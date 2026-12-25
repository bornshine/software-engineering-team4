extends RefCounted

const SYSTEM_JSON_PATH: String = "res://src/systems/sys-001/sys-001_system.json"


func run() -> Dictionary:
	var errors: Array = []
	var system: Dictionary = _load_system(SYSTEM_JSON_PATH, errors)
	if not errors.is_empty():
		return {"passed": false, "errors": errors}

	_assert_eq(system.get("inputs", []), ["IN_IN_PUSH_DOOR", "IN_SE_DRIVE_ACTION"], "inputs contract", errors)
	_assert_eq(system.get("states", []), ["ST_GAME_STATE", "ST_DOOR_PROGRESS", "ST_INPUT_CONSUMED"], "states contract", errors)
	_assert_eq(system.get("events", []), ["EVT_DOOR_OPEN_REQUESTED", "EVT_GAME_WON", "EVT_DOOR_OPEN_COMPLETED"], "events contract", errors)
	_assert_eq(system.get("eval_mode", ""), "staged", "eval_mode staged", errors)

	# S01: first push wins immediately
	var s01: Dictionary = _run_scenario(system, [
		{"input": "IN_IN_PUSH_DOOR"}
	])
	_assert_eq(s01["state"]["ST_GAME_STATE"], "won", "s01 state won", errors)
	_assert_eq(s01["state"]["ST_INPUT_CONSUMED"], true, "s01 consumed", errors)
	_assert_events(s01["events"], ["EVT_DOOR_OPEN_REQUESTED", "EVT_GAME_WON"], ["EVT_BEAT_PULSE", "EVT_VIEW_WON_SETTLED"], "s01", errors)

	# S02: se_drive(finish) drives identical full open to 1.0 and emits completed once
	var s02_actions: Array = []
	for i: int in range(6):
		s02_actions.append({"input": "IN_SE_DRIVE_ACTION", "mode": "finish"})
	var s02: Dictionary = _run_scenario(system, s02_actions)
	_assert_eq(s02["state"]["ST_GAME_STATE"], "won", "s02 state won", errors)
	_assert_eq(s02["state"]["ST_DOOR_PROGRESS"], 1.0, "s02 progress 1.0", errors)
	_assert_eq(s02["state"]["ST_INPUT_CONSUMED"], true, "s02 consumed", errors)
	_assert_eq(_count_event(s02["events"], "EVT_DOOR_OPEN_COMPLETED"), 1, "s02 completed once", errors)
	_assert_events(s02["events"], ["EVT_DOOR_OPEN_REQUESTED", "EVT_GAME_WON", "EVT_DOOR_OPEN_COMPLETED"], ["EVT_VIEW_WON_SETTLED"], "s02", errors)
	_assert_monotonic(s02["progress_history"], "s02", errors)

	# S03: repeated manual push reaches 1.0 and emits completed once
	var s03_actions: Array = []
	for j: int in range(6):
		s03_actions.append({"input": "IN_IN_PUSH_DOOR"})
	var s03: Dictionary = _run_scenario(system, s03_actions)
	_assert_eq(s03["state"]["ST_GAME_STATE"], "won", "s03 state won", errors)
	_assert_eq(s03["state"]["ST_DOOR_PROGRESS"], 1.0, "s03 progress 1.0", errors)
	_assert_eq(s03["state"]["ST_INPUT_CONSUMED"], true, "s03 consumed", errors)
	_assert_eq(_count_event(s03["events"], "EVT_DOOR_OPEN_COMPLETED"), 1, "s03 completed once", errors)
	_assert_events(s03["events"], ["EVT_DOOR_OPEN_REQUESTED", "EVT_GAME_WON", "EVT_DOOR_OPEN_COMPLETED"], ["EVT_BEAT_PULSE"], "s03", errors)
	_assert_monotonic(s03["progress_history"], "s03", errors)

	# S04: progress stays 0.0 on trigger frame
	var s04: Dictionary = _run_scenario(system, [
		{"input": "IN_IN_PUSH_DOOR"}
	])
	_assert_eq(s04["state"]["ST_GAME_STATE"], "won", "s04 state won", errors)
	_assert_eq(s04["state"]["ST_DOOR_PROGRESS"], 0.0, "s04 progress 0.0", errors)
	_assert_eq(s04["state"]["ST_INPUT_CONSUMED"], true, "s04 consumed", errors)
	_assert_events(s04["events"], ["EVT_DOOR_OPEN_REQUESTED", "EVT_GAME_WON"], ["EVT_VIEW_WON_SETTLED"], "s04", errors)

	# S05: reentry and unknown mode ignored without regressing state
	var s05: Dictionary = _run_scenario(system, [
		{"input": "IN_IN_PUSH_DOOR"},
		{"input": "IN_IN_PUSH_DOOR"},
		{"input": "IN_SE_DRIVE_ACTION", "mode": "finish"},
		{"input": "IN_SE_DRIVE_ACTION", "mode": "unknown"},
		{"input": "IN_IN_PUSH_DOOR"}
	])
	_assert_eq(s05["state"]["ST_GAME_STATE"], "won", "s05 state won", errors)
	_assert_eq(s05["state"]["ST_INPUT_CONSUMED"], true, "s05 consumed", errors)
	_assert_eq(_count_event(s05["events"], "EVT_DOOR_OPEN_REQUESTED"), 1, "s05 open requested once", errors)
	_assert_eq(_count_event(s05["events"], "EVT_GAME_WON"), 1, "s05 game won once", errors)
	_assert_events(s05["events"], ["EVT_DOOR_OPEN_REQUESTED", "EVT_GAME_WON"], ["EVT_BEAT_PULSE", "EVT_VIEW_WON_SETTLED"], "s05", errors)

	# S06: unknown action silent while playing, then push wins
	var s06: Dictionary = _run_scenario(system, [
		{"input": "IN_SE_DRIVE_ACTION", "mode": "unknown"},
		{"input": "IN_IN_PUSH_DOOR"}
	])
	_assert_eq(s06["state"]["ST_GAME_STATE"], "won", "s06 state won", errors)
	_assert_eq(s06["state"]["ST_INPUT_CONSUMED"], true, "s06 consumed", errors)
	_assert_events(s06["events"], ["EVT_DOOR_OPEN_REQUESTED", "EVT_GAME_WON"], ["EVT_PUSH_FEEDBACK_TRIGGERED", "EVT_VIEW_WON_SETTLED"], "s06", errors)

	# S07: beat pulse does not block or alter push win
	var s07: Dictionary = _run_scenario(system, [
		{"inject_event": "EVT_BEAT_PULSE"},
		{"input": "IN_IN_PUSH_DOOR"}
	])
	_assert_eq(s07["state"]["ST_GAME_STATE"], "won", "s07 state won", errors)
	_assert_eq(s07["state"]["ST_INPUT_CONSUMED"], true, "s07 consumed", errors)
	_assert_events(s07["events"], ["EVT_DOOR_OPEN_REQUESTED", "EVT_GAME_WON"], ["EVT_VIEW_WON_SETTLED", "EVT_PUSH_FEEDBACK_TRIGGERED"], "s07", errors)

	return {"passed": errors.is_empty(), "errors": errors}


