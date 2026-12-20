/**************************************************************************/
/*  rendering_device_memory_budget.cpp                                    */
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

#include "rendering_device_memory_budget.h"

#include "core/error/error_pipe.h"
#include "core/math/math_funcs.h"

#include <cstdio>

void RenderingDeviceMemoryBudget::configure(bool p_adaptive_enabled, bool p_telemetry_enabled, float p_target_ratio, float p_quality_scale) {
	bool publish_unlimited = false;
	{
		std::lock_guard<std::mutex> lock(state_mutex);
		const bool was_adaptive = status.adaptive_enabled;
		status.adaptive_enabled = p_adaptive_enabled;
		status.telemetry_enabled = p_telemetry_enabled;
		status.target_ratio = CLAMP(p_target_ratio, 0.50f, 0.92f);
		status.quality_scale = CLAMP(p_quality_scale, 0.25f, 1.25f);
		status.high_watermark = CLAMP(MAX(status.target_ratio + 0.04f, 0.86f), 0.72f, 0.90f);
		status.low_watermark = CLAMP(status.high_watermark - 0.08f, 0.55f, status.high_watermark - 0.04f);
		if (!p_adaptive_enabled && was_adaptive) {
			status.target_stream_budget_bytes = UINT64_MAX;
			publish_unlimited = true;
		}
	}
	if (publish_unlimited) {
		_publish_latest_to_listener();
	}
}

uint64_t RenderingDeviceMemoryBudget::_compute_effective_heap_budget(const FlintwakeMemoryHeapBudget &p_heap, bool p_supported, bool p_is_uma) {
	if (p_supported && !p_heap.estimated && p_heap.budget_bytes > 0) {
		return MIN(p_heap.budget_bytes, p_heap.size_bytes > 0 ? p_heap.size_bytes : p_heap.budget_bytes);
	}
	// Fallback when VK_EXT_memory_budget is unavailable:
	// Derive once from raw heap size rather than double-discounting VMA's 80% heuristic.
	if (p_heap.size_bytes > 0) {
		if (p_is_uma) {
			return (p_heap.size_bytes * 60ULL) / 100ULL;
		}
		return (p_heap.size_bytes * 80ULL) / 100ULL;
	}
	return p_heap.budget_bytes;
}

void RenderingDeviceMemoryBudget::_publish_latest_to_listener() {
	// Serialize all listener deliveries (including unregister) and always deliver the latest
	// committed state so an older thread can never overwrite a newer CRITICAL cap or race teardown.
	std::lock_guard<std::mutex> cb_lock(callback_mutex);
	PressureCallback cb = nullptr;
	void *ud = nullptr;
	uint64_t stream_bytes = UINT64_MAX;
	FlintwakeMemoryPressureState state = FLINTWAKE_MEMORY_PRESSURE_NORMAL;
	{
		std::lock_guard<std::mutex> lock(state_mutex);
		cb = pressure_callback;
		ud = pressure_userdata;
		stream_bytes = status.target_stream_budget_bytes;
		state = status.pressure;
	}
	if (cb) {
		cb(stream_bytes, state, ud);
	}
}

