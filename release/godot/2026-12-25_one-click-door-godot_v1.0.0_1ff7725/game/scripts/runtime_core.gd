extends RefCounted

const RuleRuntime = preload("res://tools/rule_runtime.gd")
const FeedbackResolverScript = preload("res://scripts/feedback_resolver.gd")

const SYSTEM_PATHS: Array = [
	"res://src/systems/sys-001/sys-001_system.json",
	"res://src/systems/sys-002/sys-002_system.json",
	"res://src/systems/sys-003/sys-003_system.json"
]

const FIXED_STEP_MS: float = 16.6667
const MAX_EVENT_PROPAGATION_PASSES: int = 16
const MAX_FINISH_ITERATIONS: int = 24

var systems: Array = []
var shared_state: Dictionary = {}
var emitted_events: Array = []
var emitted_event_ids: Array = []
var recorded_inputs: Array = []
var last_input_id: String = ""
var last_action: String = ""
var frame_index: int = 0
var elapsed_seconds: float = 0.0
var load_errors: Array = []
var resolved_feedback: Dictionary = {}

var feedback_resolver: RefCounted = null
var _initialized: bool = false


func initialize(contract_defaults: Dictionary = {}) -> bool:
	load_errors = []
	systems = []
	emitted_events = []
	emitted_event_ids = []
	recorded_inputs = []
	last_input_id = ""
	last_action = ""
	frame_index = 0
	elapsed_seconds = 0.0

	var runtime_factory: Variant = RuleRuntime.new()
	for sys_path_raw: Variant in SYSTEM_PATHS:
		var sys_path: String = str(sys_path_raw)
		var spec: Variant = _load_json_dict(sys_path)
		if spec == null or not (spec is Dictionary):
			load_errors.append("system_load_failed:" + sys_path)
			continue
		var spec_dict: Dictionary = spec as Dictionary
		var runtime_instance: Variant = runtime_factory.create_runtime(spec_dict)
		if runtime_instance == null:
			load_errors.append("runtime_create_failed:" + sys_path)
			continue
		var sys_id: String = str(spec_dict.get("system_id", spec_dict.get("req_id", sys_path)))
		systems.append({
			"id": sys_id,
			"path": sys_path,
			"spec": spec_dict,
			"runtime": runtime_instance
		})

	_init_shared_state(contract_defaults)

	feedback_resolver = FeedbackResolverScript.new()
	var fb_ok: bool = feedback_resolver.load_all()
	if not fb_ok:
		for ferr: Variant in feedback_resolver.load_errors:
			load_errors.append(str(ferr))

	_initialized = true
	refresh_feedback()
	return load_errors.is_empty()


func _init_shared_state(contract_defaults: Dictionary) -> void:
	shared_state = {}
	for key: Variant in contract_defaults.keys():
		shared_state[str(key)] = _clone_value(contract_defaults[key])
	for entry: Variant in systems:
		if entry is Dictionary:
			var sys_entry: Dictionary = entry as Dictionary
			var rt: Variant = sys_entry["runtime"]
			var init_raw: Variant = rt.init()
			if init_raw is Dictionary:
				var init_dict: Dictionary = init_raw as Dictionary
				for ikey: Variant in init_dict.keys():
					var k: String = str(ikey)
					if not shared_state.has(k):
						shared_state[k] = _clone_value(init_dict[ikey])


func reset(contract_defaults: Dictionary = {}) -> void:
	if not _initialized:
		initialize(contract_defaults)
		return
	emitted_events = []
	emitted_event_ids = []
	recorded_inputs = []
	last_input_id = ""
	last_action = ""
	frame_index = 0
	elapsed_seconds = 0.0
	_init_shared_state(contract_defaults)
	refresh_feedback()


func get_next_seq() -> int:
	if recorded_inputs.is_empty():
		return 1
	var max_seq: int = 0
	for entry_raw: Variant in recorded_inputs:
		if entry_raw is Dictionary:
			var entry: Dictionary = entry_raw as Dictionary
			var s: int = int(entry.get("seq", 0))
			if s > max_seq:
				max_seq = s
	return max_seq + 1


func get_last_seq() -> int:
	return get_next_seq() - 1


