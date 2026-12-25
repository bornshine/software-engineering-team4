extends Control
class_name ComArt001PushButton

## COM-ART-001 极简高对比「推开」按钮与严格贴合外缘的极细呼吸微光环（单屏复用组件）
## 契约: ST_BUTTON_VISIBLE / ST_BEAT_PHASE / ST_CLICK_FEEL_TIER
##       EVT_BEAT_PULSE / EVT_DOOR_OPEN_REQUESTED / EVT_PUSH_FEEDBACK_TRIGGERED

signal beat_pulse
signal door_open_requested
signal push_feedback_triggered(tier: String)

const BEAT_PERIOD_SEC := 2.0
const ON_BEAT_WINDOW := 0.075
const EXIT_DURATION_SEC := 0.2

@export var halo_node: CanvasItem
@export var body_node: CanvasItem
@export var label_node: CanvasItem

var st_button_visible := true
var st_beat_phase := 0.0
var st_click_feel_tier := "none"

var _pulse := 0.0
var _exit_tween: Tween = null


func _ready() -> void:
	mouse_filter = Control.MOUSE_FILTER_STOP
	_apply_breath()


func _process(delta: float) -> void:
	if not st_button_visible:
		return
	var prev := st_beat_phase
	st_beat_phase = fmod(st_beat_phase + delta / BEAT_PERIOD_SEC, 1.0)
	if st_beat_phase < prev:
		_on_beat_pulse()
	if _pulse > 0.0:
		_pulse = maxf(0.0, _pulse - delta / 0.28)
	_apply_breath()


func _on_beat_pulse() -> void:
	_pulse = 1.0
	beat_pulse.emit()


func set_beat_phase(phase: float) -> void:
	st_beat_phase = clampf(phase, 0.0, 1.0)
	_apply_breath()


func set_button_visible(value: bool) -> void:
	if st_button_visible == value:
		return
	st_button_visible = value
	if value:
		visible = true
		modulate = Color(1, 1, 1, 1)
		scale = Vector2.ONE
		_apply_breath()
	else:
		_play_retract()


func resolve_tier(phase: float) -> String:
	if phase <= ON_BEAT_WINDOW or phase >= 1.0 - ON_BEAT_WINDOW:
		return "on_beat"
	return "standard"


func trigger_push() -> void:
	if not st_button_visible:
		return
	st_click_feel_tier = resolve_tier(st_beat_phase)
	push_feedback_triggered.emit(st_click_feel_tier)
	door_open_requested.emit()
	set_button_visible(false)


func _apply_breath() -> void:
	if _exit_tween != null and _exit_tween.is_running():
		return
	var breath: float = 0.5 - 0.5 * cos(TAU * st_beat_phase)
	if halo_node != null:
		var a: float = minf(1.0, lerpf(0.34, 0.56, breath) + 0.18 * _pulse)
		halo_node.modulate = Color(1, 1, 1, a)
	if body_node != null:
		body_node.modulate = Color(1, 1, 1, lerpf(0.94, 1.0, breath))
	if label_node != null:
		label_node.modulate = Color(1, 1, 1, 1)


func _play_retract() -> void:
	if _exit_tween != null:
		_exit_tween.kill()
	pivot_offset = size * 0.5
	_exit_tween = create_tween()
	_exit_tween.set_parallel(true)
	_exit_tween.set_trans(Tween.TRANS_QUAD)
	_exit_tween.set_ease(Tween.EASE_OUT)
	_exit_tween.tween_property(self, "modulate:a", 0.0, EXIT_DURATION_SEC)
	_exit_tween.tween_property(self, "scale", Vector2(0.94, 0.94), EXIT_DURATION_SEC)
	_exit_tween.chain().tween_callback(_finish_retract)


func _finish_retract() -> void:
	visible = false


func _gui_input(event: InputEvent) -> void:
	if event is InputEventMouseButton:
		var mb := event as InputEventMouseButton
		if mb.pressed and mb.button_index == MOUSE_BUTTON_LEFT:
			trigger_push()
			accept_event()
