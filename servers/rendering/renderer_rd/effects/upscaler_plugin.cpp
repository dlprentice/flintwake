/**************************************************************************/
/*  upscaler_plugin.cpp                                                   */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "upscaler_plugin.h"

#include "fsr3.h"

#ifdef VULKAN_ENABLED
#include "core/config/project_settings.h"
#include "core/io/dir_access.h"
#include "core/io/file_access.h"
#include "core/os/os.h"
#include "core/string/char_utils.h"
#include "drivers/vulkan/rendering_device_driver_vulkan.h"
#include "servers/rendering/rendering_device.h"

// Include Vulkan SDK declarations after the driver's Volk configuration.
#include "flintwake_upscaler_abi.h"

#if defined(__linux__) && defined(LINUXBSD_ENABLED)
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#endif
#endif

namespace RendererRD {

#ifdef VULKAN_ENABLED
namespace {

// On Linux, pin the checked file through dlopen and the last in-flight
// dispatch. Reusing the same /proc/self/fd name for another library while
// the old one is loaded could return the old handle.
struct PluginFile {
#if defined(__linux__) && defined(LINUXBSD_ENABLED)
	int fd = -1;

	static bool trusted(int p_fd, bool p_directory) {
		struct stat st = {};
		return fstat(p_fd, &st) == 0 && (p_directory ? S_ISDIR(st.st_mode) : S_ISREG(st.st_mode)) &&
				(st.st_uid == geteuid() || st.st_uid == 0) && !(st.st_mode & (S_IWGRP | S_IWOTH));
	}

	~PluginFile() {
		if (fd >= 0) {
			close(fd);
		}
	}
#endif
};

bool under_root(DirAccess *p_fs, String p_directory, const String &p_root) {
	if (p_root.is_empty()) {
		return false;
	}
	// Compare directory identities too, so aliases of res:// and user://
	// stay excluded even when a system ancestor such as /home is a link.
	while (!p_directory.is_empty()) {
		if (p_fs->is_equivalent(p_directory, p_root)) {
			return true;
		}
		const String parent = p_directory.get_base_dir();
		if (parent == p_directory) {
			break;
		}
		p_directory = parent;
	}
	return false;
}

String find_plugin(const String &p_backend, PluginFile &r_file) {
	if (!p_backend.begins_with("plugin:")) {
		return String();
	}
	const String name = p_backend.trim_prefix("plugin:");
	if (name.is_empty() || name == "." || name.contains("..")) {
		return String();
	}
	for (int i = 0; i < name.length(); i++) {
		if (!is_ascii_identifier_char(name[i]) && name[i] != '-' && name[i] != '.') {
			return String();
		}
	}

	OS *os = OS::get_singleton();
	PackedStringArray directories;
	directories.push_back(os->get_executable_path().get_base_dir().path_join("upscalers"));
	const String paths = os->get_environment("FLINTWAKE_UPSCALER_PATH").replace_char('\\', '/');
#ifdef WINDOWS_ENABLED
	directories.append_array(paths.split(";", false));
#else
	directories.append_array(paths.split(":", false));
#endif

	// Require native absolute directories, never a virtual root or packed file.
	Ref<DirAccess> fs = DirAccess::create(DirAccess::ACCESS_FILESYSTEM);
	Ref<FileAccess> files = FileAccess::create(FileAccess::ACCESS_FILESYSTEM);
	const String project = ProjectSettings::get_singleton()->get_resource_path();
	const String user = os->get_user_data_dir();
	for (const String &entry : directories) {
#ifdef WINDOWS_ENABLED
		if (entry.length() < 3 || !is_ascii_alphabet_char(entry[0]) || entry[1] != ':' || entry[2] != '/') {
#else
		if (!entry.begins_with("/") || entry.begins_with("//")) {
#endif
			continue;
		}
		const String directory = entry.simplify_path();
		const String path = directory.path_join(name);
		if (fs->is_link(directory) || fs->is_link(path) || !files->file_exists(path) ||
				under_root(fs.ptr(), directory, project) || under_root(fs.ptr(), directory, user)) {
			continue;
		}
#if defined(__linux__) && defined(LINUXBSD_ENABLED)
		int dir = open(directory.utf8().get_data(), O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC | O_RDONLY);
		if (dir < 0) {
			continue;
		}
		int fd = PluginFile::trusted(dir, true) ? openat(dir, name.utf8().get_data(), O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK | O_RDONLY) : -1;
		close(dir);
		if (fd < 0) {
			continue;
		}
		const String pinned = "/proc/self/fd/" + itos(fd);
		const String resolved = fs->read_link(pinned);
		if (!PluginFile::trusted(fd, false) || resolved.is_empty() ||
				under_root(fs.ptr(), resolved.get_base_dir(), project) || under_root(fs.ptr(), resolved.get_base_dir(), user)) {
			close(fd);
			continue;
		}
		r_file.fd = fd;
		return pinned;
#else
		return path;
#endif
	}
	return String();
}

FlintwakeUpscalerImageV1 get_image(RD *p_rd, RID p_rid) {
	if (p_rid.is_null()) {
		return {};
	}
	FlintwakeUpscalerImageV1 image = {};
	image.image = (VkImage)p_rd->get_driver_resource(RD::DRIVER_RESOURCE_TEXTURE, p_rid);
	image.view = (VkImageView)p_rd->get_driver_resource(RD::DRIVER_RESOURCE_TEXTURE_VIEW, p_rid);
	image.format = (VkFormat)p_rd->get_driver_resource(RD::DRIVER_RESOURCE_TEXTURE_DATA_FORMAT, p_rid);
	return image;
}

} // namespace

struct UpscalerPlugin::Library : public RefCounted {
	PluginFile file;
	void *handle = nullptr;
	FlintwakeUpscalerApiV1 api = {};

