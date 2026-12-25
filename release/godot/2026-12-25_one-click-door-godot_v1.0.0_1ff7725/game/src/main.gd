extends Node2D

const RuntimeCoreScript = preload("res://scripts/runtime_core.gd")

const SCHEMA_VERSION: String = "runtime-integration/v1"
const VALID_SE_STATES: Array = ["ready", "playing", "paused", "won", "lost"]

const CONTRACT_STATES: Dictionary = {
	"ST_GAME_STATE": {
		"id": "ST_GAME_STATE",
		"value_type": "enum(playing|won)",
		"owner_req": "SYS-001",
		"default": "playing",
		"allowed_values": ["playing", "won"]
	},
	"ST_DOOR_PROGRESS": {
		"id": "ST_DOOR_PROGRESS",
		"value_type": "float(0..1)",
		"owner_req": "SYS-001",
		"default": 0.0,
		"min": 0.0,
		"max": 1.0
	},
	"ST_INPUT_CONSUMED": {
		"id": "ST_INPUT_CONSUMED",
		"value_type": "bool",
		"owner_req": "SYS-001",
		"default": false
	},
	"ST_BEAT_PHASE": {
		"id": "ST_BEAT_PHASE",
		"value_type": "float(0..1)",
		"owner_req": "SYS-002",
		"default": 0.0,
		"min": 0.0,
		"max": 1.0
	},
	"ST_CLICK_FEEL_TIER": {
		"id": "ST_CLICK_FEEL_TIER",
		"value_type": "enum(none|standard|on_beat)",
		"owner_req": "SYS-002",
		"default": "none",
		"allowed_values": ["none", "standard", "on_beat"]
	},
	"ST_NARRATIVE_STATE": {
		"id": "ST_NARRATIVE_STATE",
		"value_type": "enum(closed_prompt|faded_out)",
		"owner_req": "SYS-003",
		"default": "closed_prompt",
		"allowed_values": ["closed_prompt", "faded_out"]
	},
	"ST_BUTTON_VISIBLE": {
		"id": "ST_BUTTON_VISIBLE",
		"value_type": "bool",
		"owner_req": "SYS-003",
		"default": true
	}
}

const CONTRACT_EVENTS: Dictionary = {
	"EVT_DOOR_OPEN_REQUESTED": {
		"id": "EVT_DOOR_OPEN_REQUESTED",
		"owner_req": "SYS-001"
	},
	"EVT_GAME_WON": {
		"id": "EVT_GAME_WON",
		"owner_req": "SYS-001"
	},
	"EVT_DOOR_OPEN_COMPLETED": {
		"id": "EVT_DOOR_OPEN_COMPLETED",
		"owner_req": "SYS-001"
	},
	"EVT_BEAT_PULSE": {
		"id": "EVT_BEAT_PULSE",
		"owner_req": "SYS-002"
	},
	"EVT_PUSH_FEEDBACK_TRIGGERED": {
		"id": "EVT_PUSH_FEEDBACK_TRIGGERED",
		"owner_req": "SYS-002"
	},
	"EVT_VIEW_WON_SETTLED": {
		"id": "EVT_VIEW_WON_SETTLED",
		"owner_req": "SYS-003"
	}
}

const CONTRACT_INPUTS: Dictionary = {
	"IN_IN_PUSH_DOOR": {
		"id": "IN_IN_PUSH_DOOR",
		"req_id": "SYS-001"
	},
	"IN_SE_DRIVE_ACTION": {
		"id": "IN_SE_DRIVE_ACTION",
		"req_id": "SYS-001"
	},
	"IN_IN_PUSH_DOOR_2": {
		"id": "IN_IN_PUSH_DOOR_2",
		"req_id": "SYS-002"
	},
	"IN_IN_PUSH_DOOR_3": {
		"id": "IN_IN_PUSH_DOOR_3",
		"req_id": "SYS-003"
	}
}

