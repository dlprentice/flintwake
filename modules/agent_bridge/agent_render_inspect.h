/**************************************************************************/
/*  agent_render_inspect.h                                                */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/object/object_id.h"
#include "core/string/ustring.h"
#include "core/templates/pair.h"
#include "core/templates/rid.h"
#include "core/templates/vector.h"
#include "core/variant/dictionary.h"
#include "scene/main/viewport.h"

#include <cstdint>

class SceneTree;

struct AgentRenderInspectState {
	ObjectID viewport_id;
	RID viewport_rid;
	String viewport_path;
	bool debug_draw_requested = false;
	Viewport::DebugDraw previous_debug_draw = Viewport::DEBUG_DRAW_DISABLED;
	Viewport::DebugDraw applied_debug_draw = Viewport::DEBUG_DRAW_DISABLED;
	bool profile_requested = true;
	int64_t step_count = 0;
	int64_t max_passes = 48;
};

class AgentRenderInspect {
public:
	// RAII guard for PackedScene::pack() in scene_save / snapshot_create so temporary
	// render_inspect debug_draw overrides are never persisted into .tscn or Baku snapshots.
	class ScopedRestoreDebugDraw {
		Vector<Pair<ObjectID, Viewport::DebugDraw>> active_overrides;

	public:
		ScopedRestoreDebugDraw();
		~ScopedRestoreDebugDraw();
	};

	static bool validate_and_prepare(SceneTree *p_tree, const Dictionary &p_args, AgentRenderInspectState &r_state, String &r_err);
	static Dictionary collect(SceneTree *p_tree, const AgentRenderInspectState &p_state, bool &r_is_error);
	static void reset();
};
