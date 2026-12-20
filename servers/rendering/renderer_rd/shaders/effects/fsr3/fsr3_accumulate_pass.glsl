#[compute]

#version 450

#VERSION_DEFINES

#include "fsr3_inc.glsl"
#define FFX_FSR3UPSCALER_OPTION_REPROJECT_SAMPLERS_USE_DATA_HALF FFX_HALF
#include "thirdparty/amd-fsr3upscaler/shaders/ffx_fsr3upscaler_accumulate_pass.glsl"