const ACTION_TO_INPUT: Dictionary = {
	"push_door": "IN_IN_PUSH_DOOR",
	"confirm": "IN_IN_PUSH_DOOR",
	"finish": "IN_SE_DRIVE_ACTION",
	"IN_IN_PUSH_DOOR": "IN_IN_PUSH_DOOR",
	"IN_SE_DRIVE_ACTION": "IN_SE_DRIVE_ACTION",
	"IN_IN_PUSH_DOOR_2": "IN_IN_PUSH_DOOR_2",
	"IN_IN_PUSH_DOOR_3": "IN_IN_PUSH_DOOR_3"
}

const DOOR_OPEN_TICK_INTERVAL_SEC: float = 0.45
const VIEWPORT_WIDTH: float = 1280.0
const VIEWPORT_HEIGHT: float = 720.0

signal contract_state_changed(state_id: String, value: Variant)
signal contract_event_emitted(event_id: String, payload: Dictionary)
signal input_dispatched(input_id: String, action: String, next_state: String)

var se_state: String = "playing"
var se_phase: String = "playing"
var contract_state: Dictionary = {}
var emitted_events: Array = []
var pending_events: Array = []
var recorded_inputs: Array = []
var last_input_id: String = ""
var last_action: String = ""
var dispatch_count: int = 0
var frame_index: int = 0
var elapsed_seconds: float = 0.0
var resolved_feedback: Dictionary = {}

var _initialized: bool = false
var _runtime_core: RefCounted = null
var _input_handlers: Dictionary = {}
var _event_listeners: Dictionary = {}
var _tick_handlers: Array = []
var _door_tick_accum: float = 0.0
var _status_text: String = ""
var _last_emitted_cursor: int = 0

var _mount_root: Node2D = null
var _sys_mount: Node = null
var _input_mount: Node2D = null
var _stage_layer: CanvasLayer = null
var _dawn_bg: ColorRect = null
var _door_left: ColorRect = null
var _door_right: ColorRect = null
var _seam_light: ColorRect = null
var _phrase_label: Label = null
var _glow_ring: ColorRect = null
var _push_button: Button = null
var _audio_player: AudioStreamPlayer = null


func _ready() -> void:
	bootstrap()


func _process(delta: float) -> void:
	if _initialized:
		step_frame(delta)


func ensure_initialized() -> void:
	if not _initialized:
		bootstrap()


func bootstrap() -> void:
	_runtime_core = RuntimeCoreScript.new()
	var defaults: Dictionary = _build_contract_defaults()
	_runtime_core.initialize(defaults)
	_door_tick_accum = 0.0
	_last_emitted_cursor = 0
	pending_events = []
	_register_default_handlers()
	_assemble_scene()
	_initialized = true
	_sync_from_core(false)
	_refresh_feedback_and_view()


func _build_contract_defaults() -> Dictionary:
	var defaults: Dictionary = {}
	for state_id_raw: Variant in CONTRACT_STATES.keys():
		var state_id: String = str(state_id_raw)
		var meta: Dictionary = CONTRACT_STATES[state_id]
		defaults[state_id] = meta["default"]
	return defaults


func reset_contract_state() -> void:
	if _runtime_core == null:
		_runtime_core = RuntimeCoreScript.new()
		_runtime_core.initialize(_build_contract_defaults())
	else:
		_runtime_core.reset(_build_contract_defaults())
	_door_tick_accum = 0.0
	_last_emitted_cursor = 0
	pending_events = []
	_sync_from_core(false)
	_refresh_feedback_and_view()


func reset_handlers_to_default() -> void:
	_event_listeners = {}
	_tick_handlers = []
	_register_default_handlers()


func _register_default_handlers() -> void:
	_input_handlers = {}
	for input_id_raw: Variant in CONTRACT_INPUTS.keys():
		var input_id: String = str(input_id_raw)
		_input_handlers[input_id] = [Callable(self, "_runtime_input_handler")]


