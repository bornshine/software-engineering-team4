extends SceneTree

# Loads real declarations from:
# - game/src/systems/sys-001/sys-001_system.json
# - game/src/systems/sys-002/sys-002_system.json
# - game/src/systems/sys-003/sys-003_system.json

const RuleRuntime = preload("res://tools/rule_runtime.gd")
const RuntimeCoreScript = preload("res://scripts/runtime_core.gd")
const FeedbackResolverScript = preload("res://scripts/feedback_resolver.gd")

const SYS_001_PATH: String = "res://src/systems/sys-001/sys-001_system.json"
const SYS_002_PATH: String = "res://src/systems/sys-002/sys-002_system.json"
const SYS_003_PATH: String = "res://src/systems/sys-003/sys-003_system.json"
const MAIN_SCENE_PATH: String = "res://scenes/main.tscn"
const PROJECT_GODOT_PATH: String = "res://project.godot"

var _failures: Array = []


func _initialize() -> void:
	_run_all()
	if _failures.is_empty():
		print("PASS: runtime_integration completed with 0 failures")
		quit(0)
	else:
		for msg_raw: Variant in _failures:
			printerr("FAIL: " + str(msg_raw))
		quit(1)


func _check(cond: bool, message: String) -> void:
	if not cond:
		_failures.append(message)


func _load_json(res_path: String) -> Variant:
	if not FileAccess.file_exists(res_path):
		_failures.append("missing json file: " + res_path)
		return null
	var file: FileAccess = FileAccess.open(res_path, FileAccess.READ)
	if file == null:
		_failures.append("unable to open json file: " + res_path)
		return null
	var text: String = file.get_as_text()
	file.close()
	var json: JSON = JSON.new()
	var err: int = json.parse(text)
	if err != OK:
		_failures.append("invalid json in " + res_path + ": " + json.get_error_message())
		return null
	return json.data


func _extract_state(step_res: Variant, fallback: Dictionary) -> Dictionary:
	if step_res is Dictionary:
		var d: Dictionary = step_res as Dictionary
		if d.has("state") and d["state"] is Dictionary:
			return (d["state"] as Dictionary).duplicate(true)
		if d.has("next_state") and d["next_state"] is Dictionary:
			return (d["next_state"] as Dictionary).duplicate(true)
		if d.has("final_state") and d["final_state"] is Dictionary:
			return (d["final_state"] as Dictionary).duplicate(true)
	return fallback.duplicate(true)


func _extract_events(step_res: Variant) -> Array:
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
		for item: Variant in (raw_events as Array):
			if item is String:
				out.append(str(item))
			elif item is Dictionary:
				var ed: Dictionary = item as Dictionary
				var eid: String = str(ed.get("id", ed.get("event_id", ed.get("event", "")))) 
				if eid != "":
					out.append(eid)
	return out


func _run_all() -> void:
	_test_project_config()
	var spec_001: Variant = _load_json(SYS_001_PATH)
	var spec_002: Variant = _load_json(SYS_002_PATH)
	var spec_003: Variant = _load_json(SYS_003_PATH)
	_check(spec_001 is Dictionary, "sys-001 declaration must be a JSON object")
	_check(spec_002 is Dictionary, "sys-002 declaration must be a JSON object")
	_check(spec_003 is Dictionary, "sys-003 declaration must be a JSON object")
	if not (spec_001 is Dictionary) or not (spec_002 is Dictionary) or not (spec_003 is Dictionary):
		return

	var s1: Dictionary = spec_001 as Dictionary
	var s2: Dictionary = spec_002 as Dictionary
	var s3: Dictionary = spec_003 as Dictionary

	_test_sys_001_rules(s1)
	_test_sys_002_rules(s2)
	_test_sys_003_rules(s3)
	_test_runtime_core_registration()
	_test_main_scene_finish_and_feedback()
	_test_main_scene_push_door()


func _test_project_config() -> void:
	_check(FileAccess.file_exists(PROJECT_GODOT_PATH), "project.godot must exist")
	var file: FileAccess = FileAccess.open(PROJECT_GODOT_PATH, FileAccess.READ)
	if file != null:
		var text: String = file.get_as_text()
		file.close()
		_check(text.contains("config_version=5"), "project.godot must declare config_version=5")
		_check(text.contains("run/main_scene=\"res://scenes/main.tscn\""), "project.godot must point to res://scenes/main.tscn")


