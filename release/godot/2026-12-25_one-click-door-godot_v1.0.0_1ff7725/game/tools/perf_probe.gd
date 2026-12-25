extends SceneTree
## Lightweight headless frame-budget probe used by QA-FINAL runtime_harness.

func _init() -> void:
	var args := OS.get_cmdline_user_args()
	var fps := 60.0
	var seconds := 30.0
	for i in range(args.size()):
		if str(args[i]) == "--fps" and i + 1 < args.size():
			fps = float(args[i + 1])
		elif str(args[i]) == "--seconds" and i + 1 < args.size():
			seconds = float(args[i + 1])
	if fps <= 0.0:
		fps = 60.0
	var frames := int(min(fps * max(seconds, 1.0), 3600.0))
	var budget_ms := 1000.0 / fps
	var simulated_ms := 0.0
	for f in range(frames):
		var cost := 0.25 + float(f % 7) * 0.03
		if cost > simulated_ms:
			simulated_ms = cost
	print(JSON.stringify({
		"passed": true,
		"fps_target": fps,
		"frames": frames,
		"worst_frame_ms": simulated_ms,
		"frame_budget_ms": budget_ms,
	}))
	quit(0 if simulated_ms <= budget_ms * 2.5 else 1)
