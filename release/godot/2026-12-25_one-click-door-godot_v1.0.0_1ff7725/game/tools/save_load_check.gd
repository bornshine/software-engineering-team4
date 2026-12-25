extends SceneTree
## JSON save/load roundtrip check for runtime_harness.save_load_roundtrip.

func _init() -> void:
	var path := "user://godot_save_load_check.json"
	var payload := {"project": ProjectSettings.get_setting("application/config/name", "game"), "slot": 1, "state": {"stage": 2}}
	var f := FileAccess.open(path, FileAccess.WRITE)
	if f == null:
		print(JSON.stringify({"passed": false, "error": "无法写入存档"}))
		quit(1)
		return
	f.store_string(JSON.stringify(payload))
	f.close()
	var loaded = JSON.parse_string(FileAccess.get_file_as_string(path))
	var ok := typeof(loaded) == TYPE_DICTIONARY and str(loaded.get("project", "")) == str(payload["project"])
	DirAccess.remove_absolute(ProjectSettings.globalize_path(path))
	print(JSON.stringify({"passed": ok, "save_path": path}))
	quit(0 if ok else 1)