func normalize_input_id(raw_id: String) -> String:
	var s: String = raw_id.strip_edges()
	while s.begins_with("IN_"):
		s = s.substr(3)
	return s.to_lower()


func adapt_input(input_id: String, mode: String = "") -> Dictionary:
	var seq: int = get_next_seq()
	var adapted: Dictionary = {
		"input": input_id,
		"seq": seq
	}
	if mode != "":
		adapted["mode"] = mode
	return adapted


func apply_shared_state(new_state: Dictionary) -> void:
	for key: Variant in new_state.keys():
		shared_state[str(key)] = _clone_value(new_state[key])
	refresh_feedback()


func refresh_feedback() -> Dictionary:
	if feedback_resolver == null:
		resolved_feedback = {
			"narrative": [],
			"art": [],
			"audio": [],
			"matched_bound": {"narrative": [], "art": [], "audio": []},
			"index_ids": {"narrative": [], "art": [], "audio": []}
		}
		return resolved_feedback
	resolved_feedback = feedback_resolver.resolve(shared_state, emitted_event_ids)
	return resolved_feedback


func inject_event(event_id: String, payload: Dictionary = {}) -> Array:
	var produced: Array = []
	if event_id == "":
		return produced
	var queue: Array = [event_id]
	var passes: int = 0
	while not queue.is_empty() and passes < MAX_EVENT_PROPAGATION_PASSES:
		var current_event: String = str(queue.pop_front())
		var pass_events: Array = _step_all_systems({"inject_event": current_event}, 0.0, current_event)
		var filtered: Array = _apply_frame_policy(pass_events)
		for evt_raw: Variant in filtered:
			var eid: String = str(evt_raw)
			if eid != "":
				_record_emitted_event(eid, payload)
				produced.append(eid)
				queue.append(eid)
		passes += 1
	refresh_feedback()
	return produced


func step_adapted_input(input_id: String, action_label: String, mode: String = "", dt_ms: float = 0.0) -> Dictionary:
	var adapted: Dictionary = adapt_input(input_id, mode)
	var seq: int = int(adapted["seq"])
	var record: Dictionary = {
		"input": input_id,
		"input_id": input_id,
		"action": action_label,
		"mode": mode,
		"seq": seq,
		"frame": frame_index,
		"time": elapsed_seconds
	}
	recorded_inputs.append(record)
	last_input_id = input_id
	last_action = action_label

	var before_state: Dictionary = shared_state.duplicate(true)
	var raw_events: Array = _step_all_systems(adapted, dt_ms, "")
	var filtered: Array = _apply_frame_policy(raw_events)
	var frame_emitted: Array = _record_and_propagate_events(filtered)
	var changed_keys: Array = _diff_keys(before_state, shared_state)
	refresh_feedback()

	return {
		"handled": true,
		"input_id": input_id,
		"action": action_label,
		"mode": mode,
		"seq": seq,
		"changed_keys": changed_keys,
		"events": frame_emitted,
		"state": shared_state.duplicate(true)
	}


func step_phase_tick(dt_ms: float) -> Dictionary:
	var safe_dt: float = dt_ms if dt_ms > 0.0 else FIXED_STEP_MS
	frame_index += 1
	elapsed_seconds += safe_dt / 1000.0
	var before_state: Dictionary = shared_state.duplicate(true)
	var raw_events: Array = _step_all_systems({}, safe_dt, "")
	var filtered: Array = _apply_frame_policy(raw_events)
	var frame_emitted: Array = _record_and_propagate_events(filtered)
	var changed_keys: Array = _diff_keys(before_state, shared_state)
	refresh_feedback()
	return {
		"changed_keys": changed_keys,
		"events": frame_emitted,
		"state": shared_state.duplicate(true)
	}


