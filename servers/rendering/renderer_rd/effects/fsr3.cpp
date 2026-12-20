/**************************************************************************/
/*  fsr3.cpp                                                              */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "fsr3.h"

#include "core/os/os.h"
#include "servers/rendering/renderer_rd/shaders/effects/fsr3/fsr3_accumulate_pass.glsl.gen.h"
#include "servers/rendering/renderer_rd/shaders/effects/fsr3/fsr3_autogen_reactive_pass.glsl.gen.h"
#include "servers/rendering/renderer_rd/shaders/effects/fsr3/fsr3_debug_view_pass.glsl.gen.h"
#include "servers/rendering/renderer_rd/shaders/effects/fsr3/fsr3_luma_instability_pass.glsl.gen.h"
#include "servers/rendering/renderer_rd/shaders/effects/fsr3/fsr3_luma_pyramid_pass.glsl.gen.h"
#include "servers/rendering/renderer_rd/shaders/effects/fsr3/fsr3_prepare_inputs_pass.glsl.gen.h"
#include "servers/rendering/renderer_rd/shaders/effects/fsr3/fsr3_prepare_reactivity_pass.glsl.gen.h"
#include "servers/rendering/renderer_rd/shaders/effects/fsr3/fsr3_rcas_pass.glsl.gen.h"
#include "servers/rendering/renderer_rd/shaders/effects/fsr3/fsr3_shading_change_pass.glsl.gen.h"
#include "servers/rendering/renderer_rd/shaders/effects/fsr3/fsr3_shading_change_pyramid_pass.glsl.gen.h"
#include "servers/rendering/renderer_rd/storage_rd/material_storage.h"
#include "servers/rendering/renderer_rd/uniform_set_cache_rd.h"

#ifdef __GNUC__
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wunknown-pragmas"
#pragma GCC diagnostic ignored "-Wmissing-braces"
#endif
#define FFX_CPU
#include <FidelityFX/gpu/fsr3upscaler/ffx_fsr3upscaler_resources.h>
#include <FidelityFX/host/ffx_fsr3upscaler.h>

#ifdef __GNUC__
#pragma GCC diagnostic pop
#endif

#include <algorithm>
#include <cwchar>
#include <iterator>

// The MIT component declares these hooks but does not include the SDK message backend.
static ffxMessageCallback message_callback = nullptr;
static uint32_t message_level = FFX_MESSAGE_TYPE_WARNING;

void ffxSetPrintMessageCallback(ffxMessageCallback p_callback, uint32_t p_level) {
	message_callback = p_callback;
	message_level = p_level;
}

void ffxPrintMessage(uint32_t p_type, const wchar_t *p_message) {
	if (p_type <= message_level) {
		if (message_callback) {
			message_callback(p_type, p_message);
		} else if (p_type == FFX_MESSAGE_TYPE_ERROR) {
			ERR_PRINT(String(p_message));
		} else {
			WARN_PRINT(String(p_message));
		}
	}
}

namespace RendererRD {

// ShaderRD caches descriptor types and slots, but not the resource names used
// by the SDK to select ping-pong textures. Keep these in GLSL binding order.
struct FSR3Effect::Device {
	struct Pass {
		ShaderRD *shader = nullptr;
		RID version;
		uint32_t variant = 0;
		RID shader_rid;
		RID pipeline;
		const wchar_t *bindings[13] = {}; // Point and linear samplers occupy 13 and 14.
	};

	Pass passes[FFX_FSR3UPSCALER_PASS_COUNT];
	RID point_sampler;
	RID linear_sampler;
	bool fp16 = RD::get_singleton()->has_feature(RD::SUPPORTS_HALF_FLOAT);

