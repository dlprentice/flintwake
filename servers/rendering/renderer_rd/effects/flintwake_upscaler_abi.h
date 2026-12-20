/**************************************************************************/
/*  flintwake_upscaler_abi.h                                              */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include <stdbool.h>
#include <stdint.h>
#include <vulkan/vulkan_core.h>

#ifdef __cplusplus
extern "C" {
#endif

#define FLINTWAKE_UPSCALER_ABI_VERSION 1u

// FWUpscalerV1. All pointers are borrowed for the duration of the call except
// the opaque context and extension names, which are owned by the plugin.
// The caller sets struct_size to its buffer capacity in bytes. Check it
// before accessing members. For output structs, write back the byte count
// populated, never exceeding that capacity. Extensions are append-only.
typedef struct FlintwakeUpscalerExtensionsV1 {
	uint32_t struct_size;
	const char *const *instance_names;
	uint32_t instance_count;
	const char *const *device_names;
	uint32_t device_count;
} FlintwakeUpscalerExtensionsV1;

typedef struct FlintwakeUpscalerCreateInfoV1 {
	uint32_t struct_size;
	VkInstance instance;
	VkPhysicalDevice physical_device;
	VkDevice device;
	uint32_t queue_family_index;
	uint32_t frames_in_flight;
	uint32_t internal_width;
	uint32_t internal_height;
	uint32_t target_width;
	uint32_t target_height;
} FlintwakeUpscalerCreateInfoV1;

typedef struct FlintwakeUpscalerImageV1 {
	VkImage image;
	VkImageView view;
	VkFormat format;
} FlintwakeUpscalerImageV1;

// Record compute commands only. Do not submit or end the command buffer.
// The host transitions input views to SHADER_READ_ONLY_OPTIMAL and output to
// GENERAL. Leave these layouts intact. Synchronize plugin-private resources.
// Reactive (color alpha swizzled to red) and exposure may be zero-initialized.
// Velocity is previous UV minus current UV, with (-1, -1) marking invalid
// vectors. Reprojection maps current to previous clip coordinates.
typedef struct FlintwakeUpscalerDispatchV1 {
	uint32_t struct_size;
	uint64_t frame_index; // Zero-based per render buffer, shared by both eyes. Restarts on configure.
	VkCommandBuffer command_buffer;
	FlintwakeUpscalerImageV1 color;
	FlintwakeUpscalerImageV1 depth;
	FlintwakeUpscalerImageV1 velocity;
	FlintwakeUpscalerImageV1 reactive;
	FlintwakeUpscalerImageV1 exposure;
	FlintwakeUpscalerImageV1 output;
	uint32_t internal_width;
	uint32_t internal_height;
	uint32_t target_width;
	uint32_t target_height;
	float jitter_x; // Render pixels. Both components must be finite and in [-1, 1].
	float jitter_y;
	float z_near; // Reverse Z. Near and far are positive distances.
	float z_far;
	float fovy_rad;
	float delta_ms;
	float sharpness;
	bool reset;
	float reprojection[16]; // Column-major.
} FlintwakeUpscalerDispatchV1;

typedef struct FlintwakeUpscalerApiV1 {
	uint32_t struct_size;
	uint32_t abi_version;
	// Optional. Only extensions already enabled at device creation can be used.
	bool (*query_vulkan_extensions)(FlintwakeUpscalerExtensionsV1 *out_extensions);
	// One independent context per view. Return NULL if unsupported.
	void *(*create_context)(const FlintwakeUpscalerCreateInfoV1 *info);
	void (*destroy_context)(void *context);
	// On false, leave the same layouts intact. The host blits this frame
	// and switches the whole view family to a fallback on the next frame.
	bool (*dispatch)(void *context, const FlintwakeUpscalerDispatchV1 *params);
	int32_t (*get_jitter_phase_count)(int32_t render_width, int32_t target_width);
	bool (*get_jitter_offset)(int32_t index, int32_t phase_count, float *out_x, float *out_y);
} FlintwakeUpscalerApiV1;

typedef FlintwakeUpscalerApiV1 FWUpscalerV1;

// Export this symbol with C linkage. Reject unknown versions or insufficient capacity before writing.
bool flintwake_upscaler_get_api(uint32_t abi_version, FlintwakeUpscalerApiV1 *out_api);

#ifdef __cplusplus
}
#endif
