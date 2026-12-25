/**************************************************************************/
/*  shutdown_progress.h                                                   */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include <atomic>
#include <chrono>
#include <cstdint>

// A stopped script thread may be holding a lock needed by the main thread.
// Time one step at a time. The clock must outlive the engine singletons.
class ShutdownProgress {
	static inline std::atomic<int64_t> last_step_usec{ 0 };

	static int64_t now_usec() {
		return std::chrono::duration_cast<std::chrono::microseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
	}

public:
	static void advance() {
		last_step_usec.store(now_usec(), std::memory_order_relaxed);
	}

	static int64_t idle_usec() {
		const int64_t last = last_step_usec.load(std::memory_order_relaxed);
		return now_usec() - last;
	}
};