	Device() {
		auto add_pass = [this](FfxFsr3UpscalerPass p_id, ShaderRD *p_shader, std::initializer_list<const wchar_t *> p_bindings) {
			Pass &pass = passes[p_id];
			pass.shader = p_shader;
			DEV_ASSERT(p_bindings.size() <= std::size(pass.bindings));
			std::copy(p_bindings.begin(), p_bindings.end(), pass.bindings);

			// As for FSR2, keep accumulation at full precision on NVIDIA.
			const bool accumulate = p_id == FFX_FSR3UPSCALER_PASS_ACCUMULATE;
			const bool half = fp16 && (!accumulate || RD::get_singleton()->get_device_vendor_name() != "NVIDIA");
			Vector<String> variants = { "" };
			if (accumulate) {
				variants.push_back("\n#define FFX_FSR3UPSCALER_OPTION_APPLY_SHARPENING 1\n");
			}
			p_shader->initialize(variants, half ? "\n#define FFX_HALF 1\n" : "\n#define FFX_HALF 0\n");
			pass.version = p_shader->version_create();
			if (accumulate) {
				Pass &sharpen = passes[FFX_FSR3UPSCALER_PASS_ACCUMULATE_SHARPEN];
				sharpen = pass;
				sharpen.variant = 1;
			}
		};

		add_pass(FFX_FSR3UPSCALER_PASS_PREPARE_INPUTS, memnew(Fsr3PrepareInputsPassShaderRD), { L"r_input_motion_vectors", L"r_input_depth", L"r_input_color_jittered", L"rw_dilated_motion_vectors", L"rw_dilated_depth", L"rw_reconstructed_previous_nearest_depth", L"rw_farthest_depth", L"rw_current_luma", L"cbFSR3Upscaler" });
		add_pass(FFX_FSR3UPSCALER_PASS_LUMA_PYRAMID, memnew(Fsr3LumaPyramidPassShaderRD), { L"r_current_luma", L"r_farthest_depth", L"rw_spd_global_atomic", L"rw_frame_info", L"rw_spd_mip0", L"rw_spd_mip1", L"rw_spd_mip2", L"rw_spd_mip3", L"rw_spd_mip4", L"rw_spd_mip5", L"rw_farthest_depth_mip1", L"cbFSR3Upscaler", L"cbSPD" });
		add_pass(FFX_FSR3UPSCALER_PASS_SHADING_CHANGE_PYRAMID, memnew(Fsr3ShadingChangePyramidPassShaderRD), { L"r_current_luma", L"r_previous_luma", L"r_dilated_motion_vectors", L"r_input_exposure", L"rw_spd_global_atomic", L"rw_spd_mip0", L"rw_spd_mip1", L"rw_spd_mip2", L"rw_spd_mip3", L"rw_spd_mip4", L"rw_spd_mip5", L"cbFSR3Upscaler", L"cbSPD" });
		add_pass(FFX_FSR3UPSCALER_PASS_SHADING_CHANGE, memnew(Fsr3ShadingChangePassShaderRD), { L"r_spd_mips", L"rw_shading_change", L"cbFSR3Upscaler" });
		add_pass(FFX_FSR3UPSCALER_PASS_PREPARE_REACTIVITY, memnew(Fsr3PrepareReactivityPassShaderRD), { L"r_reconstructed_previous_nearest_depth", L"r_dilated_motion_vectors", L"r_dilated_depth", L"r_reactive_mask", L"r_transparency_and_composition_mask", L"r_accumulation", L"r_shading_change", L"r_current_luma", L"r_input_exposure", L"rw_dilated_reactive_masks", L"rw_new_locks", L"rw_accumulation", L"cbFSR3Upscaler" });
		add_pass(FFX_FSR3UPSCALER_PASS_LUMA_INSTABILITY, memnew(Fsr3LumaInstabilityPassShaderRD), { L"r_input_exposure", L"r_dilated_reactive_masks", L"r_dilated_motion_vectors", L"r_frame_info", L"r_luma_history", L"r_farthest_depth_mip1", L"r_current_luma", L"rw_luma_history", L"rw_luma_instability", L"cbFSR3Upscaler" });
		add_pass(FFX_FSR3UPSCALER_PASS_ACCUMULATE, memnew(Fsr3AccumulatePassShaderRD), { L"r_input_exposure", L"r_dilated_reactive_masks", L"r_dilated_motion_vectors", L"r_internal_upscaled_color", L"r_lanczos_lut", L"r_farthest_depth_mip1", L"r_current_luma", L"r_luma_instability", L"r_input_color_jittered", L"rw_internal_upscaled_color", L"rw_upscaled_output", L"rw_new_locks", L"cbFSR3Upscaler" });
		add_pass(FFX_FSR3UPSCALER_PASS_RCAS, memnew(Fsr3RcasPassShaderRD), { L"r_input_exposure", L"r_rcas_input", L"rw_upscaled_output", L"cbFSR3Upscaler", L"cbRCAS" });
		add_pass(FFX_FSR3UPSCALER_PASS_DEBUG_VIEW, memnew(Fsr3DebugViewPassShaderRD), { L"r_dilated_reactive_masks", L"r_dilated_motion_vectors", L"r_dilated_depth", L"r_internal_upscaled_color", L"r_input_exposure", L"rw_upscaled_output", L"cbFSR3Upscaler" });
		add_pass(FFX_FSR3UPSCALER_PASS_GENERATE_REACTIVE, memnew(Fsr3AutogenReactivePassShaderRD), { L"r_input_opaque_only", L"r_input_color_jittered", L"rw_output_autoreactive", nullptr, L"cbFSR3Upscaler", L"cbGenerateReactive" });

		RD::SamplerState sampler;
		sampler.repeat_u = sampler.repeat_v = sampler.repeat_w = RD::SAMPLER_REPEAT_MODE_CLAMP_TO_EDGE;
		sampler.mag_filter = sampler.min_filter = RD::SAMPLER_FILTER_NEAREST;
		sampler.max_lod = 1000.0f;
		point_sampler = RD::get_singleton()->sampler_create(sampler);
		sampler.mag_filter = sampler.min_filter = RD::SAMPLER_FILTER_LINEAR;
		sampler.mip_filter = RD::SAMPLER_FILTER_LINEAR;
		linear_sampler = RD::get_singleton()->sampler_create(sampler);
	}

