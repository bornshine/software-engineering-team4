extends SceneTree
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
				if typeof(act) == TYPE_DICTIONARY and act.has("inject_event") and str(act.get("inject_event", "")) != "":
					injected[str(act["inject_event"])] = true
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
				if typeof(act) == TYPE_DICTIONARY and act.has("input"):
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
			expected_events.append(str(ev))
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
			if initial.get(str(k)) != final_state[k]:
				state_changes.append(str(k))
	var legacy_assertion := false
	var legacy_states = expect.get("states", {})
	if typeof(legacy_states) == TYPE_DICTIONARY and not legacy_states.is_empty():
		legacy_assertion = true
	var legacy_emitted = expect.get("emitted_events", [])
	if typeof(legacy_emitted) == TYPE_ARRAY and not legacy_emitted.is_empty():
		legacy_assertion = true
	if expected_events.is_empty() and state_changes.is_empty() and not legacy_assertion:
		return "场景未断言任何状态变化或事件（空跑/同义反复场景，禁止作为通过依据）"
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
				if act.has("input"):
					var inp_id := _canon_input(str(act.get("input", "")))
					if not declared_inputs.is_empty() and not declared_inputs.has(inp_id):
						errors.append("系统实现未声明输入 %s" % inp_id)

	var runtime = RuleRuntime.new().create_runtime(impl)
	var state: Dictionary = runtime.init(initial_state)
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
	if transitions.is_empty() and has_positive_expectation:
		_emit({
			"passed": false,
			"scenario_id": scenario_id,
			"req_id": req_id,
			"covers": covers,
			"final_state": state,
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
			"final_state": state,
			"emitted_events": [],
			"injected_events": _collect_injected_events(scenario).keys(),
			"errors": [tautology_reason],
		})
		return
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
			if not RuleRuntime.equal(state.get(k), expected_final[k]):
				errors.append("期望 %s=%s，实际=%s" % [str(k), JSON.stringify(expected_final[k], "", true, true), JSON.stringify(state.get(k), "", true, true)])
	var include_events = expect.get("events_include", [])
	if typeof(include_events) == TYPE_ARRAY:
		for ev in include_events:
			if not emitted.has(str(ev)):
				errors.append("期望触发事件 %s 未触发（实际=%s）" % [str(ev), JSON.stringify(emitted)])
	var exclude_events = expect.get("events_exclude", [])
	if typeof(exclude_events) == TYPE_ARRAY:
		for ev in exclude_events:
			if emitted.has(str(ev)):
				errors.append("禁用事件 %s 被错误触发" % str(ev))

	_emit({
		"passed": errors.is_empty(),
		"scenario_id": scenario_id,
		"req_id": req_id,
		"covers": covers,
		"final_state": state,
		"emitted_events": emitted,
		"errors": errors,
	})