#[compute]

#version 450

#VERSION_DEFINES

#include "fsr3_inc.glsl"
// The SDK's packed pyramid load/store callbacks are stubs. Use its full-precision shared-memory path.
#undef FFX_HALF
#define FFX_HALF 0
#define FFX_SPD_NO_WAVE_OPERATIONS 1
#include "thirdparty/amd-fsr3upscaler/shaders/ffx_fsr3upscaler_shading_change_pyramid_pass.glsl"
