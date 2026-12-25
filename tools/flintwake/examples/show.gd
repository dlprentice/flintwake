extends SceneTree
# Shows one example and saves a picture.
# godot --path . -s show.gd -- armour|armour_close|cabin_plain|cabin|cabin_close|bark|bark_close|bark_tall OUT.png
# godot --path . -s show.gd -- compare OUT.png BEFORE.glb AFTER.glb [SOFT_MATERIAL,...]    AFTER.glb comes from wear_on_model.py

var world := Node3D.new()
var environment := Environment.new()
var sun := DirectionalLight3D.new()
var camera := Camera3D.new()

func maps(folder: String, soiled := false) -> ORMMaterial3D:
	var m := ORMMaterial3D.new()
	m.albedo_texture = load("res://%s/%s_basecolor.png" % [folder, folder])
	m.orm_texture = load("res://%s/%s_orm.png" % [folder, folder])
	m.normal_enabled = true
	m.normal_texture = load("res://%s/%s_normal.png" % [folder, folder])
	m.texture_filter = BaseMaterial3D.TEXTURE_FILTER_LINEAR_WITH_MIPMAPS_ANISOTROPIC
	m.vertex_color_use_as_albedo = soiled # Dirt near the ground, from the model's vertex colours.
	return m

func plain(colour: Color, roughness := 0.8, metallic := 0.0) -> StandardMaterial3D:
	var m := StandardMaterial3D.new()
	m.albedo_color = colour
	m.roughness = roughness
	m.metallic = metallic
	return m

func glowing(colour: Color, strength: float) -> StandardMaterial3D:
	var m := plain(colour)
	m.emission_enabled = true
	m.emission = colour
	m.emission_energy_multiplier = strength
	return m

func screen(picture: String) -> StandardMaterial3D:
	var m := plain(Color(0.01, 0.012, 0.015), 0.45)
	m.metallic_specular = 0.2 # A matt screen. A glossy one shows the lamp and not the map.
	m.emission_enabled = true
	m.emission_texture = load("res://screens/%s.png" % picture)
	m.emission_energy_multiplier = 1.3
	return m

func clouds() -> ImageTexture:
	var noise := FastNoiseLite.new()
	noise.noise_type = FastNoiseLite.TYPE_SIMPLEX_SMOOTH
	noise.frequency = 0.012
	noise.fractal_octaves = 5
	var image := noise.get_seamless_image(512, 512)
	image.generate_mipmaps()
	return ImageTexture.create_from_image(image)

func worn_paint(first: Color, second: Color, wear: float, dirt: float, grain := 1.0) -> ShaderMaterial:
	var m := ShaderMaterial.new()
	m.shader = load("res://worn_paint.gdshader")
	m.set_shader_parameter("paint_colour", load("res://paint/paint_basecolor.png"))
	m.set_shader_parameter("paint_normal", load("res://paint/paint_normal.png"))
	m.set_shader_parameter("paint_orm", load("res://paint/paint_orm.png"))
	m.set_shader_parameter("patches", clouds())
	m.set_shader_parameter("first_colour", first)
	m.set_shader_parameter("second_colour", second)
	m.set_shader_parameter("wear", wear)
	m.set_shader_parameter("dirt", dirt)
	m.set_shader_parameter("grain", grain)
	return m

# `materials` is one material for everything, or a Dictionary from the material's name in the model to a material.
func put(file: String, x: float, materials: Variant) -> Node3D:
	var model: Node3D = (load("res://%s.glb" % file) as PackedScene).instantiate()
	model.position.x = x
	world.add_child(model)
	var triangles := 0
	for part: MeshInstance3D in model.find_children("*", "MeshInstance3D"):
		for i in part.mesh.get_surface_count():
			triangles += part.mesh.surface_get_array_index_len(i) / 3
			if materials is Material:
				part.set_surface_override_material(i, materials)
			elif materials is Dictionary:
				part.set_surface_override_material(i, materials[part.mesh.surface_get_material(i).resource_name])
	print("SHOW ", file, " ", triangles, " triangles")
	return model

