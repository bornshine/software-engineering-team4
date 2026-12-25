extends RefCounted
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
		return abs(a - b) < 1e-9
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
				if typeof(expected) != TYPE_ARRAY or not expected.has(value):
					return false
			"lt", "lte", "gt", "gte":
				if not str(value).is_valid_float() or not str(expected).is_valid_float():
					return false
				var a := float(value)
				var b := float(expected)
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

func create_runtime(spec: Dictionary, params: Dictionary = {}) -> RefCounted:
	var rt = get_script().new()
	var raw_transitions = spec.get("transitions", [])
	if typeof(raw_transitions) == TYPE_ARRAY:
		rt.transitions = raw_transitions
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
	var act_input := canon_input(str(action.get("input", "")))
	var act_event := str(action.get("inject_event", "")) if action.has("inject_event") and action.get("inject_event") != null else ""
	if rule.has("on_input") and rule.get("on_input") != null:
		if canon_input(str(rule.get("on_input"))) != act_input:
			return false
	if rule.has("on_event") and rule.get("on_event") != null:
		if str(rule.get("on_event")) != act_event:
			return false
	# mode 缺省语义对齐：仅当规则与动作都声明非空 mode 时才要求相等。
	var rule_mode := str(rule.get("mode", "")) if rule.has("mode") and rule.get("mode") != null else ""
	var act_mode := str(action.get("mode", "")) if action.has("mode") and action.get("mode") != null else ""
	if rule_mode != "" and act_mode != "" and rule_mode != act_mode:
		return false
	var when_st = rule.get("when_state", {})
	if typeof(when_st) == TYPE_DICTIONARY:
		for k in when_st.keys():
			if not match_state.has(k) or not matches(match_state[k], when_st[k]):
				return false
	return true

func _apply_rule(state: Dictionary, rule: Dictionary, out_events: Array) -> void:
	var set_st = rule.get("set_state", {})
	if typeof(set_st) == TYPE_DICTIONARY:
		for k in set_st.keys():
			var expr = set_st[k]
			if typeof(expr) == TYPE_STRING and (expr.begins_with("+") or expr.begins_with("-")):
				var cur := float(state.get(k, 0))
				var magnitude := float(expr.substr(1))
				var delta := magnitude if expr.begins_with("+") else -magnitude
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
	return {"state": current, "emitted": emitted, "diagnostics": diagnostics, "dt_ms": dt_ms}