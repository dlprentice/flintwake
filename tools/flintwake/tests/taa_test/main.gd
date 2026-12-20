extends Node3D

var _cam: Camera3D
var _fg_box: MeshInstance3D
var _frame := 0
var _out_dir := ""

func _ready() -> void:
	_out_dir = OS.get_environment("FLINTWAKE_TAA_OUT")
	var env := WorldEnvironment.new()
	var e := Environment.new()
	e.background_mode = Environment.BG_COLOR
	e.background_color = Color(0.85, 0.9, 0.95)
	env.environment = e
	add_child(env)

	var sun := DirectionalLight3D.new()
	sun.rotation_degrees = Vector3(-45.0, 30.0, 0.0)
	add_child(sun)

	# Static high-contrast striped background wall.
	var bg := MeshInstance3D.new()
	var bg_mesh := QuadMesh.new()
	bg_mesh.size = Vector2(20.0, 12.0)
	bg.mesh = bg_mesh
	bg.position = Vector3(0.0, 0.0, -8.0)
	var bg_mat := StandardMaterial3D.new()
	bg_mat.albedo_color = Color(0.95, 0.95, 0.95)
	bg_mat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
	bg.material_override = bg_mat
	add_child(bg)

	# Fast-moving dark foreground box covering both top-left (0,0) workgroup and center.
	_fg_box = MeshInstance3D.new()
	var box_mesh := BoxMesh.new()
	box_mesh.size = Vector3(1.2, 1.2, 1.2)
	_fg_box.mesh = box_mesh
	_fg_box.position = Vector3(-2.5, 0.4, -3.0)
	var fg_mat := StandardMaterial3D.new()
	fg_mat.albedo_color = Color(0.05, 0.1, 0.05)
	fg_mat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
	_fg_box.material_override = fg_mat
	add_child(_fg_box)

	_cam = Camera3D.new()
	_cam.position = Vector3(0.0, 0.0, 2.0)
	_cam.current = true
	add_child(_cam)

func _process(_delta: float) -> void:
	_frame += 1
	# Pan camera slightly + move foreground box across screen so velocity & border disocclusion fire.
	_cam.position.x = -0.35 + float(_frame) * 0.07
	_fg_box.position.x = -2.5 + float(_frame) * 0.42
	if _frame == 8:
		var img := get_viewport().get_texture().get_image()
		var nan_count := 0
		var corner := img.get_pixel(0, 0)
		for y in range(0, img.get_height(), 8):
			for x in range(0, img.get_width(), 8):
				var c := img.get_pixel(x, y)
				if is_nan(c.r) or is_nan(c.g) or is_nan(c.b) or is_inf(c.r) or is_inf(c.g) or is_inf(c.b):
					nan_count += 1
		if _out_dir != "":
			DirAccess.make_dir_recursive_absolute(_out_dir)
			img.save_png(_out_dir.path_join("taa_frame8.png"))
		print("FLINTWAKE_TAA_DONE size=%dx%d nans=%d corner=(%.3f,%.3f,%.3f)" % [
			img.get_width(), img.get_height(), nan_count, corner.r, corner.g, corner.b
		])
		get_tree().quit(0)