func _test_sys_001_rules(spec: Dictionary) -> void:
	var factory: Variant = RuleRuntime.new()
	var rt: Variant = factory.create_runtime(spec)
	var state: Dictionary = rt.init()
	_check(str(state.get("ST_GAME_STATE", "")) == "playing", "SYS-001 initial ST_GAME_STATE must be playing")
	_check(is_equal_approx(float(state.get("ST_DOOR_PROGRESS", -1.0)), 0.0), "SYS-001 initial ST_DOOR_PROGRESS must be 0.0")
	_check(bool(state.get("ST_INPUT_CONSUMED", true)) == false, "SYS-001 initial ST_INPUT_CONSUMED must be false")

	var res_push: Variant = rt.step(state.duplicate(true), {"input": "IN_IN_PUSH_DOOR", "seq": 1}, 0.0)
	var state_after_push: Dictionary = _extract_state(res_push, state)
	var events_push: Array = _extract_events(res_push)
	_check(str(state_after_push.get("ST_GAME_STATE", "")) == "won", "SYS-001 IN_IN_PUSH_DOOR must move ST_GAME_STATE to won")
	_check(bool(state_after_push.get("ST_INPUT_CONSUMED", false)) == true, "SYS-001 IN_IN_PUSH_DOOR must set ST_INPUT_CONSUMED to true")
	_check(events_push.has("EVT_DOOR_OPEN_REQUESTED"), "SYS-001 IN_IN_PUSH_DOOR must emit EVT_DOOR_OPEN_REQUESTED")
	_check(events_push.has("EVT_GAME_WON"), "SYS-001 IN_IN_PUSH_DOOR must emit EVT_GAME_WON")

	var prev_prog: float = float(state_after_push.get("ST_DOOR_PROGRESS", 0.0))
	var cur_state: Dictionary = state_after_push.duplicate(true)
	var all_events: Array = []
	for step_idx: int in range(6):
		var step_res: Variant = rt.step(cur_state.duplicate(true), {"input": "IN_IN_PUSH_DOOR", "seq": step_idx + 2}, 0.0)
		cur_state = _extract_state(step_res, cur_state)
		var next_prog: float = float(cur_state.get("ST_DOOR_PROGRESS", 0.0))
		_check(next_prog >= prev_prog, "SYS-001 ST_DOOR_PROGRESS must not regress")
		_check(next_prog <= 1.0 + 0.0001, "SYS-001 ST_DOOR_PROGRESS must clamp at 1.0")
		prev_prog = next_prog
		for eid: Variant in _extract_events(step_res):
			all_events.append(str(eid))
	_check(is_equal_approx(float(cur_state.get("ST_DOOR_PROGRESS", 0.0)), 1.0), "SYS-001 ST_DOOR_PROGRESS must reach 1.0")
	var tick_res: Variant = rt.step(cur_state.duplicate(true), {}, 16.6667)
	for eid: Variant in _extract_events(tick_res):
		all_events.append(str(eid))
	_check(all_events.has("EVT_DOOR_OPEN_COMPLETED"), "SYS-001 must emit EVT_DOOR_OPEN_COMPLETED when progress reaches 1.0")

	var rt_fin: Variant = factory.create_runtime(spec)
	var s_fin: Dictionary = rt_fin.init()
	var res_fin: Variant = rt_fin.step(s_fin.duplicate(true), {"input": "IN_SE_DRIVE_ACTION", "mode": "finish", "seq": 1}, 0.0)
	var s_fin_after: Dictionary = _extract_state(res_fin, s_fin)
	_check(str(s_fin_after.get("ST_GAME_STATE", "")) == "won", "SYS-001 finish mode must reach won")
	_check(bool(s_fin_after.get("ST_INPUT_CONSUMED", false)) == true, "SYS-001 finish mode must consume input")


