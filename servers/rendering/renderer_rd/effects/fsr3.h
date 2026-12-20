/**************************************************************************/
/*  fsr3.h                                                                */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/math/projection.h"
#include "core/math/vector2.h"
#include "core/math/vector2i.h"
#include "core/templates/rid.h"

namespace RendererRD {

struct TemporalUpscalerParameters {
	Size2i internal_size;
	Size2i target_size;
	RID color;
	RID depth;
	RID velocity;
	RID reactive;
	RID output;
	uint64_t frame_index = 0;
	float pre_exposure = 1.0f;
	float z_near = 0.0f;
	float z_far = 0.0f;
	float fovy_rad = 0.0f;
	float delta_ms = 0.0f;
	float sharpness = 0.0f;
	bool reset = false;
	Vector2 jitter;
	Projection reprojection;
};

class FSR3Context;

class FSR3Effect {
	friend class FSR3Context;
	struct Device;
	Device *device = nullptr;

public:
	FSR3Effect();
	~FSR3Effect();

	static bool is_supported();
	static Vector2 get_jitter(int p_render_width, int p_target_width, uint64_t p_frame, int &r_index);
	FSR3Context *create_context(Size2i p_internal_size, Size2i p_target_size);
	static void destroy_context(FSR3Context *p_context);
	bool upscale(FSR3Context *p_context, const TemporalUpscalerParameters &p_params);
};

} // namespace RendererRD
