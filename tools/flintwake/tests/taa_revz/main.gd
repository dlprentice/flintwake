extends Node3D

var _bar: MeshInstance3D
var _cam: Camera3D
var _frame := 0

func _ready() -> void:
	var env := WorldEnvironment.new()
	var e := Environment.new()
	e.background_mode = Environment.BG_COLOR
	e.background_color = Color(1.0, 1.0, 1.0)
	env.environment = e
	add_child(env)

	# Static bright white background quad at z = -10.
	var bg := MeshInstance3D.new()
	var q := QuadMesh.new()
	q.size = Vector2(30.0, 20.0)
	bg.mesh = q
	bg.position = Vector3(0.0, 0.0, -10.0)
	var bg_mat := StandardMaterial3D.new()
	bg_mat.albedo_color = Color(1.0, 1.0, 1.0)
	bg_mat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
	bg.material_override = bg_mat
	add_child(bg)

	# Fast-moving black foreground vertical bar at z = -3 (close in Reverse-Z).
	_bar = MeshInstance3D.new()
	var bm := BoxMesh.new()
	bm.size = Vector3(0.45, 5.0, 0.2)
	_bar.mesh = bm
	_bar.position = Vector3(-2.6, 0.0, -3.0)
	var fg_mat := StandardMaterial3D.new()
	fg_mat.albedo_color = Color(0.0, 0.0, 0.0)
	fg_mat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
	_bar.material_override = fg_mat
	add_child(_bar)

	_cam = Camera3D.new()
	_cam.position = Vector3(0.0, 0.0, 2.0)
	_cam.fov = 50.0
	_cam.current = true
	add_child(_cam)

func _process(_delta: float) -> void:
	_frame += 1
	# Move bar steadily left-to-right at ~70+ px/frame; pan camera slightly left on final frame to exercise border disocclusion.
	_bar.position.x = -2.6 + float(_frame) * 0.38
	if _frame >= 6:
		_cam.position.x -= 0.12
	if _frame == 8:
		var img := get_viewport().get_texture().get_image()
		var w := img.get_width()
		var h := img.get_height()
		var mid_y := h / 2
		# Find current black bar trailing (left) and leading (right) edges along mid_y.
		var left_edge := -1
		var right_edge := -1
		for x in range(w):
			var c := img.get_pixel(x, mid_y)
			if c.r < 0.2:
				if left_edge == -1:
					left_edge = x
				right_edge = x
		# Inspect 1..10px immediately behind trailing edge (should converge cleanly, plus check edge halo & top-left border).
		var trail_dark_px := 0
		var trail_min_r := 1.0
		if left_edge > 20:
			for dx in range(1, 16):
				var v := img.get_pixel(left_edge - dx, mid_y).r
				trail_min_r = minf(trail_min_r, v)
				if v < 0.92:
					trail_dark_px += 1
		# Check leading edge 1..4px in front of bar.
		var lead_smear_px := 0
		if right_edge > 0 and right_edge + 10 < w:
			for dx in range(1, 8):
				var v := img.get_pixel(right_edge + dx, mid_y).r
				if v < 0.95:
					lead_smear_px += 1
		var tl := img.get_pixel(0, 0)
		var out_dir := OS.get_environment("FLINTWAKE_REVZ_OUT")
		if out_dir != "":
			DirAccess.make_dir_recursive_absolute(out_dir)
			img.save_png(out_dir.path_join("taa_revz_frame8.png"))
		print("FLINTWAKE_REVZ_DONE bar=[%d..%d] trail_dark=%d trail_min=%.4f lead_smear=%d tl=(%.3f,%.3f,%.3f)" % [
			left_edge, right_edge, trail_dark_px, trail_min_r, lead_smear_px, tl.r, tl.g, tl.b
		])
		get_tree().quit(0)
