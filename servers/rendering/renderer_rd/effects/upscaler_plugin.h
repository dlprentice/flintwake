/**************************************************************************/
/*  upscaler_plugin.h                                                     */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/math/vector2.h"
#include "core/object/ref_counted.h"
#include "servers/rendering/renderer_scene_render.h"

namespace RendererRD {

struct TemporalUpscalerParameters;

// One library per render buffer, with independent contexts per eye.
class UpscalerPlugin {
#ifdef VULKAN_ENABLED
	struct Library;
	struct Context;

	Ref<Library> library;
	Ref<Context> contexts[RendererSceneRender::MAX_RENDER_VIEWS];
#endif

public:
	UpscalerPlugin();
	~UpscalerPlugin();
	void reset_contexts();
	void unload();
	bool load(const String &p_backend);
	bool has_failed() const;
	bool dispatch(uint32_t p_view, const TemporalUpscalerParameters &p_params);
	bool get_jitter_phase_count(int p_render_width, int p_target_width, int &r_count) const;
	bool get_jitter_offset(int p_index, int p_count, Vector2 &r_jitter) const;
};

} // namespace RendererRD