func _runtime_input_handler(context: Dictionary) -> Dictionary:
	var input_id: String = str(context.get("input_id", ""))
	var action: String = str(context.get("action", ""))
	var payload_raw: Variant = context.get("payload", {})
	var mode: String = ""
	if payload_raw is Dictionary:
		mode = str((payload_raw as Dictionary).get("mode", ""))
	var res: Dictionary = _runtime_core.step_adapted_input(input_id, action, mode, 0.0)
	return {
		"handled": bool(res.get("handled", true)),
		"input_id": input_id,
		"action": action,
		"state_updates": {},
		"next_state": str(_runtime_core.shared_state.get("ST_GAME_STATE", se_state)),
		"events": res.get("events", []),
		"source": "rule_runtime"
	}


func _assemble_scene() -> void:
	if _mount_root == null:
		var existing_mount: Node = get_node_or_null("StageMount")
		if existing_mount is Node2D:
			_mount_root = existing_mount as Node2D
		else:
			_mount_root = Node2D.new()
			_mount_root.name = "StageMount"
			add_child(_mount_root)

	if _sys_mount == null:
		var existing_sys: Node = _mount_root.get_node_or_null("SystemsMount")
		if existing_sys != null:
			_sys_mount = existing_sys
		else:
			_sys_mount = Node.new()
			_sys_mount.name = "SystemsMount"
			_mount_root.add_child(_sys_mount)

	if _input_mount == null:
		var existing_input: Node = _mount_root.get_node_or_null("InputMount")
		if existing_input is Node2D:
			_input_mount = existing_input as Node2D
		else:
			_input_mount = Node2D.new()
			_input_mount.name = "InputMount"
			_mount_root.add_child(_input_mount)

	if _stage_layer == null:
		var existing_layer: Node = get_node_or_null("StageLayer")
		if existing_layer is CanvasLayer:
			_stage_layer = existing_layer as CanvasLayer
		else:
			_stage_layer = CanvasLayer.new()
			_stage_layer.name = "StageLayer"
			add_child(_stage_layer)

	if _dawn_bg == null:
		_dawn_bg = ColorRect.new()
		_dawn_bg.name = "DawnBackdrop"
		_dawn_bg.position = Vector2(0.0, 0.0)
		_dawn_bg.size = Vector2(VIEWPORT_WIDTH, VIEWPORT_HEIGHT)
		_dawn_bg.color = Color(0.14, 0.13, 0.15, 1.0)
		_stage_layer.add_child(_dawn_bg)

	if _seam_light == null:
		_seam_light = ColorRect.new()
		_seam_light.name = "DoorSeamLight"
		_seam_light.position = Vector2(VIEWPORT_WIDTH * 0.5 - 6.0, 80.0)
		_seam_light.size = Vector2(12.0, 560.0)
		_seam_light.color = Color(0.98, 0.88, 0.68, 0.25)
		_stage_layer.add_child(_seam_light)

	if _door_left == null:
		_door_left = ColorRect.new()
		_door_left.name = "StoneDoorLeft"
		_door_left.position = Vector2(360.0, 80.0)
		_door_left.size = Vector2(280.0, 560.0)
		_door_left.color = Color(0.24, 0.23, 0.22, 1.0)
		_stage_layer.add_child(_door_left)

	if _door_right == null:
		_door_right = ColorRect.new()
		_door_right.name = "StoneDoorRight"
		_door_right.position = Vector2(640.0, 80.0)
		_door_right.size = Vector2(280.0, 560.0)
		_door_right.color = Color(0.22, 0.21, 0.20, 1.0)
		_stage_layer.add_child(_door_right)

	if _phrase_label == null:
		_phrase_label = Label.new()
		_phrase_label.name = "NarrativePhrase"
		_phrase_label.position = Vector2(340.0, 220.0)
		_phrase_label.size = Vector2(600.0, 48.0)
		_phrase_label.horizontal_alignment = HORIZONTAL_ALIGNMENT_CENTER
		_phrase_label.vertical_alignment = VERTICAL_ALIGNMENT_CENTER
		_phrase_label.add_theme_color_override("font_color", Color(0.95, 0.91, 0.82, 1.0))
		_phrase_label.add_theme_font_size_override("font_size", 28)
		_stage_layer.add_child(_phrase_label)

	if _glow_ring == null:
		_glow_ring = ColorRect.new()
		_glow_ring.name = "BeatGlowRing"
		_glow_ring.position = Vector2(492.0, 492.0)
		_glow_ring.size = Vector2(296.0, 96.0)
		_glow_ring.color = Color(0.96, 0.84, 0.56, 0.25)
		_stage_layer.add_child(_glow_ring)

	if _push_button == null:
		_push_button = Button.new()
		_push_button.name = "PushButton"
		_push_button.position = Vector2(500.0, 500.0)
		_push_button.size = Vector2(280.0, 80.0)
		_push_button.pressed.connect(Callable(self, "_on_push_button_pressed"))
		_stage_layer.add_child(_push_button)

	if _audio_player == null:
		_audio_player = AudioStreamPlayer.new()
		_audio_player.name = "FeedbackAudioPlayer"
		add_child(_audio_player)