	~Device() {
		for (Pass &pass : passes) {
			// Freeing the shader also frees its dependent pipelines and cached sets.
			if (pass.shader && pass.variant == 0) {
				pass.shader->version_free(pass.version);
				memdelete(pass.shader);
			}
		}
		if (point_sampler.is_valid()) {
			RD::get_singleton()->free_rid(point_sampler);
		}
		if (linear_sampler.is_valid()) {
			RD::get_singleton()->free_rid(linear_sampler);
		}
	}

	template <size_t N>
	static void copy_name(wchar_t (&r_target)[N], const wchar_t *p_source) {
		const size_t length = std::min(std::wcslen(p_source), N - 1);
		std::copy_n(p_source, length, r_target);
		r_target[length] = 0;
	}

	static FfxErrorCode create_pipeline(FfxInterface *p_api, FfxEffect, FfxPass p_id, uint32_t, const FfxPipelineDescription *p_desc, uint32_t, FfxPipelineState *r_pipeline) {
		if (p_id >= FFX_FSR3UPSCALER_PASS_COUNT) {
			return FFX_ERROR_INVALID_ENUM;
		}
		Pass &pass = static_cast<Device *>(p_api->device)->passes[p_id];
		if (!pass.shader || pass.version.is_null()) {
			return FFX_ERROR_BACKEND_API_ERROR;
		}

		r_pipeline->pipeline = &pass;
		r_pipeline->passId = p_id;
		copy_name(r_pipeline->name, p_desc->name);
		for (uint32_t slot = 0; slot < std::size(pass.bindings); slot++) {
			const wchar_t *name = pass.bindings[slot];
			if (!name) {
				continue;
			}
			FfxResourceBinding *binding;
			if (name[0] == L'c') {
				binding = &r_pipeline->constantBufferBindings[r_pipeline->constCount++];
			} else if (name[1] == L'w') {
				binding = &r_pipeline->uavTextureBindings[r_pipeline->uavTextureCount++];
			} else {
				binding = &r_pipeline->srvTextureBindings[r_pipeline->srvTextureCount++];
			}
			binding->slotIndex = slot;
			copy_name(binding->name, name);
		}
		return FFX_OK;
	}
};

static RD::DataFormat texture_format(FfxSurfaceFormat p_format) {
	switch (p_format) {
		case FFX_SURFACE_FORMAT_R8_UNORM:
			return RD::DATA_FORMAT_R8_UNORM;
		case FFX_SURFACE_FORMAT_R8G8B8A8_UNORM:
			return RD::DATA_FORMAT_R8G8B8A8_UNORM;
		case FFX_SURFACE_FORMAT_R16_SNORM:
			return RD::DATA_FORMAT_R16_SNORM;
		case FFX_SURFACE_FORMAT_R16_FLOAT:
			return RD::DATA_FORMAT_R16_SFLOAT;
		case FFX_SURFACE_FORMAT_R16G16_FLOAT:
			return RD::DATA_FORMAT_R16G16_SFLOAT;
		case FFX_SURFACE_FORMAT_R16G16B16A16_FLOAT:
			return RD::DATA_FORMAT_R16G16B16A16_SFLOAT;
		case FFX_SURFACE_FORMAT_R32_UINT:
			return RD::DATA_FORMAT_R32_UINT;
		case FFX_SURFACE_FORMAT_R32_FLOAT:
			return RD::DATA_FORMAT_R32_SFLOAT;
		case FFX_SURFACE_FORMAT_R32G32_FLOAT:
			return RD::DATA_FORMAT_R32G32_SFLOAT;
		case FFX_SURFACE_FORMAT_R32G32B32A32_FLOAT:
			return RD::DATA_FORMAT_R32G32B32A32_SFLOAT;
		default:
			return RD::DATA_FORMAT_MAX;
	}
}

class FSR3Context {
	using Device = FSR3Effect::Device;

