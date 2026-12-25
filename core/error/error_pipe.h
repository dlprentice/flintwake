/**************************************************************************/
/*  error_pipe.h                                                          */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/error/error_list.h"
#include "core/error/error_macros.h"
#include "core/object/ref_counted.h"
#include "core/object/script_backtrace.h"
#include "core/templates/vector.h"

class String;

class ErrorPipe {
public:
	struct Counts {
		uint64_t errors = 0;
		uint64_t warnings = 0;
		uint64_t shader_errors = 0;
		uint64_t active_shader_errors = 0;
		uint64_t script_errors = 0;
		uint64_t printerrs = 0;
		uint64_t dropped_errors = 0;
		uint64_t dropped_telemetry = 0;
	};

	static Error initialize(int p_fd);
	static void shutdown();
	static bool is_enabled();

	// In-process bounded error ring buffer (independent of --error-fd, thread-safe).
	static void set_ring_enabled(bool p_enabled);
	static bool is_ring_enabled();
	static void tail_ring(uint64_t p_since_seq, uint32_t p_max, Vector<String> &r_lines, uint64_t &r_next_seq, uint64_t &r_dropped_gap, bool p_clear = false);
	static Counts get_counts();
	static void set_fail_on_error(bool p_enabled);
	static uint64_t errors_requiring_failure();
	// Returns the old count, so that it can be added again if the scene doesn't change after all.
	static uint64_t reset_active_shader_errors();
	static void add_active_shader_errors(uint64_t p_count);
	// Unlike a parser diagnostic, this failure belongs to a live shader. A successful
	// recompile or destruction resolves only that shader, even across scene changes.
	static void report_shader_rejection(const String &p_path, const String &p_message);
	static void resolve_shader_rejection();

	static void emit_error(const char *p_function, const char *p_file, int p_line,
			const char *p_error, const char *p_message, ErrorHandlerType p_type,
			const Vector<Ref<ScriptBacktrace>> &p_backtraces, bool p_live_shader = false);
	static void emit_printerr(const String &p_string);

	// FD-only structured telemetry lane: writes directly to --error-fd with its own
	// monotonic "eseq" without acquiring the error ring mutex or evicting errors_tail.
	static void emit_event(const char *p_type, const char *p_level, const char *p_fields_json = nullptr);
	static void emit_run_summary(int p_exit_code, bool p_clean_shutdown, uint64_t p_frame_override = UINT64_MAX);
	// Best effort before a forced C# exit. No engine singletons, blocking locks or thread joins.
	static void request_watchdog_summary(int p_exit_code, uint64_t p_frame);
	static String json_escape(const String &p_str, size_t p_max_input_bytes = 1024);

	static void set_headless_alerts_suppressed(bool p_suppressed);
	static bool is_headless_alerts_suppressed();
	static void begin_teardown_singletons();
};