func _on_push_button_pressed() -> void:
	se_drive("push_door")


func _sync_from_core(emit_signals: bool = true) -> void:
	if _runtime_core == null:
		return
	var prev_state: Dictionary = contract_state.duplicate(true)
	var core_state: Dictionary = _runtime_core.shared_state
	contract_state = {}
	for state_id_raw: Variant in CONTRACT_STATES.keys():
		var state_id: String = str(state_id_raw)
		if core_state.has(state_id):
			contract_state[state_id] = core_state[state_id]
		else:
			contract_state[state_id] = CONTRACT_STATES[state_id]["default"]

	var derived_game_state: String = str(contract_state.get("ST_GAME_STATE", "playing"))
	if VALID_SE_STATES.has(derived_game_state):
		se_state = derived_game_state

	if se_state == "won":
		var prog: float = float(contract_state.get("ST_DOOR_PROGRESS", 0.0))
		if prog >= 1.0:
			se_phase = "settled"
		else:
			se_phase = "opening"
	else:
			se_phase = "playing"

	emitted_events = _runtime_core.emitted_events.duplicate(true)
	recorded_inputs = _runtime_core.recorded_inputs.duplicate(true)
	last_input_id = _runtime_core.last_input_id
	last_action = _runtime_core.last_action
	dispatch_count = recorded_inputs.size()
	frame_index = _runtime_core.frame_index
	elapsed_seconds = _runtime_core.elapsed_seconds
	resolved_feedback = _runtime_core.resolved_feedback.duplicate(true)

	if emit_signals:
		for state_id_raw: Variant in CONTRACT_STATES.keys():
			var state_id: String = str(state_id_raw)
			var old_val: Variant = prev_state.get(state_id, null)
			var new_val: Variant = contract_state.get(state_id, null)
			if old_val != new_val:
				contract_state_changed.emit(state_id, new_val)

		while _last_emitted_cursor < emitted_events.size():
			var evt_entry: Dictionary = emitted_events[_last_emitted_cursor]
			_last_emitted_cursor += 1
			var eid: String = str(evt_entry.get("id", ""))
			var epayload_raw: Variant = evt_entry.get("payload", {})
			var epayload: Dictionary = epayload_raw as Dictionary if epayload_raw is Dictionary else {}
			var listeners: Array = _event_listeners.get(eid, [])
			for listener_raw: Variant in listeners:
				if listener_raw is Callable:
					var listener: Callable = listener_raw as Callable
					if listener.is_valid():
						listener.call(eid, epayload)
			contract_event_emitted.emit(eid, epayload)