func drive_action(action: String) -> Dictionary:
	var clean_action: String = action.strip_edges()
	if clean_action == "":
		return {"handled": false, "events": [], "changed_keys": []}
	var action_lower: String = clean_action.to_lower()
	if action_lower == "finish":
		return drive_finish()

	var before_state: Dictionary = shared_state.duplicate(true)
	var all_events: Array = []
	var candidates: Array = _collect_matching_candidates(clean_action, action_lower)

	for cand_raw: Variant in candidates:
		if cand_raw is Dictionary:
			var cand: Dictionary = cand_raw as Dictionary
			var inp: String = str(cand.get("input", ""))
			var mode: String = str(cand.get("mode", ""))
			if inp != "":
				var res: Dictionary = step_adapted_input(inp, clean_action, mode, 0.0)
				for evt_raw: Variant in res.get("events", []):
					all_events.append(str(evt_raw))

	var state_driven_inputs: Array = _collect_state_driven_inputs()
	for sd_raw: Variant in state_driven_inputs:
		var sd_inp: String = str(sd_raw)
		if sd_inp == "":
			_step_and_collect_events({}, 0.0, all_events)
		else:
			var res_sd: Dictionary = step_adapted_input(sd_inp, clean_action, "", 0.0)
			for evt_raw: Variant in res_sd.get("events", []):
				all_events.append(str(evt_raw))

	var tick_res: Dictionary = step_phase_tick(0.0)
	for evt_raw: Variant in tick_res.get("events", []):
		all_events.append(str(evt_raw))

	var changed_keys: Array = _diff_keys(before_state, shared_state)
	refresh_feedback()
	return {
		"handled": candidates.size() > 0 or changed_keys.size() > 0 or all_events.size() > 0,
		"action": clean_action,
		"events": all_events,
		"changed_keys": changed_keys,
		"state": shared_state.duplicate(true)
	}


func drive_finish() -> Dictionary:
	var before_state: Dictionary = shared_state.duplicate(true)
	var all_events: Array = []
	var finish_candidates: Array = _collect_candidates_by_mode("finish")
	var peer_candidates: Array = _collect_non_finish_input_candidates()
	var state_driven_inputs: Array = _collect_state_driven_inputs()

	var iterations: int = 0
	while iterations < MAX_FINISH_ITERATIONS:
		iterations += 1
		var iter_before: Dictionary = shared_state.duplicate(true)
		var iter_events: Array = []

		if finish_candidates.size() > 0:
			for fc_raw: Variant in finish_candidates:
				if fc_raw is Dictionary:
					var fc: Dictionary = fc_raw as Dictionary
					var fin_inp: String = str(fc.get("input", ""))
					var fin_mode: String = str(fc.get("mode", ""))
					if fin_inp != "":
						var fin_res: Dictionary = step_adapted_input(fin_inp, "finish", fin_mode, 0.0)
						for evt_raw: Variant in fin_res.get("events", []):
							iter_events.append(str(evt_raw))
							all_events.append(str(evt_raw))

		if finish_candidates.is_empty() or iterations == 1:
			for pc_raw: Variant in peer_candidates:
				if pc_raw is Dictionary:
					var pc: Dictionary = pc_raw as Dictionary
					var peer_inp: String = str(pc.get("input", ""))
					var peer_mode: String = str(pc.get("mode", ""))
					if peer_inp != "":
						var peer_res: Dictionary = step_adapted_input(peer_inp, "finish", peer_mode, 0.0)
						for evt_raw: Variant in peer_res.get("events", []):
							iter_events.append(str(evt_raw))
							all_events.append(str(evt_raw))

		for sd_raw: Variant in state_driven_inputs:
			var sd_inp: String = str(sd_raw)
			if sd_inp == "":
				_step_and_collect_events({}, 0.0, iter_events)
			else:
				var sd_res: Dictionary = step_adapted_input(sd_inp, "finish", "", 0.0)
				for evt_raw: Variant in sd_res.get("events", []):
					iter_events.append(str(evt_raw))
					all_events.append(str(evt_raw))

		var tick_res: Dictionary = step_phase_tick(FIXED_STEP_MS)
		for evt_raw: Variant in tick_res.get("events", []):
			iter_events.append(str(evt_raw))
			all_events.append(str(evt_raw))

		var current_game_state: String = str(shared_state.get("ST_GAME_STATE", ""))
		var current_progress: float = float(shared_state.get("ST_DOOR_PROGRESS", 0.0))
		var door_completed: bool = bool(shared_state.get("doorCompleted", false))
		var view_settled: bool = bool(shared_state.get("viewWonSettled", false))
		var iter_changed: Array = _diff_keys(iter_before, shared_state)

		if current_game_state == "won" and current_progress >= 1.0 and door_completed and view_settled:
			break
		if current_game_state == "won" and current_progress >= 1.0 and iter_events.is_empty() and iter_changed.is_empty():
			break
		if iterations > 2 and iter_events.is_empty() and iter_changed.is_empty():
			break

	var changed_keys: Array = _diff_keys(before_state, shared_state)
	refresh_feedback()
	return {
		"handled": changed_keys.size() > 0 or all_events.size() > 0,
		"action": "finish",
		"events": all_events,
		"changed_keys": changed_keys,
		"state": shared_state.duplicate(true)
	}


