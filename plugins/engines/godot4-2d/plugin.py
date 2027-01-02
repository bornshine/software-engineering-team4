"""External Game Engine Plugin: Godot 4 (2D / GDScript) for the Execution Plane.

本插件为第三层执行层提供 Godot 4 技术栈支持：
- 生成 ``TechProfile``（GDScript、godot_2d、无头构建/回放/测试命令）；
- 在 TECH-001 激活后向工程注入最小可运行 Godot 工程骨架与 ``res://tools/*.gd`` 验收脚本；
- 向执行层 AI 生产/验收提示注入 Godot 规范；
- 对产出的 ``.gd`` / ``.tscn`` / ``.json`` 文件做静态校验。
"""

from __future__ import annotations

import json
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from engine_plugins.contracts import (
    DeliberationGuidance,
    EngineCapabilities,
    EngineEnvironmentStatus,
    EnginePluginManifest,
    GameEnginePlugin,
    normalize_system_skeleton_paths,
)
from se_contracts.schemas import HandoffBundle, SessionState, TaskKind, TechProfile
from se_contracts.state_owner import atomic_write_text
from se_contracts.tech_scaffold import render_engine_theme_tokens

RULE_RUNTIME_TEMPLATE = r'''extends RefCounted
## Platform shared rule runtime (single source of truth) for Godot 4.
## scenario_replay.gd and the main project scripts share this implementation.
## API: RuleRuntime.new().create_runtime(spec, params) -> runtime;
##      runtime.init(override_state) / runtime.step(state, action, dt_ms := 0.0).

var transitions: Array = []
var initial_state: Dictionary = {}
var frame_policy: Dictionary = {}
var eval_mode: String = "sequential"
var diagnostics: Array = []
var saved_states: Dictionary = {}
var _input_mode_profiles: Dictionary = {}
var _rule_index: int = 0

static func canon_input(value: String) -> String:
	var text := value.strip_edges()
	if text.to_upper() == "IN_SE_DRIVE" or text.to_upper() == "SE_DRIVE":
		return "se_drive"
	while text.begins_with("IN_IN_"):
		text = text.substr(3)
	return text

static func equal(a: Variant, b: Variant) -> bool:
	if typeof(a) in [TYPE_FLOAT, TYPE_INT] and typeof(b) in [TYPE_FLOAT, TYPE_INT]:
		var fa := float(a)
		var fb := float(b)
		return is_finite(fa) and is_finite(fb) and abs(fa - fb) < 1e-9
	return typeof(a) == typeof(b) and a == b

static func matches(value: Variant, condition: Variant) -> bool:
	if typeof(condition) != TYPE_DICTIONARY:
		return equal(value, condition)
	for op in condition:
		var expected = condition[op]
		match op:
			"eq":
				if not equal(value, expected):
					return false
			"ne":
				if equal(value, expected):
					return false
			"in":
				if typeof(expected) != TYPE_ARRAY:
					return false
				var in_matched := false
				for item in expected:
					if equal(value, item):
						in_matched = true
						break
				if not in_matched:
					return false
			"lt", "lte", "gt", "gte":
				if typeof(value) in [TYPE_BOOL, TYPE_NIL] or typeof(expected) in [TYPE_BOOL, TYPE_NIL]:
					return false
				var vs := str(value).strip_edges()
				var es := str(expected).strip_edges()
				if not vs.is_valid_float() or not es.is_valid_float():
					return false
				var a := vs.to_float()
				var b := es.to_float()
				if not is_finite(a) or not is_finite(b):
					return false
				if (op == "lt" and a >= b) or (op == "lte" and a > b) or (op == "gt" and a <= b) or (op == "gte" and a < b):
					return false
			_:
				return false
	return true

static func _has_trigger(rule: Dictionary) -> bool:
	var has_input := rule.has("on_input") and rule.get("on_input") != null and str(rule.get("on_input")) != ""
	var has_event := rule.has("on_event") and rule.get("on_event") != null and str(rule.get("on_event")) != ""
	return has_input or has_event

static func _is_post(rule: Dictionary) -> bool:
	return str(rule.get("phase", "")).strip_edges().to_lower() == "post"

static func _is_tick_only(rule: Dictionary) -> bool:
	return bool(rule.get("on_tick", false)) and not _has_trigger(rule)

static func _is_numeric_delta_expr(expr: String) -> bool:
	var re := RegEx.new()
	if re.compile("^[+-]\\d+(?:\\.\\d+)?$") != OK:
		return false
	return re.search(expr) != null

static func _build_input_mode_profiles(rules: Array) -> Dictionary:
	var profiles: Dictionary = {}
	for rule in rules:
		if typeof(rule) != TYPE_DICTIONARY:
			continue
		if _is_tick_only(rule):
			continue
		var raw_inp = rule.get("on_input", null)
		var inp_text := str(raw_inp).strip_edges() if raw_inp != null else ""
		if inp_text == "":
			continue
		var inp := canon_input(inp_text)
		if not profiles.has(inp):
			profiles[inp] = {"has_unmoded": false, "modes": {}}
		var entry: Dictionary = profiles[inp]
		var raw_mode = rule.get("mode", null)
		var rmode := str(raw_mode).strip_edges() if raw_mode != null else ""
		if rmode != "":
			entry["modes"][rmode] = true
		else:
			entry["has_unmoded"] = true
	return profiles

func create_runtime(spec: Dictionary, params: Dictionary = {}) -> RefCounted:
	var rt = get_script().new()
	var raw_transitions = spec.get("transitions", [])
	if typeof(raw_transitions) == TYPE_ARRAY:
		rt.transitions = raw_transitions
	rt._input_mode_profiles = _build_input_mode_profiles(rt.transitions)
	var raw_initial = params.get("initial_state", spec.get("initial_state", {}))
	if typeof(raw_initial) == TYPE_DICTIONARY:
		rt.initial_state = raw_initial.duplicate(true)
	var raw_policy = params.get("frame_policy", spec.get("frame_policy", {}))
	if typeof(raw_policy) == TYPE_DICTIONARY:
		rt.frame_policy = raw_policy.duplicate(true)
	var raw_mode = params.get("eval_mode", spec.get("eval_mode", "sequential"))
	var mode_text := str(raw_mode).strip_edges().to_lower() if raw_mode != null else "sequential"
	if mode_text == "staged":
		rt.eval_mode = "staged"
	elif mode_text != "" and mode_text != "sequential":
		rt.diagnostics.append("未知 eval_mode %s，已按 sequential 求值" % mode_text)
		rt.eval_mode = "sequential"
	else:
		rt.eval_mode = "sequential"
	return rt

func init(override_state: Dictionary = {}) -> Dictionary:
	var state: Dictionary = initial_state.duplicate(true)
	if typeof(override_state) == TYPE_DICTIONARY:
		for k in override_state.keys():
			state[str(k)] = override_state[k]
	return state

func _rule_matches(rule: Dictionary, match_state: Dictionary, action: Dictionary) -> bool:
	var raw_act_input = action.get("input", "")
	var act_input := canon_input(str(raw_act_input)) if raw_act_input != null else ""
	var raw_act_event = action.get("inject_event", "")
	var act_event := str(raw_act_event).strip_edges() if raw_act_event != null else ""
	var raw_rule_input = rule.get("on_input", null)
	var rule_input := canon_input(str(raw_rule_input)) if raw_rule_input != null else ""
	if rule_input != "" and rule_input != act_input:
		return false
	var raw_rule_event = rule.get("on_event", null)
	var rule_event := str(raw_rule_event).strip_edges() if raw_rule_event != null else ""
	if rule_event != "" and rule_event != act_event:
		return false
	# mode 语义三端对齐：
	# 1) action.mode 非空时，带 rule.mode 的规则须严格相等；
	# 2) action.mode 为空时，同 on_input 同时存在无 mode 与带 mode 规则，或存在 >=2 个不同 mode 时，
	#    不触发带 rule.mode 的互斥分支；仅单一 mode 时保持向后兼容匹配。
	var rule_mode := str(rule.get("mode", "")).strip_edges() if rule.has("mode") and rule.get("mode") != null else ""
	var act_mode := str(action.get("mode", "")).strip_edges() if action.has("mode") and action.get("mode") != null else ""
	if rule_mode != "":
		if act_mode != "":
			if rule_mode != act_mode:
				return false
		elif rule_input != "" and _input_mode_profiles.has(rule_input):
			var profile: Dictionary = _input_mode_profiles[rule_input]
			var modes_map: Dictionary = profile.get("modes", {})
			if bool(profile.get("has_unmoded", false)) or modes_map.size() >= 2:
				return false
	var when_st = rule.get("when_state", {})
	if typeof(when_st) == TYPE_DICTIONARY:
		for k in when_st.keys():
			if not matches(match_state.get(k, null), when_st[k]):
				return false
	return true

func _apply_rule(state: Dictionary, rule: Dictionary, out_events: Array) -> void:
	var set_st = rule.get("set_state", {})
	if typeof(set_st) == TYPE_DICTIONARY:
		for k in set_st.keys():
			var expr = set_st[k]
			if typeof(expr) == TYPE_STRING and _is_numeric_delta_expr(expr):
				var cur := float(state.get(k, 0))
				var delta := float(expr)
				var nxt := cur + delta
				var cl = rule.get("clamp", {})
				if typeof(cl) == TYPE_DICTIONARY and cl.has(k):
					var bounds = cl[k]
					if typeof(bounds) == TYPE_ARRAY and bounds.size() >= 2:
						nxt = clampf(nxt, float(bounds[0]), float(bounds[1]))
				state[k] = nxt
			else:
				state[k] = expr
	var emit_list: Array = []
	if rule.has("emit_events") and typeof(rule.get("emit_events")) == TYPE_ARRAY:
		emit_list = rule.get("emit_events")
	elif rule.has("emit_event") and str(rule.get("emit_event")) != "":
		emit_list = [rule.get("emit_event")]
	for ev in emit_list:
		out_events.append(str(ev))

func step(state: Dictionary, action: Dictionary, dt_ms: float = 0.0) -> Dictionary:
	var current := state.duplicate(true)
	var emitted: Array = []
	var act_op := str(action.get("op", "")).strip_edges().to_lower()
	var act_slot := str(action.get("slot", "")).strip_edges()
	if act_op == "save" and act_slot != "":
		saved_states[act_slot] = current.duplicate(true)
		return {"state": current, "emitted": emitted, "diagnostics": diagnostics, "dt_ms": dt_ms}
	if act_op == "load" and act_slot != "":
		if saved_states.has(act_slot):
			current = saved_states[act_slot].duplicate(true)
		return {"state": current, "emitted": emitted, "diagnostics": diagnostics, "dt_ms": dt_ms}
	if eval_mode == "staged":
		# Phase 1: input/event rules evaluated against the pre-action snapshot.
		var input_snapshot := current.duplicate(true)
		for rule in transitions:
			_rule_index += 1
			if typeof(rule) != TYPE_DICTIONARY:
				continue
			if _is_tick_only(rule):
				continue
			if _is_post(rule) or not _has_trigger(rule):
				continue
			if not _rule_matches(rule, input_snapshot, action):
				continue
			_apply_rule(current, rule, emitted)
		# Phase 2: post/threshold rules evaluated against the updated state.
		var post_snapshot := current.duplicate(true)
		for rule in transitions:
			_rule_index += 1
			if typeof(rule) != TYPE_DICTIONARY:
				continue
			if _is_tick_only(rule):
				continue
			if not _is_post(rule) and _has_trigger(rule):
				continue
			if not _rule_matches(rule, post_snapshot, action):
				continue
			_apply_rule(current, rule, emitted)
	else:
		for rule in transitions:
			_rule_index += 1
			if typeof(rule) != TYPE_DICTIONARY:
				continue
			if _is_tick_only(rule):
				continue
			if not _rule_matches(rule, current, action):
				continue
			_apply_rule(current, rule, emitted)
	return {"state": current, "emitted": emitted, "diagnostics": diagnostics, "dt_ms": dt_ms}

func step_frame(state: Dictionary, actions: Array, dt_ms: float = 0.0) -> Dictionary:
	var current := state.duplicate(true)
	var frame_emitted: Array = []
	for act in actions:
		if typeof(act) != TYPE_DICTIONARY:
			continue
		var out := step(current, act, dt_ms)
		current = out["state"]
		for ev in out["emitted"]:
			frame_emitted.append(ev)
	var break_event := str(frame_policy.get("break_priority_event", ""))
	var suppressed := {}
	var raw_suppressed = frame_policy.get("suppressed_on_break", [])
	if typeof(raw_suppressed) == TYPE_ARRAY:
		for item in raw_suppressed:
			suppressed[str(item)] = true
	var suppress_frame := break_event != "" and frame_emitted.has(break_event)
	var emitted: Array = []
	for ev in frame_emitted:
		if suppress_frame and suppressed.has(str(ev)):
			continue
		emitted.append(ev)
	return {"state": current, "emitted": emitted, "diagnostics": diagnostics, "dt_ms": dt_ms}'''

