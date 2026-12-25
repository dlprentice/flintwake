/**************************************************************************/
/*  agent_bridge_hooks.h                                                  */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/error/error_list.h"
#include "core/string/ustring.h"

#include <cstdint>

class Node;

// Thin hooks called by main/main.cpp under #ifdef MODULE_AGENT_BRIDGE_ENABLED
// to minimize upstream Godot rebase surface.
namespace AgentBridgeHooks {

Error configure_cli(const String &p_mcp_socket, bool p_mcp_paused, const String &p_journal_dir);
void set_runtime_config(int p_fixed_fps, bool p_gpu_profile_cli);
void set_edge_clear_callback(void (*p_cb)(bool p_bump_physics, bool p_bump_process));
void bump_input_edge_frames_sync(bool p_bump_physics = true, bool p_bump_process = true);
bool is_physics_step_active();
void on_physics_flush_queries(bool p_pre_flush_active);
void on_physics_step();
int get_configured_fixed_fps();
bool is_gpu_profile_cli_enabled();
void set_sim_physics_phase(uint64_t p_phase);
uint64_t get_sim_physics_phase();
bool is_scene_swap_iteration();
bool consume_pending_physics_phase_sync(uint64_t &r_target_phase);
bool is_active();
bool has_startup_error();
bool wants_empty_scene();
String dump_mcp_schema_json();
Error dump_skills_to_dir(const String &p_dir, String &r_err);
Error validate_shaders(const String &p_target_path);
void emit_validate_shaders_error(const String &p_target_path, const String &p_message);
void on_scene_instantiated(Node *p_root); // Before scripts of the scene can change it.
bool on_pre_iteration(); // Returns true if engine should exit immediately (e.g. SIGTERM / I/O exit).
void on_pre_draw();
void on_post_draw();
void on_shutdown();

} // namespace AgentBridgeHooks