	struct Texture {
		RID rid;
		FfxResourceDescription desc = {};
		bool owned = false;
	};
	struct Constants {
		RID buffer;
		bool uploaded = false;
	};

	// One SDK context, one resource namespace and one temporal history per eye.
	alignas(8) FfxFsr3UpscalerContext sdk;
	bool initialized = false;
	Device *device = nullptr;
	Texture textures[FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_COUNT];
	RID spd_mips[6];
	Constants constants[FFX_FSR3UPSCALER_CONSTANTBUFFER_COUNT];
	LocalVector<RD::Uniform> uniforms;
	float reprojection[16];
	Size2i previous_size;
	FfxErrorCode status = FFX_OK;

	static FSR3Context &get(FfxInterface *p_api) {
		return *static_cast<FSR3Context *>(p_api->scratchBuffer);
	}

	static FfxErrorCode create_resource(FfxInterface *p_api, const FfxCreateResourceDescription *p_create, uint32_t, FfxResourceInternal *r_resource) {
		FSR3Context &ctx = get(p_api);
		if (p_create->id >= std::size(ctx.textures) || p_create->resourceDescription.type != FFX_RESOURCE_TYPE_TEXTURE2D) {
			return FFX_ERROR_INVALID_ARGUMENT;
		}
		Texture &texture = ctx.textures[p_create->id];
		texture.desc = p_create->resourceDescription;
		RD::TextureFormat format;
		format.width = texture.desc.width;
		format.height = texture.desc.height;
		format.format = texture_format(texture.desc.format);
		if (!format.width || !format.height || format.format == RD::DATA_FORMAT_MAX) {
			return FFX_ERROR_INVALID_SIZE;
		}
		if (!texture.desc.mipCount) {
			// SPD stores levels 0..5. The remaining levels are never bound.
			texture.desc.mipCount = MIN(6u, 1u + uint32_t(Math::floor(Math::log2(float(MAX(format.width, format.height))))));
		}
		format.mipmaps = texture.desc.mipCount;
		format.usage_bits = RD::TEXTURE_USAGE_SAMPLING_BIT;
		if (texture.desc.usage & FFX_RESOURCE_USAGE_UAV) {
			format.usage_bits |= RD::TEXTURE_USAGE_STORAGE_BIT | RD::TEXTURE_USAGE_CAN_COPY_TO_BIT;
			if (format.format == RD::DATA_FORMAT_R32_UINT) {
				format.usage_bits |= RD::TEXTURE_USAGE_STORAGE_ATOMIC_BIT;
			}
		}

		const FfxResourceInitData &init = p_create->initData;
		Vector<PackedByteArray> initial_data;
		if (init.type == FFX_RESOURCE_INIT_DATA_TYPE_BUFFER || init.type == FFX_RESOURCE_INIT_DATA_TYPE_VALUE) {
			PackedByteArray bytes;
			bytes.resize(init.size);
			if (init.type == FFX_RESOURCE_INIT_DATA_TYPE_BUFFER) {
				memcpy(bytes.ptrw(), init.buffer, init.size);
			} else {
				memset(bytes.ptrw(), init.value, init.size);
			}
			format.usage_bits |= RD::TEXTURE_USAGE_CAN_UPDATE_BIT;
			initial_data.push_back(bytes);
		}

		RD *rd = RD::get_singleton();
		texture.rid = rd->texture_create(format, RD::TextureView(), initial_data);
		if (texture.rid.is_null()) {
			return FFX_ERROR_BACKEND_API_ERROR;
		}
		rd->set_resource_name(texture.rid, String(p_create->name));
		texture.owned = true;
		r_resource->internalIndex = p_create->id;
		return FFX_OK;
	}

	FfxResource reference(uint32_t p_id) {
		Texture &texture = textures[p_id];
		FfxResource result = {};
		if (texture.rid.is_valid()) {
			result.resource = &texture;
			result.description = texture.desc;
			result.state = (texture.desc.usage & FFX_RESOURCE_USAGE_UAV) ? FFX_RESOURCE_STATE_UNORDERED_ACCESS : FFX_RESOURCE_STATE_COMPUTE_READ;
		}
		return result;
	}