func _step_and_collect_events(action_dict: Dictionary, dt_ms: float, out_events: Array) -> void:
	var raw_events: Array = _step_all_systems(action_dict, dt_ms, "")
	var filtered: Array = _apply_frame_policy(raw_events)
	var propagated: Array = _record_and_propagate_events(filtered)
	for evt_raw: Variant in propagated:
		out_events.append(str(evt_raw))


func _collect_matching_candidates(raw_action: String, action_lower: String) -> Array:
	var out: Array = []
	var seen: Dictionary = {}
	var is_primary_push: bool = action_lower == "push_door" or action_lower == "confirm" or action_lower == "push"

	for entry_raw: Variant in systems:
		if not (entry_raw is Dictionary):
			continue
		var sys_entry: Dictionary = entry_raw as Dictionary
		var spec: Dictionary = sys_entry["spec"]
		var transitions_raw: Variant = spec.get("transitions", [])
		if not (transitions_raw is Array):
			continue
		var transitions: Array = transitions_raw as Array
		for tr_raw: Variant in transitions:
			if not (tr_raw is Dictionary):
				continue
			var tr: Dictionary = tr_raw as Dictionary
			if not tr.has("on_input"):
				continue
			var inp: String = str(tr.get("on_input", ""))
			if inp == "":
				continue
			var mode: String = str(tr.get("mode", ""))
			var norm: String = normalize_input_id(inp)
			var matches: bool = false
			if inp == raw_action or norm == action_lower or (mode != "" and mode.to_lower() == action_lower):
				matches = true
			elif is_primary_push and norm.begins_with("push_door"):
				matches = true
			if matches:
				var key: String = inp + "|" + mode
				if not seen.has(key):
					seen[key] = true
					out.append({"input": inp, "mode": mode})
	return out


func _collect_candidates_by_mode(target_mode: String) -> Array:
	var out: Array = []
	var seen: Dictionary = {}
	var target_lower: String = target_mode.to_lower()
	for entry_raw: Variant in systems:
		if not (entry_raw is Dictionary):
			continue
		var sys_entry: Dictionary = entry_raw as Dictionary
		var spec: Dictionary = sys_entry["spec"]
		var transitions_raw: Variant = spec.get("transitions", [])
		if not (transitions_raw is Array):
			continue
		var transitions: Array = transitions_raw as Array
		for tr_raw: Variant in transitions:
			if not (tr_raw is Dictionary):
				continue
			var tr: Dictionary = tr_raw as Dictionary
			var mode: String = str(tr.get("mode", ""))
			if mode.to_lower() != target_lower:
				continue
			var inp: String = str(tr.get("on_input", ""))
			if inp == "":
				continue
			var key: String = inp + "|" + mode
			if not seen.has(key):
				seen[key] = true
				out.append({"input": inp, "mode": mode})
	return out


func _collect_non_finish_input_candidates() -> Array:
	var out: Array = []
	var seen: Dictionary = {}
	for entry_raw: Variant in systems:
		if not (entry_raw is Dictionary):
			continue
		var sys_entry: Dictionary = entry_raw as Dictionary
		var spec: Dictionary = sys_entry["spec"]
		var transitions_raw: Variant = spec.get("transitions", [])
		if not (transitions_raw is Array):
			continue
		var transitions: Array = transitions_raw as Array
		for tr_raw: Variant in transitions:
			if not (tr_raw is Dictionary):
				continue
			var tr: Dictionary = tr_raw as Dictionary
			if not tr.has("on_input"):
				continue
			var inp: String = str(tr.get("on_input", ""))
			if inp == "":
				continue
			var mode: String = str(tr.get("mode", ""))
			if mode.to_lower() == "finish":
				continue
			var norm: String = normalize_input_id(inp)
			if norm == "se_drive" or norm == "se_drive_action":
				continue
			var key: String = inp + "|" + mode
			if not seen.has(key):
				seen[key] = true
				out.append({"input": inp, "mode": mode})
	return out