REPLAY_TEMPLATE = r'''extends SceneTree
## Authoritative scenario/v1 replay harness for Godot 4 (injected by engine plugin).
## 规则求值核心统一来自平台共享运行时 res://tools/rule_runtime.gd（单一事实源）。

const RuleRuntime = preload("res://tools/rule_runtime.gd")

func _emit(result: Dictionary) -> void:
	print(JSON.stringify(result))
	quit(0)

func _load_system_spec(req_id: String) -> Variant:
	var slug := req_id.to_lower()
	var candidates := [
		"res://src/systems/%s/%s_system.json" % [slug, slug],
		"res://game/src/systems/%s/%s_system.json" % [slug, slug],
		"res://%s_system.json" % slug,
	]
	for rel in candidates:
		if FileAccess.file_exists(rel):
			var parsed = JSON.parse_string(FileAccess.get_file_as_string(rel))
			if typeof(parsed) == TYPE_DICTIONARY:
				return parsed
	return null

func _canon_input(value: String) -> String:
	return RuleRuntime.canon_input(value)

func _collect_injected_events(scenario: Dictionary) -> Dictionary:
	var injected := {}
	var steps = scenario.get("steps", [])
	if typeof(steps) == TYPE_ARRAY:
		for step in steps:
			if typeof(step) != TYPE_DICTIONARY:
				continue
			var actions = step.get("actions", [])
			if typeof(actions) != TYPE_ARRAY:
				continue
			for act in actions:
				if typeof(act) != TYPE_DICTIONARY:
					continue
				if act.get("inject_event") != null:
					var ev_text := str(act.get("inject_event")).strip_edges()
					if ev_text != "":
						injected[ev_text] = true
	return injected

func _has_input_action(scenario: Dictionary) -> bool:
	var steps = scenario.get("steps", [])
	if typeof(steps) == TYPE_ARRAY:
		for step in steps:
			if typeof(step) != TYPE_DICTIONARY:
				continue
			var actions = step.get("actions", [])
			if typeof(actions) != TYPE_ARRAY:
				continue
			for act in actions:
				if typeof(act) != TYPE_DICTIONARY:
					continue
				if act.get("input") != null and str(act.get("input")).strip_edges() != "":
					return true
	return false

func _has_any_action(scenario: Dictionary) -> bool:
	var steps = scenario.get("steps", [])
	if typeof(steps) == TYPE_ARRAY:
		for step in steps:
			if typeof(step) != TYPE_DICTIONARY:
				continue
			var actions = step.get("actions", [])
			if typeof(actions) == TYPE_ARRAY and not actions.is_empty():
				return true
	return false

func _to_finite_number(v: Variant) -> Variant:
	if typeof(v) == TYPE_BOOL or typeof(v) == TYPE_NIL:
		return null
	if typeof(v) == TYPE_INT or typeof(v) == TYPE_FLOAT:
		var f := float(v)
		return f if is_finite(f) else null
	if typeof(v) == TYPE_STRING:
		var text := str(v).strip_edges()
		var num_re := RegEx.new()
		if num_re.compile("^[+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:[eE][+-]?\\d+)?$") != OK:
			return null
		if num_re.search(text) == null:
			return null
		var parsed := text.to_float()
		return parsed if is_finite(parsed) else null
	return null

func _expected_state_matches(actual: Variant, expected_v: Variant) -> bool:
	if typeof(actual) in [TYPE_INT, TYPE_FLOAT] and typeof(expected_v) in [TYPE_INT, TYPE_FLOAT]:
		return RuleRuntime.equal(actual, expected_v)
	if typeof(expected_v) == TYPE_STRING:
		var s := str(expected_v).strip_edges()
		var cmp_re := RegEx.new()
		if cmp_re.compile("^(>=|<=|!=|==|>|<)\\s*([+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:[eE][+-]?\\d+)?)$") == OK:
			var m := cmp_re.search(s)
			if m != null:
				var num = _to_finite_number(actual)
				var rhs := m.get_string(2).to_float()
				if num == null or not is_finite(rhs):
					return false
				var n := float(num)
				match m.get_string(1):
					">":
						return n > rhs
					">=":
						return n >= rhs - 1e-9
					"<":
						return n < rhs
					"<=":
						return n <= rhs + 1e-9
					"==":
						return abs(n - rhs) < 1e-9
					"!=":
						return abs(n - rhs) >= 1e-9
				return false
		var rng_re := RegEx.new()
		if rng_re.compile("^([+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:[eE][+-]?\\d+)?)\\s*(?:~|\\.\\.)\\s*([+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:[eE][+-]?\\d+)?)$") == OK:
			var r := rng_re.search(s)
			if r != null:
				var rng_num = _to_finite_number(actual)
				var lo := r.get_string(1).to_float()
				var hi := r.get_string(2).to_float()
				if rng_num == null or not is_finite(lo) or not is_finite(hi):
					return false
				var rn := float(rng_num)
				return rn >= lo - 1e-9 and rn <= hi + 1e-9
	return RuleRuntime.equal(actual, expected_v)

func _scenario_tautology_reason(scenario: Dictionary) -> String:
	if not _has_any_action(scenario):
		return "场景 steps 不包含任何可执行动作（空步），回放器不会触发任何状态转移（空步场景，禁止作为验收依据）"
	var initial = scenario.get("initial_state", {})
	if typeof(initial) != TYPE_DICTIONARY:
		initial = {}
	var expect = scenario.get("expect", {})
	if typeof(expect) != TYPE_DICTIONARY:
		expect = {}
	var injected := _collect_injected_events(scenario)
	var expected_events: Array = []
	var raw_events = expect.get("events_include", [])
	if typeof(raw_events) == TYPE_ARRAY:
		for ev in raw_events:
			if ev == null:
				continue
			var inc_text := str(ev).strip_edges()
			if inc_text != "":
				expected_events.append(inc_text)
	var excluded_events: Array = []
	var raw_excluded = expect.get("events_exclude", [])
	if typeof(raw_excluded) == TYPE_ARRAY:
		for ex in raw_excluded:
			if ex == null:
				continue
			var ex_text := str(ex).strip_edges()
			if ex_text != "":
				excluded_events.append(ex_text)
	if not expected_events.is_empty():
		var all_injected := true
		for ev in expected_events:
			if not injected.has(ev):
				all_injected = false
		if all_injected:
			return "期望事件全部由 inject_event 注入提供（回显），不能证明实现产生了事件（恒真场景，禁止作为通过依据）"
	var state_changes: Array = []
	var final_state = expect.get("final_state", {})
	if typeof(final_state) == TYPE_DICTIONARY:
		for k in final_state.keys():
			var sk := str(k)
			if not initial.has(sk) or not RuleRuntime.equal(initial.get(sk), final_state[k]):
				state_changes.append(sk)
	var legacy_assertion := false
	var legacy_states = expect.get("states", {})
	if typeof(legacy_states) == TYPE_DICTIONARY and not legacy_states.is_empty():
		legacy_assertion = true
	var legacy_emitted = expect.get("emitted_events", [])
	if typeof(legacy_emitted) == TYPE_ARRAY and not legacy_emitted.is_empty():
		legacy_assertion = true
	var is_input_negative := (not excluded_events.is_empty()) and _has_input_action(scenario)
	if expected_events.is_empty() and state_changes.is_empty() and not legacy_assertion and not is_input_negative:
		return "场景未断言任何状态变化、非注入事件或带 input 驱动的 events_exclude 负向抑制（空跑/同义反复场景，禁止作为通过依据）"
	if not state_changes.is_empty() and not injected.is_empty() and not _has_input_action(scenario):
		return "期望状态变化完全由 inject_event 注入造成，缺少 input 动作驱动实现逻辑（恒真场景，禁止作为通过依据）"
	return ""

func _init() -> void:
	var args := OS.get_cmdline_user_args()
	if args.is_empty():
		_emit({
			"passed": false,
			"scenario_id": "",
			"req_id": "",
			"covers": [],
			"final_state": {},
			"emitted_events": [],
			"errors": ["缺少 scenario/v1 文件路径参数"],
		})
		return
	var scen_path := str(args[0])
	if not FileAccess.file_exists(scen_path):
		_emit({
			"passed": false,
			"scenario_id": "",
			"req_id": "",
			"covers": [],
			"final_state": {},
			"emitted_events": [],
			"errors": ["无法打开场景文件: %s" % scen_path],
		})
		return
	var scenario = JSON.parse_string(FileAccess.get_file_as_string(scen_path))
	if typeof(scenario) != TYPE_DICTIONARY:
		_emit({
			"passed": false,
			"scenario_id": "",
			"req_id": "",
			"covers": [],
			"final_state": {},
			"emitted_events": [],
			"errors": ["无法解析场景 JSON"],
		})
		return

	var scenario_id := str(scenario.get("scenario_id", ""))
	var req_id := str(scenario.get("req_id", ""))
	var covers: Array = []
	var raw_covers = scenario.get("covers", [])
	if typeof(raw_covers) == TYPE_ARRAY:
		for c in raw_covers:
			covers.append(str(c))
	var initial_state: Dictionary = {}
	var raw_initial = scenario.get("initial_state", {})
	if typeof(raw_initial) == TYPE_DICTIONARY:
		for k in raw_initial.keys():
			initial_state[str(k)] = raw_initial[k]

	var impl = _load_system_spec(req_id)
	if impl == null or typeof(impl) != TYPE_DICTIONARY:
		_emit({
			"passed": false,
			"scenario_id": scenario_id,
			"req_id": req_id,
			"covers": covers,
			"final_state": initial_state,
			"emitted_events": [],
			"errors": ["缺少系统实现文件 game/src/systems/%s/%s_system.json" % [req_id.to_lower(), req_id.to_lower()]],
		})
		return

	var errors: Array = []
	var declared_inputs := {}
	var raw_inputs = impl.get("inputs", [])
	if typeof(raw_inputs) == TYPE_ARRAY:
		for inp in raw_inputs:
			declared_inputs[_canon_input(str(inp))] = true
	var declared_states := {}
	var raw_declared_states = impl.get("states", null)
	if typeof(raw_declared_states) == TYPE_ARRAY:
		for st_name in raw_declared_states:
			declared_states[str(st_name)] = true
	else:
		for k in initial_state.keys():
			declared_states[str(k)] = true
	var declared_events := {}
	var raw_declared_events = impl.get("events", null)
	if typeof(raw_declared_events) == TYPE_ARRAY:
		for ev_name in raw_declared_events:
			declared_events[str(ev_name)] = true
	var steps = scenario.get("steps", [])
	if typeof(steps) == TYPE_ARRAY:
		for step in steps:
			if typeof(step) != TYPE_DICTIONARY:
				continue
			var actions = step.get("actions", [])
			if typeof(actions) != TYPE_ARRAY:
				continue
			for act in actions:
				if typeof(act) != TYPE_DICTIONARY:
					continue
				if act.get("input") != null and str(act.get("input")).strip_edges() != "":
					var inp_id := _canon_input(str(act.get("input")))
					if not declared_inputs.is_empty() and not declared_inputs.has(inp_id):
						errors.append("系统实现未声明输入 %s" % inp_id)

	var emitted: Array = []
	var transitions: Array = []
	var raw_transitions = impl.get("transitions", [])
	if typeof(raw_transitions) == TYPE_ARRAY:
		transitions = raw_transitions
	# 空 transitions 拦截（与 Python/HTML 解释器对齐）：有正向期望但无可执行规则
	# 不得放行（空实现 + 期望等于初值即可 passed 属于假绿）。
	var expect_pre = scenario.get("expect", {})
	var has_positive_expectation := false
	if typeof(expect_pre) == TYPE_DICTIONARY:
		var fs_pre = expect_pre.get("final_state", {})
		if typeof(fs_pre) == TYPE_DICTIONARY and not fs_pre.is_empty():
			has_positive_expectation = true
		var ei_pre = expect_pre.get("events_include", [])
		if typeof(ei_pre) == TYPE_ARRAY and not ei_pre.is_empty():
			has_positive_expectation = true
		var st_pre = expect_pre.get("states", {})
		if typeof(st_pre) == TYPE_DICTIONARY and not st_pre.is_empty():
			has_positive_expectation = true
		var ee_pre = expect_pre.get("events_exclude", [])
		if typeof(ee_pre) == TYPE_ARRAY:
			for ex_ev in ee_pre:
				if ex_ev != null and str(ex_ev).strip_edges() != "":
					has_positive_expectation = true
					break
		var em_pre = expect_pre.get("emitted_events", [])
		if typeof(em_pre) == TYPE_ARRAY and not em_pre.is_empty():
			has_positive_expectation = true
	if transitions.is_empty() and has_positive_expectation:
		_emit({
			"passed": false,
			"scenario_id": scenario_id,
			"req_id": req_id,
			"covers": covers,
			"final_state": initial_state,
			"emitted_events": [],
			"errors": ["系统实现 %s 缺少可执行 transitions，无法证明场景断言（禁止空实现回放假绿）" % req_id],
		})
		return
	# 恒真/空跑场景拦截（与 Python/HTML 解释器同一语义）。
	var tautology_reason := _scenario_tautology_reason(scenario)
	if tautology_reason != "":
		_emit({
			"passed": false,
			"scenario_id": scenario_id,
			"req_id": req_id,
			"covers": covers,
			"final_state": initial_state,
			"emitted_events": [],
			"injected_events": _collect_injected_events(scenario).keys(),
			"errors": [tautology_reason],
		})
		return
	var runtime = RuleRuntime.new().create_runtime(impl)
	var state: Dictionary = runtime.init(initial_state)
	# 逐帧驱动共享规则运行时：同一结算帧内 break_priority_event 压制 suppressed_on_break。
	if typeof(steps) == TYPE_ARRAY:
		for step in steps:
			if typeof(step) != TYPE_DICTIONARY:
				continue
			var actions = step.get("actions", [])
			if typeof(actions) != TYPE_ARRAY:
				actions = []
			var frame_out: Dictionary = runtime.step_frame(state, actions, 0.0)
			state = frame_out["state"]
			for ev in frame_out["emitted"]:
				emitted.append(str(ev))

	var expect = scenario.get("expect", {})
	if typeof(expect) != TYPE_DICTIONARY:
		expect = {}
	var expected_final = expect.get("final_state", {})
	if typeof(expected_final) == TYPE_DICTIONARY:
		for k in expected_final.keys():
			if not _expected_state_matches(state.get(k), expected_final[k]):
				errors.append("期望 %s=%s，实际=%s" % [str(k), JSON.stringify(expected_final[k], "", true, true), JSON.stringify(state.get(k), "", true, true)])
	var include_events = expect.get("events_include", [])
	if typeof(include_events) == TYPE_ARRAY:
		for ev in include_events:
			if ev == null:
				continue
			var inc_ev := str(ev).strip_edges()
			if inc_ev == "":
				continue
			if not emitted.has(inc_ev):
				errors.append("期望触发事件 %s 未触发（实际=%s）" % [inc_ev, JSON.stringify(emitted)])
	var exclude_events = expect.get("events_exclude", [])
	if typeof(exclude_events) == TYPE_ARRAY:
		for ev in exclude_events:
			if ev == null:
				continue
			var exc_ev := str(ev).strip_edges()
			if exc_ev == "":
				continue
			if emitted.has(exc_ev):
				errors.append("禁用事件 %s 被错误触发" % exc_ev)
	var expect_states = expect.get("states", null)
	if typeof(expect_states) == TYPE_DICTIONARY:
		for k in expect_states.keys():
			var sk := str(k)
			if not declared_states.is_empty() and not declared_states.has(sk):
				errors.append("Expected state %s not declared in system implementation." % sk)
			elif not transitions.is_empty() and state.has(sk) and not _expected_state_matches(state.get(sk), expect_states[k]):
				errors.append("State mismatch for %s: expected=%s, actual=%s" % [sk, JSON.stringify(expect_states[k], "", true, true), JSON.stringify(state.get(sk), "", true, true)])
	var expect_emitted = expect.get("emitted_events", null)
	if typeof(expect_emitted) == TYPE_ARRAY:
		for ev in expect_emitted:
			if ev == null:
				continue
			var exp_ev := str(ev).strip_edges()
			if exp_ev == "":
				continue
			if not declared_events.is_empty() and not declared_events.has(exp_ev) and not emitted.has(exp_ev):
				errors.append("Expected event %s not declared or emitted by system implementation." % exp_ev)

	_emit({
		"passed": errors.is_empty(),
		"scenario_id": scenario_id,
		"req_id": req_id,
		"covers": covers,
		"final_state": state,
		"emitted_events": emitted,
		"injected_events": _collect_injected_events(scenario).keys(),
		"errors": errors,
	})'''