	FfxResource borrow(uint32_t p_id, RID p_rid, FfxSurfaceFormat p_format, Size2i p_size, FfxResourceUsage p_usage = FFX_RESOURCE_USAGE_READ_ONLY) {
		Texture &texture = textures[p_id];
		DEV_ASSERT(!texture.owned);
		texture.rid = p_rid;
		texture.desc.type = FFX_RESOURCE_TYPE_TEXTURE2D;
		texture.desc.format = p_format;
		texture.desc.width = p_size.x;
		texture.desc.height = p_size.y;
		texture.desc.depth = texture.desc.mipCount = 1;
		texture.desc.usage = p_usage;
		return reference(p_id);
	}

	FfxErrorCode compute(const FfxComputeJobDescription &p_job) {
		RD *rd = RD::get_singleton();
		const FfxPipelineState &state = p_job.pipeline;
		// A one-pixel viewport can have no half-resolution work to dispatch.
		if (state.passId == FFX_FSR3UPSCALER_PASS_SHADING_CHANGE && (!p_job.dimensions[0] || !p_job.dimensions[1])) {
			RID mask = textures[FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_SHADING_CHANGE].rid;
			return rd->texture_clear(mask, Color(), 0, 1, 0, 1) == OK ? FFX_OK : FFX_ERROR_BACKEND_API_ERROR;
		}
		Device::Pass &pass = *static_cast<Device::Pass *>(state.pipeline);
		if (pass.pipeline.is_null()) {
			pass.shader_rid = pass.shader->version_get_shader(pass.version, pass.variant);
			if (pass.shader_rid.is_null()) {
				return FFX_ERROR_BACKEND_API_ERROR;
			}
			pass.pipeline = rd->compute_pipeline_create(pass.shader_rid);
			if (pass.pipeline.is_null()) {
				return FFX_ERROR_BACKEND_API_ERROR;
			}
		}

		uniforms.clear();
		for (uint32_t i = 0; i < state.srvTextureCount; i++) {
			RID rid = textures[p_job.srvTextures[i].resource.internalIndex].rid;
			if (rid.is_null()) {
				return FFX_ERROR_INVALID_ARGUMENT;
			}
			uniforms.push_back(RD::Uniform(RD::UNIFORM_TYPE_TEXTURE, state.srvTextureBindings[i].slotIndex, rid));
		}
		for (uint32_t i = 0; i < state.uavTextureCount; i++) {
			const FfxTextureUAV &image = p_job.uavTextures[i];
			const Texture &texture = textures[image.resource.internalIndex];
			RID rid = texture.rid;
			if (image.resource.internalIndex == FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_SPD_MIPS) {
				// Even level zero needs a single-level view. Binding the whole chain
				// here would overlap the other writes in the same compute list.
				if (image.mip >= std::size(spd_mips) || image.mip >= texture.desc.mipCount) {
					return FFX_ERROR_INVALID_SIZE;
				}
				RID &view = spd_mips[image.mip];
				if (view.is_null()) {
					view = rd->texture_create_shared_from_slice(RD::TextureView(), rid, 0, image.mip);
				}
				rid = view;
			}
			if (rid.is_null()) {
				return FFX_ERROR_INVALID_ARGUMENT;
			}
			uniforms.push_back(RD::Uniform(RD::UNIFORM_TYPE_IMAGE, state.uavTextureBindings[i].slotIndex, rid));
		}
		for (uint32_t i = 0; i < state.constCount; i++) {
			const FfxResourceBinding &binding = state.constantBufferBindings[i];
			Constants &cb = constants[binding.resourceIdentifier];
			if (!cb.uploaded) {
				const FfxConstantBuffer &data = p_job.cbs[i];
				const uint32_t size = data.num32BitEntries * sizeof(uint32_t);
				if (cb.buffer.is_null()) {
					cb.buffer = rd->uniform_buffer_create((size + 15u) & ~15u);
				}
				if (cb.buffer.is_null() || rd->buffer_update(cb.buffer, 0, size, data.data) != OK) {
					return FFX_ERROR_BACKEND_API_ERROR;
				}
				cb.uploaded = true;
			}
			uniforms.push_back(RD::Uniform(RD::UNIFORM_TYPE_UNIFORM_BUFFER, binding.slotIndex, cb.buffer));
		}
		uniforms.push_back(RD::Uniform(RD::UNIFORM_TYPE_SAMPLER, 13, device->point_sampler));
		uniforms.push_back(RD::Uniform(RD::UNIFORM_TYPE_SAMPLER, 14, device->linear_sampler));
		RID set = UniformSetCacheRD::get_singleton()->get_cache_vec(pass.shader_rid, 0, uniforms);
		if (set.is_null()) {
			return FFX_ERROR_BACKEND_API_ERROR;
		}

		RD::ComputeListID list = rd->compute_list_begin();
		rd->compute_list_bind_compute_pipeline(list, pass.pipeline);
		rd->compute_list_bind_uniform_set(list, set, 0);
		if (state.passId == FFX_FSR3UPSCALER_PASS_PREPARE_INPUTS) {
			rd->compute_list_set_push_constant(list, reprojection, sizeof(reprojection));
		}
		rd->compute_list_dispatch(list, p_job.dimensions[0], p_job.dimensions[1], p_job.dimensions[2]);
		rd->compute_list_end();
		return FFX_OK;
	}

