extends RefCounted

const SYSTEM_PATH: String = "res://src/systems/sys-003/sys-003_system.json"


func _load_system() -> Dictionary:
	if not FileAccess.file_exists(SYSTEM_PATH):
		return {}
	var raw: String = FileAccess.get_file_as_string(SYSTEM_PATH)
	var parsed: Variant = JSON.parse_string(raw)
	if parsed is Dictionary:
		return parsed
	return {}


func _values_equal(a: Variant, b: Variant) -> bool:
	if (a is int or a is float) and (b is int or b is float):
		return is_equal_approx(float(a), float(b))
	return typeof(a) == typeof(b) and a == b


func _matches_when(state: Dictionary, when_state: Dictionary) -> bool:
	for key in when_state.keys():
		if not state.has(key):
			return false
		var actual: Variant = state[key]
		var cond: Variant = when_state[key]
		if cond is Dictionary:
			for op in cond.keys():
				var target: Variant = cond[op]
				if op == "eq":
					if not _values_equal(actual, target):
						return false
				elif op == "ne":
					if _values_equal(actual, target):
						return false
				elif op == "lt":
					if not (float(actual) < float(target)):
						return false
				elif op == "lte":
					if not (float(actual) <= float(target)):
						return false
				elif op == "gt":
					if not (float(actual) > float(target)):
						return false
				elif op == "gte":
					if not (float(actual) >= float(target)):
						return false
				elif op == "in":
					if not (target is Array and (target as Array).has(actual)):
						return false
				else:
					return false
		else:
			if not _values_equal(actual, cond):
				return false
	return true


func _apply_rule_effects(rule: Dictionary, state: Dictionary, events_out: Array) -> void:
	var set_map: Dictionary = rule.get("set_state", {})
	for k in set_map.keys():
		state[k] = set_map[k]
	var emitted: Array = rule.get("emit_events", [])
	for ev in emitted:
		events_out.append(str(ev))


func _step(sys_def: Dictionary, state: Dictionary, action: Dictionary, events_out: Array) -> void:
	var transitions: Array = sys_def.get("transitions", [])
	var pre_snapshot: Dictionary = state.duplicate(true)
	for rule_v in transitions:
		var rule: Dictionary = rule_v
		if str(rule.get("phase", "")) == "post":
			continue
		var has_input: bool = rule.has("on_input")
		var has_event: bool = rule.has("on_event")
		if not has_input and not has_event:
			continue
		if has_input:
			if not action.has("input") or str(action["input"]) != str(rule["on_input"]):
				continue
		if has_event:
			if not action.has("inject_event") or str(action["inject_event"]) != str(rule["on_event"]):
				continue
		if rule.has("mode") and action.has("mode") and str(rule["mode"]) != str(action["mode"]):
			continue
		if _matches_when(pre_snapshot, rule.get("when_state", {})):
			_apply_rule_effects(rule, state, events_out)
	var post_snapshot: Dictionary = state.duplicate(true)
	for rule_v in transitions:
		var rule: Dictionary = rule_v
		if str(rule.get("phase", "")) != "post":
			continue
		if _matches_when(post_snapshot, rule.get("when_state", {})):
			_apply_rule_effects(rule, state, events_out)


func _make_state(sys_def: Dictionary, overrides: Dictionary) -> Dictionary:
	var st: Dictionary = sys_def.get("initial_state", {}).duplicate(true)
	for k in overrides.keys():
		st[k] = overrides[k]
	return st