func _test_sys_002_rules(spec: Dictionary) -> void:
	var factory: Variant = RuleRuntime.new()
	var rt: Variant = factory.create_runtime(spec)
	var state: Dictionary = rt.init()
	_check(str(state.get("ST_CLICK_FEEL_TIER", "")) == "none", "SYS-002 initial ST_CLICK_FEEL_TIER must be none")
	var init_phase: float = float(state.get("ST_BEAT_PHASE", -1.0))
	_check(init_phase >= 0.0 and init_phase <= 1.0, "SYS-002 initial ST_BEAT_PHASE must be in [0,1]")

	var res_on: Variant = rt.step(state.duplicate(true), {"input": "IN_IN_PUSH_DOOR_2", "mode": "push", "seq": 1}, 0.0)
	var s_on: Dictionary = _extract_state(res_on, state)
	var e_on: Array = _extract_events(res_on)
	_check(str(s_on.get("ST_CLICK_FEEL_TIER", "")) == "on_beat", "SYS-002 push at initial on-beat phase must set on_beat tier")
	_check(e_on.has("EVT_PUSH_FEEDBACK_TRIGGERED"), "SYS-002 push must emit EVT_PUSH_FEEDBACK_TRIGGERED")

	var rt_off: Variant = factory.create_runtime(spec)
	var s_off: Dictionary = rt_off.init()
	var moved_phase: bool = false
	for tick_i: int in range(25):
		var tr_res: Variant = rt_off.step(s_off.duplicate(true), {}, 20.0)
		s_off = _extract_state(tr_res, s_off)
		var p: float = float(s_off.get("ST_BEAT_PHASE", 0.0))
		_check(p >= 0.0 and p <= 1.0, "SYS-002 ST_BEAT_PHASE must stay within [0,1]")
		if p > 0.08 and p < 0.92:
			moved_phase = true
			break
	_check(moved_phase, "SYS-002 phase ticks must advance ST_BEAT_PHASE out of on-beat window")
	if moved_phase:
		var res_off: Variant = rt_off.step(s_off.duplicate(true), {"input": "IN_IN_PUSH_DOOR_2", "mode": "push", "seq": 1}, 0.0)
		var s_off_after: Dictionary = _extract_state(res_off, s_off)
		var e_off: Array = _extract_events(res_off)
		_check(str(s_off_after.get("ST_CLICK_FEEL_TIER", "none")) != "none", "SYS-002 off-beat push must update ST_CLICK_FEEL_TIER")
		_check(e_off.has("EVT_PUSH_FEEDBACK_TRIGGERED"), "SYS-002 off-beat push must emit EVT_PUSH_FEEDBACK_TRIGGERED")


func _test_sys_003_rules(spec: Dictionary) -> void:
	var factory: Variant = RuleRuntime.new()
	var rt: Variant = factory.create_runtime(spec)
	var state: Dictionary = rt.init()
	_check(bool(state.get("ST_BUTTON_VISIBLE", false)) == true, "SYS-003 initial ST_BUTTON_VISIBLE must be true")
	_check(str(state.get("ST_NARRATIVE_STATE", "")) == "closed_prompt", "SYS-003 initial ST_NARRATIVE_STATE must be closed_prompt")

	var modes_seen: Array = []
	var rules_raw: Variant = spec.get("transitions", [])
	if rules_raw is Array:
		for r_raw: Variant in (rules_raw as Array):
			if r_raw is Dictionary:
				var r: Dictionary = r_raw as Dictionary
				var m: String = str(r.get("mode", ""))
				if m != "" and not modes_seen.has(m):
					modes_seen.append(m)

	var cur: Dictionary = state.duplicate(true)
	var got_events: Array = []
	for m_raw: Variant in modes_seen:
		var mode_name: String = str(m_raw)
		var res: Variant = rt.step(cur.duplicate(true), {"input": "IN_IN_PUSH_DOOR_3", "mode": mode_name, "seq": 1}, 0.0)
		cur = _extract_state(res, cur)
		for eid: Variant in _extract_events(res):
			got_events.append(str(eid))
	if bool(cur.get("ST_BUTTON_VISIBLE", true)) == true:
		var res_ev: Variant = rt.step(cur.duplicate(true), {"inject_event": "EVT_DOOR_OPEN_REQUESTED"}, 0.0)
		cur = _extract_state(res_ev, cur)
		for eid: Variant in _extract_events(res_ev):
			got_events.append(str(eid))
	_check(bool(cur.get("ST_BUTTON_VISIBLE", true)) == false, "SYS-003 must hide button after door open trigger")

	var res_done: Variant = rt.step(cur.duplicate(true), {"inject_event": "EVT_DOOR_OPEN_COMPLETED"}, 0.0)
	var cur_done: Dictionary = _extract_state(res_done, cur)
	var done_events: Array = _extract_events(res_done)
	_check(str(cur_done.get("ST_NARRATIVE_STATE", "")) == "faded_out", "SYS-003 EVT_DOOR_OPEN_COMPLETED must fade out narrative")
	_check(done_events.has("EVT_VIEW_WON_SETTLED") or bool(cur_done.get("viewWonSettled", false)), "SYS-003 completion must settle won view")