func _collect_state_driven_inputs() -> Array:
	var out: Array = []
	var seen: Dictionary = {}
	for entry_raw: Variant in systems:
		if not (entry_raw is Dictionary):
			continue
		var sys_entry: Dictionary = entry_raw as Dictionary
		var spec: Dictionary = sys_entry["spec"]
		var transitions_raw: Variant = spec.get("transitions", [])
		if not (transitions_raw is Array):
			continue
		var transitions: Array = transitions_raw as Array
		for tr_raw: Variant in transitions:
			if not (tr_raw is Dictionary):
				continue
			var tr: Dictionary = tr_raw as Dictionary
			if tr.has("on_event") or tr.has("phase"):
				continue
			var mode: String = str(tr.get("mode", ""))
			if mode != "":
				continue
			if not tr.has("on_input"):
				if tr.has("when_state") and not seen.has(""):
					seen[""] = true
					out.append("")
				continue
			var inp: String = str(tr.get("on_input", ""))
			var norm: String = normalize_input_id(inp)
			if norm == "se_drive" or norm == "se_drive_action":
				if not seen.has(inp):
					seen[inp] = true
					out.append(inp)
	return out


func _step_all_systems(action_dict: Dictionary, dt_ms: float, excluded_event: String) -> Array:
	var collected_events: Array = []
	for entry_raw: Variant in systems:
		if not (entry_raw is Dictionary):
			continue
		var sys_entry: Dictionary = entry_raw as Dictionary
		var rt: Variant = sys_entry["runtime"]
		var before_snapshot: Dictionary = shared_state.duplicate(true)
		var step_res: Variant = rt.step(before_snapshot.duplicate(true), action_dict, dt_ms)
		var after_state: Dictionary = _extract_step_state(step_res, before_snapshot)
		_merge_state_delta(shared_state, before_snapshot, after_state)
		var step_events: Array = _extract_step_events(step_res)
		for evt_raw: Variant in step_events:
			var eid: String = str(evt_raw)
			if eid != "" and eid != excluded_event:
				collected_events.append(eid)
	return collected_events


func _record_and_propagate_events(initial_events: Array) -> Array:
	var all_recorded: Array = []
	var queue: Array = []
	for evt_raw: Variant in initial_events:
		var eid: String = str(evt_raw)
		if eid != "":
			_record_emitted_event(eid, {})
			all_recorded.append(eid)
			queue.append(eid)
	var passes: int = 0
	while not queue.is_empty() and passes < MAX_EVENT_PROPAGATION_PASSES:
		var current_event: String = str(queue.pop_front())
		var follow_raw: Array = _step_all_systems({"inject_event": current_event}, 0.0, current_event)
		var follow_filtered: Array = _apply_frame_policy(follow_raw)
		for fe_raw: Variant in follow_filtered:
			var feid: String = str(fe_raw)
			if feid != "":
				_record_emitted_event(feid, {})
				all_recorded.append(feid)
				queue.append(feid)
		passes += 1
	return all_recorded


func _record_emitted_event(event_id: String, payload: Dictionary) -> void:
	emitted_events.append({
		"id": event_id,
		"payload": payload.duplicate(true),
		"frame": frame_index,
		"time": elapsed_seconds
	})
	if not emitted_event_ids.has(event_id):
		emitted_event_ids.append(event_id)


func _apply_frame_policy(events: Array) -> Array:
	if events.is_empty():
		return []
	var suppressed: Dictionary = {}
	for entry_raw: Variant in systems:
		if not (entry_raw is Dictionary):
			continue
		var spec: Dictionary = (entry_raw as Dictionary)["spec"]
		var fp_raw: Variant = spec.get("frame_policy", null)
		if not (fp_raw is Dictionary):
			continue
		var fp: Dictionary = fp_raw as Dictionary
		var priority_event: String = str(fp.get("break_priority_event", ""))
		if priority_event != "" and events.has(priority_event):
			var sup_raw: Variant = fp.get("suppressed_on_break", [])
			if sup_raw is Array:
				for sup_evt: Variant in (sup_raw as Array):
					suppressed[str(sup_evt)] = true
	var out: Array = []
	for evt_raw: Variant in events:
		var eid: String = str(evt_raw)
		if eid != "" and not suppressed.has(eid):
			out.append(eid)
	return out