UNIT_TEST_TEMPLATE = r'''extends SceneTree
## Generic Godot 4 unit/integration test runner for the project.
## 1) Validates the base project files and system declaration JSON.
## 2) Recursively discovers and runs every test script under
##    res://tests/systems/ and res://tests/integration/.
##    - SceneTree scripts run in an isolated headless child process (exit code).
##    - RefCounted/Node scripts are instantiated and executed via run() or all
##      test_*() methods; bool/Dictionary/Array results and error properties are
##      checked, and nodes are freed to avoid leaks.
## Exits 0 only when structure checks and all discovered tests pass.

const TEST_ROOTS := ["res://tests/systems", "res://tests/integration"]
const SELF_PATH := "res://tools/run_unit_tests.gd"


func _init() -> void:
	var errors: Array = []
	for rel in ["res://project.godot", "res://scenes/main.tscn", "res://src/main.gd"]:
		if not FileAccess.file_exists(rel):
			errors.append("缺少工程文件 %s" % rel)
	var systems_dir := "res://src/systems"
	var checked := 0
	if DirAccess.dir_exists_absolute(systems_dir):
		for dir_name in _list_dirs(systems_dir):
			var file_rel := "%s/%s/%s_system.json" % [systems_dir, dir_name, dir_name]
			if FileAccess.file_exists(file_rel):
				checked += 1
				var parsed = JSON.parse_string(FileAccess.get_file_as_string(file_rel))
				if typeof(parsed) != TYPE_DICTIONARY:
					errors.append("系统实现 JSON 无效: %s" % file_rel)
	var scoped_ids: Array[String] = _smoke_scope_ids()
	var scoped_set: Dictionary = {}
	for req_id in scoped_ids:
		scoped_set[req_id.to_upper()] = true
	var test_files: Array[String] = []
	var discovered := 0
	var skipped_out_of_scope := 0
	for root in TEST_ROOTS:
		var root_files: Array[String] = []
		_collect_gd_files(root, root_files)
		var category := "integration" if root == "res://tests/integration" else "systems"
		for res_path in root_files:
			discovered += 1
			if _test_in_smoke_scope(category, res_path, scoped_ids, scoped_set):
				test_files.append(res_path)
			else:
				skipped_out_of_scope += 1
	test_files.sort()
	var passed := 0
	var failed := 0
	var skipped := 0
	var results: Array = []
	for res_path in test_files:
		var outcome: Dictionary = _run_test_file(res_path)
		var status := str(outcome.get("status", "failed"))
		if status == "passed":
			passed += 1
			results.append({"path": res_path, "status": "passed"})
		elif status == "skipped":
			skipped += 1
			results.append({"path": res_path, "status": "skipped", "reason": str(outcome.get("reason", ""))})
		else:
			failed += 1
			var reason := str(outcome.get("reason", "failed"))
			errors.append("%s: %s" % [res_path, reason])
			results.append({
				"path": res_path,
				"status": "failed",
				"reason": reason,
				"output": str(outcome.get("output", "")),
			})
	print("UNIT TESTS: discovered=%d executed=%d passed=%d failed=%d skipped=%d" % [
		discovered, passed + failed, passed, failed, skipped
	])
	for result_item in results:
		var line := "  [%s] %s" % [str(result_item.get("status", "")), str(result_item.get("path", ""))]
		if str(result_item.get("reason", "")) != "":
			line += " :: " + str(result_item.get("reason", ""))
		print(line)
	var payload: Dictionary = {
		"passed": errors.is_empty() and failed == 0,
		"checked_systems": checked,
		"discovered": discovered,
		"executed": passed + failed,
		"passed_count": passed,
		"failed_count": failed,
		"skipped_count": skipped,
		"skipped_out_of_scope": skipped_out_of_scope,
		"errors": errors,
		"results": results,
	}
	if not scoped_ids.is_empty():
		payload["scoped_req_ids"] = scoped_ids
	print(JSON.stringify(payload))
	quit(0 if (errors.is_empty() and failed == 0) else 1)


func _smoke_scope_ids() -> Array[String]:
	# 与 HTML5 run_smoke_tests.mjs / web-canvas-ts run_tests.mjs 完全一致的
	# SE_SMOKE_REQ_IDS 语义：逗号分隔、去重、大小写不敏感；未设置/为空时跑全量。
	var raw := OS.get_environment("SE_SMOKE_REQ_IDS").strip_edges()
	var ids: Array[String] = []
	if raw == "":
		return ids
	var seen: Dictionary = {}
	for part in raw.split(","):
		var clean := str(part).strip_edges()
		if clean == "":
			continue
		var key := clean.to_upper()
		if seen.has(key):
			continue
		seen[key] = true
		ids.append(clean)
	return ids


func _path_contains_req_id(rel_path: String, req_id: String) -> bool:
	var token := str(req_id).strip_edges().to_lower()
	if token == "":
		return false
	var lowered := str(rel_path).to_lower()
	var start := 0
	while true:
		var idx := lowered.find(token, start)
		if idx < 0:
			return false
		var before_ok := idx == 0 or "/._-".find(lowered.substr(idx - 1, 1)) >= 0
		var end_idx := idx + token.length()
		var after_ok := end_idx >= lowered.length() or "/._-".find(lowered.substr(end_idx, 1)) >= 0
		if before_ok and after_ok:
			return true
		start = idx + 1
	return false


func _test_in_smoke_scope(category: String, res_path: String, scoped_ids: Array[String], scoped_set: Dictionary) -> bool:
	if scoped_ids.is_empty():
		return true
	if category == "systems":
		for req_id in scoped_ids:
			if _path_contains_req_id(res_path, req_id):
				return true
		return false
	# tests/integration/：与 HTML5/web-canvas-ts 一致，只有作用域显式包含
	# INTEG-RUNTIME 或路径本身指向 integ-runtime 的集成测试才运行。
	if scoped_set.has("INTEG-RUNTIME"):
		return true
	return res_path.to_lower().find("integ-runtime") >= 0


func _list_dirs(dir_path: String) -> Array[String]:
	var out: Array[String] = []
	if not DirAccess.dir_exists_absolute(dir_path):
		return out
	var da := DirAccess.open(dir_path)
	if da == null:
		return out
	da.list_dir_begin()
	var name := da.get_next()
	while name != "":
		if da.current_is_dir() and not name.begins_with("."):
			out.append(name)
		name = da.get_next()
	da.list_dir_end()
	return out


func _collect_gd_files(dir_path: String, out: Array[String]) -> void:
	if not DirAccess.dir_exists_absolute(dir_path):
		return
	var da := DirAccess.open(dir_path)
	if da == null:
		return
	da.list_dir_begin()
	var name := da.get_next()
	while name != "":
		if not name.begins_with("."):
			var full := dir_path.path_join(name)
			if da.current_is_dir():
				_collect_gd_files(full, out)
			elif name.ends_with(".gd"):
				if name.to_lower() != "run_unit_tests.gd" and full != SELF_PATH and not out.has(full):
					out.append(full)
		name = da.get_next()
	da.list_dir_end()


func _script_source(res_path: String) -> String:
	var file := FileAccess.open(res_path, FileAccess.READ)
	if file == null:
		return ""
	var text := file.get_as_text()
	file.close()
	return text


func _has_scene_tree_base(src: String) -> bool:
	var rx := RegEx.new()
	if rx.compile("(?m)^\\s*extends\\s+SceneTree\\b") == OK:
		if rx.search(src) != null:
			return true
	return false


func _tail_text(text: String, limit: int) -> String:
	var trimmed := text.strip_edges()
	if trimmed.length() <= limit:
		return trimmed
	return "..." + trimmed.substr(trimmed.length() - limit + 3)


func _run_scenetree_script(res_path: String) -> Dictionary:
	var project_root := ProjectSettings.globalize_path("res://")
	if project_root.ends_with("/"):
		project_root = project_root.substr(0, project_root.length() - 1)
	var args := PackedStringArray()
	args.append("--headless")
	args.append("--no-header")
	args.append("--path")
	args.append(project_root)
	args.append("--script")
	args.append(res_path)
	var output: Array = []
	var exit_code := OS.execute(OS.get_executable_path(), args, output, true)
	var text := ""
	for line in output:
		text += str(line) + "\n"
	if exit_code != 0:
		return {
			"status": "failed",
			"reason": "exit_code=%d" % exit_code,
			"output": _tail_text(text, 2000),
		}
	return {"status": "passed", "output": _tail_text(text, 400)}


func _collect_test_methods(instance: Object) -> Array[String]:
	var names: Array[String] = []
	for info in instance.get_method_list():
		var mname := str(info.get("name", ""))
		if not mname.begins_with("test_"):
			continue
		var args_list = info.get("args", [])
		if args_list is Array and not (args_list as Array).is_empty():
			continue
		if not names.has(mname):
			names.append(mname)
	names.sort()
	return names


func _interpret_result(outcome: Variant) -> Dictionary:
	if outcome == null:
		return {"passed": true}
	var kind := typeof(outcome)
	if kind == TYPE_BOOL:
		var ok := bool(outcome)
		return {"passed": ok, "reason": "" if ok else "返回 false"}
	if kind == TYPE_INT:
		var code := int(outcome)
		return {"passed": code == 0, "reason": "" if code == 0 else "返回非零整数 %d" % code}
	if kind == TYPE_STRING:
		var text := str(outcome).strip_edges()
		if text == "":
			return {"passed": true}
		var upper := text.to_upper()
		if upper.begins_with("FAIL") or upper.find("FAIL:") >= 0 or upper.find("ERROR:") >= 0:
			return {"passed": false, "reason": text}
		return {"passed": true}
	if kind == TYPE_ARRAY:
		var items: Array = outcome
		if items.is_empty():
			return {"passed": true}
		var parts: Array[String] = []
		for entry in items:
			parts.append(str(entry))
		return {"passed": false, "reason": " | ".join(parts)}
	if kind == TYPE_DICTIONARY:
		var d: Dictionary = outcome
		var failed := false
		var reasons: Array[String] = []
		for flag_key in ["passed", "ok", "success"]:
			if d.has(flag_key) and typeof(d[flag_key]) == TYPE_BOOL and not bool(d[flag_key]):
				failed = true
		for list_key in ["errors", "failures"]:
			if d.has(list_key) and d[list_key] is Array and not (d[list_key] as Array).is_empty():
				failed = true
				for item in (d[list_key] as Array):
					reasons.append(str(item))
		if d.has("failed") and (typeof(d["failed"]) == TYPE_INT or typeof(d["failed"]) == TYPE_FLOAT) and int(d["failed"]) > 0:
			failed = true
		if failed:
			if reasons.is_empty():
				reasons.append(str(d.get("reason", d.get("message", "返回 passed=false"))))
			return {"passed": false, "reason": " | ".join(reasons)}
		return {"passed": true}
	return {"passed": true}


func _instance_error_reason(instance: Variant) -> String:
	if instance == null:
		return ""
	for prop in ["errors", "failures"]:
		var value = instance.get(prop)
		if value is Array and not (value as Array).is_empty():
			var parts: Array[String] = []
			for entry in (value as Array):
				parts.append(str(entry))
			return " | ".join(parts)
	if instance.get("failed") is bool and bool(instance.get("failed")):
		return "failed=true"
	return ""


func _free_instance(instance: Variant) -> void:
	if instance == null:
		return
	if instance is Node:
		var node: Node = instance
		if node.get_parent() != null:
			node.get_parent().remove_child(node)
		node.free()


func _run_obj_script(res_path: String) -> Dictionary:
	var script_res = load(res_path)
	if script_res == null or not (script_res is Script):
		return {"status": "failed", "reason": "无法加载测试脚本"}
	var instance: Variant = script_res.new()
	if instance == null:
		return {"status": "failed", "reason": "无法实例化测试脚本（需要无参构造）"}
	var methods: Array[String] = []
	if instance.has_method("run"):
		methods.append("run")
	else:
		methods = _collect_test_methods(instance)
	if methods.is_empty():
		_free_instance(instance)
		return {"status": "skipped", "reason": "未发现 run() 或 test_*() 入口"}
	var failures: Array[String] = []
	for method_name in methods:
		var outcome = instance.call(method_name)
		var verdict := _interpret_result(outcome)
		if not verdict.get("passed", false):
			failures.append("%s: %s" % [method_name, str(verdict.get("reason", "失败"))])
			continue
		var prop_error := _instance_error_reason(instance)
		if prop_error != "":
			failures.append("%s: %s" % [method_name, prop_error])
	_free_instance(instance)
	if failures.is_empty():
		return {"status": "passed"}
	return {"status": "failed", "reason": "; ".join(failures), "output": "; ".join(failures)}


func _run_test_file(res_path: String) -> Dictionary:
	var src := _script_source(res_path)
	if src.strip_edges() == "":
		return {"status": "failed", "reason": "测试脚本为空或无法读取"}
	if _has_scene_tree_base(src):
		return _run_scenetree_script(res_path)
	var script_res = load(res_path)
	if script_res is Script and str(script_res.get_instance_base_type()) == "SceneTree":
		return _run_scenetree_script(res_path)
	return _run_obj_script(res_path)
'''

