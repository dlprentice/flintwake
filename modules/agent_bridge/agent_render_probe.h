/**************************************************************************/
/*  agent_render_probe.h                                                  */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/templates/rid.h"
#include "core/variant/dictionary.h"

class SceneTree;

class AgentRenderProbe {
public:
	static bool ensure_viewport_measured(const RID &p_vp_rid);
	static void reset_measurement_cache();
	static bool validate_probe_args(SceneTree *p_tree, const Dictionary &p_args, String &r_err);
	static Dictionary diag_viewports(SceneTree *p_tree, const Dictionary &p_args, bool &r_is_error);
	static Dictionary render_pixel_probe(SceneTree *p_tree, const Dictionary &p_args, bool &r_is_error, uint64_t p_scene_revision = 0, uint64_t p_last_drawn_scene_revision = 0);
};