func _load_system(path: String, errors: Array) -> Dictionary:
	var file: FileAccess = FileAccess.open(path, FileAccess.READ)
	if file == null:
		errors.append("cannot open " + path)
		return {}
	var raw_text: String = file.get_as_text()
	file.close()
	var parser: JSON = JSON.new()
	var parse_err: int = parser.parse(raw_text)
	if parse_err != OK:
		errors.append("invalid json in " + path + ": " + parser.get_error_message())
		return {}
	if typeof(parser.data) != TYPE_DICTIONARY:
		errors.append("root json must be object")
		return {}
	return parser.data as Dictionary


func _run_scenario(system: Dictionary, actions: Array) -> Dictionary:
	var initial_raw: Dictionary = system.get("initial_state", {}) as Dictionary
	var state: Dictionary = initial_raw.duplicate(true)
	var emitted: Array = []
	var progress_history: Array = [float(state.get("ST_DOOR_PROGRESS", 0.0))]
	var transitions: Array = system.get("transitions", []) as Array

	for action_item: Variant in actions:
		var action: Dictionary = action_item as Dictionary
		var pre_snapshot: Dictionary = state.duplicate(true)
		var has_input: bool = action.has("input")
		var has_event: bool = action.has("inject_event")
		var action_input: String = str(action.get("input", ""))
		var action_event: String = str(action.get("inject_event", ""))
		var has_mode: bool = action.has("mode")
		var action_mode: String = str(action.get("mode", ""))

		for rule_item: Variant in transitions:
			var rule: Dictionary = rule_item as Dictionary
			if str(rule.get("phase", "")) == "post":
				continue
			if not rule.has("on_input") and not rule.has("on_event"):
				continue
			var matched_trigger: bool = false
			if rule.has("on_input") and has_input and str(rule["on_input"]) == action_input:
				matched_trigger = true
			if rule.has("on_event") and has_event and str(rule["on_event"]) == action_event:
				matched_trigger = true
			if not matched_trigger:
				continue
			if rule.has("mode") and has_mode and str(rule["mode"]) != action_mode:
				continue
			var when_map: Dictionary = rule.get("when_state", {}) as Dictionary
			if _matches_when(pre_snapshot, when_map):
				_apply_rule(state, rule, emitted)

		var post_snapshot: Dictionary = state.duplicate(true)
		for rule_item: Variant in transitions:
			var rule: Dictionary = rule_item as Dictionary
			var is_post: bool = str(rule.get("phase", "")) == "post" or (not rule.has("on_input") and not rule.has("on_event"))
			if not is_post:
				continue
			var when_map: Dictionary = rule.get("when_state", {}) as Dictionary
			if _matches_when(post_snapshot, when_map):
				_apply_rule(state, rule, emitted)

		progress_history.append(float(state.get("ST_DOOR_PROGRESS", 0.0)))

	return {
		"state": state,
		"events": emitted,
		"progress_history": progress_history
	}