PERF_PROBE_TEMPLATE = r'''extends SceneTree
## Headless frame-budget probe used by QA-FINAL runtime_harness.
## 与 HTML5 perf_probe.mjs 反假绿契约对齐：只有项目提供真实业务模块
## res://src/perf_probe.gd（导出 run_perf_probe(fps, seconds) -> Dictionary，
## 返回 {passed: bool, worst_frame_ms: float}）时才实测并汇报真实结果；
## 未提供时诚实输出 NOT_RUN/unsupported，绝不伪造帧耗时数值。

func _init() -> void:
	var args := OS.get_cmdline_user_args()
	var fps := 60.0
	var seconds := 30.0
	for i in range(args.size()):
		if str(args[i]) == "--fps" and i + 1 < args.size():
			fps = float(args[i + 1])
		elif str(args[i]) == "--seconds" and i + 1 < args.size():
			seconds = float(args[i + 1])
	if fps <= 0.0:
		fps = 60.0
	if seconds <= 0.0:
		seconds = 1.0
	var hook_path := "res://src/perf_probe.gd"
	if not FileAccess.file_exists(hook_path):
		print(JSON.stringify({
			"passed": false,
			"result": "NOT_RUN",
			"run_mode": "NONE",
			"unsupported": true,
			"engine": "godot4-2d",
			"fps_target": fps,
			"seconds": seconds,
			"reason": "未提供真实性能采样实现（需在 res://src/perf_probe.gd 导出 run_perf_probe）；不伪造 worst_frame_ms 等数值。",
		}))
		quit(0)
		return
	var script_res = load(hook_path)
	if script_res == null or not (script_res is Script):
		_fail("无法加载性能采样模块 res://src/perf_probe.gd", fps, seconds)
		return
	var instance: Variant = script_res.new()
	if instance == null:
		_fail("无法实例化性能采样模块（需要无参构造）", fps, seconds)
		return
	if not instance.has_method("run_perf_probe"):
		_fail("性能采样模块必须导出 run_perf_probe(fps, seconds) 方法", fps, seconds)
		return
	var method_args := _method_args(instance, "run_perf_probe")
	var result: Variant = null
	if method_args.is_empty():
		result = instance.call("run_perf_probe")
	else:
		result = instance.call("run_perf_probe", fps, seconds)
	if typeof(result) != TYPE_DICTIONARY:
		_fail("run_perf_probe 必须返回 { passed: bool, worst_frame_ms: number, ... }", fps, seconds)
		return
	var data: Dictionary = result
	if typeof(data.get("passed", null)) != TYPE_BOOL:
		_fail("run_perf_probe 返回缺少布尔 passed 字段", fps, seconds)
		return
	var worst = data.get("worst_frame_ms", null)
	if typeof(worst) != TYPE_INT and typeof(worst) != TYPE_FLOAT:
		_fail("run_perf_probe 返回缺少数值 worst_frame_ms 字段", fps, seconds)
		return
	var worst_value := float(worst)
	if is_nan(worst_value) or is_inf(worst_value):
		_fail("run_perf_probe 返回的 worst_frame_ms 不是有限数值", fps, seconds)
		return
	var passed := bool(data["passed"])
	var payload := {
		"passed": passed,
		"result": "PASS" if passed else "FAIL",
		"run_mode": "REAL",
		"engine": "godot4-2d",
		"fps_target": fps,
		"seconds": seconds,
		"worst_frame_ms": worst_value,
	}
	for key in data.keys():
		if not payload.has(key):
			payload[key] = data[key]
	print(JSON.stringify(payload))
	quit(0 if passed else 1)


func _method_args(instance: Variant, method_name: String) -> Array:
	for info in instance.get_method_list():
		if str(info.get("name", "")) == method_name:
			var raw = info.get("args", [])
			if raw is Array:
				return raw
			return []
	return []


func _fail(message: String, fps: float, seconds: float) -> void:
	print(JSON.stringify({
		"passed": false,
		"result": "FAIL",
		"run_mode": "REAL",
		"engine": "godot4-2d",
		"fps_target": fps,
		"seconds": seconds,
		"errors": [message],
	}))
	quit(1)
'''

SAVE_LOAD_TEMPLATE = r'''extends SceneTree
## JSON save/load roundtrip check for runtime_harness.save_load_roundtrip.
## 与 HTML5 save_load_check.mjs 反假绿契约对齐：仅在项目提供真实业务模块
## res://src/save_load.gd（导出 save_state(state) 与 load_state(data)）时
## 才执行真实往返校验；未提供时诚实输出 NOT_RUN/unsupported，绝不伪造通过。

func _init() -> void:
	var hook_path := "res://src/save_load.gd"
	if not FileAccess.file_exists(hook_path):
		print(JSON.stringify({
			"passed": false,
			"result": "NOT_RUN",
			"run_mode": "NONE",
			"unsupported": true,
			"engine": "godot4-2d",
			"reason": "未提供真实存读档实现（需在 res://src/save_load.gd 导出 save_state/load_state）；不伪造存档往返校验。",
		}))
		quit(0)
		return
	var script_res = load(hook_path)
	if script_res == null or not (script_res is Script):
		_fail("无法加载存读档模块 res://src/save_load.gd")
		return
	var instance: Variant = script_res.new()
	if instance == null:
		_fail("无法实例化存读档模块（需要无参构造）")
		return
	if not instance.has_method("save_state") or not instance.has_method("load_state"):
		_fail("存读档模块必须导出 save_state() 与 load_state() 方法")
		return
	var original := {
		"slot": 1,
		"engine": "godot4-2d",
		"state": {"progress": 3, "flags": {"talked": true, "clues": ["a", "b"]}},
	}
	var saved: Variant = instance.call("save_state", original)
	if typeof(saved) == TYPE_NIL:
		_fail("save_state() 未返回可序列化存档数据")
		return
	var transport: Variant = saved
	if typeof(saved) == TYPE_STRING:
		var parsed = JSON.parse_string(str(saved))
		if parsed == null:
			_fail("save_state() 返回的存档字符串不是合法 JSON")
			return
	else:
		transport = saved.duplicate(true) if typeof(saved) == TYPE_DICTIONARY else saved
	var loaded: Variant = instance.call("load_state", transport)
	var equal := _deep_equal(loaded, original) or (
		typeof(loaded) == TYPE_DICTIONARY
		and (loaded as Dictionary).has("state")
		and _deep_equal((loaded as Dictionary).get("state"), original["state"])
	)
	var payload := {
		"passed": equal,
		"result": "PASS" if equal else "FAIL",
		"run_mode": "REAL",
		"engine": "godot4-2d",
	}
	if not equal:
		payload["errors"] = ["save_state/load_state 往返后的状态与原始状态不一致"]
	print(JSON.stringify(payload))
	quit(0 if equal else 1)


func _deep_equal(a: Variant, b: Variant) -> bool:
	var ta := typeof(a)
	var tb := typeof(b)
	if (ta == TYPE_INT or ta == TYPE_FLOAT) and (tb == TYPE_INT or tb == TYPE_FLOAT):
		return absf(float(a) - float(b)) < 0.000001
	if ta != tb:
		return false
	if ta == TYPE_DICTIONARY:
		var da: Dictionary = a
		var db: Dictionary = b
		if da.size() != db.size():
			return false
		for key in da.keys():
			if not db.has(key):
				return false
			if not _deep_equal(da[key], db[key]):
				return false
		return true
	if ta == TYPE_ARRAY:
		var aa: Array = a
		var ab: Array = b
		if aa.size() != ab.size():
			return false
		for i in range(aa.size()):
			if not _deep_equal(aa[i], ab[i]):
				return false
		return true
	return a == b


func _fail(message: String) -> void:
	print(JSON.stringify({
		"passed": false,
		"result": "FAIL",
		"run_mode": "REAL",
		"engine": "godot4-2d",
		"errors": [message],
	}))
	quit(1)
'''

RENDER_PREVIEW_TEMPLATE = r'''extends SceneTree
## Asset existence/preview probe for runtime_harness.render_preview.

func _init() -> void:
	var args := OS.get_cmdline_user_args()
	if args.is_empty():
		print(JSON.stringify({"passed": true, "skipped": true, "reason": "未提供 asset_file"}))
		quit(0)
		return
	var target := str(args[0])
	var candidates := [target, "res://%s" % target.trim_prefix("game/"), "res://%s" % target]
	var found := ""
	for c in candidates:
		if FileAccess.file_exists(c):
			found = c
			break
	print(JSON.stringify({"passed": found != "", "asset": target, "resolved": found}))
	quit(0 if found != "" else 1)
'''

MAIN_GD_TEMPLATE = r'''extends Node2D
## Godot 4 project bootstrap entry (preserved if already customized).

var _title: String = "__TITLE__"
var _modules: Array = []

## 发布门真实入口契约：主场景根节点暴露可断言状态与核心交互驱动。
## 生产者实现真实玩法时保留这两个接口：se_state 反映当前可观测状态
## （终局为 "won"/"lost" 等终局值），se_drive(action) 执行命名核心交互。
## 注意：本文件仅初始引导入口；联调实现（INTEG-RUNTIME）须经
## res://tools/rule_runtime.gd 的真实 transitions 驱动状态推进，
## 严禁保留或新增直写 se_state = "won" 的硬编码终局捷径。
var se_state: String = "playing"

func se_drive(action: String) -> void:
	# 仅引导契约入口：真实玩法须经 rule_runtime.gd 的 transitions 驱动，
	# 严禁直写 se_state = "won" 绕过规则求值。
	if action == "finish" and se_state == "playing":
		se_state = "won"
		queue_redraw()

func _ready() -> void:
	var cfg_path := "res://generated/modules_registry.json"
	if FileAccess.file_exists(cfg_path):
		var parsed = JSON.parse_string(FileAccess.get_file_as_string(cfg_path))
		if typeof(parsed) == TYPE_DICTIONARY and typeof(parsed.get("modules")) == TYPE_ARRAY:
			_modules = parsed.get("modules")
	queue_redraw()

func _draw() -> void:
	var vp := get_viewport_rect().size
	draw_rect(Rect2(Vector2.ZERO, vp), Color("#14181f"))
	var font := ThemeDB.fallback_font
	draw_string(font, Vector2(48, 84), _title, HORIZONTAL_ALIGNMENT_LEFT, -1, 32, Color("#f3ede0"))
	draw_string(font, Vector2(48, 128), "Godot 4 · GDScript · modules: %d" % _modules.size(), HORIZONTAL_ALIGNMENT_LEFT, -1, 18, Color("#c8a85a"))
	draw_string(font, Vector2(48, 164), "state: %s" % se_state, HORIZONTAL_ALIGNMENT_LEFT, -1, 18, Color("#f3ede0"))
'''

MAIN_TSCN_TEMPLATE = r'''[gd_scene load_steps=2 format=3]

[ext_resource type="Script" path="res://src/main.gd" id="1_main"]

[node name="Main" type="Node2D"]
script = ExtResource("1_main")
'''

PROJECT_GODOT_TEMPLATE = r'''; Engine configuration file.
config_version=5

[application]

config/name="__TITLE__"
run/main_scene="res://scenes/main.tscn"
config/features=PackedStringArray("4.2", "GL Compatibility")

[display]

window/size/viewport_width=1280
window/size/viewport_height=720

[rendering]

renderer/rendering_method="gl_compatibility"
renderer/rendering_method.mobile="gl_compatibility"
environment/defaults/default_clear_color=__CLEAR_COLOR__
'''

ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 128 128">'
    '<rect width="128" height="128" rx="18" fill="#14181f"/>'
    '<circle cx="64" cy="64" r="36" fill="none" stroke="#4f8cc9" stroke-width="8"/>'
    '<circle cx="50" cy="58" r="6" fill="#f3ede0"/><circle cx="78" cy="58" r="6" fill="#f3ede0"/>'
    '</svg>\n'
)

TOOL_FILES = {
    "game/tools/rule_runtime.gd": RULE_RUNTIME_TEMPLATE,
    "game/tools/scenario_replay.gd": REPLAY_TEMPLATE,
    "game/tools/run_unit_tests.gd": UNIT_TEST_TEMPLATE,
    "game/tools/perf_probe.gd": PERF_PROBE_TEMPLATE,
    "game/tools/save_load_check.gd": SAVE_LOAD_TEMPLATE,
    "game/tools/render_preview.gd": RENDER_PREVIEW_TEMPLATE,
}


def _quote_cmd(exe: str) -> str:
    return f'"{exe}"' if " " in exe else exe


def _godot_clear_color(visual_style_contract: Optional[Dict[str, Any]]) -> str:
    """Derive Godot default_clear_color from contract stage_bg (neutral fallback)."""
    stage_bg = "#ECEBE5"
    if isinstance(visual_style_contract, dict):
        palette = visual_style_contract.get("palette_tokens")
        if isinstance(palette, dict):
            raw = str(palette.get("stage_bg") or "").strip()
            if re.fullmatch(r"#[0-9A-Fa-f]{6}", raw):
                stage_bg = raw
    r = int(stage_bg[1:3], 16) / 255.0
    g = int(stage_bg[3:5], 16) / 255.0
    b = int(stage_bg[5:7], 16) / 255.0
    return f"Color({r:.4f}, {g:.4f}, {b:.4f}, 1)"


_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")
_STABILITY_RANK = {"stable": 5, "rc": 4, "beta": 3, "alpha": 2, "dev": 1}
MCP_DISCLAIMER = (
    "Godot 插件必须经 Godot AI MCP（用户自行安装的 addons/godot_ai 插件）才能控制 Godot 编辑器；"
    "本插件不是 MCP 安装器，不会替用户下载、安装、启用或配置任何 MCP 插件/MCP 服务器，"
    "也不会改动用户项目里的 project.godot 或 addons/。未安装或未启用 MCP 时如实标记为不可操作。"
)
_MCP_CLIENT_MODULE = None


def _load_mcp_client():
    """Load sibling mcp_client.py regardless of how plugin.py was imported."""
    global _MCP_CLIENT_MODULE
    if _MCP_CLIENT_MODULE is not None:
        return _MCP_CLIENT_MODULE
    mod_name = "_se_godot4_mcp_client"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        _MCP_CLIENT_MODULE = existing
        return existing
    path = Path(__file__).with_name("mcp_client.py")
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 Godot MCP 客户端模块: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    _MCP_CLIENT_MODULE = module
    return module


