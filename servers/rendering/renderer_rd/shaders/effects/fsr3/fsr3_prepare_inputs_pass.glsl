#[compute]

#version 450

#VERSION_DEFINES

#include "fsr3_inc.glsl"
#include "../motion_vector_inc.glsl"

layout(push_constant, std430) uniform Params {
	mat4 reprojection_matrix;
} params;

vec2 godot_motion_vector(vec2 velocity, ivec2 pixel, float depth, ivec2 render_size, vec2 jitter) {
	// The invalid sentinel marks static geometry. Sky may instead have zero velocity at the far plane.
	const vec2 GODOT_MV_INVALID = vec2(-1.0);
	if (all(lessThanEqual(velocity, GODOT_MV_INVALID)) || (depth == 0.0 && velocity == vec2(0.0))) {
		vec2 uv = (vec2(pixel) + 0.5 - jitter) / vec2(render_size);
		velocity = derive_motion_vector(uv, depth, params.reprojection_matrix);
	}
	return any(isnan(velocity)) || any(isinf(velocity)) ? vec2(0.0) : velocity;
}

#define FFX_FSR3UPSCALER_OPTION_GODOT_MOTION_VECTOR godot_motion_vector
#include "thirdparty/amd-fsr3upscaler/shaders/ffx_fsr3upscaler_prepare_inputs_pass.glsl"
