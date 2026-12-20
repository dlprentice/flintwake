/**************************************************************************/
/*  audio_capture_tap.h                                                   */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/error/error_list.h"
#include "core/string/ustring.h"

#include <cstdint>

class AudioCaptureTap {
public:
	struct Status {
		bool configured = false;
		bool active = false;
		String path;
		String format = "pcm16";
		int mix_rate = 0;
		uint32_t channels = 0;
		uint32_t fps = 0;
		uint64_t frames_written = 0;
		uint64_t steps = 0;
		double peak_abs = 0.0;
		double rms = 0.0;
		uint64_t clipped_samples = 0;
		bool truncated = false;
		bool write_error = false;
	};

	static void configure(const String &p_path, int p_mix_rate_override = -1, bool p_float32 = false);
	static void reset();
	static bool is_configured();
	static bool is_active();

	static Error begin(uint32_t p_fps);
	static void step_frame();
	static void end();

	static Status get_status();
};