void RenderingDeviceMemoryBudget::update(const FlintwakeMemoryBudgetSnapshot &p_snapshot, uint64_t p_pending_free_bytes, uint64_t p_streamed_bytes, uint64_t p_now_usec) {
	bool should_notify = false;
	bool emit_transition_event = false;
	FlintwakeMemoryPressureState prev_state_for_event = FLINTWAKE_MEMORY_PRESSURE_NORMAL;
	FlintwakeMemoryPressureState new_state_for_event = FLINTWAKE_MEMORY_PRESSURE_NORMAL;
	double ratio_for_event = 0.0;
	uint64_t budget_for_event = 0;
	uint64_t spill_bytes_for_event = 0;
	uint64_t stream_bytes_for_event = UINT64_MAX;

	{
		std::lock_guard<std::mutex> lock(state_mutex);
		status.snapshot = p_snapshot;
		status.pending_free_bytes = p_pending_free_bytes;
		status.streamed_texture_bytes = p_streamed_bytes;

		if (!status.telemetry_enabled && !status.adaptive_enabled) {
			status.target_stream_budget_bytes = UINT64_MAX;
			return;
		}

		if (p_snapshot.heap_count == 0) {
			status.primary_heap_index = -1;
			status.primary_usage_ratio = 0.0;
			status.effective_budget_bytes = 0;
			status.target_stream_budget_bytes = UINT64_MAX;
			return;
		}

		// Deterministic multi-pass primary heap selection (independent of Vulkan enumeration order):
		// 1) Discrete GPUs: largest dedicated VRAM heap (>256 MiB) if at least half as large as largest device-local heap.
		// 2) Largest device-local heap (>256 MiB, e.g. ReBAR or UMA).
		// 3) Largest device-local heap of any size.
		// 4) Largest heap overall.
		const uint32_t heap_n = MIN(p_snapshot.heap_count, FLINTWAKE_MAX_MEMORY_HEAPS);
		int32_t largest_dedicated = -1;
		int32_t largest_dev_local_big = -1;
		int32_t largest_dev_local = -1;
		int32_t largest_any = 0;
		for (uint32_t i = 0; i < heap_n; i++) {
			const FlintwakeMemoryHeapBudget &h = p_snapshot.heaps[i];
			if (h.size_bytes > p_snapshot.heaps[largest_any].size_bytes) {
				largest_any = int32_t(i);
			}
			if (!h.device_local) {
				continue;
			}
			if (largest_dev_local < 0 || h.size_bytes > p_snapshot.heaps[largest_dev_local].size_bytes) {
				largest_dev_local = int32_t(i);
			}
			if (h.size_bytes > SMALL_BAR_HEAP_THRESHOLD) {
				if (largest_dev_local_big < 0 || h.size_bytes > p_snapshot.heaps[largest_dev_local_big].size_bytes) {
					largest_dev_local_big = int32_t(i);
				}
				if (!p_snapshot.is_uma && !h.host_visible) {
					if (largest_dedicated < 0 || h.size_bytes > p_snapshot.heaps[largest_dedicated].size_bytes) {
						largest_dedicated = int32_t(i);
					}
				}
			}
		}
		int32_t primary_idx = largest_any;
		if (largest_dev_local_big >= 0) {
			primary_idx = largest_dev_local_big;
			if (largest_dedicated >= 0 && p_snapshot.heaps[largest_dedicated].size_bytes >= p_snapshot.heaps[largest_dev_local_big].size_bytes / 2ULL) {
				primary_idx = largest_dedicated;
			}
		} else if (largest_dev_local >= 0) {
			primary_idx = largest_dev_local;
		}

		status.primary_heap_index = primary_idx;
		const FlintwakeMemoryHeapBudget &primary = p_snapshot.heaps[primary_idx];
		const uint64_t primary_budget = _compute_effective_heap_budget(primary, p_snapshot.supported, p_snapshot.is_uma);
		status.effective_budget_bytes = primary_budget;

		// Compute worst pressure ratio across significant device-local heaps (ignoring small <=256 MiB BAR heaps
		// unless the primary heap itself is <=256 MiB). Use consistent effective ratio (net of device-local
		// pending frees) for both entering and leaving HIGH to prevent churn oscillation.
		double worst_raw_ratio = 0.0;
		double worst_effective_ratio = 0.0;
		for (uint32_t i = 0; i < heap_n; i++) {
			const FlintwakeMemoryHeapBudget &h = p_snapshot.heaps[i];
			const bool include_heap = (int32_t(i) == primary_idx) || (h.device_local && h.size_bytes > SMALL_BAR_HEAP_THRESHOLD);
			if (!include_heap) {
				continue;
			}
			const uint64_t eff_budget = _compute_effective_heap_budget(h, p_snapshot.supported, p_snapshot.is_uma);
			if (eff_budget == 0) {
				continue;
			}
			const double raw_r = double(h.usage_bytes) / double(eff_budget);
			uint64_t eff_usage = h.usage_bytes;
			if (int32_t(i) == primary_idx) {
				eff_usage = (h.usage_bytes > p_pending_free_bytes) ? (h.usage_bytes - p_pending_free_bytes) : 0;
			}
			const double eff_r = double(eff_usage) / double(eff_budget);
			if (raw_r > worst_raw_ratio) {
				worst_raw_ratio = raw_r;
			}
			if (eff_r > worst_effective_ratio) {
				worst_effective_ratio = eff_r;
			}
		}
		status.primary_usage_ratio = worst_raw_ratio;

		// Hysteresis state machine.
		const double critical_threshold = 0.92;
		const double critical_recover_threshold = 0.88;
		const FlintwakeMemoryPressureState prev_state = status.pressure;
		FlintwakeMemoryPressureState next_state = prev_state;
		const bool new_spill = !p_snapshot.is_uma && p_snapshot.device_local_spill_count > last_seen_spill_count;
		if (new_spill) {
			last_seen_spill_count = p_snapshot.device_local_spill_count;
		}

		if (worst_raw_ratio >= critical_threshold || new_spill) {
			next_state = FLINTWAKE_MEMORY_PRESSURE_CRITICAL;
			if (prev_state != FLINTWAKE_MEMORY_PRESSURE_CRITICAL) {
				last_state_change_usec = p_now_usec;
			}
			if (new_spill) {
				last_oom_usec = p_now_usec;
			}
		} else if (prev_state == FLINTWAKE_MEMORY_PRESSURE_CRITICAL) {
			const bool oom_cooled = (p_now_usec >= last_oom_usec) && ((p_now_usec - last_oom_usec) >= CRITICAL_COOLDOWN_USEC);
			const bool state_cooled = (p_now_usec >= last_state_change_usec) && ((p_now_usec - last_state_change_usec) >= CRITICAL_COOLDOWN_USEC);
			if (oom_cooled && state_cooled && worst_effective_ratio <= critical_recover_threshold) {
				next_state = FLINTWAKE_MEMORY_PRESSURE_HIGH;
				last_state_change_usec = p_now_usec;
			}
		} else if (worst_effective_ratio >= double(status.high_watermark)) {
			next_state = FLINTWAKE_MEMORY_PRESSURE_HIGH;
			if (prev_state != FLINTWAKE_MEMORY_PRESSURE_HIGH) {
				last_state_change_usec = p_now_usec;
			}
		} else if (prev_state == FLINTWAKE_MEMORY_PRESSURE_HIGH) {
			const bool cooled = (p_now_usec >= last_state_change_usec) && ((p_now_usec - last_state_change_usec) >= HIGH_COOLDOWN_USEC);
			if (cooled && worst_effective_ratio <= double(status.low_watermark)) {
				next_state = FLINTWAKE_MEMORY_PRESSURE_NORMAL;
				last_state_change_usec = p_now_usec;
			}
		}
		if (next_state != prev_state) {
			status.pressure_transitions++;
			emit_transition_event = true;
			prev_state_for_event = prev_state;
			new_state_for_event = next_state;
			ratio_for_event = worst_raw_ratio;
			budget_for_event = primary_budget;
			spill_bytes_for_event = p_snapshot.device_local_spill_bytes;
		}
		status.pressure = next_state;

		// Compute adaptive TextureStreaming byte budget.
		if (!status.adaptive_enabled || primary_budget == 0) {
			status.target_stream_budget_bytes = UINT64_MAX;
		} else if (status.pressure == FLINTWAKE_MEMORY_PRESSURE_CRITICAL) {
			status.target_stream_budget_bytes = 0;
		} else {
			double scaled_ratio = 0.0;
			if (p_snapshot.supported && !primary.estimated) {
				scaled_ratio = CLAMP(double(status.target_ratio) * double(status.quality_scale), 0.25, 0.85);
			} else {
				// Keep fallback target comfortably below high_watermark (accounting for streaming's +5% deadband)
				// while avoiding double-discounting the 80% discrete / 60% UMA effective budget.
				scaled_ratio = CLAMP(0.84 * double(status.quality_scale), 0.30, double(status.high_watermark) - 0.02);
			}
			if (status.pressure == FLINTWAKE_MEMORY_PRESSURE_HIGH) {
				scaled_ratio = MIN(scaled_ratio, double(status.low_watermark));
			}

			const uint64_t target_total = uint64_t(double(primary_budget) * scaled_ratio);
			const uint64_t transient_headroom = MIN(uint64_t(256ULL * 1024ULL * 1024ULL), primary_budget / 12ULL);
			const uint64_t primary_eff_usage = (primary.usage_bytes > p_pending_free_bytes) ? (primary.usage_bytes - p_pending_free_bytes) : 0;
			const uint64_t non_streamed = (primary_eff_usage > p_streamed_bytes) ? (primary_eff_usage - p_streamed_bytes) : 0;
			const uint64_t reserved = non_streamed + transient_headroom;
			status.target_stream_budget_bytes = (target_total > reserved) ? (target_total - reserved) : 0;
		}
		if (emit_transition_event) {
			stream_bytes_for_event = status.target_stream_budget_bytes;
		}

		// Notify listener only on state transition or meaningful (>= 16 MiB / zero / inactive) change.
		if (pressure_callback) {
			const uint64_t new_mb = (status.target_stream_budget_bytes == UINT64_MAX) ? UINT64_MAX : (status.target_stream_budget_bytes / (1024ULL * 1024ULL));
			const bool state_changed = !has_notified || (status.pressure != last_notified_pressure);
			const bool mode_changed = (new_mb == UINT64_MAX) != (last_notified_stream_mb == UINT64_MAX) || (new_mb == 0) != (last_notified_stream_mb == 0);
			const bool delta_significant = !mode_changed && (new_mb != UINT64_MAX) &&
					((new_mb > last_notified_stream_mb ? (new_mb - last_notified_stream_mb) : (last_notified_stream_mb - new_mb)) >= 16ULL);
			if (state_changed || mode_changed || delta_significant) {
				last_notified_stream_mb = new_mb;
				last_notified_pressure = status.pressure;
				has_notified = true;
				should_notify = true;
			}
		}
	}

	if (emit_transition_event && ErrorPipe::is_enabled()) {
		char buf[320];
		const long long stream_mb = (stream_bytes_for_event == UINT64_MAX) ? -1LL : static_cast<long long>(stream_bytes_for_event / (1024ULL * 1024ULL));
		std::snprintf(buf, sizeof(buf),
				"\"from\":\"%s\",\"to\":\"%s\",\"usage_ratio\":%.4f,\"effective_budget_bytes\":%llu,\"spill_bytes\":%llu,\"target_stream_mb\":%lld",
				pressure_state_name(prev_state_for_event),
				pressure_state_name(new_state_for_event),
				ratio_for_event,
				static_cast<unsigned long long>(budget_for_event),
				static_cast<unsigned long long>(spill_bytes_for_event),
				stream_mb);
		const char *lvl = (new_state_for_event == FLINTWAKE_MEMORY_PRESSURE_NORMAL) ? "info" : "warning";
		ErrorPipe::emit_event("vram_pressure", lvl, buf);
	}

	if (should_notify) {
		_publish_latest_to_listener();
	}
}

