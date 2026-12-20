/**************************************************************************/
/*  agent_skills.h                                                        */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/error/error_list.h"
#include "core/string/ustring.h"

namespace AgentSkills {

// Generates live-introspected Flintwake agent skills (SKILL.md, tools_reference.md,
// classdb_summary.json) directly from ClassDB and the AgentCommands registry into p_dir.
Error dump_to_dir(const String &p_dir, String &r_err);

} // namespace AgentSkills
