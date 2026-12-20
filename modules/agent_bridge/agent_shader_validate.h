/**************************************************************************/
/*  agent_shader_validate.h                                               */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/error/error_list.h"
#include "core/string/ustring.h"
#include "core/templates/hash_map.h"

class AgentShaderValidate {
public:
	// Scans p_target_path (empty => "res://") for .gdshader files, validates them headless
	// using ShaderPreprocessor + ShaderLanguage + global uniform checks, streams structured
	// JSONL shader_validation records to --error-fd, prints one JSON summary to stdout,
	// and returns OK iff all scanned shaders pass (and target resolution succeeded).
	static Error run_cli(const String &p_target_path);

	// Emits a structured --error-fd shader_validation event + stdout JSON summary
	// for early CLI errors (empty target, flag conflicts, missing project.godot).
	static void emit_early_error(const String &p_target_path, const String &p_message);

	// Validates a single in-memory .gdshader or .gdshaderinc source string with full
	// res:// #include symlink/junction confinement for asset_reload hot-reload.
	// Optional p_include_overrides supplies staged in-memory .gdshaderinc contents so
	// preflight sees pending edits rather than stale ResourceCache entries.
	static bool validate_source_for_reload(const String &p_res_path, const String &p_code, bool p_is_include, String &r_err_file, int &r_err_line, String &r_err_msg, const HashMap<String, String> *p_include_overrides = nullptr);

	// Extracts direct confined res:// #include targets from shader or include source text.
	static void collect_direct_includes(const String &p_owner_res_path, const String &p_code, Vector<String> &r_includes);
};
