/**************************************************************************/
/*  flintwake_syncval_canary.cpp                                          */
/**************************************************************************/
/*                         This file is part of:                          */
/*                           FLINTWAKE ENGINE                             */
/*                   (MIT fork of Godot Engine 4.8)                       */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "rendering_device_driver_vulkan.h"

#include "core/error/error_pipe.h"

// Deliberate negative-control synchronization hazard canary invoked ONLY via
// --flintwake-syncval-canary. Records vkCmdFillBuffer followed immediately by
// vkCmdCopyBuffer on the same buffer with no pipeline barrier, proving that
// VK_LAYER_KHRONOS_validation synchronization validation actually fires
// SYNC-HAZARD-READ-AFTER-WRITE rather than passing vacuously.
void RenderingDeviceDriverVulkan::run_syncval_canary() {
	if (vk_device == VK_NULL_HANDLE || allocator == nullptr) {
		return;
	}

	uint32_t queue_family = UINT32_MAX;
	VkQueue vk_queue = VK_NULL_HANDLE;
	for (uint32_t f = 0; f < queue_families.size(); f++) {
		if (!queue_families[f].is_empty() && (queue_family_properties[f].queueFlags & (VK_QUEUE_GRAPHICS_BIT | VK_QUEUE_TRANSFER_BIT))) {
			queue_family = f;
			vk_queue = queue_families[f][0].queue;
			break;
		}
	}
	if (queue_family == UINT32_MAX || vk_queue == VK_NULL_HANDLE) {
		return;
	}

	VkBufferCreateInfo buf_ci = {};
	buf_ci.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO;
	buf_ci.size = 256;
	buf_ci.usage = VK_BUFFER_USAGE_TRANSFER_SRC_BIT | VK_BUFFER_USAGE_TRANSFER_DST_BIT;
	buf_ci.sharingMode = VK_SHARING_MODE_EXCLUSIVE;

	VmaAllocationCreateInfo alloc_ci = {};
	alloc_ci.usage = VMA_MEMORY_USAGE_AUTO_PREFER_DEVICE;

	VkBuffer src_buf = VK_NULL_HANDLE;
	VkBuffer dst_buf = VK_NULL_HANDLE;
	VmaAllocation src_alloc = nullptr;
	VmaAllocation dst_alloc = nullptr;

	if (vmaCreateBuffer(allocator, &buf_ci, &alloc_ci, &src_buf, &src_alloc, nullptr) != VK_SUCCESS) {
		return;
	}
	if (vmaCreateBuffer(allocator, &buf_ci, &alloc_ci, &dst_buf, &dst_alloc, nullptr) != VK_SUCCESS) {
		vmaDestroyBuffer(allocator, src_buf, src_alloc);
		return;
	}

	VkCommandPoolCreateInfo pool_ci = {};
	pool_ci.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO;
	pool_ci.queueFamilyIndex = queue_family;
	pool_ci.flags = VK_COMMAND_POOL_CREATE_TRANSIENT_BIT;
	VkCommandPool pool = VK_NULL_HANDLE;

	VkCommandBuffer cmd = VK_NULL_HANDLE;
	bool recorded = false;

	if (vkCreateCommandPool(vk_device, &pool_ci, VKC::get_allocation_callbacks(VK_OBJECT_TYPE_COMMAND_POOL), &pool) == VK_SUCCESS) {
		VkCommandBufferAllocateInfo cb_ai = {};
		cb_ai.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO;
		cb_ai.commandPool = pool;
		cb_ai.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
		cb_ai.commandBufferCount = 1;

		if (vkAllocateCommandBuffers(vk_device, &cb_ai, &cmd) == VK_SUCCESS) {
			VkCommandBufferBeginInfo begin_info = {};
			begin_info.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO;
			begin_info.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
			if (vkBeginCommandBuffer(cmd, &begin_info) == VK_SUCCESS) {
				// Intentional missing barrier between TRANSFER_WRITE (FillBuffer) and TRANSFER_READ (CopyBuffer).
				// Record and discard without submitting so the GPU never executes unsynchronized work;
				// VK_LAYER_KHRONOS_validation sync validation detects intra-command-buffer RAW hazards at record time.
				vkCmdFillBuffer(cmd, src_buf, 0, 256, 0x12345678u);
				VkBufferCopy region = {};
				region.srcOffset = 0;
				region.dstOffset = 0;
				region.size = 256;
				vkCmdCopyBuffer(cmd, src_buf, dst_buf, 1, &region);
				if (vkEndCommandBuffer(cmd) == VK_SUCCESS) {
					recorded = true;
				}
			}
		}
	}

	if (pool != VK_NULL_HANDLE) {
		vkDestroyCommandPool(vk_device, pool, VKC::get_allocation_callbacks(VK_OBJECT_TYPE_COMMAND_POOL));
	}
	vmaDestroyBuffer(allocator, dst_buf, dst_alloc);
	vmaDestroyBuffer(allocator, src_buf, src_alloc);

	if (recorded) {
		ErrorPipe::emit_event("syncval_canary_complete", "info", "\"expected_hazard\":\"SYNC-HAZARD-READ-AFTER-WRITE\"");
	} else {
		ERR_PRINT("Flintwake syncval canary failed to record validation command buffer.");
	}
}