	FfxErrorCode record(const FfxGpuJobDescription &p_job) {
		switch (p_job.jobType) {
			case FFX_GPU_JOB_CLEAR_FLOAT: {
				const FfxClearFloatJobDescription &clear = p_job.clearJobDescriptor;
				const Texture &target = textures[clear.target.internalIndex];
				Color color(clear.color[0], clear.color[1], clear.color[2], clear.color[3]);
				return RD::get_singleton()->texture_clear(target.rid, color, 0, target.desc.mipCount, 0, 1) == OK ? FFX_OK : FFX_ERROR_BACKEND_API_ERROR;
			}
			case FFX_GPU_JOB_COMPUTE:
				return compute(p_job.computeJobDescriptor);
			case FFX_GPU_JOB_DISCARD:
				// RD owns distinct allocations. This hint only applies to aliased heaps.
				return FFX_OK;
			default:
				return FFX_ERROR_INVALID_ARGUMENT;
		}
	}

public:
	bool initialize(Device *p_device, Size2i p_internal_size, Size2i p_target_size) {
		device = p_device;
		if (device->point_sampler.is_null() || device->linear_sampler.is_null()) {
			return false;
		}
		FfxFsr3UpscalerContextDescription desc = {};
		desc.flags = FFX_FSR3UPSCALER_ENABLE_HIGH_DYNAMIC_RANGE | FFX_FSR3UPSCALER_ENABLE_DEPTH_INVERTED | FFX_FSR3UPSCALER_ENABLE_AUTO_EXPOSURE;
		// Keep nonzero half-resolution resources even in one-pixel subviewports.
		desc.maxRenderSize = { uint32_t(MAX(2, p_internal_size.x)), uint32_t(MAX(2, p_internal_size.y)) };
		desc.maxUpscaleSize = { uint32_t(p_target_size.x), uint32_t(p_target_size.y) };
		FfxInterface &api = desc.backendInterface;
		api.device = device;
		api.scratchBuffer = this;
		api.scratchBufferSize = sizeof(*this);
		api.fpGetSDKVersion = [](FfxInterface *) -> FfxVersionNumber {
			return FFX_SDK_MAKE_VERSION(FFX_SDK_VERSION_MAJOR, FFX_SDK_VERSION_MINOR, FFX_SDK_VERSION_PATCH);
		};
		api.fpGetDeviceCapabilities = [](FfxInterface *p_api, FfxDeviceCapabilities *r_caps) -> FfxErrorCode {
			*r_caps = {};
			r_caps->maximumSupportedShaderModel = FFX_SHADER_MODEL_5_1;
			r_caps->fp16Supported = get(p_api).device->fp16;
			return FFX_OK;
		};
		api.fpCreateBackendContext = [](FfxInterface *, FfxEffect, FfxEffectBindlessConfig *, uint32_t *r_id) -> FfxErrorCode {
			*r_id = 0; // Each interface has its own scratch buffer.
			return FFX_OK;
		};
		api.fpDestroyBackendContext = [](FfxInterface *, uint32_t) -> FfxErrorCode { return FFX_OK; };
		api.fpCreatePipeline = Device::create_pipeline;
		// Pipeline lifetimes span every view using this device.
		api.fpDestroyPipeline = [](FfxInterface *, FfxPipelineState *, uint32_t) -> FfxErrorCode { return FFX_OK; };
		api.fpCreateResource = create_resource;
		// The SDK also releases synthetic upload resources at index + 1.
		// RD owns its staging allocations, so release all owned textures together.
		api.fpDestroyResource = [](FfxInterface *, FfxResourceInternal, uint32_t) -> FfxErrorCode { return FFX_OK; };
		api.fpRegisterResource = [](FfxInterface *p_api, const FfxResource *p_resource, uint32_t, FfxResourceInternal *r_handle) -> FfxErrorCode {
			const Texture *texture = static_cast<const Texture *>(p_resource->resource);
			r_handle->internalIndex = texture ? int32_t(texture - get(p_api).textures) : FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_NULL;
			return FFX_OK;
		};
		api.fpGetResourceDescription = [](FfxInterface *p_api, FfxResourceInternal p_resource) {
			return get(p_api).textures[p_resource.internalIndex].desc;
		};
		api.fpUnregisterResources = [](FfxInterface *p_api, FfxCommandList, uint32_t) -> FfxErrorCode {
			for (Texture &texture : get(p_api).textures) {
				if (!texture.owned) {
					texture.rid = RID();
				}
			}
			return FFX_OK;
		};
		// The SDK's constants live through scheduling. Record jobs directly into
		// the RD graph, which copies buffer data and retains dependencies itself.
		api.fpStageConstantBufferDataFunc = [](FfxInterface *, void *p_data, uint32_t p_bytes, FfxConstantBuffer *r_cb) -> FfxErrorCode {
			r_cb->data = static_cast<uint32_t *>(p_data);
			r_cb->num32BitEntries = p_bytes / sizeof(uint32_t);
			return FFX_OK;
		};
		api.fpScheduleGpuJob = [](FfxInterface *p_api, const FfxGpuJobDescription *p_job) {
			FSR3Context &ctx = get(p_api);
			if (ctx.status == FFX_OK) {
				ctx.status = ctx.record(*p_job);
			}
			return ctx.status;
		};
		api.fpExecuteGpuJobs = [](FfxInterface *p_api, FfxCommandList, uint32_t) { return get(p_api).status; };

		initialized = ffxFsr3UpscalerContextCreate(&sdk, &desc) == FFX_OK;
#ifdef TESTS_ENABLED
		// Simulate failure allocating the first shared texture.
		if (OS::get_singleton()->get_environment("FLINTWAKE_TEST_FAIL_FSR3") == "1") {
			return false;
		}
#endif
		float min_disocclusion = -0.333f;
		FfxFsr3UpscalerSharedResourceDescriptions shared = {};
		if (!initialized || ffxFsr3UpscalerSetConstant(&sdk, FFX_FSR3UPSCALER_CONFIGURE_UPSCALE_KEY_FMINDISOCCLUSIONACCUMULATION, &min_disocclusion) != FFX_OK ||
				ffxFsr3UpscalerGetSharedResourceDescriptions(&sdk, &shared) != FFX_OK) {
			return false;
		}
		FfxResourceInternal handle;
		return create_resource(&api, &shared.reconstructedPrevNearestDepth, 0, &handle) == FFX_OK &&
				create_resource(&api, &shared.dilatedDepth, 0, &handle) == FFX_OK &&
				create_resource(&api, &shared.dilatedMotionVectors, 0, &handle) == FFX_OK;
	}

