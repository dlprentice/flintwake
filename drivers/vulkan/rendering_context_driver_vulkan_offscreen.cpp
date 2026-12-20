/**************************************************************************/
/*  rendering_context_driver_vulkan_offscreen.cpp                         */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#ifdef VULKAN_ENABLED

#include "rendering_context_driver_vulkan_offscreen.h"

RenderingContextDriver::SurfaceID RenderingContextDriverVulkanOffscreen::surface_create(const void *p_platform_data) {
	const WindowPlatformData *data = static_cast<const WindowPlatformData *>(p_platform_data);
	Surface *surface = memnew(Surface);
	surface->vk_surface = VK_NULL_HANDLE;
	surface->width = data ? MAX(1u, data->width) : 1280u;
	surface->height = data ? MAX(1u, data->height) : 720u;
	surface->vsync_mode = DisplayServerEnums::VSYNC_DISABLED;
	surface->needs_resize = true;
	surface->is_offscreen = true;
	return SurfaceID(surface);
}

#endif // VULKAN_ENABLED