def _is_windows() -> bool:
    return os.name == "nt"


def _no_window_kwargs() -> Dict[str, Any]:
    if _is_windows():
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _console_sibling(path: Path) -> Path:
    """Windows 下优先使用 *_console.exe，确保无头命令的 stdout 能被稳定捕获。

    同时检查原路径目录与 ``resolve()`` 后的真实目录，兼容 WinGet/Scoop 等
    通过软链接/重解析点暴露 Godot 主程序、而 ``*_console.exe`` 位于真实
    安装目录中的情况。
    """
    if not _is_windows() or path.name.lower().endswith("_console.exe"):
        return path
    if not path.name.lower().endswith(".exe"):
        return path
    bases: List[Path] = [path]
    try:
        resolved = path.resolve()
        if resolved != path:
            bases.append(resolved)
    except OSError:
        pass
    for base in bases:
        sibling = base.with_name(base.name[:-4] + "_console.exe")
        try:
            if sibling.is_file():
                return sibling
        except OSError:
            continue
    return path


def _gui_binary_for_launch(exe: str) -> str:
    """启动 Godot 编辑器 GUI 时使用普通 exe（有 console 包装器时回退到同目录非 console 版本）。"""
    path = Path(exe)
    low = path.name.lower()
    if _is_windows() and low.endswith("_console.exe"):
        candidate = path.with_name(path.name[: -len("_console.exe")] + ".exe")
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            pass
    return exe


def _looks_like_godot_exe(path: Path, *, from_which: bool = False) -> bool:
    try:
        if not path.is_file():
            return False
    except OSError:
        return False
    name = path.name.lower()
    if _is_windows():
        if not name.endswith(".exe") or "godot" not in name:
            return False
        # 排除安装包、卸载器、崩溃处理与 MCP 伴生程序等非引擎 .exe
        return not any(
            token in name
            for token in ("uninstall", "setup", "installer", "crashhandler", "mcp")
        )
    if from_which:
        return "godot" in name
    return "godot" in name and os.access(str(path), os.X_OK)


def _version_key(text: str) -> Optional[Tuple[int, int, int, int]]:
    if not text:
        return None
    match = _VERSION_RE.search(text)
    if not match:
        return None
    major, minor = int(match.group(1)), int(match.group(2))
    patch = int(match.group(3) or 0)
    low = text.lower()
    stability = 0
    for token, rank in _STABILITY_RANK.items():
        if token in low:
            stability = rank
            break
    return (major, minor, patch, stability)


def _probe_version(exe: str) -> str:
    try:
        proc = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
            check=False,
            **_no_window_kwargs(),
        )
        text = (proc.stdout or proc.stderr or "").strip()
        return text.splitlines()[0].strip() if text else ""
    except Exception:
        return ""


def _pick_exe_in_dir(folder: Path, *, max_depth: int = 2) -> Optional[Path]:
    """在目录中寻找 Godot 可执行文件（兼容“把便携版解压进以 exe 命名的文件夹”的常见形态）。"""
    try:
        if not folder.is_dir():
            return None
        entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return None
    exe_hits: List[Path] = []
    dir_hits: List[Path] = []
    for entry in entries:
        try:
            if entry.is_file() and _looks_like_godot_exe(entry):
                exe_hits.append(entry)
            elif entry.is_dir() and "godot" in entry.name.lower() and max_depth > 0:
                dir_hits.append(entry)
        except OSError:
            continue
    if exe_hits:
        # 同目录同时存在主程序与 console 包装器时固定选 console 版本
        for hit in exe_hits:
            if hit.name.lower().endswith("_console.exe"):
                return hit.resolve()
        return _console_sibling(exe_hits[0]).resolve()
    for sub in dir_hits:
        nested = _pick_exe_in_dir(sub, max_depth=max_depth - 1)
        if nested is not None:
            return nested
    return None


def _resolve_env_override() -> Optional[Path]:
    for env_key in ("GODOT_BIN", "GODOT4_BIN", "GODOT_EXECUTABLE"):
        raw = os.environ.get(env_key, "").strip().strip('"').strip("'")
        if not raw:
            continue
        candidate = Path(raw).expanduser()
        try:
            if candidate.is_file():
                return _console_sibling(candidate).resolve()
            if candidate.is_dir():
                hit = _pick_exe_in_dir(candidate)
                if hit is not None:
                    return hit
        except OSError:
            continue
    return None


def _windows_registry_candidates() -> List[Path]:
    if not _is_windows():
        return []
    try:
        import winreg  # type: ignore
    except Exception:
        return []
    out: List[Path] = []
    app_path_roots = [
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\App Paths"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths"),
    ]
    for hive, base in app_path_roots:
        try:
            with winreg.OpenKey(hive, base) as root_key:
                idx = 0
                while True:
                    try:
                        sub = winreg.EnumKey(root_key, idx)
                        idx += 1
                    except OSError:
                        break
                    if "godot" not in sub.lower():
                        continue
                    try:
                        with winreg.OpenKey(root_key, sub) as sub_key:
                            value, _ = winreg.QueryValueEx(sub_key, "")
                            if isinstance(value, str) and value.strip():
                                out.append(Path(value.strip().strip('"')))
                    except OSError:
                        continue
        except OSError:
            continue
    for assoc in (r"godot\shell\open\command", r"Godot.Project\shell\open\command", r"Godot.scene\shell\open\command"):
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, assoc) as cmd_key:
                value, _ = winreg.QueryValueEx(cmd_key, "")
                text = str(value).strip()
                match = re.match(r'^\s*"([^"]+)"', text) or re.match(r"^\s*(\S+)", text)
                if match:
                    out.append(Path(match.group(1)))
        except OSError:
            continue
    return out


def _fixed_drive_roots() -> List[Path]:
    if not _is_windows():
        return []
    roots: List[Path] = []
    letters: List[str] = []
    lister = getattr(os, "listdrives", None)
    if callable(lister):
        try:
            letters = list(lister())
        except OSError:
            letters = []
    if not letters:
        letters = [f"{ch}:\\" for ch in "CDEFGHIJKLMNOPQRSTUVWXYZ"]
    for raw in letters:
        p = Path(raw if raw.endswith("\\") else raw + "\\")
        try:
            if p.exists():
                roots.append(p)
        except OSError:
            continue
    return roots


