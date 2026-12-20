#[compute]

#version 450

#VERSION_DEFINES

#include "fsr3_inc.glsl"
// FSR 3 selects the full-precision RCAS kernel on desktop.
#undef FFX_HALF
#define FFX_HALF 0
#include "thirdparty/amd-fsr3upscaler/shaders/ffx_fsr3upscaler_rcas_pass.glsl"