	~Library() {
		if (handle) {
			OS::get_singleton()->close_dynamic_library(handle);
		}
	}
};

struct UpscalerPlugin::Context : public RefCounted {
	Ref<Library> library;
	void *handle = nullptr;
	Size2i internal_size;
	Size2i target_size;
	bool failed = false;

	struct Dispatch : public RDG::DriverCallbackJob {
		Ref<Context> context;
		FlintwakeUpscalerDispatchV1 params = {};
		uint32_t view = 0;

		// Already recording the graph. Recover just this layer and restore
		// both layouts before the next RD command consumes the output.
		void blit_fallback() const {
			VkImageMemoryBarrier barriers[2] = {};
			for (int i = 0; i < 2; i++) {
				VkImageMemoryBarrier &b = barriers[i];
				b.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER;
				b.image = i ? params.output.image : params.color.image;
				b.srcAccessMask = VK_ACCESS_MEMORY_READ_BIT | VK_ACCESS_MEMORY_WRITE_BIT;
				b.dstAccessMask = i ? VK_ACCESS_TRANSFER_WRITE_BIT : VK_ACCESS_TRANSFER_READ_BIT;
				b.oldLayout = i ? VK_IMAGE_LAYOUT_GENERAL : VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL;
				b.newLayout = i ? VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL : VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL;
				b.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
				b.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED;
				b.subresourceRange = { VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, view, 1 };
			}
			vkCmdPipelineBarrier(params.command_buffer, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, VK_PIPELINE_STAGE_TRANSFER_BIT, 0, 0, nullptr, 0, nullptr, 2, barriers);
			VkImageBlit region = {};
			region.srcSubresource = { VK_IMAGE_ASPECT_COLOR_BIT, 0, view, 1 };
			region.dstSubresource = region.srcSubresource;
			region.srcOffsets[1] = { int32_t(params.internal_width), int32_t(params.internal_height), 1 };
			region.dstOffsets[1] = { int32_t(params.target_width), int32_t(params.target_height), 1 };
			vkCmdBlitImage(params.command_buffer, params.color.image, barriers[0].newLayout, params.output.image, barriers[1].newLayout, 1, &region, VK_FILTER_LINEAR);
			for (VkImageMemoryBarrier &b : barriers) {
				SWAP(b.oldLayout, b.newLayout);
				SWAP(b.srcAccessMask, b.dstAccessMask);
			}
			vkCmdPipelineBarrier(params.command_buffer, VK_PIPELINE_STAGE_TRANSFER_BIT, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, 0, 0, nullptr, 0, nullptr, 2, barriers);
		}

		void record(RDD *p_driver, RDD::CommandBufferID p_command_buffer) override {
			RenderingDeviceDriverVulkan *driver = static_cast<RenderingDeviceDriverVulkan *>(p_driver);
			// The graph owns this job until reset. The fence owns the context
			// and library even if the viewport resizes before the GPU is done.
			driver->command_buffer_retain(p_command_buffer, context);
			params.command_buffer = driver->command_buffer_get_native_handle(p_command_buffer);
			if (!context->library->api.dispatch(context->handle, &params)) {
				context->failed = true;
				blit_fallback();
			}
		}
	};