	bool upscale(const TemporalUpscalerParameters &p_params) {
		FfxFsr3UpscalerDispatchDescription desc = {};
		desc.commandList = this;
		desc.color = borrow(FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_INPUT_COLOR, p_params.color, FFX_SURFACE_FORMAT_R16G16B16A16_FLOAT, p_params.internal_size);
		desc.depth = borrow(FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_INPUT_DEPTH, p_params.depth, FFX_SURFACE_FORMAT_R32_FLOAT, p_params.internal_size, FFX_RESOURCE_USAGE_DEPTHTARGET);
		desc.motionVectors = borrow(FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_INPUT_MOTION_VECTORS, p_params.velocity, FFX_SURFACE_FORMAT_R16G16_FLOAT, p_params.internal_size);
		desc.reactive = borrow(FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_INPUT_REACTIVE_MASK, p_params.reactive, FFX_SURFACE_FORMAT_R16G16B16A16_FLOAT, p_params.internal_size);
		desc.output = borrow(FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_UPSCALED_OUTPUT, p_params.output, FFX_SURFACE_FORMAT_R16G16B16A16_FLOAT, p_params.target_size, FFX_RESOURCE_USAGE_UAV);
		desc.dilatedDepth = reference(FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_DILATED_DEPTH);
		desc.dilatedMotionVectors = reference(FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_DILATED_MOTION_VECTORS);
		desc.reconstructedPrevNearestDepth = reference(FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_RECONSTRUCTED_PREVIOUS_NEAREST_DEPTH);
		desc.renderSize = { uint32_t(p_params.internal_size.x), uint32_t(p_params.internal_size.y) };
		desc.upscaleSize = { uint32_t(p_params.target_size.x), uint32_t(p_params.target_size.y) };
		desc.motionVectorScale = { float(p_params.internal_size.x), float(p_params.internal_size.y) };
		desc.jitterOffset = { float(p_params.jitter.x), float(p_params.jitter.y) };
		desc.cameraNear = p_params.z_far; // Reverse-Z.
		desc.cameraFar = p_params.z_near;
		desc.cameraFovAngleVertical = p_params.fovy_rad;
		desc.frameTimeDelta = p_params.delta_ms;
		desc.sharpness = p_params.sharpness;
		desc.enableSharpening = p_params.sharpness > 1e-6f;
		desc.preExposure = p_params.pre_exposure;
		desc.viewSpaceToMetersFactor = 1.0f;
		desc.reset = p_params.reset || previous_size != p_params.internal_size;
		if (desc.reset) {
			// The SDK resets accumulation but can still sample these histories.
			// Uninitialized half-float texels may be NaN even with a zero weight.
			for (int id : { FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_INTERNAL_UPSCALED_COLOR_1, FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_INTERNAL_UPSCALED_COLOR_2,
						 FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_LUMA_HISTORY_1, FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_LUMA_HISTORY_2,
						 FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_LUMA_1, FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_LUMA_2, FFX_FSR3UPSCALER_RESOURCE_IDENTIFIER_NEW_LOCKS }) {
				if (RD::get_singleton()->texture_clear(textures[id].rid, Color(0, 0, 0, 0), 0, 1, 0, 1) != OK) {
					return false;
				}
			}
		}
		MaterialStorage::store_camera(p_params.reprojection, reprojection);
		for (Constants &cb : constants) {
			cb.uploaded = false;
		}
		status = FFX_OK;
		// SDK 1.1.4 does not propagate individual scheduling errors.
		if (ffxFsr3UpscalerContextDispatch(&sdk, &desc) != FFX_OK || status != FFX_OK) {
			return false;
		}
		previous_size = p_params.internal_size;
		return true;
	}