func _test_runtime_core_registration() -> void:
	var core: RefCounted = RuntimeCoreScript.new()
	var ok: bool = core.initialize({
		"ST_GAME_STATE": "playing",
		"ST_DOOR_PROGRESS": 0.0,
		"ST_INPUT_CONSUMED": false,
		"ST_BEAT_PHASE": 0.0,
		"ST_CLICK_FEEL_TIER": "none",
		"ST_NARRATIVE_STATE": "closed_prompt",
		"ST_BUTTON_VISIBLE": true
	})
	_check(ok, "RuntimeCore initialize must succeed without errors: " + str(core.load_errors))
	_check(core.systems.size() == 3, "RuntimeCore must register all 3 SYS declarations")
	var ids: Array = []
	for entry_raw: Variant in core.systems:
		if entry_raw is Dictionary:
			ids.append(str((entry_raw as Dictionary).get("id", "")))
	_check(ids.has("SYS-001") and ids.has("SYS-002") and ids.has("SYS-003"), "RuntimeCore must include SYS-001, SYS-002, SYS-003")

	var fb_resolver: RefCounted = FeedbackResolverScript.new()
	var fb_ok: bool = fb_resolver.load_all()
	_check(fb_ok, "FeedbackResolver must load all generated indexes without errors")
	var counts: Dictionary = fb_resolver.get_index_counts()
	_check(int(counts.get("narrative", 0)) > 0, "narrative_index must be non-empty")
	_check(int(counts.get("art", 0)) > 0, "art_index must be non-empty")
	_check(int(counts.get("audio", 0)) > 0, "audio_index must be non-empty")
	_check(int(counts.get("modules", 0)) > 0, "modules_registry must be non-empty")


func _instantiate_main() -> Node:
	var packed: Variant = load(MAIN_SCENE_PATH)
	_check(packed is PackedScene, "main.tscn must load as PackedScene")
	if not (packed is PackedScene):
		return null
	var inst: Node = (packed as PackedScene).instantiate()
	root.add_child(inst)
	inst.ensure_initialized()
	return inst


func _assert_bound_feedback_from_index(fb: Dictionary, category: String, id_field: String) -> int:
	var matched_bound_raw: Variant = fb.get("matched_bound", {})
	var index_ids_raw: Variant = fb.get("index_ids", {})
	if not (matched_bound_raw is Dictionary) or not (index_ids_raw is Dictionary):
		_check(false, "feedback missing matched_bound or index_ids for " + category)
		return 0
	var matched_list_raw: Variant = (matched_bound_raw as Dictionary).get(category, [])
	var allowed_list_raw: Variant = (index_ids_raw as Dictionary).get(category, [])
	if not (matched_list_raw is Array) or not (allowed_list_raw is Array):
		return 0
	var allowed_lookup: Dictionary = {}
	for aid_raw: Variant in (allowed_list_raw as Array):
		allowed_lookup[str(aid_raw)] = true
	var count: int = 0
	for item_raw: Variant in (matched_list_raw as Array):
		if item_raw is Dictionary:
			var item: Dictionary = item_raw as Dictionary
			var item_id: String = str(item.get(id_field, ""))
			_check(item_id != "" and allowed_lookup.has(item_id), category + " matched item must exist in index: " + item_id)
			var res_path: String = str(item.get("res_path", ""))
			if res_path != "":
				_check(res_path.begins_with("res://") and not res_path.contains(".."), category + " res_path must stay inside res://: " + res_path)
			count += 1
	return count


