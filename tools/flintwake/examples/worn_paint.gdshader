// Painted metal that has been used. One calm paint texture serves every vehicle: wear and dirt follow the model.
// Vertex colours: red = near an edge, green = dirt collects here, blue = second paint colour.
// A model without vertex colours counts as white: worn, dirty and in the second colour everywhere. wear_on_model.py adds them.
// UV counts metres, one repeat of the paint each. With own_texture the three maps are the model's own, and UV2 counts the metres.
shader_type spatial;

uniform sampler2D paint_colour : source_color, filter_linear_mipmap_anisotropic, repeat_enable;
uniform sampler2D paint_normal : hint_normal, filter_linear_mipmap_anisotropic, repeat_enable;
uniform sampler2D paint_orm : hint_default_white, filter_linear_mipmap_anisotropic, repeat_enable;
uniform sampler2D patches : hint_default_black, filter_linear_mipmap, repeat_enable; // Grey clouds, 0 to 1, with mipmaps. Without them there is no wear.
uniform bool own_texture = false;
uniform float own_ao : hint_range(0.0, 1.0) = 1.0; // 0 if red in the model's own map isn't AO.
uniform vec3 first_colour : source_color = vec3(0.62, 0.64, 0.65);
uniform vec3 second_colour : source_color = vec3(0.10, 0.22, 0.45);
uniform vec3 dirt_colour : source_color = vec3(0.36, 0.31, 0.25);
uniform float wear : hint_range(0.0, 1.0) = 0.5;
uniform float dirt : hint_range(0.0, 1.0) = 0.5;
uniform float gloss : hint_range(0.0, 1.0) = 0.35;
uniform float grain : hint_range(0.0, 2.0) = 1.0; // How rough the paint feels. Less for rooms, where the eye is close.

void fragment() {
	vec2 metres = own_texture ? UV2 : UV;
	// Two sizes that don't divide evenly, so the clouds don't repeat together with the paint.
	float fine = texture(patches, metres * 2.3).r;
	float broad = texture(patches, metres * 0.37 + 0.2).r;
	vec3 paint = texture(paint_colour, UV).rgb;
	vec3 orm = texture(paint_orm, UV).rgb;
	float rough = orm.g;
	if (own_texture) {
		paint *= first_colour;
	} else {
		paint = mix(first_colour, second_colour, COLOR.b) * (paint / max(textureLod(paint_colour, UV, 12.0).rgb, vec3(0.01)));
		paint *= mix(0.88, 1.08, broad);
		rough = clamp(mix(0.75, 0.38, gloss) + (broad - 0.5) * 0.30 + (orm.g - 0.6), 0.1, 1.0);
	}

	// Chipped edges. The broad clouds leave long stretches untouched, the small ones shape the chip. Primer shows only where
	// a third cloud lets it: a rim of the same width around every chip looks like an ink line.
	float small = texture(patches, metres * 6.1 + 0.4).r;
	float rubbed = COLOR.r * (0.05 + 1.10 * wear) + (small - 0.5) * 0.9 + (broad - 0.5) * 1.1 - 0.72;
	float chip = smoothstep(0.00, 0.04, rubbed) * step(0.001, wear);
	float primer = chip * (1.0 - smoothstep(0.02, 0.10, rubbed - max(fine - 0.48, 0.0) * 1.2));
	float metal = chip - primer;
	vec3 colour = mix(mix(paint, paint * 0.45 + vec3(0.02, 0.014, 0.01), primer), vec3(0.30, 0.295, 0.285) * mix(0.7, 1.2, small), metal);
	rough = mix(mix(rough, 0.8, primer), 0.38 + 0.25 * small, metal);

	// Dust lies where the model says so, and rain draws it down in streaks.
	float streak = texture(patches, metres * vec2(4.1, 0.19)).r;
	float dusty = dirt * smoothstep(0.30, 1.05, COLOR.g + (broad - 0.5) * 0.6 + (fine - 0.5) * 0.25 + max(streak - 0.5, 0.0) * 1.1);
	ALBEDO = mix(colour, dirt_colour * mix(0.7, 1.1, fine), dusty);
	ROUGHNESS = mix(rough, 0.95, dusty);
	METALLIC = max(metal, own_texture ? orm.b * (1.0 - primer) : 0.0) * (1.0 - dusty);
	AO = own_texture ? mix(1.0, orm.r, own_ao) : orm.r;
	NORMAL_MAP = texture(paint_normal, UV).rgb;
	NORMAL_MAP_DEPTH = grain * (1.0 - 0.6 * dusty);
}
