class_name Dress
# Gives a model that wear_on_model.py has prepared worn, dirty paint. Its own colours and textures stay.
#   Dress.model(tank, load_paint(), 0.5, 0.6, ["Rubber", "Canvas"])
# Glass, lights and bare metal keep their material. Surfaces named in `soft` get dirt but no chipped edges.

static func paint(folder: String) -> ShaderMaterial: # The shared paint set and clouds. One for all models: the textures are loaded once.
	var m := ShaderMaterial.new()
	m.shader = load("res://worn_paint.gdshader")
	for pair: Array in [["paint_colour", "basecolor"], ["paint_normal", "normal"], ["paint_orm", "orm"]]:
		m.set_shader_parameter(pair[0], load("%s_%s.png" % [folder, pair[1]]))
	var noise := FastNoiseLite.new()
	noise.noise_type = FastNoiseLite.TYPE_SIMPLEX_SMOOTH
	noise.frequency = 0.012
	noise.fractal_octaves = 5
	var clouds := noise.get_seamless_image(512, 512)
	clouds.generate_mipmaps()
	m.set_shader_parameter("patches", ImageTexture.create_from_image(clouds))
	return m

static func model(root: Node, shared: ShaderMaterial, wear := 0.5, dirt := 0.6, soft: PackedStringArray = []) -> void:
	var done := {} # One new material for each old one, so that parts can still be drawn together.
	for part: MeshInstance3D in root.find_children("*", "MeshInstance3D", true, false):
		for i in part.mesh.get_surface_count():
			var old := part.get_active_material(i) as BaseMaterial3D
			if old == null:
				continue
			if old.transparency != BaseMaterial3D.TRANSPARENCY_DISABLED or old.emission_enabled or (old.albedo_texture == null and old.metallic > 0.5):
				if old.vertex_color_use_as_albedo: # Godot turns this on for every model with vertex colours, and would show the masks as red and green.
					if not done.has(old):
						done[old] = old.duplicate()
						done[old].vertex_color_use_as_albedo = false
					part.set_surface_override_material(i, done[old])
				continue
			if not (part.mesh.surface_get_format(i) & Mesh.ARRAY_FORMAT_COLOR):
				push_warning("%s has no vertex colours. Run wear_on_model.py first." % part.name)
				continue
			if not done.has(old):
				var m: ShaderMaterial = shared.duplicate()
				m.set_shader_parameter("first_colour", old.albedo_color)
				m.set_shader_parameter("wear", 0.0 if soft.has(old.resource_name) else wear)
				m.set_shader_parameter("dirt", dirt)
				m.set_shader_parameter("gloss", clampf((0.9 - old.roughness) / 0.5, 0.0, 1.0))
				if old.albedo_texture:
					m.set_shader_parameter("own_texture", true)
					m.set_shader_parameter("paint_colour", old.albedo_texture)
					m.set_shader_parameter("paint_normal", old.normal_texture)
					m.set_shader_parameter("paint_orm", old.roughness_texture)
					m.set_shader_parameter("own_ao", 1.0 if old.ao_enabled and old.ao_texture == old.roughness_texture else 0.0)
				done[old] = m
			part.set_surface_override_material(i, done[old])