func _matches_when(snapshot: Dictionary, when_map: Dictionary) -> bool:
	for key: Variant in when_map.keys():
		var state_key: String = str(key)
		if not snapshot.has(state_key):
			return false
		var actual: Variant = snapshot[state_key]
		var cond: Variant = when_map[key]
		if typeof(cond) == TYPE_DICTIONARY:
			var ops: Dictionary = cond as Dictionary
			for op_key: Variant in ops.keys():
				var op: String = str(op_key)
				var target: Variant = ops[op_key]
				if op == "eq" and not _values_equal(actual, target):
					return false
				if op == "ne" and _values_equal(actual, target):
					return false
				if op == "lt" and not (float(actual) < float(target)):
					return false
				if op == "lte" and not (float(actual) <= float(target)):
					return false
				if op == "gt" and not (float(actual) > float(target)):
					return false
				if op == "gte" and not (float(actual) >= float(target)):
					return false
				if op == "in" and typeof(target) == TYPE_ARRAY:
					var found: bool = false
					for candidate: Variant in (target as Array):
						if _values_equal(actual, candidate):
							found = true
							break
					if not found:
						return false
		else:
			if not _values_equal(actual, cond):
				return false
	return true


func _values_equal(a: Variant, b: Variant) -> bool:
	var ta: int = typeof(a)
	var tb: int = typeof(b)
	if ta == TYPE_BOOL or tb == TYPE_BOOL:
		return ta == tb and bool(a) == bool(b)
	if (ta == TYPE_INT or ta == TYPE_FLOAT) and (tb == TYPE_INT or tb == TYPE_FLOAT):
		return is_equal_approx(float(a), float(b))
	return a == b


func _apply_rule(state: Dictionary, rule: Dictionary, emitted: Array) -> void:
	var updates: Dictionary = rule.get("set_state", {}) as Dictionary
	var clamps: Dictionary = rule.get("clamp", {}) as Dictionary
	for key: Variant in updates.keys():
		var state_key: String = str(key)
		var val: Variant = updates[key]
		if typeof(val) == TYPE_STRING and (str(val).begins_with("+") or str(val).begins_with("-")):
			var delta: float = float(str(val))
			var next_val: float = float(state.get(state_key, 0.0)) + delta
			if clamps.has(state_key) and typeof(clamps[state_key]) == TYPE_ARRAY:
				var bounds: Array = clamps[state_key] as Array
				if bounds.size() == 2:
					next_val = clampf(next_val, float(bounds[0]), float(bounds[1]))
			state[state_key] = next_val
		else:
			state[state_key] = val
	var events_out: Array = rule.get("emit_events", []) as Array
	for evt: Variant in events_out:
		emitted.append(str(evt))


func _count_event(events: Array, target: String) -> int:
	var count: int = 0
	for evt: Variant in events:
		if str(evt) == target:
			count += 1
	return count


func _assert_eq(actual: Variant, expected: Variant, label: String, errors: Array) -> void:
	if actual != expected:
		errors.append(label + ": expected " + str(expected) + ", got " + str(actual))


func _assert_events(events: Array, include_list: Array, exclude_list: Array, label: String, errors: Array) -> void:
	for req_evt: Variant in include_list:
		if not events.has(str(req_evt)):
			errors.append(label + ": missing event " + str(req_evt))
	for ban_evt: Variant in exclude_list:
		if events.has(str(ban_evt)):
			errors.append(label + ": forbidden event " + str(ban_evt))


func _assert_monotonic(history: Array, label: String, errors: Array) -> void:
	for idx: int in range(1, history.size()):
		var prev_v: float = float(history[idx - 1])
		var curr_v: float = float(history[idx])
		if curr_v < prev_v or curr_v < 0.0 or curr_v > 1.0:
			errors.append(label + ": non-monotonic or out-of-range progress " + str(prev_v) + " -> " + str(curr_v))
