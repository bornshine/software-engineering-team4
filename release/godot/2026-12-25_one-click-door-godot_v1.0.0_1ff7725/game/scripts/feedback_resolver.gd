extends RefCounted

const NARRATIVE_INDEX_PATH: String = "res://src/generated/narrative_index.json"
const ART_INDEX_PATH: String = "res://src/generated/art_index.json"
const AUDIO_INDEX_PATH: String = "res://src/generated/audio_index.json"
const MODULES_REGISTRY_PATH: String = "res://src/generated/modules_registry.json"

const STATE_NUMERIC_ENCODING: Dictionary = {
	"ready": 0.0,
	"playing": 1.0,
	"paused": 2.0,
	"won": 3.0,
	"lost": 4.0
}

var narrative_items: Array = []
var art_items: Array = []
var audio_items: Array = []
var modules_registry: Array = []
var load_errors: Array = []
var _loaded: bool = false


func load_all() -> bool:
	load_errors = []
	narrative_items = _load_items_array(NARRATIVE_INDEX_PATH, "items")
	art_items = _load_items_array(ART_INDEX_PATH, "items")
	audio_items = _load_items_array(AUDIO_INDEX_PATH, "items")
	modules_registry = _load_items_array(MODULES_REGISTRY_PATH, "modules")
	_loaded = true
	return load_errors.is_empty()


func ensure_loaded() -> void:
	if not _loaded:
		load_all()


func _load_json(res_path: String) -> Variant:
	var normalized: String = normalize_res_path(res_path)
	if normalized == "":
		load_errors.append("invalid_path:" + res_path)
		return null
	if not FileAccess.file_exists(normalized):
		load_errors.append("missing_file:" + normalized)
		return null
	var file: FileAccess = FileAccess.open(normalized, FileAccess.READ)
	if file == null:
		load_errors.append("open_failed:" + normalized)
		return null
	var text: String = file.get_as_text()
	file.close()
	var json: JSON = JSON.new()
	var err: int = json.parse(text)
	if err != OK:
		load_errors.append("parse_failed:" + normalized + ":" + json.get_error_message())
		return null
	return json.data


func _load_items_array(res_path: String, array_key: String) -> Array:
	var parsed: Variant = _load_json(res_path)
	var result: Array = []
	if parsed is Dictionary:
		var dict: Dictionary = parsed as Dictionary
		var raw_items: Variant = dict.get(array_key, [])
		if raw_items is Array:
			var arr: Array = raw_items as Array
			for entry: Variant in arr:
				if entry is Dictionary:
					result.append((entry as Dictionary).duplicate(true))
	elif parsed is Array:
		var arr2: Array = parsed as Array
		for entry2: Variant in arr2:
			if entry2 is Dictionary:
				result.append((entry2 as Dictionary).duplicate(true))
	return result


func normalize_res_path(raw_path: String) -> String:
	var cleaned: String = raw_path.strip_edges().replace("\\", "/")
	if cleaned == "":
		return ""
	if cleaned.contains(".."):
		return ""
	if cleaned.begins_with("/"):
		return ""
	if cleaned.begins_with("res://"):
		return cleaned
	if cleaned.length() >= 2 and cleaned.substr(1, 1) == ":":
		return ""
	if cleaned.contains(":"):
		return ""
	if cleaned.begins_with("game/"):
		cleaned = cleaned.substr(5)
	if cleaned.begins_with("/") or cleaned == "":
		return ""
	return "res://" + cleaned


func get_index_ids() -> Dictionary:
	ensure_loaded()
	var nar_ids: Array = []
	for entry: Variant in narrative_items:
		if entry is Dictionary:
			var nid: String = str((entry as Dictionary).get("line_id", ""))
			if nid != "":
				nar_ids.append(nid)
	var art_ids: Array = []
	for entry: Variant in art_items:
		if entry is Dictionary:
			var aid: String = str((entry as Dictionary).get("asset_id", ""))
			if aid != "":
				art_ids.append(aid)
	var aud_ids: Array = []
	for entry: Variant in audio_items:
		if entry is Dictionary:
			var uid: String = str((entry as Dictionary).get("asset_id", ""))
			if uid != "":
				aud_ids.append(uid)
	return {
		"narrative": nar_ids,
		"art": art_ids,
		"audio": aud_ids
	}


func get_index_counts() -> Dictionary:
	ensure_loaded()
	return {
		"narrative": narrative_items.size(),
		"art": art_items.size(),
		"audio": audio_items.size(),
		"modules": modules_registry.size()
	}


func get_modules_registry() -> Array:
	ensure_loaded()
	return modules_registry.duplicate(true)


