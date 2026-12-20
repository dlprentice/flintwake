/**************************************************************************/
/*  agent_orbit_sweep.h                                                   */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/variant/dictionary.h"

class AgentBridge;
class SceneTree;

namespace AgentOrbitSweep {

Dictionary execute(AgentBridge *p_bridge, SceneTree *p_tree, const Dictionary &p_args, bool &r_is_error);

} // namespace AgentOrbitSweep
