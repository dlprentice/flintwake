/**************************************************************************/
/*  agent_commands.h                                                      */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/string/ustring.h"
#include "core/variant/array.h"
#include "core/variant/dictionary.h"
#include "core/variant/variant.h"

class Object;
class Node;
class SceneTree;
class AgentBridge;
class AgentJournal;

namespace AgentCommands {

// Single source of truth for the MCP tool catalog (CI-enforced <=23 tools, <=3,000 schema tokens).
Array build_tools_list_array();
String build_tools_list_json();
bool is_known_tool(const String &p_name);
bool is_io_thread_tool(const String &p_name);

// Executed directly on the I/O thread (works even if main thread is blocked).
Dictionary execute_io_thread_tool(const String &p_name, const Dictionary &p_args, bool &r_is_error);

// Executed on the main thread inside AgentBridge::on_pre_iteration().
Dictionary execute_main_thread_tool(AgentBridge *p_bridge, SceneTree *p_tree, const String &p_name, const Dictionary &p_args, bool &r_is_error);

// Compact Variant <-> JSON conversion helpers (shared by commands & 1C extensions).
Variant variant_to_compact_json(const Variant &p_val, bool *r_cut = nullptr); // `r_cut`: whether entries were left out.
bool json_to_variant_for_property(const Variant &p_json, const PropertyInfo &p_pi, const AgentJournal *p_journal, Variant &r_out, String &r_err);

// Default structural scene lint (can be augmented/replaced by Milestone 1C 3D clipping/UV provider).
Dictionary default_structural_lint(SceneTree *p_tree, const Dictionary &p_args);

} // namespace AgentCommands