	~FSR3Context() {
		if (initialized) {
			ffxFsr3UpscalerContextDestroy(&sdk);
		}
		RD *rd = RD::get_singleton();
		for (Constants &cb : constants) {
			if (cb.buffer.is_valid()) {
				rd->free_rid(cb.buffer);
			}
		}
		for (RID mip : spd_mips) {
			if (mip.is_valid()) {
				rd->free_rid(mip);
			}
		}
		for (Texture &texture : textures) {
			if (texture.owned) {
				rd->free_rid(texture.rid);
			}
		}
	}
};

FSR3Effect::FSR3Effect() {
	device = memnew(Device);
}

FSR3Effect::~FSR3Effect() {
	memdelete(device);
}

bool FSR3Effect::is_supported() {
	return RD::get_singleton()->has_feature(RD::SUPPORTS_IMAGE_ATOMIC_32_BIT);
}

Vector2 FSR3Effect::get_jitter(int p_render_width, int p_target_width, uint64_t p_frame, int &r_index) {
	const int phases = ffxFsr3UpscalerGetJitterPhaseCount(p_render_width, p_target_width);
	ERR_FAIL_COND_V(phases <= 0, Vector2());
	r_index = int(p_frame % phases);
	float x, y;
	ffxFsr3UpscalerGetJitterOffset(&x, &y, r_index, phases);
	return Vector2(x, y);
}

FSR3Context *FSR3Effect::create_context(Size2i p_internal_size, Size2i p_target_size) {
	FSR3Context *context = memnew(FSR3Context);
	if (!context->initialize(device, p_internal_size, p_target_size)) {
		memdelete(context);
		return nullptr;
	}
	return context;
}

void FSR3Effect::destroy_context(FSR3Context *p_context) {
	memdelete(p_context);
}

bool FSR3Effect::upscale(FSR3Context *p_context, const TemporalUpscalerParameters &p_params) {
	return p_context && p_context->upscale(p_params);
}

} // namespace RendererRD
