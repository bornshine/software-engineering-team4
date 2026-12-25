extends SceneTree
## Asset existence/preview probe for runtime_harness.render_preview.

func _init() -> void:
	var args := OS.get_cmdline_user_args()
	if args.is_empty():
		print(JSON.stringify({"passed": true, "skipped": true, "reason": "未提供 asset_file"}))
		quit(0)
		return
	var target := str(args[0])
	var candidates := [target, "res://%s" % target.trim_prefix("game/"), "res://%s" % target]
	var found := ""
	for c in candidates:
		if FileAccess.file_exists(c):
			found = c
			break
	print(JSON.stringify({"passed": found != "", "asset": target, "resolved": found}))
	quit(0 if found != "" else 1)