func look(from: Vector3, to: Vector3, fov: float) -> void:
	camera.fov = fov
	camera.look_at_from_position(from, to)

func _initialize() -> void:
	var args := OS.get_cmdline_user_args()
	root.add_child(world)
	var sky := Sky.new()
	var sky_look := ProceduralSkyMaterial.new()
	sky_look.sky_top_color = Color(0.36, 0.47, 0.62)
	sky_look.sky_horizon_color = Color(0.72, 0.76, 0.80)
	sky_look.ground_horizon_color = Color(0.72, 0.76, 0.80)
	sky_look.ground_bottom_color = Color(0.28, 0.26, 0.24)
	sky.sky_material = sky_look
	environment.background_mode = Environment.BG_SKY
	environment.sky = sky
	environment.tonemap_mode = Environment.TONE_MAPPER_AGX
	environment.ssao_enabled = true
	environment.ssao_radius = 0.35
	environment.glow_enabled = true
	environment.glow_intensity = 0.35
	var sky_node := WorldEnvironment.new()
	sky_node.environment = environment
	world.add_child(sky_node)
	sun.rotation_degrees = Vector3(-38, 55, 0)
	sun.light_energy = 1.8
	sun.light_angular_distance = 0.5
	sun.shadow_enabled = true
	sun.directional_shadow_max_distance = 25.0
	world.add_child(sun)
	world.add_child(camera)
	var ground := MeshInstance3D.new()
	var plane := PlaneMesh.new()
	plane.size = Vector2(4000, 4000)
	ground.mesh = plane
	ground.material_override = plain(Color(0.45, 0.42, 0.38), 0.95)
	world.add_child(ground)

	var bark := maps("bark")
	var bark_old := maps("bark", true)
	match args[0]:
		"armour", "armour_close":
			var grey := Color(0.60, 0.62, 0.63)
			var strip := plain(Color(0.2, 0.7, 1.0))
			strip.emission_enabled = true
			strip.emission = Color(0.15, 0.65, 1.0)
			strip.emission_energy_multiplier = 3.0
			var glass := plain(Color(0.42, 0.52, 0.62), 0.05, 1.0) # Coated glass. Plain black glass looks like a hole.
			glass.emission_enabled = true
			glass.emission = Color(0.010, 0.030, 0.045)
			put("armour_plain", -1.35, plain(grey))
			put("armour_worked", 1.35, {"paint": worn_paint(grey, Color(0.12, 0.27, 0.52), 0.5, 0.75), "light": strip,
				"dark": worn_paint(Color(0.17, 0.175, 0.18), Color.BLACK, 0.35, 0.6), "glass": glass})
			var number := Label3D.new() # Markings give the eye a size. A Decal works too.
			number.text = "C-07"
			number.font_size = 96
			number.pixel_size = 0.0014
			number.outline_size = 0
			number.modulate = Color(0.10, 0.11, 0.12, 0.85)
			number.shaded = true
			number.transform = Transform3D(Basis(Vector3.RIGHT, -atan2(0.44, 0.58)), Vector3(1.35 + 0.72, 0.42 + 0.24 * 0.797 + 0.0615 * 0.604, 0.42 - 0.24 * 0.604 + 0.0615 * 0.797))
			world.add_child(number)
			if args[0] == "armour":
				look(Vector3(0.9, 1.7, 7.2), Vector3(0.02, 0.56, 0), 25)
			else:
				look(Vector3(2.1, 1.55, 2.0), Vector3(1.45, 0.75, 0.2), 38)
		"cabin_plain", "cabin", "cabin_close":
			ground.visible = false
			sun.visible = false
			environment.background_mode = Environment.BG_COLOR
			environment.background_color = Color.BLACK
			environment.ambient_light_source = Environment.AMBIENT_SOURCE_COLOR
			environment.ambient_light_color = Color(0.62, 0.68, 0.78)
			environment.ambient_light_energy = 0.22
			environment.ssil_enabled = true # Light from the lit walls reaches the corners.
			var lamp := AreaLight3D.new()
			lamp.area_size = Vector2(0.22, 1.08)
			lamp.position = Vector3(0, 1.86, -0.15)
			lamp.rotation_degrees = Vector3(-90, 0, 0)
			lamp.light_color = Color(1.0, 0.95, 0.88)
			lamp.light_energy = 3.0
			lamp.area_range = 5.0
			lamp.shadow_enabled = true
			world.add_child(lamp)
			if args[0] == "cabin_plain":
				put("cabin_plain", 0.0, plain(Color(0.55, 0.57, 0.57)))
			else:
				var grey := Color(0.50, 0.52, 0.52)
				put("cabin_worked", 0.0, {"paint": worn_paint(grey, Color.BLACK, 0.08, 0.45, 0.35), "dark": worn_paint(Color(0.10, 0.105, 0.11), Color.BLACK, 0.3, 0.22), "plastic": plain(Color(0.045, 0.047, 0.05), 0.55),
					"accent": worn_paint(Color(0.72, 0.20, 0.04), Color.BLACK, 0.1, 0.3, 0.3), "cloth": maps("cloth"), "light": glowing(Color(1.0, 0.95, 0.88), 2.2), "glow": glowing(Color(0.25, 0.75, 1.0), 1.6),
					"screen_map": screen("map"), "screen_state": screen("state"), "legend": screen("keys")})
				var shine := OmniLight3D.new() # What the screens throw onto the desk and the seat.
				shine.position = Vector3(0.4, 1.05, -0.35)
				shine.light_color = Color(0.45, 0.80, 1.0)
				shine.light_energy = 0.25
				shine.omni_range = 1.2
				shine.light_specular = 0.0
				world.add_child(shine)
			if args[0] == "cabin_close":
				look(Vector3(0.05, 1.28, 0.15), Vector3(0.40, 0.92, -0.75), 58)
			else:
				look(Vector3(0.38, 1.42, 1.28), Vector3(-0.08, 0.86, -0.75), 68)
		"bark":
			put("bark_plain", -1.5, plain(Color(0.42, 0.37, 0.32)))
			put("bark_plain", 0.0, bark)
			put("bark_worked", 1.5, bark)
			look(Vector3(0.2, 1.5, 4.6), Vector3(0, 1.0, 0), 40)
		"bark_close":
			put("bark_tall", 0.0, bark_old)
			look(Vector3(0.45, 1.65, 1.25), Vector3(0.05, 1.5, 0), 55)
		"bark_tall":
			put("bark_tall", 0.0, bark_old)
			put("bark_tall", 2.8, bark)
			look(Vector3(1.4, 1.7, 9.5), Vector3(1.4, 2.7, 0), 38)
		"compare": # Your own model: as it was on the left, prepared and dressed on the right.
			await process_frame # Before the first frame, no node knows its place.
			var width := 0.0
			var tall := 0.0
			for i in 2:
				var model := put(args[2 + i].get_basename(), 0.0, null)
				var bounds := AABB()
				for part: MeshInstance3D in model.find_children("*", "MeshInstance3D"):
					var own := part.global_transform * part.get_aabb()
					bounds = own if bounds.size == Vector3.ZERO else bounds.merge(own)
				model.rotation.y = deg_to_rad(-35)
				width = maxf(bounds.size.x, bounds.size.z) * 0.95
				tall = bounds.size.y
				model.position = Vector3(width * (i - 0.5), -bounds.position.y, 0)
				if i == 1:
					Dress.model(model, Dress.paint("res://paint/paint"), 0.5, 0.6, args[4].split(",") if args.size() > 4 else PackedStringArray())
			look(Vector3(0, tall * 0.8 + width * 0.25, width * 1.75), Vector3(0, tall * 0.42, 0), 40)
	for i in 40:
		await process_frame
	await RenderingServer.frame_post_draw
	root.get_texture().get_image().save_png(args[1])
	print("SHOW ", args[0], ", card ", RenderingServer.get_video_adapter_name())
	quit()