func _refresh_feedback_and_view() -> void:
	if _runtime_core != null:
		resolved_feedback = _runtime_core.refresh_feedback()
	_status_text = "state=%s | phase=%s | inputs=%d | events=%d | last=%s" % [
		se_state,
		se_phase,
		dispatch_count,
		emitted_events.size(),
		last_input_id if last_input_id != "" else "none"
	]

	var progress: float = clampf(float(contract_state.get("ST_DOOR_PROGRESS", 0.0)), 0.0, 1.0)
	var beat_phase: float = clampf(float(contract_state.get("ST_BEAT_PHASE", 0.0)), 0.0, 1.0)
	var feel_tier: String = str(contract_state.get("ST_CLICK_FEEL_TIER", "none"))
	var narrative_state: String = str(contract_state.get("ST_NARRATIVE_STATE", "closed_prompt"))
	var button_visible: bool = bool(contract_state.get("ST_BUTTON_VISIBLE", true))

	if _door_left != null and _door_right != null:
		var slide: float = progress * 240.0
		_door_left.position = Vector2(360.0 - slide, 80.0)
		_door_right.position = Vector2(640.0 + slide, 80.0)

	if _seam_light != null:
		var beam_boost: float = 1.45 if feel_tier == "on_beat" else 1.0
		var seam_w: float = (12.0 + progress * 480.0) * (1.1 if feel_tier == "on_beat" else 1.0)
		_seam_light.position = Vector2(VIEWPORT_WIDTH * 0.5 - seam_w * 0.5, 80.0)
		_seam_light.size = Vector2(seam_w, 560.0)
		_seam_light.color = Color(0.98, 0.89, 0.70, clampf((0.22 + progress * 0.78) * beam_boost, 0.0, 1.0))

	if _dawn_bg != null:
		_dawn_bg.color = Color(
			0.14 + progress * 0.36,
			0.13 + progress * 0.30,
			0.15 + progress * 0.22,
			1.0
		)

	var prompt_text: String = ""
	var button_text: String = ""
	var nar_list_raw: Variant = resolved_feedback.get("narrative", [])
	if nar_list_raw is Array:
		var nar_list: Array = nar_list_raw as Array
		for entry_raw: Variant in nar_list:
			if entry_raw is Dictionary:
				var entry: Dictionary = entry_raw as Dictionary
				var variant_name: String = str(entry.get("variant", ""))
				var item_text: String = str(entry.get("text", ""))
				if variant_name == "door_prompt" and prompt_text == "":
					prompt_text = item_text
				elif variant_name == "button_label" and button_text == "":
					button_text = item_text
		if prompt_text == "" and nar_list.size() > 0 and nar_list[0] is Dictionary:
			prompt_text = str((nar_list[0] as Dictionary).get("text", ""))

	if _phrase_label != null:
		_phrase_label.text = prompt_text
		_phrase_label.visible = (narrative_state != "faded_out" and prompt_text != "")

	if _push_button != null:
		_push_button.text = button_text
		_push_button.visible = button_visible

	if _glow_ring != null:
		var pulse_wave: float = 0.5 + 0.5 * cos(beat_phase * TAU)
		var on_window: bool = beat_phase <= 0.075 or beat_phase >= 0.925
		var alpha_base: float = 0.22 + 0.38 * pulse_wave
		if on_window:
			alpha_base += 0.20
		_glow_ring.visible = button_visible
		_glow_ring.color = Color(0.96, 0.84, 0.56, clampf(alpha_base, 0.0, 1.0))

	_try_play_feedback_audio()


func _try_play_feedback_audio() -> void:
	if _audio_player == null:
		return
	if DisplayServer.get_name() == "headless":
		return
	var audio_list_raw: Variant = resolved_feedback.get("audio", [])
	if not (audio_list_raw is Array):
		return
	var audio_list: Array = audio_list_raw as Array
	for entry_raw: Variant in audio_list:
		if entry_raw is Dictionary:
			var entry: Dictionary = entry_raw as Dictionary
			var res_path: String = str(entry.get("res_path", ""))
			if res_path != "" and ResourceLoader.exists(res_path):
				if not _audio_player.playing:
					var stream: Variant = load(res_path)
					if stream is AudioStream:
						_audio_player.stream = stream as AudioStream
						_audio_player.volume_db = float(entry.get("gain_db", -14.0))
						_audio_player.play()
						break


func se_get_state() -> String:
	return se_state


func se_drive(action: String) -> void:
	ensure_initialized()
	var clean_action: String = action.strip_edges()
	if clean_action == "":
		return
	if clean_action.to_lower() == "finish":
		_runtime_core.drive_finish()
	else:
		_runtime_core.drive_action(clean_action)
	_sync_from_core(true)
	_refresh_feedback_and_view()
	input_dispatched.emit(last_input_id, clean_action, se_state)