func run() -> Dictionary:
	var errors: Array = []
	var sys_def: Dictionary = _load_system()
	if sys_def.is_empty():
		return {"passed": false, "errors": ["failed to load sys-003_system.json"]}

	if str(sys_def.get("eval_mode", "")) != "staged":
		errors.append("eval_mode must be staged")
	if sys_def.get("inputs", []) != ["IN_IN_PUSH_DOOR_3"]:
		errors.append("inputs must exactly match contract")

	var expected_states: Array = [
		"ST_DOOR_PROGRESS",
		"ST_BEAT_PHASE",
		"ST_CLICK_FEEL_TIER",
		"ST_NARRATIVE_STATE",
		"ST_BUTTON_VISIBLE"
	]
	if sys_def.get("states", []) != expected_states:
		errors.append("states must exactly match contract")

	var expected_events: Array = [
		"EVT_DOOR_OPEN_REQUESTED",
		"EVT_DOOR_OPEN_COMPLETED",
		"EVT_BEAT_PULSE",
		"EVT_PUSH_FEEDBACK_TRIGGERED",
		"EVT_VIEW_WON_SETTLED"
	]
	if sys_def.get("events", []) != expected_events:
		errors.append("events must exactly match contract")

	# SC-001: standard full flow
	var s1: Dictionary = _make_state(sys_def, {"ST_BEAT_PHASE": 0.5})
	var e1: Array = []
	_step(sys_def, s1, {"input": "IN_IN_PUSH_DOOR_3", "mode": "standard"}, e1)
	_step(sys_def, s1, {"inject_event": "EVT_DOOR_OPEN_COMPLETED"}, e1)
	if not _values_equal(s1["ST_DOOR_PROGRESS"], 1.0) or s1["ST_CLICK_FEEL_TIER"] != "standard" or s1["ST_NARRATIVE_STATE"] != "faded_out" or s1["ST_BUTTON_VISIBLE"] != false:
		errors.append("SC-001 final state mismatch")
	if not e1.has("EVT_VIEW_WON_SETTLED"):
		errors.append("SC-001 missing EVT_VIEW_WON_SETTLED")

	# SC-002: opening phrase kept before completion
	var s2: Dictionary = _make_state(sys_def, {"ST_BEAT_PHASE": 0.5})
	var e2: Array = []
	_step(sys_def, s2, {"input": "IN_IN_PUSH_DOOR_3", "mode": "standard"}, e2)
	if s2["ST_NARRATIVE_STATE"] != "closed_prompt" or s2["ST_BUTTON_VISIBLE"] != false:
		errors.append("SC-002 final state mismatch")
	if e2.has("EVT_VIEW_WON_SETTLED"):
		errors.append("SC-002 prematurely emitted EVT_VIEW_WON_SETTLED")

	# SC-003: on_beat full flow
	var s3: Dictionary = _make_state(sys_def, {"ST_BEAT_PHASE": 0.03})
	var e3: Array = []
	_step(sys_def, s3, {"input": "IN_IN_PUSH_DOOR_3", "mode": "on_beat"}, e3)
	_step(sys_def, s3, {"inject_event": "EVT_DOOR_OPEN_COMPLETED"}, e3)
	if s3["ST_CLICK_FEEL_TIER"] != "on_beat" or s3["ST_NARRATIVE_STATE"] != "faded_out" or s3["ST_BUTTON_VISIBLE"] != false:
		errors.append("SC-003 final state mismatch")
	if not e3.has("EVT_VIEW_WON_SETTLED"):
		errors.append("SC-003 missing EVT_VIEW_WON_SETTLED")

	# SC-004: repeat request ignored
	var s4: Dictionary = _make_state(sys_def, {"ST_BEAT_PHASE": 0.5})
	var e4: Array = []
	_step(sys_def, s4, {"input": "IN_IN_PUSH_DOOR_3", "mode": "standard"}, e4)
	_step(sys_def, s4, {"input": "IN_IN_PUSH_DOOR_3", "mode": "standard"}, e4)
	_step(sys_def, s4, {"inject_event": "EVT_DOOR_OPEN_REQUESTED"}, e4)
	if s4["ST_NARRATIVE_STATE"] != "closed_prompt" or s4["ST_BUTTON_VISIBLE"] != false:
		errors.append("SC-004 final state mismatch")
	if e4.has("EVT_VIEW_WON_SETTLED"):
		errors.append("SC-004 unexpectedly emitted EVT_VIEW_WON_SETTLED")

	# Edge: upper beat wrap window, beat pulse ignored after hide, single settled event
	var s5: Dictionary = _make_state(sys_def, {"ST_BEAT_PHASE": 0.95})
	var e5: Array = []
	_step(sys_def, s5, {"input": "IN_IN_PUSH_DOOR_3"}, e5)
	_step(sys_def, s5, {"inject_event": "EVT_BEAT_PULSE"}, e5)
	if s5["ST_CLICK_FEEL_TIER"] != "on_beat" or s5["ST_BUTTON_VISIBLE"] != false or s5["beatPulseDriven"] != false:
		errors.append("upper beat wrap or pulse override failed")
	_step(sys_def, s5, {"inject_event": "EVT_DOOR_OPEN_COMPLETED"}, e5)
	_step(sys_def, s5, {"inject_event": "EVT_DOOR_OPEN_COMPLETED"}, e5)
	var settled_count: int = 0
	for ev in e5:
		if ev == "EVT_VIEW_WON_SETTLED":
			settled_count += 1
	if settled_count != 1:
		errors.append("EVT_VIEW_WON_SETTLED must emit exactly once")

	# Edge: direct EVT_DOOR_OPEN_REQUESTED bypasses hover/input
	var s6: Dictionary = _make_state(sys_def, {"ST_BEAT_PHASE": 0.5})
	var e6: Array = []
	_step(sys_def, s6, {"inject_event": "EVT_DOOR_OPEN_REQUESTED"}, e6)
	if s6["ST_BUTTON_VISIBLE"] != false or s6["ST_NARRATIVE_STATE"] != "closed_prompt":
		errors.append("direct open request failed")
	_step(sys_def, s6, {"inject_event": "EVT_DOOR_OPEN_COMPLETED"}, e6)
	if s6["ST_NARRATIVE_STATE"] != "faded_out" or not e6.has("EVT_VIEW_WON_SETTLED"):
		errors.append("direct open completion failed")

	# Presentation constraints (AC1, AC2, AC5, AC6, AC7)
	var cfg: Dictionary = sys_def.get("presentation_config", {})
	if int(cfg.get("max_visible_elements", 99)) > 4:
		errors.append("max_visible_elements exceeds 4")
	if int(cfg.get("phrase_max_lines", 99)) != 1 or int(cfg.get("phrase_max_hanzi", 99)) > 16:
		errors.append("phrase budget exceeded")
	var exit_dur: float = float(cfg.get("button_exit_duration_seconds", 0.0))
	if exit_dur < 0.15 or exit_dur > 0.30:
		errors.append("button_exit_duration_seconds outside target")
	var fade_dur: float = float(cfg.get("phrase_fade_duration_seconds", 0.0))
	if fade_dur < 0.30 or fade_dur > 0.60:
		errors.append("phrase_fade_duration_seconds outside target")
	var profiles: Dictionary = cfg.get("feedback_profiles", {})
	var std_p: Dictionary = profiles.get("standard", {})
	var beat_p: Dictionary = profiles.get("on_beat", {})
	if not (float(beat_p.get("beam_intensity", 0.0)) > float(std_p.get("beam_intensity", 0.0))):
		errors.append("on_beat beam_intensity must exceed standard")
	if not (float(beat_p.get("shake_amplitude", 0.0)) > float(std_p.get("shake_amplitude", 0.0))):
		errors.append("on_beat shake_amplitude must exceed standard")

	return {"passed": errors.is_empty(), "errors": errors}