def _discover_godot_candidates() -> List[Path]:
    """在 PATH、注册表、常见安装目录及本机磁盘浅层目录中搜集 Godot 可执行文件候选。"""
    found: List[Path] = []
    seen: set[str] = set()

    def add(path: Path, *, from_which: bool = False) -> None:
        try:
            if not _looks_like_godot_exe(path, from_which=from_which):
                return
            resolved = _console_sibling(path).resolve()
        except OSError:
            return
        key = str(resolved).lower()
        if key not in seen:
            seen.add(key)
            found.append(resolved)

    # 1) PATH 中的常见命令名
    for name in (
        "godot4",
        "godot",
        "godot4.7",
        "godot4.6",
        "godot4.5",
        "godot4.4",
        "godot4.3",
        "godot4.2",
        "Godot",
        "Godot4",
    ):
        hit = shutil.which(name)
        if hit:
            add(Path(hit), from_which=True)

    # 2) 注册表（App Paths / 文件关联）
    for p in _windows_registry_candidates():
        add(p)

    # 3) 已知安装目录与常见便携版位置
    known_dirs: List[Path] = []
    if _is_windows():
        home = Path(os.environ.get("USERPROFILE") or Path.home())
        for env_key, default in (
            ("ProgramFiles", r"C:\Program Files"),
            ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ):
            base = Path(os.environ.get(env_key, default))
            known_dirs.extend([base, base / "Godot", base / "Godot Engine"])
        local = os.environ.get("LOCALAPPDATA", "")
        roaming = os.environ.get("APPDATA", "")
        program_data = os.environ.get("ProgramData", r"C:\ProgramData")
        if local:
            known_dirs.extend(
                [
                    Path(local) / "Programs",
                    Path(local) / "Programs" / "Godot",
                    Path(local) / "Microsoft" / "WinGet" / "Links",
                    Path(local) / "Godot",
                ]
            )
        if roaming:
            known_dirs.extend([Path(roaming) / "Godot", Path(roaming) / "Microsoft" / "Windows" / "Start Menu" / "Programs"])
        known_dirs.extend(
            [
                home,
                home / "Downloads",
                home / "Desktop",
                home / "Documents",
                home / "scoop" / "apps" / "godot" / "current",
                home / "scoop" / "shims",
                Path(program_data) / "chocolatey" / "bin",
            ]
        )
    else:
        home = Path.home()
        known_dirs.extend(
            [
                Path("/Applications"),
                home / "Applications",
                Path("/usr/bin"),
                Path("/usr/local/bin"),
                Path("/snap/bin"),
                Path("/opt"),
                home / ".local" / "bin",
                home / "workspace" / "tools" / "godot",
                Path("/var/lib/flatpak/exports/bin"),
            ]
        )
    for folder in known_dirs:
        try:
            if not folder.is_dir():
                continue
            for entry in folder.iterdir():
                low = entry.name.lower()
                if "godot" in low:
                    if entry.is_file():
                        add(entry)
                    elif entry.is_dir():
                        hit = _pick_exe_in_dir(entry)
                        if hit is not None:
                            add(hit)
        except OSError:
            continue
    # macOS / Linux 指定路径
    for direct in (
        Path("/Applications/Godot.app/Contents/MacOS/Godot"),
        Path.home() / "Applications" / "Godot.app" / "Contents" / "MacOS" / "Godot",
        Path("/usr/bin/godot"),
        Path("/usr/local/bin/godot"),
        Path("/snap/bin/godot"),
        Path("/opt/godot/godot"),
    ):
        add(direct)

    # 4) Windows 各固定磁盘根目录浅扫描（覆盖 D:\Godot_v4.x-stable_win64.exe\ 这类便携解压形态）
    if _is_windows():
        for drive in _fixed_drive_roots():
            try:
                entries = sorted(drive.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for entry in entries:
                low = entry.name.lower()
                if "godot" in low:
                    try:
                        if entry.is_file():
                            add(entry)
                        elif entry.is_dir():
                            hit = _pick_exe_in_dir(entry)
                            if hit is not None:
                                add(hit)
                    except OSError:
                        continue
            for common in ("Tools", "Games", "Apps", "Software", "soft", "Dev", "Develop", "SteamLibrary"):
                folder = drive / common
                try:
                    if not folder.is_dir():
                        continue
                    for sub in folder.iterdir():
                        if "godot" not in sub.name.lower():
                            continue
                        if sub.is_file():
                            add(sub)
                        elif sub.is_dir():
                            hit = _pick_exe_in_dir(sub)
                            if hit is not None:
                                add(hit)
                except OSError:
                    continue
    return found


def _select_godot_install(env_override: Optional[Path], candidates: List[Path]) -> Dict[str, Any]:
    """探测候选版本并按版本/稳定性选优，返回检测结果字典。"""
    def describe(exe: Path) -> Dict[str, Any]:
        resolved = _console_sibling(exe).resolve() if exe.exists() else exe
        probed = _probe_version(str(resolved))
        key = _version_key(probed) or _version_key(resolved.name)
        version_text = probed or (f"{key[0]}.{key[1]}.{key[2]} (文件名推断)" if key else "")
        return {"exe": str(resolved), "version": version_text, "key": key or (0, 0, 0, 0), "verified": bool(probed)}

    if env_override is not None:
        info = describe(env_override)
        key = info["key"]
        if key[0] in (0, 4):
            return {"detected": True, **info, "source": "env"}
        return {
            "detected": False,
            "exe": "",
            "version": info["version"],
            "key": key,
            "notes": f"GODOT_BIN 指向的 Godot 版本为 {info['version'] or '未知'}，本插件需要 Godot 4.x。",
            "source": "env",
        }

    entries = [describe(c) for c in candidates]
    entries.sort(
        key=lambda e: (
            e["key"],
            1 if e["verified"] else 0,
            1 if str(e["exe"]).lower().endswith("_console.exe") else 0,
            len(e["exe"]),
        ),
        reverse=True,
    )
    v4 = [e for e in entries if e["key"][0] == 4]
    if v4:
        return {"detected": True, **v4[0], "source": "scan"}
    if entries:
        return {
            "detected": False,
            "exe": "",
            "version": entries[0]["version"],
            "key": entries[0]["key"],
            "notes": f"检测到 Godot {entries[0]['version'] or '（版本未知）'}，但本插件需要 Godot 4.x；请安装 Godot 4 或设置 GODOT_BIN。",
            "source": "scan",
        }
    return {"detected": False, "exe": "", "version": "", "key": (0, 0, 0, 0), "notes": "", "source": "scan"}


def _find_godot_binary() -> str:
    """兼容旧辅助函数：返回选优后的 Godot 4 可执行文件路径（找不到返回空串）。"""
    info = _select_godot_install(_resolve_env_override(), _discover_godot_candidates())
    return str(info.get("exe") or "") if info.get("detected") else ""


def _harness_commands(godot_cmd: str, fps: Any = 60) -> Dict[str, str]:
    """生成 Godot 4 CLI 命令：--no-header 确保脚本 stdout 为纯净 JSON，供执行层回放器解析。

    命令必须与调用方 cwd 无关：scenario_replay 在工程根运行，而
    INTEG.BUILD.SMOKE 见 game/package.json 会把 cwd 切进 game/。旧版
    ``--path game`` 在后者拼出 game/game 必挂。``cd game || cd .`` 在
    工程根进 game/、在 game/ 内原地不动（POSIX sh 与 cmd.exe 均支持
    ``||``/``&&``），之后 ``--path .`` 恒指 Godot 工程根。
    """
    if os.name == "nt":
        # Windows cmd.exe parses `A || B && C` as `A || (B && C)`, which skips Godot
        # whenever `cd game` succeeds! Parentheses group in-process in cmd.exe.
        prefix = "(cd game 2>nul || cd .) && "
    else:
        prefix = "{ cd game 2>/dev/null || cd .; } && "
    return {
        "build": f"{prefix}{godot_cmd} --headless --path . --editor --quit",
        "unit_test": f"{prefix}{godot_cmd} --headless --no-header --path . --script res://tools/run_unit_tests.gd",
        "scenario_replay": f"{prefix}{godot_cmd} --headless --no-header --path . --script res://tools/scenario_replay.gd -- {{scenario_file}}",
        "perf_probe": f"{prefix}{godot_cmd} --headless --no-header --path . --script res://tools/perf_probe.gd -- --fps {fps} --seconds 30",
        "save_load_roundtrip": f"{prefix}{godot_cmd} --headless --no-header --path . --script res://tools/save_load_check.gd",
        "render_preview": f"{prefix}{godot_cmd} --headless --no-header --path . --script res://tools/render_preview.gd -- {{asset_file}}",
    }


class Godot4Plugin(GameEnginePlugin):
    """Godot 4 (2D / GDScript) 引擎插件：通过用户自行安装的 Godot AI MCP 控制 Godot。"""

    ENV_CACHE_TTL_SECONDS = 5.0

    def __init__(self) -> None:
        super().__init__()
        self._env_cache: Optional[Tuple[float, EngineEnvironmentStatus]] = None
        self._env_lock = threading.Lock()
        self._mcp_client = None
        self._mcp_lock = threading.RLock()

    def manifest(self) -> EnginePluginManifest:
        return EnginePluginManifest(
            plugin_id="godot4-2d",
            name="Godot 4 (2D / GDScript · Godot AI MCP)",
            version="1.2.0",
            engine_family="godot",
            description=(
                "使用 Godot 4 与 GDScript 制作 2D / 轻 2.5D 游戏的执行层插件：自动生成可运行工程与无头验收脚本，"
                "并通过用户自行安装的 Godot AI MCP 插件（godot_ai）控制 Godot 编辑器。"
                "本插件不是 MCP 安装器，不会代装/配置 MCP；未安装 MCP 时如实标记且无法操作 Godot。"
            ),
            author="software-engineering-team4",
            homepage="https://godotengine.org",
            entry_point="plugin.py:Godot4Plugin",
            supported_scope_tiers=["micro_2d", "indie_stylized_2d", "indie_light_25d"],
            default_platform="desktop",
            default_language="gdscript",
            default_render="godot_2d",
            data_format="json",
            capabilities=EngineCapabilities(
                dimensions=["2d", "2.5d"],
                headless_replay=True,
                auto_build=True,
                auto_test=True,
                asset_formats=["svg", "png", "webp"],
                audio_formats=["wav", "ogg"],
                script_extensions=[".gd", ".tscn", ".tres", ".godot"],
            ),
            config_schema={
                "render_override": {
                    "type": "string",
                    "enum": ["godot_2d", "godot_2d_forward_plus", "godot_2d_gl_compatibility"],
                    "description": "可选覆盖 Godot 2D 渲染后端配置标识",
                }
            },
            integration_mode="godot_ai_mcp",
            mcp_required=True,
            mcp_install_managed=False,
            mcp_plugin="Godot AI (addons/godot_ai)",
            mcp_note=MCP_DISCLAIMER,
        )

    def _detect_engine(self) -> Dict[str, Any]:
        return _select_godot_install(_resolve_env_override(), _discover_godot_candidates())

    def _probe_mcp_state(self, *, timeout: float = 1.5) -> Dict[str, Any]:
        mcp = _load_mcp_client()
        try:
            state = mcp.probe_servers(timeout=timeout)
        except Exception as exc:  # defensive: probe must never crash the UI
            return {
                "installed": False,
                "server_running": False,
                "editor_connected": False,
                "sessions": [],
                "endpoint": "",
                "errors": [{"code": "MCP_PROBE_ERROR", "message": str(exc)}],
            }
        chosen = state.get("chosen") or {}
        endpoint = chosen.get("endpoint")
        return {
            "installed": bool(state.get("installed")),
            "server_running": bool(state.get("server_running")),
            "editor_connected": bool(state.get("editor_connected")),
            "sessions": list(state.get("sessions") or []),
            "endpoint": endpoint.url if endpoint is not None else "",
            "errors": list(state.get("errors") or []),
        }

    def _probe_environment(self) -> EngineEnvironmentStatus:
        info = self._detect_engine()
        engine_detected = bool(info.get("detected"))
        exe = str(info.get("exe") or "")
        version = str(info.get("version") or "")
        mcp_state = self._probe_mcp_state()
        mcp_installed = bool(mcp_state["installed"])
        server_running = bool(mcp_state["server_running"])
        editor_connected = bool(mcp_state["editor_connected"])
        sessions = list(mcp_state.get("sessions") or [])
        endpoint = str(mcp_state.get("endpoint") or "")

        missing: List[str] = []
        parts: List[str] = []
        if engine_detected:
            parts.append(f"已检测到 Godot {version}（{exe}）。")
        else:
            extra = str(info.get("notes") or "").strip()
            if extra:
                parts.append(extra)
            parts.append("未检测到 Godot 4 引擎。")
            missing.append("godot")
        if not mcp_installed:
            parts.append(
                "未检测到 Godot AI MCP 插件/服务（未安装，或未在 Godot 编辑器中启用 Godot AI 插件）；"
                "本插件必须经 Godot AI MCP 才能控制 Godot，未安装 MCP 时无法操作，且本插件不会代为安装 MCP。"
            )
            missing.append("godot-ai-mcp")
        elif not server_running:
            parts.append("检测到 Godot AI MCP 安装记录，但 MCP 服务当前不可达；请在 Godot 编辑器中启用 Godot AI 插件。")
            missing.append("godot-ai-mcp-server")
        elif not editor_connected:
            parts.append(
                f"Godot AI MCP 服务运行中（{endpoint}），但当前没有已连接的 Godot 编辑器会话；"
                "请用已安装并启用 Godot AI 插件的项目打开 Godot 编辑器。"
            )
        else:
            parts.append(f"Godot AI MCP 已连接 {len(sessions)} 个 Godot 编辑器会话（{endpoint}）。")

        # 整体可用性：必须同时具备 Godot 引擎与可运行的 Godot AI MCP 服务；无 MCP 即视为不可操作
        detected = bool(engine_detected and mcp_installed and server_running)
        if not mcp_installed:
            mcp_status = "未安装 Godot AI MCP（未检测到 godot-ai 能力文件）"
        elif not server_running:
            mcp_status = "已检测到 Godot AI MCP 安装记录，但 MCP 服务不可达"
        elif not editor_connected:
            mcp_status = "Godot AI MCP 服务运行中，但当前没有已连接的 Godot 编辑器会话"
        else:
            mcp_status = f"Godot AI MCP 服务运行中，已连接 {len(sessions)} 个 Godot 编辑器会话"
        mcp_note = f"{mcp_status}。{MCP_DISCLAIMER}"

        hints: List[str] = []
        if not engine_detected:
            hints.append("安装 Godot 4.x 并加入 PATH，或设置 GODOT_BIN 指向 Godot 可执行文件。")
        if not (mcp_installed and server_running and editor_connected):
            hints.append(
                "Godot AI MCP 插件需由用户自行在 Godot 编辑器中安装并启用（addons/godot_ai + 项目设置 Plugins 中启用）；"
                "本插件不会替用户安装、配置或启用 MCP。"
            )
        return EngineEnvironmentStatus(
            detected=detected,
            tool_name="Godot 4 CLI + Godot AI MCP",
            executable_path=exe,
            version=version,
            missing_tools=missing,
            install_hint=" ".join(hints),
            notes=" ".join(parts),
            integration_mode="godot_ai_mcp",
            mcp_required=True,
            mcp_installed=mcp_installed,
            mcp_server_running=server_running,
            mcp_editor_connected=editor_connected,
            mcp_sessions=len(sessions),
            mcp_endpoint=endpoint,
            mcp_note=mcp_note,
        )

    def detect_environment(self, force: bool = False) -> EngineEnvironmentStatus:
        now = time.monotonic()
        if not force:
            with self._env_lock:
                cached = self._env_cache
                if cached is not None and (now - cached[0]) < self.ENV_CACHE_TTL_SECONDS:
                    return cached[1].model_copy(deep=True)
        status = self._probe_environment()
        with self._env_lock:
            self._env_cache = (now, status)
        return status.model_copy(deep=True)

    # ------------------------------------------------------------------
    # Godot AI MCP 控制接口（本系统控制 Godot 软件的唯一通道）
    # ------------------------------------------------------------------

    def inspect_project_mcp(self, project_dir: Path) -> Dict[str, Any]:
        """只读检查目标 Godot 项目是否安装并启用了 Godot AI MCP 插件（绝不改动项目）。"""
        return _load_mcp_client().detect_project_mcp_addon(Path(project_dir))

    def mcp_status(self, project_dir: Optional[Path] = None) -> Dict[str, Any]:
        engine = self._detect_engine()
        mcp_state = self._probe_mcp_state()
        result: Dict[str, Any] = {
            "engine_detected": bool(engine.get("detected")),
            "engine_executable": str(engine.get("exe") or ""),
            "engine_version": str(engine.get("version") or ""),
            **mcp_state,
            "mcp_required": True,
            "mcp_install_managed": False,
            "operable": bool(
                engine.get("detected")
                and mcp_state["installed"]
                and mcp_state["server_running"]
                and mcp_state["editor_connected"]
            ),
        }
        if project_dir is not None:
            pinfo = self.inspect_project_mcp(project_dir)
            result["project"] = pinfo
            result["project_mcp_ready"] = bool(pinfo.get("addon_installed") and pinfo.get("addon_enabled"))
        return result

    def _reset_mcp_client(self) -> None:
        with self._mcp_lock:
            self._mcp_client = None

    def _get_mcp_client(self):
        mcp = _load_mcp_client()
        with self._mcp_lock:
            if self._mcp_client is not None:
                return self._mcp_client
            endpoints = mcp.discover_endpoints()
            if not endpoints:
                raise mcp.GodotMcpError(
                    "MCP_NOT_INSTALLED",
                    "未检测到 Godot AI MCP 插件（未安装，或未在 Godot 编辑器中启用 Godot AI 插件）。"
                    "本插件必须经 Godot AI MCP 才能控制 Godot，未安装 MCP 时无法操作；本插件不会代为安装 MCP。",
                    {"searched_capability_dirs": [str(d) for d in mcp._capability_dirs()]},
                )
            errors: List[Dict[str, str]] = []
            fallback = None
            for ep in endpoints:
                client = mcp.GodotAiMcpClient(ep, timeout=2.0)
                try:
                    client.initialize(timeout=1.5)
                    sessions = client.list_sessions()
                except mcp.GodotMcpError as exc:
                    errors.append({"endpoint": ep.url, "code": exc.code, "message": exc.message})
                    continue
                client.timeout = 20.0
                if sessions:
                    self._mcp_client = client
                    return client
                if fallback is None:
                    fallback = client
            if fallback is not None:
                self._mcp_client = fallback
                return fallback
            raise mcp.GodotMcpError(
                "MCP_SERVER_UNREACHABLE",
                "检测到 Godot AI MCP 能力文件，但 MCP 服务当前不可达；请在 Godot 编辑器中启用 Godot AI 插件后重试。",
                {"errors": errors, "endpoints": [ep.url for ep in endpoints]},
            )

    def mcp_call(self, tool_name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """调用 Godot AI MCP 工具；未安装/未连接 MCP 时抛出带稳定错误码的 GodotMcpError。"""
        mcp = _load_mcp_client()
        for attempt in range(2):
            client = self._get_mcp_client()
            try:
                return client.call_tool(tool_name, arguments or {})
            except mcp.GodotMcpError as exc:
                if exc.code in ("MCP_AUTH_FAILED", "MCP_SERVER_UNREACHABLE", "MCP_PROTOCOL_ERROR") and attempt == 0:
                    self._reset_mcp_client()
                    continue
                if exc.code == "MCP_EDITOR_NOT_CONNECTED":
                    self._reset_mcp_client()
                raise
        raise mcp.GodotMcpError("MCP_TOOL_ERROR", f"Godot AI MCP 工具 {tool_name} 调用失败。")

    @staticmethod
    def _sessions_from_result(result: Dict[str, Any]) -> List[Dict[str, Any]]:
        data = result.get("data")
        if not isinstance(data, dict):
            try:
                data = json.loads(result.get("text") or "")
            except Exception:
                data = {}
        sessions = data.get("sessions") if isinstance(data, dict) else None
        return [s for s in sessions if isinstance(s, dict)] if isinstance(sessions, list) else []

    def mcp_list_sessions(self) -> List[Dict[str, Any]]:
        return self._sessions_from_result(self.mcp_call("session_manage", {"op": "list"}))

    def activate_session(self, session_hint: str) -> Dict[str, Any]:
        return self.mcp_call("session_activate", {"session_id": session_hint})

    def get_editor_state(self, session_id: str = "") -> Dict[str, Any]:
        args: Dict[str, Any] = {}
        if session_id:
            args["session_id"] = session_id
        return self.mcp_call("editor_state", args)

    def create_script(self, path: str, content: str, *, session_id: str = "") -> Dict[str, Any]:
        args: Dict[str, Any] = {"path": path, "content": content}
        if session_id:
            args["session_id"] = session_id
        return self.mcp_call("script_create", args)

    def patch_script(self, path: str, old_text: str, new_text: str, *, replace_all: bool = False, session_id: str = "") -> Dict[str, Any]:
        args: Dict[str, Any] = {"path": path, "old_text": old_text, "new_text": new_text, "replace_all": replace_all}
        if session_id:
            args["session_id"] = session_id
        return self.mcp_call("script_patch", args)

    def read_script(self, path: str, *, session_id: str = "") -> Dict[str, Any]:
        args: Dict[str, Any] = {"op": "read", "params": {"path": path}}
        if session_id:
            args["session_id"] = session_id
        return self.mcp_call("script_manage", args)

    def open_scene(self, path: str, *, force_reload: bool = False, session_id: str = "") -> Dict[str, Any]:
        args: Dict[str, Any] = {"path": path, "force_reload": force_reload}
        if session_id:
            args["session_id"] = session_id
        return self.mcp_call("scene_open", args)

    def save_scene(self, *, session_id: str = "") -> Dict[str, Any]:
        args = {"session_id": session_id} if session_id else {}
        return self.mcp_call("scene_save", args)

    def get_scene_hierarchy(self, *, depth: int = 10, limit: int = 100, session_id: str = "") -> Dict[str, Any]:
        args: Dict[str, Any] = {"depth": depth, "limit": limit}
        if session_id:
            args["session_id"] = session_id
        return self.mcp_call("scene_get_hierarchy", args)

    def create_node(self, node_type: str, *, name: str = "", parent_path: str = "", scene_file: str = "", session_id: str = "") -> Dict[str, Any]:
        args: Dict[str, Any] = {"type": node_type, "name": name, "parent_path": parent_path}
        if scene_file:
            args["scene_file"] = scene_file
        if session_id:
            args["session_id"] = session_id
        return self.mcp_call("node_create", args)

    def set_node_property(self, path: str, property_name: str, value: Any, *, scene_file: str = "", session_id: str = "") -> Dict[str, Any]:
        args: Dict[str, Any] = {"path": path, "property": property_name, "value": value}
        if scene_file:
            args["scene_file"] = scene_file
        if session_id:
            args["session_id"] = session_id
        return self.mcp_call("node_set_property", args)

    def run_project(self, *, mode: str = "main", scene: str = "", autosave: bool = True, session_id: str = "") -> Dict[str, Any]:
        args: Dict[str, Any] = {"mode": mode, "autosave": autosave}
        if scene:
            args["scene"] = scene
        if session_id:
            args["session_id"] = session_id
        return self.mcp_call("project_run", args)

    def stop_project(self, *, session_id: str = "") -> Dict[str, Any]:
        args: Dict[str, Any] = {"op": "stop"}
        if session_id:
            args["session_id"] = session_id
        return self.mcp_call("project_manage", args)

    def screenshot(self, **kwargs: Any) -> Dict[str, Any]:
        return self.mcp_call("editor_screenshot", {k: v for k, v in kwargs.items() if v is not None})

    def read_logs(self, **kwargs: Any) -> Dict[str, Any]:
        return self.mcp_call("logs_read", {k: v for k, v in kwargs.items() if v is not None})

    def run_tests(self, **kwargs: Any) -> Dict[str, Any]:
        return self.mcp_call("test_run", {k: v for k, v in kwargs.items() if v is not None})

    def quit_editor(self, *, session_id: str = "") -> Dict[str, Any]:
        args: Dict[str, Any] = {"op": "quit"}
        if session_id:
            args["session_id"] = session_id
        return self.mcp_call("editor_manage", args)

    def launch_editor(self, project_dir: Path, *, wait_seconds: float = 60.0) -> Dict[str, Any]:
        """启动 Godot 编辑器打开项目并等待 Godot AI MCP 会话就绪；项目未安装/未启用 MCP 时拒绝操作。"""
        mcp = _load_mcp_client()
        project_dir = Path(project_dir).expanduser().resolve()
        if not (project_dir / "project.godot").is_file():
            raise mcp.GodotMcpError(
                "PROJECT_INVALID",
                f"不是有效的 Godot 项目目录（缺少 project.godot）: {project_dir}",
                {"project_dir": str(project_dir)},
            )
        addon = self.inspect_project_mcp(project_dir)
        if not addon.get("addon_installed"):
            raise mcp.GodotMcpError(
                "MCP_NOT_INSTALLED",
                "该项目未安装 Godot AI MCP 插件（缺少 addons/godot_ai/plugin.cfg）。"
                "本插件必须经 Godot AI MCP 才能控制 Godot，且不会替用户安装 MCP；请由用户在 Godot 中安装并启用 Godot AI 插件后再试。",
                {"project_dir": str(project_dir), "mcp_addon": addon},
            )
        if not addon.get("addon_enabled"):
            raise mcp.GodotMcpError(
                "MCP_NOT_ENABLED",
                "该项目已放置 Godot AI 插件但未在 project.godot 的 [editor_plugins] 中启用；"
                "请在 Godot 编辑器中通过 Project Settings → Plugins 启用 Godot AI（本插件不会代用户启用或修改 MCP 配置）。",
                {"project_dir": str(project_dir), "mcp_addon": addon},
            )
        engine = self._detect_engine()
        if not engine.get("detected"):
            raise mcp.GodotMcpError(
                "ENGINE_NOT_FOUND",
                "未检测到本机 Godot 4 CLI，无法启动 Godot 编辑器。",
                {"notes": engine.get("notes", "")},
            )
        exe = _gui_binary_for_launch(str(engine.get("exe") or ""))
        before_ids: set[str] = set()
        try:
            for item in self.mcp_list_sessions():
                sid = str(item.get("session_id") or item.get("id") or "")
                if sid:
                    before_ids.add(sid)
        except Exception:
            before_ids = set()
        cmd = [exe, "--editor", "--path", str(project_dir)]
        popen_kwargs: Dict[str, Any] = {
            "cwd": str(project_dir),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if _is_windows():
            popen_kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        else:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kwargs)
        deadline = time.monotonic() + max(1.0, float(wait_seconds))
        slug = project_dir.name.lower()
        project_posix = project_dir.as_posix().lower()
        last_error = ""
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise mcp.GodotMcpError(
                    "EDITOR_EXITED",
                    f"Godot 编辑器进程提前退出（exit={proc.returncode}），无法建立 Godot AI MCP 会话。",
                    {"pid": proc.pid, "project_dir": str(project_dir)},
                )
            try:
                sessions = self.mcp_list_sessions()
            except Exception as exc:
                sessions = []
                last_error = getattr(exc, "message", str(exc))
            for item in sessions:
                sid = str(item.get("session_id") or item.get("id") or "")
                path_val = str(item.get("project_path") or item.get("path") or "").replace("\\", "/").lower()
                if (
                    (sid and sid not in before_ids)
                    or (path_val and project_posix in path_val)
                    or (slug and slug in sid.lower())
                ):
                    return {
                        "launched": True,
                        "pid": proc.pid,
                        "project_dir": str(project_dir),
                        "executable": exe,
                        "session": item,
                        "sessions": sessions,
                    }
            time.sleep(0.8)
        raise mcp.GodotMcpError(
            "MCP_EDITOR_CONNECT_TIMEOUT",
            f"已启动 Godot 编辑器（pid={proc.pid}），但在 {wait_seconds:.0f} 秒内未检测到 Godot AI MCP 编辑器会话；"
            "请确认 Godot AI 插件已启用且后端服务运行正常。",
            {"pid": proc.pid, "project_dir": str(project_dir), "last_error": last_error},
        )

    def get_deliberation_guidance(self, scope_tier: str = "indie_stylized_2d") -> DeliberationGuidance:
        return DeliberationGuidance(
            plugin_id="godot4-2d",
            engine_name="Godot 4 (2D / GDScript)",
            recommended_scope_tiers=["micro_2d", "indie_stylized_2d", "indie_light_25d"],
            art_constraints=["优先输出 SVG / 透明底 PNG / WebP 精灵图与统一像素尺寸规范", "按状态/事件可复用帧组织资源，便于 Godot Sprite2D/AnimatedSprite2D 绑定"],
            audio_constraints=["使用 WAV / OGG 短音频与可循环声景，并与事件触发语义绑定"],
            system_constraints=["核心玩法逻辑保持数据/事件驱动，可导出为 JSON 状态机以支持 Godot 无头回放", "目标平台为桌面端 Godot 4 2D 工程，避免依赖平台专属插件"],
            notes=(
                "适合 2D 叙事、卡牌策略、解谜与轻量 2.5D 独立游戏，使用 Godot 4 + GDScript 交付可运行工程；"
                "该插件经用户自行安装的 Godot AI MCP 插件控制 Godot 编辑器（本平台不会代装 MCP）。"
            ),
        )

    def build_tech_profile(
        self,
        bundle: HandoffBundle,
        *,
        engine_config: Optional[Dict[str, Any]] = None,
    ) -> TechProfile:
        cfg = dict(engine_config or {})
        nfr = bundle.system_requirements.global_constraints.get("non_functional_targets", {}) or {}
        fps = nfr.get("target_frame_rate_hz", 60)
        render = str(cfg.get("render_override") or self.manifest().default_render)
        env = self.detect_environment()
        godot_cmd = _quote_cmd(env.executable_path or "godot")
        harness = _harness_commands(godot_cmd, fps)
        engine_config = {
            "control_channel": "godot_ai_mcp",
            "mcp_required": True,
            "mcp_install_managed": False,
        }
        if env.mcp_endpoint:
            engine_config["mcp_endpoint"] = env.mcp_endpoint
        engine_config.update(cfg)
        return TechProfile(
            engine_plugin_id="godot4-2d",
            engine_config=engine_config,
            platform=str(cfg.get("platform") or "desktop"),
            language="gdscript",
            render=render,
            data_format="json",
            directories={
                "systems": "game/src/systems/",
                "narrative": "game/data/narrative/",
                "art": "game/assets/art/",
                "audio": "game/assets/audio/",
                "modules": "game/src/modules/",
                "generated": "game/src/generated/",
            },
            runtime_harness=harness,
        )

    def get_task_writable_paths(
        self,
        kind: TaskKind,
        req_id: Optional[str] = None,
        gdd_ref: Optional[str] = None,
    ) -> Optional[List[str]]:
        # 沿用标准 game/ 目录，使 Godot res:// 根（game/）直接对应平台契约路径。
        return None

    def inject_harness(
        self,
        session: SessionState,
        workspace: Path,
        *,
        visual_style_contract: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        workspace = Path(workspace)
        game_dir = workspace / "game"
        game_dir.mkdir(parents=True, exist_ok=True)
        modified: List[str] = []
        theme_rel, theme_content = render_engine_theme_tokens(
            "godot4-2d", visual_style_contract
        )
        theme_target = workspace / theme_rel
        if isinstance(visual_style_contract, dict) or not theme_target.is_file():
            theme_target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(theme_target, theme_content)
            modified.append(theme_rel)
        # TECH 骨架可能写出大写系统路径；与内置 web-canvas-ts 共用同一小写归一化。
        modified.extend(normalize_system_skeleton_paths(workspace))

        # 1. 注入权威无头回放/测试脚本（每次覆盖为插件最新版本）
        for rel, content in TOOL_FILES.items():
            target = workspace / rel
            atomic_write_text(target, content)
            modified.append(rel)

        # 2. 仅在缺失时创建 Godot 工程骨架，保留执行层 AI 已产出的自定义内容
        title = str(getattr(session, "project_id", "") or "godot-game")
        clear_color = _godot_clear_color(visual_style_contract)
        skeleton_files = {
            "game/project.godot": PROJECT_GODOT_TEMPLATE.replace(
                "__TITLE__", title
            ).replace("__CLEAR_COLOR__", clear_color),
            "game/scenes/main.tscn": MAIN_TSCN_TEMPLATE,
            "game/src/main.gd": MAIN_GD_TEMPLATE.replace("__TITLE__", title),
            "game/icon.svg": ICON_SVG,
        }
        for rel, content in skeleton_files.items():
            target = workspace / rel
            if not target.is_file():
                atomic_write_text(target, content)
                modified.append(rel)
        if isinstance(visual_style_contract, dict):
            project_path = workspace / "game" / "project.godot"
            if project_path.is_file():
                project_text = project_path.read_text(encoding="utf-8", errors="replace")
                legacy_line = "environment/defaults/default_clear_color=Color(0.078, 0.094, 0.122, 1)"
                if legacy_line in project_text:
                    updated = project_text.replace(
                        legacy_line,
                        f"environment/defaults/default_clear_color={clear_color}",
                    )
                    if updated != project_text:
                        atomic_write_text(project_path, updated)
                        modified.append("game/project.godot")

        # 3. 保证 game/package.json 存在（L1 TECH 产物契约与元数据兼容）
        pkg_path = workspace / "game" / "package.json"
        pkg: Dict[str, Any] = {}
        if pkg_path.is_file():
            try:
                loaded = json.loads(pkg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    pkg = loaded
            except Exception:
                pkg = {}
        before = json.dumps(pkg, sort_keys=True) if pkg else ""
        pkg.setdefault("name", title)
        pkg.setdefault("version", "0.1.0")
        pkg.setdefault("private", True)
        pkg.setdefault("godot", {"main_scene": "res://scenes/main.tscn", "language": "gdscript"})
        after = json.dumps(pkg, sort_keys=True)
        if not pkg_path.is_file() or before != after:
            atomic_write_text(pkg_path, json.dumps(pkg, ensure_ascii=False, indent=2) + "\n")
            modified.append("game/package.json")

        if session.tech_profile is not None:
            harness_cfg = dict(session.tech_profile.runtime_harness or {})
            env = self.detect_environment()
            godot_cmd = _quote_cmd(env.executable_path or "godot")
            fresh = _harness_commands(godot_cmd)
            updated = False
            for key, value in fresh.items():
                current = str(harness_cfg.get(key) or "").strip()
                # 缺失时补齐；占位命令 "godot" 升级为真实 CLI 路径；
                # 旧版 "--path game" 在 BUILD.SMOKE 的 game/ cwd 下拼出
                # game/game 必挂，必须迁移到 cwd 无关的新命令。
                if (
                    not current
                    or (current.startswith("godot ") and env.executable_path)
                    or " --path game" in current
                ):
                    harness_cfg[key] = value
                    updated = True
            if updated:
                session.tech_profile.runtime_harness = harness_cfg
        return sorted(set(modified))

    def get_execution_prompt_addon(self, task_kind: str, tech_profile: TechProfile) -> str:
        base = super().get_execution_prompt_addon(task_kind, tech_profile)
        return (
            f"{base} Godot 4 / GDScript 引擎规范：工程根目录为 game/（即 res:// 根），"
            "主场景位于 game/scenes/，脚本位于 game/src/，使用 GDScript 4 语法与 Node2D/Control 场景树；"
            "系统数据保持 game/src/systems/<req>/<req>_system.json 的 JSON 数据驱动格式；"
            "不要产出 TypeScript/npm 构建链依赖（package.json 仅作元数据）；新增 .gd/.tscn 文件必须语法合法；"
            "发布门真实入口契约（由有主场景写域的骨架与联调任务实现，SYS 只交付授权系统声明和域内测试）：主场景根节点脚本暴露 var se_state: String（当前可观测状态，"
            "开局如 \"playing\"、终局为 \"won\"/\"lost\" 等终局值；或等价的 func se_get_state() -> String）与 "
            "func se_drive(action: String) -> void（执行命名核心交互，如 \"finish\"/\"confirm\"/\"move_left\"，"
            "必须驱动真实玩法逻辑使 se_state 随之变化，严禁只翻状态变量造假）；发布验收会无头导入工程、"
            "实例化主场景、逐步断言 se_state 的输入前/后值并要求至少一个终局（win/loss）断言，"
            "缺接口或状态不变化即阻止发布。骨架 main.gd 已含该接口示例，改玩法时保留并接真实逻辑。"
            "工程必须可直接用 Godot 4 编辑器打开并运行主场景；控制 Godot 编辑器的唯一通道是用户自行安装的 "
            "Godot AI MCP 插件（addons/godot_ai），本平台不会代为安装或配置 MCP，也不要在产物中写入 "
            "addons/godot_ai、_mcp_game_helper autoload 或 .mcp.json 配置；若用户未安装 MCP，则不能操作 Godot 编辑器。"
        )

    def validate_artifact_files(
        self,
        task_kind: str,
        files: Dict[str, bytes],
        workspace: Path,
    ) -> List[str]:
        errors: List[str] = []
        for rel, raw in (files or {}).items():
            norm = str(rel).replace("\\", "/")
            suffix = Path(norm).suffix.lower()
            try:
                text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            except UnicodeDecodeError:
                if suffix in (".gd", ".tscn", ".json", ".godot"):
                    errors.append(f"{norm}: 不是有效的 UTF-8 文本文件")
                continue
            if suffix == ".json":
                try:
                    json.loads(text)
                except Exception as exc:
                    errors.append(f"{norm}: JSON 格式无效 ({exc})")
            elif suffix == ".gd":
                stripped = text.strip()
                if not stripped:
                    errors.append(f"{norm}: GDScript 文件为空")
                elif not any(token in text for token in ("extends ", "class_name ", "func ")):
                    errors.append(f"{norm}: 不是合法的 GDScript 脚本")
            elif suffix == ".tscn":
                if "[gd_scene" not in text:
                    errors.append(f"{norm}: 不是合法的 Godot 场景文件（缺少 [gd_scene]）")
            elif suffix == ".godot":
                if "config_version=5" not in text:
                    errors.append(f"{norm}: Godot 4 工程文件缺少 config_version=5")
                if "_mcp_game_helper" in text or "addons/godot_ai" in text or "addons/mcp" in text:
                    errors.append(f"{norm}: 禁止由插件/产物写入 MCP 插件或 autoload（MCP 需由用户自行安装并启用，本插件不代装）")
        if str(task_kind).upper() == "TECH" and files:
            normalized = {str(p).replace("\\", "/") for p in files}
            for required in ("game/project.godot", "game/src/main.gd"):
                if required not in normalized:
                    errors.append(f"TECH-001 缺少 Godot 工程必需文件: {required}")
        return errors

    def get_runtime_media_guidance(self) -> str:
        return (
            "Godot 4 实时与真实媒体硬要求："
            "（a）单一权威状态源：在 main.gd 维持唯一权威 se_state 状态源（严禁拆出脱离系统的空壳状态），所有节点与 HUD 必须读同一份由输入与帧步进更新的权威状态；"
            "（b）实时帧推进与确定性入口：使用 _process(delta) 推进计时器、节拍与动画游标，同时保留确定性可测的 se_drive(action: String) -> void 入口；"
            "（c）真实美术渲染：通过 Sprite2D / Texture2D（load()/preload() 自 res://assets/art/...）加载并展示真实生成的 SVG/PNG/WebP 资源；"
            "（d）真实音频播放：通过 AudioStreamPlayer / AudioStreamWAV（load()/preload() 自 res://assets/audio/...）加载并播放真实生成的 WAV/OGG 资源，"
            "严禁仅靠 print 日志或元数据字段假装已接媒体。"
        )

    def capture_visual_frames(
        self,
        workspace: Path,
        contract: Any = None,
        output_dir: Optional[Path] = None,
        timeout_sec: float = 30.0,
    ):
        """Delegate Godot keyframe capture to the offscreen GL Compatibility collector."""
        from execution_plane.godot_release_entry import capture_godot_visual_frames

        visual_contract = None
        release_contract = None
        if isinstance(contract, dict) and (
            contract.get("schema_version") == "visual_style_contract/v1"
            or "palette_tokens" in contract
            or "render_mode" in contract
        ):
            visual_contract = contract
        else:
            release_contract = contract
        return capture_godot_visual_frames(
            Path(workspace),
            contract=release_contract,
            visual_style_contract=visual_contract,
            output_dir=output_dir,
            timeout_sec=timeout_sec,
        )

    def verify_playable_entry(
        self,
        workspace: Path,
        *,
        timeout_sec: float = 25.0,
    ) -> Dict[str, Any]:
        root = Path(workspace) / "game"
        project_godot = root / "project.godot"
        art_suffixes = {".svg", ".png", ".jpg", ".jpeg", ".webp"}
        audio_suffixes = {".wav", ".mp3", ".ogg"}

        def _collect(subdir: str, suffixes: set[str]) -> List[str]:
            base = root / "assets" / subdir
            if not base.is_dir():
                return []
            return sorted(
                p.relative_to(root).as_posix()
                for p in base.rglob("*")
                if p.is_file() and p.suffix.lower() in suffixes
            )

        art_files = _collect("art", art_suffixes)
        audio_files = _collect("audio", audio_suffixes)

        project_text = ""
        project_godot_exists = project_godot.is_file()
        main_scene_res = ""
        main_scene_path: Optional[Path] = None
        if project_godot_exists:
            try:
                project_text = project_godot.read_text(encoding="utf-8", errors="replace")
            except OSError:
                project_text = ""
            m_scene = re.search(r'^\s*run/main_scene\s*=\s*"([^"]+)"', project_text, re.MULTILINE)
            if m_scene:
                main_scene_res = m_scene.group(1).strip()
                if main_scene_res.startswith("res://"):
                    cand = (root / main_scene_res[len("res://"):]).resolve()
                    try:
                        cand.relative_to(root.resolve())
                        main_scene_path = cand
                    except ValueError:
                        main_scene_path = None

        main_scene_text = ""
        main_scene_exists = bool(main_scene_path and main_scene_path.is_file())
        if main_scene_exists and main_scene_path is not None:
            try:
                main_scene_text = main_scene_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                main_scene_text = ""
            if "[gd_scene" not in main_scene_text:
                main_scene_exists = False

        # 解析主场景引用的 .gd 脚本，未引用时回退到 game/src/main.gd
        main_script_path: Optional[Path] = None
        main_script_res = ""
        if main_scene_text:
            m_gd = re.search(r'path\s*=\s*"(res://[^"]+\.gd)"', main_scene_text)
            if m_gd:
                main_script_res = m_gd.group(1).strip()
                cand = (root / main_script_res[len("res://"):]).resolve()
                try:
                    cand.relative_to(root.resolve())
                    main_script_path = cand
                except ValueError:
                    main_script_path = None
        if main_script_path is None:
            fallback_gd = root / "src" / "main.gd"
            if fallback_gd.is_file():
                main_script_path = fallback_gd
                main_script_res = "res://src/main.gd"

        main_script_text = ""
        main_script_exists = bool(main_script_path and main_script_path.is_file())
        if main_script_exists and main_script_path is not None:
            try:
                main_script_text = main_script_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                main_script_text = ""

        has_state_hook = bool(
            re.search(r"\b(?:var\s+se_state|func\s+se_get_state)\b", main_script_text)
        )
        has_drive_or_process = bool(
            re.search(r"\bfunc\s+(?:se_drive|_process)\s*\(", main_script_text)
        )
        entry_hooks_present = bool(main_script_exists and has_state_hook and has_drive_or_process)

        # 汇总工程运行时源代码（排除 tools/tests/addons）核对真实媒体接线
        source_chunks: List[str] = []
        if root.is_dir():
            for ext in ("*.gd", "*.tscn"):
                for path in sorted(root.rglob(ext)):
                    if not path.is_file():
                        continue
                    rel = path.relative_to(root).as_posix()
                    if rel.startswith(("tools/", "tests/", "addons/")):
                        continue
                    try:
                        source_chunks.append(path.read_text(encoding="utf-8", errors="replace"))
                    except OSError:
                        continue
        combined_source = "\n".join(source_chunks)

        if art_files:
            has_art_node_or_type = bool(
                re.search(r"\b(?:Sprite2D|AnimatedSprite2D|TextureRect|Texture2D)\b", combined_source)
            )
            has_art_load = bool(
                re.search(r"\b(?:load|preload)\s*\(|res://assets/art/|Image\.load_from_file", combined_source)
            )
            art_assets_wired = bool(has_art_node_or_type and has_art_load)
        else:
            art_assets_wired = True

        if audio_files:
            has_audio_node_or_type = bool(
                re.search(r"\b(?:AudioStreamPlayer2D|AudioStreamPlayer|AudioStreamWAV|AudioStreamOggVorbis|AudioStreamMP3)\b", combined_source)
            )
            has_audio_load = bool(
                re.search(r"\b(?:load|preload)\s*\(|res://assets/audio/", combined_source)
            )
            audio_assets_wired = bool(has_audio_node_or_type and has_audio_load)
        else:
            audio_assets_wired = True

        checks: Dict[str, bool] = {
            "project_godot_exists": project_godot_exists and bool(main_scene_res),
            "main_scene_exists": main_scene_exists,
            "main_script_exists": main_script_exists,
            "entry_hooks_present": entry_hooks_present,
            "art_assets_wired": art_assets_wired,
            "audio_assets_wired": audio_assets_wired,
        }
        failures: List[str] = []
        if not project_godot_exists:
            failures.append("缺少 Godot 工程入口 game/project.godot")
        elif not main_scene_res:
            failures.append("game/project.godot 未声明 run/main_scene")
        if not main_scene_exists:
            failures.append(f"Godot 主场景缺失或缺少 [gd_scene] 头: {main_scene_res or 'res://scenes/main.tscn'}")
        if not main_script_exists:
            failures.append(f"Godot 主脚本缺失: {main_script_res or 'res://src/main.gd'}")
        elif not entry_hooks_present:
            missing_hooks: List[str] = []
            if not has_state_hook:
                missing_hooks.append("se_state / se_get_state")
            if not has_drive_or_process:
                missing_hooks.append("se_drive / _process")
            failures.append(f"Godot 主脚本缺少可玩入口钩子: {', '.join(missing_hooks)}")
        if not art_assets_wired:
            failures.append(
                f"项目包含 {len(art_files)} 个美术资源（如 {art_files[0]}），但未检测到 Sprite2D/Texture2D 加载引用（load/preload/res://assets/art/）"
            )
        if not audio_assets_wired:
            failures.append(
                f"项目包含 {len(audio_files)} 个音频资源（如 {audio_files[0]}），但未检测到 AudioStreamPlayer/AudioStreamWAV 加载引用（load/preload/res://assets/audio/）"
            )

        # 中文豆腐块风险自检（仅告警，不误杀纯 ASCII 测试夹具或既有无字体夹具测试）
        cjk_re = re.compile(r"[\u4e00-\u9fff]")
        font_suffixes = {".ttf", ".otf", ".ttc", ".woff", ".woff2"}
        has_cjk_text = False
        cjk_sample_file = ""
        font_files: List[str] = []
        if root.is_dir():
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(root).as_posix()
                if rel.startswith((".godot/", "addons/")):
                    continue
                suffix = path.suffix.lower()
                if suffix in font_suffixes:
                    font_files.append(rel)
                if (
                    not has_cjk_text
                    and suffix in {".gd", ".tscn", ".json"}
                    and not rel.startswith(("tools/", "tests/"))
                ):
                    try:
                        text = path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        text = ""
                    if cjk_re.search(text):
                        has_cjk_text = True
                        cjk_sample_file = rel
        has_custom_font_config = bool(
            project_text
            and re.search(r'^\s*(?:gui/theme/)?(?:theme/)?custom_font\s*=\s*"[^"]+"', project_text, re.MULTILINE)
        )
        font_warnings: List[str] = []
        if has_cjk_text and not font_files and not has_custom_font_config:
            font_warnings.append(
                f"检测到中文文本（如 {cjk_sample_file}），但未发现内嵌字体文件（.ttf/.otf/.ttc/.woff/.woff2）且 project.godot 未配置 gui/theme/custom_font，导出后可能出现中文豆腐块。"
            )

        details: Dict[str, Any] = {
            "project_godot_exists": project_godot_exists,
            "main_scene": main_scene_res,
            "main_script": main_script_res,
            "art_asset_count": len(art_files),
            "audio_asset_count": len(audio_files),
            "headless_parse_skipped": True,
            "has_cjk_text": has_cjk_text,
            "font_files": font_files,
            "has_custom_font_config": has_custom_font_config,
            "font_warnings": font_warnings,
        }

        env = self.detect_environment()
        godot_exe = str(env.executable_path or "").strip()
        if godot_exe and Path(godot_exe).is_file() and project_godot_exists and main_scene_exists:
            details["headless_parse_skipped"] = False
            details["godot_executable"] = godot_exe
            try:
                proc = subprocess.run(
                    [godot_exe, "--headless", "--path", str(root), "--quit"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=max(5.0, min(float(timeout_sec), 60.0)),
                    check=False,
                )
                output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
                has_script_error = ("SCRIPT ERROR" in output) or ("Parse Error" in output)
                headless_ok = (proc.returncode == 0) and (not has_script_error)
                checks["headless_parse_ok"] = headless_ok
                details["headless_rc"] = proc.returncode
                details["headless_output_excerpt"] = output[:1200]
                if not headless_ok:
                    failures.append(
                        f"Godot 无头解析检查未通过（rc={proc.returncode}）: {output[:300] or '未知错误'}"
                    )
            except Exception as exc:
                checks["headless_parse_ok"] = False
                details["headless_error"] = str(exc)
                failures.append(f"Godot 无头解析检查执行异常: {exc}")

        return {
            "ok": all(checks.values()),
            "skipped": False,
            "engine_plugin_id": "godot4-2d",
            "checks": checks,
            "failures": failures,
            "warnings": list(font_warnings),
            "font_warnings": list(font_warnings),
            "details": details,
        }
