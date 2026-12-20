/**************************************************************************/
/*  rendering_device_memory_budget.h                                      */
/**************************************************************************/
/*                         This file is part of:                          */
/*                           FLINTWAKE ENGINE                             */
/*                   (MIT fork of Godot Engine 4.8)                       */
/**************************************************************************/
/* Copyright (c) 2014-present Godot Engine contributors (see AUTHORS.md). */
/* Copyright (c) 2007-2014 Juan Linietsky, Ariel Manzur.                  */
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/*                                                                        */
/* Permission is hereby granted, free of charge, to any person obtaining  */
/* a copy of this software and associated documentation files (the        */
/* "Software"), to deal in the Software without restriction, including    */
/* without limitation the rights to use, copy, modify, merge, publish,    */
/* distribute, sublicense, and/or sell copies of the Software, and to     */
/* permit persons to whom the Software is furnished to do so, subject to  */
/* the following conditions:                                              */
/*                                                                        */
/* The above copyright notice and this permission notice shall be         */
/* included in all copies or substantial portions of the Software.        */
/*                                                                        */
/* THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,        */
/* EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF     */
/* MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. */
/* IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY   */
/* CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT,   */
/* TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE      */
/* SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.                 */
/**************************************************************************/

#pragma once

#include <cstdint>
#include <mutex>

// Internal Flintwake VRAM budget & adaptive residency controller.
// Deliberately NOT a GDCLASS so stock Godot 4.x ClassDB / C# API hashes remain untouched.

constexpr uint32_t FLINTWAKE_MAX_MEMORY_HEAPS = 16;

struct FlintwakeMemoryHeapBudget {
	uint32_t heap_index = 0;
	bool device_local = false;
	bool host_visible = false;
	bool estimated = true;
	uint64_t size_bytes = 0;
	uint64_t budget_bytes = 0;
	uint64_t usage_bytes = 0;
	uint64_t allocation_bytes = 0;
	uint64_t block_bytes = 0;
	uint32_t allocation_count = 0;
	uint32_t block_count = 0;
};

struct FlintwakeMemoryBudgetSnapshot {
	bool supported = false; // True when backed by live VK_EXT_memory_budget.
	bool is_uma = false; // True on integrated/software GPUs sharing system RAM.
	uint32_t heap_count = 0;
	uint64_t timestamp_usec = 0;
	uint64_t device_local_spill_count = 0;
	uint64_t device_local_spill_bytes = 0;
	FlintwakeMemoryHeapBudget heaps[FLINTWAKE_MAX_MEMORY_HEAPS] = {};
};

enum FlintwakeMemoryPressureState : uint8_t {
	FLINTWAKE_MEMORY_PRESSURE_NORMAL = 0,
	FLINTWAKE_MEMORY_PRESSURE_HIGH = 1,
	FLINTWAKE_MEMORY_PRESSURE_CRITICAL = 2,
};

struct FlintwakeMemoryBudgetStatus {
	FlintwakeMemoryBudgetSnapshot snapshot;
	bool adaptive_enabled = true;
	bool telemetry_enabled = true;
	float target_ratio = 0.82f;
	float quality_scale = 1.0f;
	float high_watermark = 0.85f;
	float low_watermark = 0.78f;
	FlintwakeMemoryPressureState pressure = FLINTWAKE_MEMORY_PRESSURE_NORMAL;
	int32_t primary_heap_index = -1;
	double primary_usage_ratio = 0.0;
	uint64_t effective_budget_bytes = 0;
	uint64_t target_stream_budget_bytes = UINT64_MAX;
	uint64_t pending_free_bytes = 0;
	uint64_t streamed_texture_bytes = 0;
	uint64_t oom_events = 0;
	uint64_t oom_recovered = 0;
	uint64_t pressure_transitions = 0;
};

class RenderingDeviceMemoryBudget {
public:
	typedef void (*PressureCallback)(uint64_t p_allowed_stream_bytes, FlintwakeMemoryPressureState p_state, void *p_userdata);

private:
	mutable std::mutex state_mutex;
	// Serializes pressure callback invocation with registration/unregistration.
	// Lock order whenever both are taken: callback_mutex -> state_mutex.
	std::mutex callback_mutex;
	FlintwakeMemoryBudgetStatus status;
	uint64_t last_state_change_usec = 0;
	uint64_t last_oom_usec = 0;
	uint64_t last_seen_spill_count = 0;
	uint64_t last_notified_stream_mb = UINT64_MAX;
	FlintwakeMemoryPressureState last_notified_pressure = FLINTWAKE_MEMORY_PRESSURE_NORMAL;
	bool has_notified = false;

	PressureCallback pressure_callback = nullptr;
	void *pressure_userdata = nullptr;

	static constexpr uint64_t HIGH_COOLDOWN_USEC = 1500000ULL; // 1.5s hold before relaxing HIGH -> NORMAL.
	static constexpr uint64_t CRITICAL_COOLDOWN_USEC = 3000000ULL; // 3.0s hold before relaxing CRITICAL -> HIGH.
	static constexpr uint64_t SMALL_BAR_HEAP_THRESHOLD = 256ULL * 1024ULL * 1024ULL;

	void _publish_latest_to_listener();
	static uint64_t _compute_effective_heap_budget(const FlintwakeMemoryHeapBudget &p_heap, bool p_supported, bool p_is_uma);

public:
	void configure(bool p_adaptive_enabled, bool p_telemetry_enabled, float p_target_ratio, float p_quality_scale);
	void update(const FlintwakeMemoryBudgetSnapshot &p_snapshot, uint64_t p_pending_free_bytes, uint64_t p_streamed_bytes, uint64_t p_now_usec);
	void notify_allocation_failed(uint64_t p_now_usec, const char *p_kind, uint64_t p_requested_bytes);
	void notify_allocation_recovered(const char *p_kind, uint64_t p_requested_bytes);
	void set_pressure_callback(PressureCallback p_callback, void *p_userdata);
	FlintwakeMemoryBudgetStatus get_status() const;

	static const char *pressure_state_name(FlintwakeMemoryPressureState p_state);
};

struct FlintwakePsoTelemetryStats {
	bool enabled = false;
	bool feedback_ext_supported = false;
	uint64_t graphics_count = 0;
	uint64_t compute_count = 0;
	uint64_t total_wall_us = 0;
	uint64_t max_wall_us = 0;
	uint64_t cache_hits = 0;
	uint64_t cache_misses = 0;
};