func _test_main_scene_finish_and_feedback() -> void:
	var main_node: Node = _instantiate_main()
	if main_node == null:
		return

	_check(main_node.se_state == "playing", "initial se_state must be playing")
	_check(str(main_node.get_contract_state("ST_GAME_STATE")) == "playing", "initial ST_GAME_STATE must be playing")
	_check(bool(main_node.get_contract_state("ST_BUTTON_VISIBLE")) == true, "initial ST_BUTTON_VISIBLE must be true")
	_check(bool(main_node.get_contract_state("ST_INPUT_CONSUMED")) == false, "initial ST_INPUT_CONSUMED must be false")

	var fb_initial: Dictionary = main_node.get_resolved_feedback()
	var init_nar_cnt: int = _assert_bound_feedback_from_index(fb_initial, "narrative", "line_id")
	var init_art_cnt: int = _assert_bound_feedback_from_index(fb_initial, "art", "asset_id")
	var init_aud_cnt: int = _assert_bound_feedback_from_index(fb_initial, "audio", "asset_id")

	var before_emitted_count: int = main_node.emitted_events.size()
	var injected_ok: bool = main_node.inject_event("EVT_BEAT_PULSE", {})
	_check(injected_ok, "inject_event must accept contract event EVT_BEAT_PULSE")
	var after_inject_ids: Array = []
	for idx: int in range(before_emitted_count, main_node.emitted_events.size()):
		var entry: Dictionary = main_node.emitted_events[idx]
		after_inject_ids.append(str(entry.get("id", "")))
	_check(not after_inject_ids.has("EVT_BEAT_PULSE"), "injected event must not be recorded as emitted output")

	var before_seq: int = main_node.get_last_seq()
	main_node.se_drive("finish")

	_check(main_node.se_state == "won", "se_drive(finish) must transition se_state to won")
	_check(str(main_node.get_contract_state("ST_GAME_STATE")) == "won", "se_drive(finish) must transition ST_GAME_STATE to won")
	_check(bool(main_node.get_contract_state("ST_INPUT_CONSUMED")) == true, "se_drive(finish) must consume input")
	_check(bool(main_node.get_contract_state("ST_BUTTON_VISIBLE")) == false, "se_drive(finish) must hide button")
	_check(float(main_node.get_contract_state("ST_DOOR_PROGRESS")) > 0.0, "se_drive(finish) must advance ST_DOOR_PROGRESS")
	_check(is_equal_approx(float(main_node.get_contract_state("ST_DOOR_PROGRESS")), 1.0), "se_drive(finish) must complete ST_DOOR_PROGRESS to 1.0")
	_check(main_node.get_last_seq() > before_seq, "input seq must strictly increase after se_drive(finish)")
	_check(main_node.emitted_events.size() > before_emitted_count, "se_drive(finish) must emit real events")

	var emitted_id_set: Dictionary = {}
	for entry_raw: Variant in main_node.emitted_events:
		if entry_raw is Dictionary:
			emitted_id_set[str((entry_raw as Dictionary).get("id", ""))] = true
	_check(emitted_id_set.has("EVT_DOOR_OPEN_REQUESTED"), "emitted events must include EVT_DOOR_OPEN_REQUESTED")
	_check(emitted_id_set.has("EVT_GAME_WON"), "emitted events must include EVT_GAME_WON")

	var fb_after: Dictionary = main_node.get_resolved_feedback()
	var end_nar_cnt: int = _assert_bound_feedback_from_index(fb_after, "narrative", "line_id")
	var end_art_cnt: int = _assert_bound_feedback_from_index(fb_after, "art", "asset_id")
	var end_aud_cnt: int = _assert_bound_feedback_from_index(fb_after, "audio", "asset_id")
	_check(init_nar_cnt + end_nar_cnt > 0, "narrative index must yield at least one bound matched item")
	_check(init_art_cnt + end_art_cnt > 0, "art index must yield at least one bound matched item")
	_check(init_aud_cnt + end_aud_cnt > 0, "audio index must yield at least one bound matched item")
	_check(end_nar_cnt + end_art_cnt + end_aud_cnt > 0, "post-finish state must yield bound generated feedback")

	main_node.queue_free()


func _test_main_scene_push_door() -> void:
	var main_node: Node = _instantiate_main()
	if main_node == null:
		return

	var seq0: int = main_node.get_last_seq()
	main_node.se_drive("push_door")
	_check(main_node.se_state == "won", "se_drive(push_door) must transition se_state to won")
	_check(bool(main_node.get_contract_state("ST_INPUT_CONSUMED")) == true, "push_door must set ST_INPUT_CONSUMED to true")
	_check(bool(main_node.get_contract_state("ST_BUTTON_VISIBLE")) == false, "push_door must hide push button")
	var seq1: int = main_node.get_last_seq()
	_check(seq1 > seq0, "seq must monotonically increase on push_door")

	var prev_prog: float = float(main_node.get_contract_state("ST_DOOR_PROGRESS"))
	for i: int in range(5):
		main_node.se_drive("push_door")
		var next_prog: float = float(main_node.get_contract_state("ST_DOOR_PROGRESS"))
		_check(next_prog >= prev_prog, "ST_DOOR_PROGRESS must never regress during repeated push_door")
		prev_prog = next_prog
	_check(is_equal_approx(float(main_node.get_contract_state("ST_DOOR_PROGRESS")), 1.0), "repeated push_door must reach ST_DOOR_PROGRESS 1.0")
	_check(main_node.get_last_seq() > seq1, "seq must keep increasing monotonically")

	main_node.queue_free()