void RenderingDeviceMemoryBudget::notify_allocation_failed(uint64_t p_now_usec, const char *p_kind, uint64_t p_requested_bytes) {
	bool should_notify = false;
	{
		std::lock_guard<std::mutex> lock(state_mutex);
		status.oom_events++;
		last_oom_usec = p_now_usec;
		last_state_change_usec = p_now_usec;
		if (status.pressure != FLINTWAKE_MEMORY_PRESSURE_CRITICAL) {
			status.pressure_transitions++;
		}
		status.pressure = FLINTWAKE_MEMORY_PRESSURE_CRITICAL;
		if (status.adaptive_enabled) {
			status.target_stream_budget_bytes = 0;
		}
		if (pressure_callback && status.adaptive_enabled) {
			last_notified_stream_mb = 0;
			last_notified_pressure = FLINTWAKE_MEMORY_PRESSURE_CRITICAL;
			has_notified = true;
			should_notify = true;
		}
	}
	if (ErrorPipe::is_enabled()) {
		char buf[256];
		std::snprintf(buf, sizeof(buf), "\"kind\":\"%s\",\"requested_bytes\":%llu,\"recovered\":false",
				p_kind ? p_kind : "unknown",
				static_cast<unsigned long long>(p_requested_bytes));
		ErrorPipe::emit_event("vram_alloc_failure", "warning", buf);
	}
	if (should_notify) {
		_publish_latest_to_listener();
	}
}