func dispatch_input(input_id: String, action: String, payload: Dictionary = {}) -> Dictionary:
	ensure_initialized()
	if not CONTRACT_INPUTS.has(input_id):
		return {"handled": false, "reason": "unknown_input"}
	var handlers: Array = _input_handlers.get(input_id, [])
	var handled: bool = false
	var context: Dictionary = {
		"input_id": input_id,
		"action": action,
		"state": contract_state.duplicate(true),
		"frame_index": frame_index,
		"elapsed_seconds": elapsed_seconds,
		"payload": payload.duplicate(true)
	}
	var last_result: Dictionary = {"handled": false, "input_id": input_id, "action": action}
	for entry: Variant in handlers:
		if not (entry is Callable):
			continue
		var handler: Callable = entry as Callable
		if not handler.is_valid():
			continue
		var raw_res: Variant = handler.call(context)
		if raw_res is Dictionary:
			var res: Dictionary = raw_res as Dictionary
			handled = handled or bool(res.get("handled", false))
			last_result = res
			var updates_raw: Variant = res.get("state_updates", {})
			if updates_raw is Dictionary:
				var updates: Dictionary = updates_raw as Dictionary
				for state_id: Variant in updates.keys():
					set_contract_state(str(state_id), updates[state_id])
			context["state"] = _runtime_core.shared_state.duplicate(true)
	if handled:
		_sync_from_core(true)
		_refresh_feedback_and_view()
		input_dispatched.emit(input_id, action, se_state)
	return last_result


func register_input_handler(input_id: String, handler: Callable, replace_existing: bool = true) -> bool:
	ensure_initialized()
	if not CONTRACT_INPUTS.has(input_id) or not handler.is_valid():
		return false
	if replace_existing:
		_input_handlers[input_id] = [handler]
	else:
		var list: Array = _input_handlers.get(input_id, [])
		list.append(handler)
		_input_handlers[input_id] = list
	return true


func register_event_listener(event_id: String, listener: Callable) -> bool:
	ensure_initialized()
	if not CONTRACT_EVENTS.has(event_id) or not listener.is_valid():
		return false
	var list: Array = _event_listeners.get(event_id, [])
	list.append(listener)
	_event_listeners[event_id] = list
	return true


func register_tick_handler(handler: Callable) -> bool:
	ensure_initialized()
	if not handler.is_valid():
		return false
	_tick_handlers.append(handler)
	return true


func inject_event(event_id: String, payload: Dictionary = {}) -> bool:
	ensure_initialized()
	if not CONTRACT_EVENTS.has(event_id):
		return false
	_runtime_core.inject_event(event_id, payload)
	_sync_from_core(true)
	_refresh_feedback_and_view()
	return true


func consume_event_queue() -> Array:
	var consumed: Array = []
	while pending_events.size() > 0:
		var entry: Dictionary = pending_events.pop_front()
		var eid: String = str(entry.get("id", ""))
		var epayload_raw: Variant = entry.get("payload", {})
		var epayload: Dictionary = epayload_raw as Dictionary if epayload_raw is Dictionary else {}
		consumed.append(entry)
		contract_event_emitted.emit(eid, epayload)
	return consumed


func step_frame(delta: float = 0.0166667) -> void:
	ensure_initialized()
	var safe_delta: float = delta if delta > 0.0 else 0.0
	_runtime_core.step_phase_tick(safe_delta * 1000.0)
	if se_state == "won" and float(_runtime_core.shared_state.get("ST_DOOR_PROGRESS", 0.0)) < 1.0:
		_door_tick_accum += safe_delta
		if _door_tick_accum >= DOOR_OPEN_TICK_INTERVAL_SEC:
			_door_tick_accum -= DOOR_OPEN_TICK_INTERVAL_SEC
			_runtime_core.drive_action("push_door")
	for entry: Variant in _tick_handlers:
		if entry is Callable:
			var handler: Callable = entry as Callable
			if handler.is_valid():
				handler.call(safe_delta, self)
	_sync_from_core(true)
	_refresh_feedback_and_view()


