extends SceneTree
# What do many finished vehicles cost? godot --path . -s measure.gd -- MODEL COUNT [lod off]
# Prints the average time of the graphics card and of the draw preparation over 200 frames.

func _initialize() -> void:
	var args := OS.get_cmdline_user_args()
	var world := Node3D.new()
	root.add_child(world)
	var sun := DirectionalLight3D.new()
	sun.rotation_degrees = Vector3(-38, 55, 0)
	sun.shadow_enabled = true
	world.add_child(sun)
	var camera := Camera3D.new()
	camera.fov = 60
	world.add_child(camera)
	camera.look_at_from_position(Vector3(0, 9, 16), Vector3(0, 0, -8))
	var paint: ShaderMaterial = ShaderMaterial.new()
	paint.shader = load("res://worn_paint.gdshader")
	for pair: Array in [["paint_colour", "basecolor"], ["paint_normal", "normal"], ["paint_orm", "orm"]]:
		paint.set_shader_parameter(pair[0], load("res://paint/paint_%s.png" % pair[1]))
	var noise := FastNoiseLite.new()
	var image := noise.get_seamless_image(512, 512)
	image.generate_mipmaps()
	paint.set_shader_parameter("patches", ImageTexture.create_from_image(image))
	var scene: PackedScene = load("res://%s.glb" % args[0])
	var count := int(args[1])
	var side := int(ceil(sqrt(count)))
	for i in count:
		var model: Node3D = scene.instantiate()
		model.position = Vector3((i % side - side / 2.0) * 2.8, 0, -(i / side) * 2.4)
		for part: MeshInstance3D in model.find_children("*", "MeshInstance3D"):
			part.material_override = paint
			if args.size() > 2:
				part.lod_bias = 128.0
		world.add_child(model)
	var view := root.get_viewport_rid()
	RenderingServer.viewport_set_measure_render_time(view, true)
	for i in 60:
		await process_frame
	var gpu := 0.0
	var cpu := 0.0
	for i in 200:
		await process_frame
		gpu += RenderingServer.viewport_get_measured_render_time_gpu(view)
		cpu += RenderingServer.viewport_get_measured_render_time_cpu(view)
	print("MEASURE %s x%d%s: card %.2f ms, processor %.2f ms, %d draw calls, %d triangles drawn" % [args[0], count, " without LOD" if args.size() > 2 else "", gpu / 200, cpu / 200,
		root.get_render_info(Viewport.RENDER_INFO_TYPE_VISIBLE, Viewport.RENDER_INFO_DRAW_CALLS_IN_FRAME), root.get_render_info(Viewport.RENDER_INFO_TYPE_VISIBLE, Viewport.RENDER_INFO_PRIMITIVES_IN_FRAME)])
	quit()