void RenderingDeviceMemoryBudget::notify_allocation_recovered(const char *p_kind, uint64_t p_requested_bytes) {
	{
		std::lock_guard<std::mutex> lock(state_mutex);
		status.oom_recovered++;
	}
	if (ErrorPipe::is_enabled()) {
		char buf[256];
		std::snprintf(buf, sizeof(buf), "\"kind\":\"%s\",\"requested_bytes\":%llu,\"recovered\":true",
				p_kind ? p_kind : "unknown",
				static_cast<unsigned long long>(p_requested_bytes));
		ErrorPipe::emit_event("vram_alloc_failure", "info", buf);
	}
}

void RenderingDeviceMemoryBudget::set_pressure_callback(PressureCallback p_callback, void *p_userdata) {
	// Acquire callback_mutex so unregistering waits for any in-flight callback to complete.
	std::lock_guard<std::mutex> cb_lock(callback_mutex);
	uint64_t stream_bytes = UINT64_MAX;
	FlintwakeMemoryPressureState state = FLINTWAKE_MEMORY_PRESSURE_NORMAL;
	bool should_notify = false;
	{
		std::lock_guard<std::mutex> lock(state_mutex);
		pressure_callback = p_callback;
		pressure_userdata = p_userdata;
		has_notified = false;
		if (pressure_callback && status.snapshot.heap_count > 0) {
			stream_bytes = status.target_stream_budget_bytes;
			state = status.pressure;
			last_notified_stream_mb = (stream_bytes == UINT64_MAX) ? UINT64_MAX : (stream_bytes / (1024ULL * 1024ULL));
			last_notified_pressure = state;
			has_notified = true;
			should_notify = true;
		}
	}
	if (should_notify && p_callback) {
		p_callback(stream_bytes, state, p_userdata);
	}
}

FlintwakeMemoryBudgetStatus RenderingDeviceMemoryBudget::get_status() const {
	std::lock_guard<std::mutex> lock(state_mutex);
	return status;
}

const char *RenderingDeviceMemoryBudget::pressure_state_name(FlintwakeMemoryPressureState p_state) {
	switch (p_state) {
		case FLINTWAKE_MEMORY_PRESSURE_NORMAL:
			return "normal";
		case FLINTWAKE_MEMORY_PRESSURE_HIGH:
			return "pressure";
		case FLINTWAKE_MEMORY_PRESSURE_CRITICAL:
			return "critical";
	}
	return "normal";
}
