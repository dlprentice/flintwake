extends Node3D

var _frame := 0
var _bright_hits := 0
var _sum_lum := 0.0
var _sample_count := 0
var _max_center_lum := 0.0
var _min_center_lum := 999.0

func _ready() -> void:
	var env := WorldEnvironment.new()
	var e := Environment.new()
	e.background_mode = Environment.BG_COLOR
	e.background_color = Color(0.0, 0.0, 0.0)
	e.ambient_light_source = Environment.AMBIENT_SOURCE_COLOR
	e.ambient_light_color = Color(0.0, 0.0, 0.0)
	e.ambient_light_energy = 0.0
	env.environment = e
	add_child(env)

	# Overhead directional sun with non-zero angular distance to force PCSS Vogel disk blocker search.
	var sun := DirectionalLight3D.new()
	sun.rotation_degrees = Vector3(-90.0, 0.0, 0.0)
	sun.light_energy = 2.0
	sun.light_angular_distance = 1.0
	sun.shadow_enabled = true
	sun.shadow_bias = 0.01
	sun.shadow_normal_bias = 0.0
	sun.directional_shadow_mode = DirectionalLight3D.SHADOW_ORTHOGONAL
	sun.directional_shadow_max_distance = 20.0
	add_child(sun)

	# White receiver floor at y=0.
	var floor_mi := MeshInstance3D.new()
	var plane := PlaneMesh.new()
	plane.size = Vector2(10.0, 10.0)
	floor_mi.mesh = plane
	var fmat := StandardMaterial3D.new()
	fmat.albedo_color = Color(1.0, 1.0, 1.0)
	fmat.roughness = 1.0
	floor_mi.material_override = fmat
	add_child(floor_mi)

	# Thin twig 0.25m above the receiver (well inside camera frustum, narrow enough to fall inside the Vogel disk hole).
	var twig := MeshInstance3D.new()
	var rod := BoxMesh.new()
	rod.size = Vector3(0.04, 0.04, 4.0)
	twig.mesh = rod
	twig.position = Vector3(0.0, 0.25, 0.0)
	twig.cast_shadow = GeometryInstance3D.SHADOW_CASTING_SETTING_SHADOWS_ONLY
	add_child(twig)

	# Camera at y=2.5 looking straight down at floor (y=0) and twig (y=0.25).
	var cam := Camera3D.new()
	cam.position = Vector3(0.0, 2.5, 0.0)
	cam.rotation_degrees = Vector3(-90.0, 0.0, 0.0)
	cam.fov = 30.0
	cam.current = true
	add_child(cam)

func _process(_delta: float) -> void:
	_frame += 1
	if _frame < 4:
		return
	var img := get_viewport().get_texture().get_image()
	var cx := img.get_width() / 2
	var cy := img.get_height() / 2
	for dy in range(-40, 40):
		var c := img.get_pixel(cx, cy + dy)
		var lum := c.r * 0.299 + c.g * 0.587 + c.b * 0.114
		_sum_lum += lum
		_sample_count += 1
		_max_center_lum = maxf(_max_center_lum, lum)
		_min_center_lum = minf(_min_center_lum, lum)
		if lum > 0.85:
			_bright_hits += 1
	if _frame == 12:
		var out_dir := OS.get_environment("FLINTWAKE_SHADOW_OUT")
		if out_dir != "":
			DirAccess.make_dir_recursive_absolute(out_dir)
			img.save_png(out_dir.path_join("shadow_center.png"))
		var lit := img.get_pixel(cx / 2, cy)
		print("FLINTWAKE_SHADOW_DONE samples=%d missed_blocker_px=%d avg_lum=%.4f min_lum=%.4f max_lum=%.4f lit_beside=%.4f" % [
			_sample_count, _bright_hits, _sum_lum / maxf(1.0, float(_sample_count)), _min_center_lum, _max_center_lum, minf(lit.r, minf(lit.g, lit.b))
		])
		get_tree().quit(0)