	~Context() {
		if (handle) {
			library->api.destroy_context(handle);
		}
	}
};
#endif

UpscalerPlugin::UpscalerPlugin() = default;
UpscalerPlugin::~UpscalerPlugin() = default;

void UpscalerPlugin::reset_contexts() {
#ifdef VULKAN_ENABLED
	for (Ref<Context> &context : contexts) {
		context.unref();
	}
#endif
}

void UpscalerPlugin::unload() {
#ifdef VULKAN_ENABLED
	reset_contexts();
	library.unref();
#endif
}

bool UpscalerPlugin::load(const String &p_backend) {
#ifdef VULKAN_ENABLED
	unload();
	RD *rd = RD::get_singleton();
	if (!rd || rd->get_device_api_name() != "Vulkan") {
		return false;
	}
	Ref<Library> candidate;
	candidate.instantiate();
	const String path = find_plugin(p_backend, candidate->file);
	if (path.is_empty()) {
		return false;
	}
	OS *os = OS::get_singleton();
	String resolved;
	OS::GDExtensionData options;
	options.r_resolved_path = &resolved;
	options.also_set_library_path = true;
	if (os->open_dynamic_library(path, candidate->handle, &options) != OK || resolved != path) {
		return false;
	}
	void *entry = nullptr;
	if (os->get_dynamic_library_symbol_handle(candidate->handle, "flintwake_upscaler_get_api", entry, true) != OK || !entry) {
		return false;
	}
	auto get_api = reinterpret_cast<decltype(&flintwake_upscaler_get_api)>(entry);
	FlintwakeUpscalerApiV1 &api = candidate->api;
	api.struct_size = sizeof(api);
	if (!get_api(FLINTWAKE_UPSCALER_ABI_VERSION, &api) || api.struct_size != sizeof(api) || api.abi_version != FLINTWAKE_UPSCALER_ABI_VERSION ||
			!api.create_context || !api.destroy_context || !api.dispatch || !api.get_jitter_phase_count || !api.get_jitter_offset) {
		return false;
	}

	if (api.query_vulkan_extensions) {
		FlintwakeUpscalerExtensionsV1 extensions = {};
		extensions.struct_size = sizeof(extensions);
		if (!api.query_vulkan_extensions(&extensions) || extensions.struct_size != sizeof(extensions)) {
			return false;
		}
		const RenderingDeviceDriverVulkan *driver = static_cast<RenderingDeviceDriverVulkan *>(rd->get_device_driver());
		for (uint32_t i = 0; i < extensions.instance_count; i++) {
			if (!extensions.instance_names || !extensions.instance_names[i] || !driver->has_instance_extension(extensions.instance_names[i])) {
				return false;
			}
		}
		for (uint32_t i = 0; i < extensions.device_count; i++) {
			if (!extensions.device_names || !extensions.device_names[i] || !driver->has_device_extension(extensions.device_names[i])) {
				return false;
			}
		}
	}
	library = candidate;
	return true;
#else
	return false;
#endif
}

bool UpscalerPlugin::has_failed() const {
#ifdef VULKAN_ENABLED
	for (const Ref<Context> &context : contexts) {
		if (context.is_valid() && context->failed) {
			return true;
		}
	}
#endif
	return false;
}

bool UpscalerPlugin::dispatch(uint32_t p_view, const TemporalUpscalerParameters &p_params) {
#ifdef VULKAN_ENABLED
	ERR_FAIL_UNSIGNED_INDEX_V(p_view, RendererSceneRender::MAX_RENDER_VIEWS, false);
	Ref<Context> &context = contexts[p_view];
	if (library.is_null() || has_failed() ||
			p_params.color.is_null() || p_params.depth.is_null() || p_params.velocity.is_null() || p_params.output.is_null()) {
		return false;
	}

	RD *rd = RD::get_singleton();
	const bool recreate = context.is_null() || context->internal_size != p_params.internal_size || context->target_size != p_params.target_size;
	if (recreate) {
		FlintwakeUpscalerCreateInfoV1 info = {};
		info.struct_size = sizeof(info);
		info.instance = (VkInstance)rd->get_driver_resource(RD::DRIVER_RESOURCE_TOPMOST_OBJECT);
		info.physical_device = (VkPhysicalDevice)rd->get_driver_resource(RD::DRIVER_RESOURCE_PHYSICAL_DEVICE);
		info.device = (VkDevice)rd->get_driver_resource(RD::DRIVER_RESOURCE_LOGICAL_DEVICE);
		info.queue_family_index = rd->get_driver_resource(RD::DRIVER_RESOURCE_QUEUE_FAMILY);
		info.frames_in_flight = rd->get_frame_delay();
		info.internal_width = p_params.internal_size.width;
		info.internal_height = p_params.internal_size.height;
		info.target_width = p_params.target_size.width;
		info.target_height = p_params.target_size.height;

		// The internal and upscaled images share the render buffer format.
		VkFormatProperties props = {};
		vkGetPhysicalDeviceFormatProperties(info.physical_device, (VkFormat)rd->get_driver_resource(RD::DRIVER_RESOURCE_TEXTURE_DATA_FORMAT, p_params.color), &props);
		constexpr VkFormatFeatureFlags required = VK_FORMAT_FEATURE_BLIT_SRC_BIT | VK_FORMAT_FEATURE_BLIT_DST_BIT | VK_FORMAT_FEATURE_SAMPLED_IMAGE_FILTER_LINEAR_BIT;
		if ((props.optimalTilingFeatures & required) != required) {
			return false;
		}
		void *handle = library->api.create_context(&info);
		if (!handle) {
			return false;
		}
		context.instantiate();
		context->library = library;
		context->handle = handle;
		context->internal_size = p_params.internal_size;
		context->target_size = p_params.target_size;
	}

	Context::Dispatch *job = memnew(Context::Dispatch);
	job->context = context;
	job->view = p_view;
	FlintwakeUpscalerDispatchV1 &params = job->params;
	params.struct_size = sizeof(params);
	params.frame_index = p_params.frame_index;
	params.color = get_image(rd, p_params.color);
	params.depth = get_image(rd, p_params.depth);
	params.velocity = get_image(rd, p_params.velocity);
	params.reactive = get_image(rd, p_params.reactive);
	params.output = get_image(rd, p_params.output);
	params.internal_width = p_params.internal_size.width;
	params.internal_height = p_params.internal_size.height;
	params.target_width = p_params.target_size.width;
	params.target_height = p_params.target_size.height;
	params.jitter_x = p_params.jitter.x;
	params.jitter_y = p_params.jitter.y;
	params.z_near = p_params.z_near;
	params.z_far = p_params.z_far;
	params.fovy_rad = p_params.fovy_rad;
	params.delta_ms = p_params.delta_ms;
	params.sharpness = p_params.sharpness;
	params.reset = recreate || p_params.reset;
	for (int col = 0; col < 4; col++) {
		for (int row = 0; row < 4; row++) {
			params.reprojection[col * 4 + row] = p_params.reprojection[col][row];
		}
	}

	RD::CallbackResource resources[5] = {
		{ p_params.color, RD::CALLBACK_RESOURCE_TYPE_TEXTURE, RD::CALLBACK_RESOURCE_USAGE_TEXTURE_SAMPLE },
		{ p_params.depth, RD::CALLBACK_RESOURCE_TYPE_TEXTURE, RD::CALLBACK_RESOURCE_USAGE_TEXTURE_SAMPLE },
		{ p_params.velocity, RD::CALLBACK_RESOURCE_TYPE_TEXTURE, RD::CALLBACK_RESOURCE_USAGE_TEXTURE_SAMPLE },
		{ p_params.output, RD::CALLBACK_RESOURCE_TYPE_TEXTURE, RD::CALLBACK_RESOURCE_USAGE_STORAGE_IMAGE_READ_WRITE },
	};
	uint32_t count = 4;
	// The alpha-swizzled view uses the same subresource as this view's color.
	if (p_params.reactive.is_valid() && params.reactive.image != params.color.image) {
		resources[count++] = { p_params.reactive, RD::CALLBACK_RESOURCE_TYPE_TEXTURE, RD::CALLBACK_RESOURCE_USAGE_TEXTURE_SAMPLE };
	}
	if (rd->driver_callback_add(RDG::DriverCallbackJob::invoke, static_cast<RDG::DriverCallbackJob *>(job), VectorView<RD::CallbackResource>(resources, count)) != OK) {
		memdelete(job);
		return false;
	}
	return true;
#else
	return false;
#endif
}

bool UpscalerPlugin::get_jitter_phase_count(int p_render_width, int p_target_width, int &r_count) const {
#ifdef VULKAN_ENABLED
	if (library.is_valid()) {
		r_count = library->api.get_jitter_phase_count(p_render_width, p_target_width);
		return r_count > 0;
	}
#endif
	return false;
}

bool UpscalerPlugin::get_jitter_offset(int p_index, int p_count, Vector2 &r_jitter) const {
#ifdef VULKAN_ENABLED
	float x = 0.0f;
	float y = 0.0f;
	if (library.is_valid() && p_count > 0 && library->api.get_jitter_offset(p_index, p_count, &x, &y)) {
		r_jitter = Vector2(x, y);
		return r_jitter.is_finite() && Math::abs(x) <= 1.0f && Math::abs(y) <= 1.0f;
	}
#endif
	return false;
}

} // namespace RendererRD
