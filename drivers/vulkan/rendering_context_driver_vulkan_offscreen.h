/**************************************************************************/
/*  rendering_context_driver_vulkan_offscreen.h                           */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#ifdef VULKAN_ENABLED

#include "drivers/vulkan/rendering_context_driver_vulkan.h"

class RenderingContextDriverVulkanOffscreen : public RenderingContextDriverVulkan {
private:
	virtual const char *_get_platform_surface_extension() const override final { return nullptr; }

public:
	struct WindowPlatformData {
		uint32_t width = 1280;
		uint32_t height = 720;
	};

	virtual bool is_offscreen() const override final { return true; }
	virtual SurfaceID surface_create(const void *p_platform_data) override final;
};

#endif // VULKAN_ENABLED
