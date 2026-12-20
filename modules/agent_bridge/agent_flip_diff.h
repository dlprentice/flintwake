/**************************************************************************/
/*  agent_flip_diff.h                                                     */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/io/image.h"
#include "core/variant/dictionary.h"

class AgentBridge;

namespace AgentFlipDiff {

Ref<Image> resolve_image(AgentBridge *p_bridge, const String &p_name, String &r_err);
Dictionary compare(const Ref<Image> &p_ref, const Ref<Image> &p_test, const Dictionary &p_args);

} // namespace AgentFlipDiff