func is_valid_state_value(state_id: String, value: Variant) -> bool:
	if not CONTRACT_STATES.has(state_id):
		return false
	var meta: Dictionary = CONTRACT_STATES[state_id]
	var value_type: String = str(meta.get("value_type", ""))
	if value_type == "bool":
		return typeof(value) == TYPE_BOOL
	if value_type.begins_with("float"):
		var t: int = typeof(value)
		return t == TYPE_FLOAT or t == TYPE_INT
	if value_type.begins_with("enum("):
		if typeof(value) != TYPE_STRING:
			return false
		var allowed_raw: Variant = meta.get("allowed_values", [])
		if allowed_raw is Array:
			var allowed: Array = allowed_raw as Array
			return allowed.has(str(value))
		return false
	return false


func set_contract_state(state_id: String, value: Variant) -> bool:
	ensure_initialized()
	if not is_valid_state_value(state_id, value):
		return false
	var meta: Dictionary = CONTRACT_STATES[state_id]
	var value_type: String = str(meta.get("value_type", ""))
	var normalized: Variant = value
	if value_type.begins_with("float"):
		normalized = float(value)
	contract_state[state_id] = normalized
	if _runtime_core != null:
		_runtime_core.shared_state[state_id] = normalized
	if state_id == "ST_GAME_STATE" and VALID_SE_STATES.has(str(normalized)):
		se_state = str(normalized)
	contract_state_changed.emit(state_id, normalized)
	_refresh_feedback_and_view()
	return true


func get_contract_state(state_id: String) -> Variant:
	ensure_initialized()
	return contract_state.get(state_id, null)


func get_runtime_core() -> RefCounted:
	ensure_initialized()
	return _runtime_core


func get_resolved_feedback() -> Dictionary:
	ensure_initialized()
	return resolved_feedback.duplicate(true)


func get_last_seq() -> int:
	ensure_initialized()
	return _runtime_core.get_last_seq()


func get_contract_registry() -> Dictionary:
	return {
		"schema_version": SCHEMA_VERSION,
		"states": CONTRACT_STATES.duplicate(true),
		"events": CONTRACT_EVENTS.duplicate(true),
		"inputs": CONTRACT_INPUTS.duplicate(true),
		"actions": ACTION_TO_INPUT.duplicate(true)
	}


func get_snapshot() -> Dictionary:
	ensure_initialized()
	return {
		"schema_version": SCHEMA_VERSION,
		"se_state": se_state,
		"se_phase": se_phase,
		"frame_index": frame_index,
		"elapsed_seconds": elapsed_seconds,
		"dispatch_count": dispatch_count,
		"last_input_id": last_input_id,
		"last_action": last_action,
		"contract_state": contract_state.duplicate(true),
		"emitted_event_count": emitted_events.size(),
		"pending_event_count": pending_events.size()
	}


func get_status_text() -> String:
	ensure_initialized()
	return _status_text


func apply_initial_state(initial: Dictionary) -> void:
	ensure_initialized()
	reset_contract_state()
	var nested_raw: Variant = initial.get("contract_state", null)
	if nested_raw is Dictionary:
		var nested: Dictionary = nested_raw as Dictionary
		for key: Variant in nested.keys():
			set_contract_state(str(key), nested[key])
	for key: Variant in initial.keys():
		var key_str: String = str(key)
		if CONTRACT_STATES.has(key_str):
			set_contract_state(key_str, initial[key])
	if initial.has("se_state"):
		var target_state: String = str(initial["se_state"])
		if VALID_SE_STATES.has(target_state):
			se_state = target_state
			if is_valid_state_value("ST_GAME_STATE", target_state):
				contract_state["ST_GAME_STATE"] = target_state
				if _runtime_core != null:
					_runtime_core.shared_state["ST_GAME_STATE"] = target_state
	if initial.has("se_phase"):
		se_phase = str(initial["se_phase"])
	_refresh_feedback_and_view()