func resolve(shared_state: Dictionary, event_ids: Array = []) -> Dictionary:
	ensure_loaded()
	var event_lookup: Dictionary = {}
	for evt_raw: Variant in event_ids:
		if evt_raw is String:
			var eid: String = str(evt_raw)
			if eid != "":
				event_lookup[eid] = true
		elif evt_raw is Dictionary:
			var ed: Dictionary = evt_raw as Dictionary
			var eid2: String = str(ed.get("id", ed.get("event_id", "")))
			if eid2 != "":
				event_lookup[eid2] = true

	var nar_matched: Array = []
	var nar_bound: Array = []
	for entry: Variant in narrative_items:
		if entry is Dictionary:
			var item: Dictionary = entry as Dictionary
			var eval_res: Dictionary = _evaluate_item_conditions(item, shared_state, event_lookup)
			if bool(eval_res.get("matched", false)):
				var copy_item: Dictionary = item.duplicate(true)
				copy_item["has_condition"] = bool(eval_res.get("has_condition", false))
				nar_matched.append(copy_item)
				if bool(eval_res.get("has_condition", false)):
					nar_bound.append(copy_item)
	nar_matched.sort_custom(Callable(self, "_sort_narrative"))
	nar_bound.sort_custom(Callable(self, "_sort_narrative"))

	var art_matched: Array = []
	var art_bound: Array = []
	for entry: Variant in art_items:
		if entry is Dictionary:
			var item: Dictionary = entry as Dictionary
			var eval_res: Dictionary = _evaluate_item_conditions(item, shared_state, event_lookup)
			if bool(eval_res.get("matched", false)):
				var copy_item: Dictionary = item.duplicate(true)
				copy_item["has_condition"] = bool(eval_res.get("has_condition", false))
				var file_raw: String = str(copy_item.get("file", ""))
				var res_path: String = normalize_res_path(file_raw)
				if res_path != "":
					copy_item["res_path"] = res_path
				art_matched.append(copy_item)
				if bool(eval_res.get("has_condition", false)):
					art_bound.append(copy_item)
	art_matched.sort_custom(Callable(self, "_sort_asset"))
	art_bound.sort_custom(Callable(self, "_sort_asset"))

	var aud_matched: Array = []
	var aud_bound: Array = []
	for entry: Variant in audio_items:
		if entry is Dictionary:
			var item: Dictionary = entry as Dictionary
			var eval_res: Dictionary = _evaluate_item_conditions(item, shared_state, event_lookup)
			if bool(eval_res.get("matched", false)):
				var copy_item: Dictionary = item.duplicate(true)
				copy_item["has_condition"] = bool(eval_res.get("has_condition", false))
				var file_raw: String = str(copy_item.get("file", ""))
				var res_path: String = normalize_res_path(file_raw)
				if res_path != "":
					copy_item["res_path"] = res_path
				aud_matched.append(copy_item)
				if bool(eval_res.get("has_condition", false)):
					aud_bound.append(copy_item)
	aud_matched.sort_custom(Callable(self, "_sort_asset"))
	aud_bound.sort_custom(Callable(self, "_sort_asset"))

	return {
		"narrative": nar_matched,
		"art": art_matched,
		"audio": aud_matched,
		"matched_bound": {
			"narrative": nar_bound,
			"art": art_bound,
			"audio": aud_bound
		},
		"index_ids": get_index_ids()
	}


func _evaluate_item_conditions(item: Dictionary, shared_state: Dictionary, event_lookup: Dictionary) -> Dictionary:
	var has_condition: bool = false
	var matched: bool = true

	var when_raw: Variant = item.get("when", null)
	if when_raw is Dictionary:
		var when_dict: Dictionary = when_raw as Dictionary
		var when_res: Dictionary = _evaluate_condition_block(when_dict, shared_state, event_lookup)
		if bool(when_res.get("has_condition", false)):
			has_condition = true
			if not bool(when_res.get("matched", false)):
				matched = false

	var binds_raw: Variant = item.get("binds", null)
	if binds_raw is Dictionary:
		var binds_dict: Dictionary = binds_raw as Dictionary
		var binds_res: Dictionary = _evaluate_condition_block(binds_dict, shared_state, event_lookup)
		if bool(binds_res.get("has_condition", false)):
			has_condition = true
			if not bool(binds_res.get("matched", false)):
				matched = false

	return {
		"has_condition": has_condition,
		"matched": matched
	}