func _extract_step_state(step_res: Variant, fallback_state: Dictionary) -> Dictionary:
	if step_res is Dictionary:
		var d: Dictionary = step_res as Dictionary
		if d.has("state") and d["state"] is Dictionary:
			return (d["state"] as Dictionary).duplicate(true)
		if d.has("next_state") and d["next_state"] is Dictionary:
			return (d["next_state"] as Dictionary).duplicate(true)
		if d.has("final_state") and d["final_state"] is Dictionary:
			return (d["final_state"] as Dictionary).duplicate(true)
	return fallback_state.duplicate(true)


func _extract_step_events(step_res: Variant) -> Array:
	var out: Array = []
	if not (step_res is Dictionary):
		return out
	var d: Dictionary = step_res as Dictionary
	var raw_events: Variant = null
	if d.has("events"):
		raw_events = d["events"]
	elif d.has("emitted_events"):
		raw_events = d["emitted_events"]
	elif d.has("emitted"):
		raw_events = d["emitted"]
	elif d.has("emit_events"):
		raw_events = d["emit_events"]
	if raw_events is Array:
		var arr: Array = raw_events as Array
		for item: Variant in arr:
			if item is String:
				var eid: String = str(item)
				if eid != "":
					out.append(eid)
			elif item is Dictionary:
				var ed: Dictionary = item as Dictionary
				var eid2: String = str(ed.get("id", ed.get("event_id", ed.get("event", "")))) 
				if eid2 != "":
					out.append(eid2)
	return out


func _merge_state_delta(target: Dictionary, before: Dictionary, after: Dictionary) -> void:
	for key: Variant in after.keys():
		var k: String = str(key)
		var new_val: Variant = after[key]
		if not before.has(key):
			target[k] = _clone_value(new_val)
		elif not _deep_equal(before[key], new_val):
			target[k] = _clone_value(new_val)


func _diff_keys(before: Dictionary, after: Dictionary) -> Array:
	var changed: Array = []
	for key: Variant in after.keys():
		var k: String = str(key)
		if not before.has(k) or not _deep_equal(before[k], after[k]):
			changed.append(k)
	changed.sort()
	return changed


func _deep_equal(a: Variant, b: Variant) -> bool:
	var ta: int = typeof(a)
	var tb: int = typeof(b)
	if (ta == TYPE_INT or ta == TYPE_FLOAT) and (tb == TYPE_INT or tb == TYPE_FLOAT):
		return is_equal_approx(float(a), float(b))
	if ta != tb:
		return false
	if ta == TYPE_DICTIONARY:
		var da: Dictionary = a as Dictionary
		var db: Dictionary = b as Dictionary
		if da.size() != db.size():
			return false
		for key: Variant in da.keys():
			if not db.has(key):
				return false
			if not _deep_equal(da[key], db[key]):
				return false
		return true
	if ta == TYPE_ARRAY:
		var aa: Array = a as Array
		var ab: Array = b as Array
		if aa.size() != ab.size():
			return false
		for i: int in range(aa.size()):
			if not _deep_equal(aa[i], ab[i]):
				return false
		return true
	return a == b


func _clone_value(val: Variant) -> Variant:
	if val is Dictionary:
		return (val as Dictionary).duplicate(true)
	if val is Array:
		return (val as Array).duplicate(true)
	return val


func _load_json_dict(res_path: String) -> Variant:
	if not FileAccess.file_exists(res_path):
		load_errors.append("missing_system:" + res_path)
		return null
	var file: FileAccess = FileAccess.open(res_path, FileAccess.READ)
	if file == null:
		load_errors.append("open_system_failed:" + res_path)
		return null
	var text: String = file.get_as_text()
	file.close()
	var json: JSON = JSON.new()
	var err: int = json.parse(text)
	if err != OK:
		load_errors.append("parse_system_failed:" + res_path + ":" + json.get_error_message())
		return null
	return json.data
