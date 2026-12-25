extends SceneTree
## Minimal deterministic smoke test for the Godot project skeleton.

func _init() -> void:
	var errors: Array = []
	for rel in ["res://project.godot", "res://scenes/main.tscn", "res://src/main.gd"]:
		if not FileAccess.file_exists(rel):
			errors.append("缺少工程文件 %s" % rel)
	var systems_dir := "res://src/systems"
	var checked := 0
	if DirAccess.dir_exists_absolute(systems_dir):
		var da := DirAccess.open(systems_dir)
		if da != null:
			da.list_dir_begin()
			var name := da.get_next()
			while name != "":
				if da.current_is_dir() and not name.begins_with("."):
					var file_rel := "%s/%s/%s_system.json" % [systems_dir, name, name]
					if FileAccess.file_exists(file_rel):
						checked += 1
						var parsed = JSON.parse_string(FileAccess.get_file_as_string(file_rel))
						if typeof(parsed) != TYPE_DICTIONARY:
							errors.append("系统实现 JSON 无效: %s" % file_rel)
				name = da.get_next()
	print(JSON.stringify({"passed": errors.is_empty(), "checked_systems": checked, "errors": errors}))
	quit(0 if errors.is_empty() else 1)