func _evaluate_condition_block(block: Dictionary, shared_state: Dictionary, event_lookup: Dictionary) -> Dictionary:
	var has_condition: bool = false
	var matched: bool = true

	if block.has("state_condition") and block["state_condition"] is Dictionary:
		var sc: Dictionary = block["state_condition"] as Dictionary
		var sid: String = str(sc.get("state_id", ""))
		if sid != "":
			has_condition = true
			if not shared_state.has(sid):
				matched = false
			else:
				var actual: Variant = shared_state[sid]
				var values_raw: Variant = sc.get("values", null)
				if values_raw is Array:
					var arr: Array = values_raw as Array
					if not _matches_any(actual, arr):
						matched = false
				elif sc.has("value"):
					if not _values_match(actual, sc["value"]):
						matched = false
				else:
					matched = false

	if block.has("event_trigger") and block["event_trigger"] is Dictionary:
		var et: Dictionary = block["event_trigger"] as Dictionary
		var eid: String = str(et.get("event_id", ""))
		if eid != "":
			has_condition = true
			if not event_lookup.has(eid):
				matched = false

	if block.has("state_range") and block["state_range"] is Dictionary:
		var sr: Dictionary = block["state_range"] as Dictionary
		var rsid: String = str(sr.get("state_id", ""))
		if rsid != "":
			has_condition = true
			if not shared_state.has(rsid):
				matched = false
			else:
				if not _matches_range(shared_state[rsid], sr):
					matched = false

	if block.has("state_id"):
		var dsid: String = str(block.get("state_id", ""))
		if dsid != "" and (block.has("value") or block.has("values")):
			has_condition = true
			if not shared_state.has(dsid):
				matched = false
			else:
				var dactual: Variant = shared_state[dsid]
				if block.has("values") and block["values"] is Array:
					if not _matches_any(dactual, block["values"] as Array):
						matched = false
				elif block.has("value"):
					if not _values_match(dactual, block["value"]):
						matched = false

	return {
		"has_condition": has_condition,
		"matched": matched
	}


func _matches_any(actual: Variant, candidates: Array) -> bool:
	for candidate: Variant in candidates:
		if _values_match(actual, candidate):
			return true
	return false


func _matches_range(actual: Variant, range_dict: Dictionary) -> bool:
	var has_min: bool = range_dict.has("min")
	var has_max: bool = range_dict.has("max")
	if not has_min and not has_max:
		return false
	var min_raw: Variant = range_dict.get("min", null)
	var max_raw: Variant = range_dict.get("max", null)
	var num_val: Variant = _to_comparable_number(actual)
	if num_val != null:
		var fval: float = float(num_val)
		if has_min:
			var min_num: Variant = _to_comparable_number(min_raw)
			if min_num == null or fval < float(min_num):
				return false
		if has_max:
			var max_num: Variant = _to_comparable_number(max_raw)
			if max_num == null or fval > float(max_num):
				return false
		return true
	if typeof(actual) == TYPE_STRING:
		var astr: String = str(actual)
		if has_min and typeof(min_raw) == TYPE_STRING and astr < str(min_raw):
			return false
		if has_max and typeof(max_raw) == TYPE_STRING and astr > str(max_raw):
			return false
		if has_min and typeof(min_raw) == TYPE_STRING:
			return true
		if has_max and typeof(max_raw) == TYPE_STRING:
			return true
	return false


func _to_comparable_number(val: Variant) -> Variant:
	var t: int = typeof(val)
	if t == TYPE_INT or t == TYPE_FLOAT:
		return float(val)
	if t == TYPE_BOOL:
		return 1.0 if bool(val) else 0.0
	if t == TYPE_STRING:
		var s: String = str(val)
		if STATE_NUMERIC_ENCODING.has(s):
			return float(STATE_NUMERIC_ENCODING[s])
		if s.is_valid_float():
			return s.to_float()
	return null


func _values_match(actual: Variant, expected: Variant) -> bool:
	var ta: int = typeof(actual)
	var te: int = typeof(expected)
	if ta == TYPE_BOOL and (te == TYPE_INT or te == TYPE_FLOAT):
		var ef: float = float(expected)
		return (bool(actual) and is_equal_approx(ef, 1.0)) or ((not bool(actual)) and is_equal_approx(ef, 0.0))
	if te == TYPE_BOOL and (ta == TYPE_INT or ta == TYPE_FLOAT):
		var af: float = float(actual)
		return (bool(expected) and is_equal_approx(af, 1.0)) or ((not bool(expected)) and is_equal_approx(af, 0.0))
	if (ta == TYPE_INT or ta == TYPE_FLOAT) and (te == TYPE_INT or te == TYPE_FLOAT):
		return is_equal_approx(float(actual), float(expected))
	if ta == TYPE_STRING and te == TYPE_STRING:
		return str(actual) == str(expected)
	if ta == te:
		return actual == expected
	return false


func _sort_narrative(a: Dictionary, b: Dictionary) -> bool:
	var order_a: int = int(a.get("order", 0))
	var order_b: int = int(b.get("order", 0))
	if order_a != order_b:
		return order_a < order_b
	return str(a.get("line_id", "")) < str(b.get("line_id", ""))


func _sort_asset(a: Dictionary, b: Dictionary) -> bool:
	return str(a.get("asset_id", "")) < str(b.get("asset_id", ""))
