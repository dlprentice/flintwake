/**************************************************************************/
/*  display_server_offscreen.cpp                                          */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#if defined(RD_ENABLED) && defined(VULKAN_ENABLED)

#include "display_server_offscreen.h"

#include "core/os/thread.h"
#include "drivers/vulkan/rendering_context_driver_vulkan_offscreen.h"
#include "servers/rendering/renderer_rd/renderer_compositor_rd.h"
#include "servers/rendering/rendering_device.h"
#include "servers/rendering/rendering_server.h"

Vector<String> DisplayServerOffscreen::get_rendering_drivers_func() {
	Vector<String> drivers;
	drivers.push_back("vulkan");
	return drivers;
}

DisplayServer *DisplayServerOffscreen::create_func(const String &p_rendering_driver, DisplayServerEnums::WindowMode p_mode, DisplayServerEnums::VSyncMode p_vsync_mode, uint32_t p_flags, const Vector2i *p_position, const Vector2i &p_resolution, int p_screen, DisplayServerEnums::Context p_context, int64_t p_parent_window, Error &r_error) {
	DisplayServerOffscreen *ds = memnew(DisplayServerOffscreen(p_rendering_driver, p_resolution, r_error));
	if (r_error != OK) {
		memdelete(ds);
		return nullptr;
	}
	return ds;
}

void DisplayServerOffscreen::register_offscreen_driver() {
	register_create_function("offscreen", create_func, get_rendering_drivers_func);
}

Vector<DisplayServerEnums::WindowID> DisplayServerOffscreen::get_window_list() const {
	Vector<DisplayServerEnums::WindowID> list;
	list.push_back(DisplayServerEnums::MAIN_WINDOW_ID);
	return list;
}

void DisplayServerOffscreen::window_attach_instance_id(ObjectID p_instance, DisplayServerEnums::WindowID p_window) {
	if (p_window == DisplayServerEnums::MAIN_WINDOW_ID) {
		main_window_instance_id = p_instance;
	}
}

ObjectID DisplayServerOffscreen::window_get_attached_instance_id(DisplayServerEnums::WindowID p_window) const {
	return p_window == DisplayServerEnums::MAIN_WINDOW_ID ? main_window_instance_id : ObjectID();
}

void DisplayServerOffscreen::window_set_size(const Size2i p_size, DisplayServerEnums::WindowID p_window) {
	if (p_window != DisplayServerEnums::MAIN_WINDOW_ID) {
		return;
	}
	Size2i clamped(MAX(1, p_size.x), MAX(1, p_size.y));
	if (clamped == size) {
		return;
	}
	size = clamped;
	if (rendering_context) {
		if (RenderingServer::get_singleton() && Thread::is_main_thread()) {
			RenderingServer::get_singleton()->sync();
		}
		rendering_context->window_set_size(DisplayServerEnums::MAIN_WINDOW_ID, static_cast<uint32_t>(size.x), static_cast<uint32_t>(size.y));
	}
	if (rect_changed_callback.is_valid()) {
		rect_changed_callback.call(Rect2i(Point2i(), size));
	}
}

DisplayServerOffscreen::DisplayServerOffscreen(const String &p_rendering_driver, const Vector2i &p_resolution, Error &r_error) {
	r_error = OK;
	size = Vector2i(MAX(1, p_resolution.x), MAX(1, p_resolution.y));

	if (p_rendering_driver != "vulkan") {
		r_error = ERR_UNAVAILABLE;
		ERR_FAIL_MSG(vformat("DisplayServerOffscreen only supports the 'vulkan' rendering driver (got '%s').", p_rendering_driver));
	}

	rendering_context = memnew(RenderingContextDriverVulkanOffscreen);
	Error err = rendering_context->initialize();
	if (err != OK) {
		memdelete(rendering_context);
		rendering_context = nullptr;
		r_error = err;
		ERR_FAIL_MSG("DisplayServerOffscreen: failed to initialize offscreen Vulkan rendering context.");
	}

	RenderingContextDriverVulkanOffscreen::WindowPlatformData platform_data;
	platform_data.width = static_cast<uint32_t>(size.x);
	platform_data.height = static_cast<uint32_t>(size.y);

	err = rendering_context->window_create(DisplayServerEnums::MAIN_WINDOW_ID, &platform_data);
	if (err != OK) {
		memdelete(rendering_context);
		rendering_context = nullptr;
		r_error = err;
		ERR_FAIL_MSG("DisplayServerOffscreen: failed to create offscreen main surface.");
	}

	rendering_device = memnew(RenderingDevice);
	err = rendering_device->initialize(rendering_context, DisplayServerEnums::MAIN_WINDOW_ID);
	if (err != OK) {
		rendering_context->window_destroy(DisplayServerEnums::MAIN_WINDOW_ID);
		memdelete(rendering_device);
		rendering_device = nullptr;
		memdelete(rendering_context);
		rendering_context = nullptr;
		r_error = err;
		ERR_FAIL_MSG("DisplayServerOffscreen: failed to initialize Vulkan RenderingDevice.");
	}

	err = rendering_device->screen_create(DisplayServerEnums::MAIN_WINDOW_ID);
	if (err != OK) {
		memdelete(rendering_device);
		rendering_device = nullptr;
		rendering_context->window_destroy(DisplayServerEnums::MAIN_WINDOW_ID);
		memdelete(rendering_context);
		rendering_context = nullptr;
		r_error = err;
		ERR_FAIL_MSG("DisplayServerOffscreen: failed to create offscreen swapchain.");
	}

	RendererCompositorRD::make_current();
}

DisplayServerOffscreen::~DisplayServerOffscreen() {
	if (rendering_device) {
		// Restore RD thread ownership after RenderingServer::finish() joins a separate render thread.
		rendering_device->make_current();
		rendering_device->screen_free(DisplayServerEnums::MAIN_WINDOW_ID);
	}
	if (rendering_context) {
		rendering_context->window_destroy(DisplayServerEnums::MAIN_WINDOW_ID);
	}
	if (rendering_device) {
		memdelete(rendering_device);
		rendering_device = nullptr;
	}
	if (rendering_context) {
		memdelete(rendering_context);
		rendering_context = nullptr;
	}
}

#endif // RD_ENABLED && VULKAN_ENABLED
