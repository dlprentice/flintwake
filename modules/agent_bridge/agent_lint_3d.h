/**************************************************************************/
/*  agent_lint_3d.h                                                       */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/variant/dictionary.h"

class Node;
class SceneTree;

namespace AgentLint3D {

struct Options {
	Node *scene = nullptr;
	Node *root = nullptr;
	bool check_uv = true;
	bool check_clipping = true;
	bool include_hidden = false;
	bool skip_hierarchy = true;
	bool skip_same_instance = true;
	double uv_stretch_threshold = 3.0;
	double clip_epsilon = 0.002;
	int64_t max_findings = 64;

	// Both passes use the command registry's strict readers and scene path resolver.
	bool parse(SceneTree *p_tree, const Dictionary &p_args, String &r_err);
};

Dictionary lint(SceneTree *p_tree, const Dictionary &p_args);

} // namespace AgentLint3D
