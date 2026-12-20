#!/usr/bin/env python3
"""Validate Forward+ temporal histories, native FSR and FWUpscalerV1 with Vulkan sync validation."""

import argparse
import fcntl
import json
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

from phase1a_verify import GPU_LOCK, ROOT, clean_env, find_editor_bin

IGPU_LOCK = Path("/var/tmp/godot-igpu.lock")
LAYERS = Path("/var/tmp/flintwake-vk-layers/usr")
WIDTH, HEIGHT = 480, 270
SETTING = "flintwake/scaling_3d/temporal_backend"

MOCK_SHADER_GLSL = """#version 450
#extension GL_EXT_samplerless_texture_functions : require
layout(local_size_x = 8, local_size_y = 8) in;
layout(set = 0, binding = 0, rgba16f) writeonly uniform image2D out_img;
layout(set = 0, binding = 1) uniform texture2D in_img;
void main() {
    ivec2 p = ivec2(gl_GlobalInvocationID.xy);
    ivec2 s = imageSize(out_img);
    if (p.x < s.x && p.y < s.y) {
        ivec2 q = ivec2((vec2(p) + 0.5) * vec2(textureSize(in_img, 0)) / vec2(s));
        imageStore(out_img, p, vec4(texelFetch(in_img, q, 0).r, 0.75, 0.50, 1.0));
    }
}
"""

MOCK_PLUGIN_C = r"""
#include <dlfcn.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "flintwake_upscaler_abi.h"
#include "mock_comp_spv.h"

typedef PFN_vkVoidFunction (*PFN_vkGetDeviceProcAddr_t)(VkDevice, const char *);

#define MOCK_RING 16
_Static_assert(offsetof(FlintwakeUpscalerApiV1, struct_size) == 0, "api size");
_Static_assert(offsetof(FlintwakeUpscalerExtensionsV1, struct_size) == 0, "extension size");
_Static_assert(offsetof(FlintwakeUpscalerCreateInfoV1, struct_size) == 0, "create size");
_Static_assert(offsetof(FlintwakeUpscalerDispatchV1, struct_size) == 0, "dispatch size");
_Static_assert(sizeof(((FlintwakeUpscalerDispatchV1 *)0)->frame_index) == 8, "frame index");

static bool reject(const char *field) {
	const char *value = getenv("FLINTWAKE_MOCK_INVALID");
	return value && !strcmp(value, field);
}

struct MockCtx {
	void *lib;
	VkDevice device;
	PFN_vkCreateShaderModule create_shader;
	PFN_vkDestroyShaderModule destroy_shader;
	PFN_vkCreateDescriptorSetLayout create_dsl;
	PFN_vkDestroyDescriptorSetLayout destroy_dsl;
	PFN_vkCreatePipelineLayout create_pl;
	PFN_vkDestroyPipelineLayout destroy_pl;
	PFN_vkCreateComputePipelines create_pipe;
	PFN_vkDestroyPipeline destroy_pipe;
	PFN_vkCreateDescriptorPool create_pool;
	PFN_vkDestroyDescriptorPool destroy_pool;
	PFN_vkAllocateDescriptorSets alloc_sets;
	PFN_vkUpdateDescriptorSets update_sets;
	PFN_vkCmdBindPipeline cmd_bind_pipe;
	PFN_vkCmdBindDescriptorSets cmd_bind_sets;
	PFN_vkCmdDispatch cmd_dispatch;
	VkDescriptorSetLayout dsl;
	VkPipelineLayout pl;
	VkPipeline pipe;
	VkDescriptorPool pool;
	VkDescriptorSet sets[MOCK_RING];
	int dispatches;
	int fail_at;
};

static bool mock_query_exts(FlintwakeUpscalerExtensionsV1 *out_exts) {
	if (!out_exts || out_exts->struct_size < sizeof(*out_exts)) return false;
	memset(out_exts, 0, sizeof(*out_exts));
	out_exts->struct_size = reject("extensions") ? sizeof(*out_exts) - 1 : sizeof(*out_exts);
	return true;
}

static void mock_destroy(void *raw) {
	struct MockCtx *ctx = (struct MockCtx *)raw;
	if (!ctx) return;
	if (ctx->pipe) ctx->destroy_pipe(ctx->device, ctx->pipe, NULL);
	if (ctx->pl) ctx->destroy_pl(ctx->device, ctx->pl, NULL);
	if (ctx->pool) ctx->destroy_pool(ctx->device, ctx->pool, NULL);
	if (ctx->dsl) ctx->destroy_dsl(ctx->device, ctx->dsl, NULL);
	dlclose(ctx->lib);
	free(ctx);
}

static void *mock_create(const FlintwakeUpscalerCreateInfoV1 *info) {
	if (!info || info->struct_size < sizeof(*info) || !info->device || info->frames_in_flight > MOCK_RING) return NULL;
	if (reject("create")) return NULL;
	void *lib = dlopen("libvulkan.so.1", RTLD_LAZY | RTLD_LOCAL);
	if (!lib) return NULL;
	PFN_vkGetDeviceProcAddr_t gp = (PFN_vkGetDeviceProcAddr_t)dlsym(lib, "vkGetDeviceProcAddr");
	if (!gp) { dlclose(lib); return NULL; }
	struct MockCtx *ctx = (struct MockCtx *)calloc(1, sizeof(struct MockCtx));
	if (!ctx) { dlclose(lib); return NULL; }
	ctx->lib = lib;
	ctx->device = info->device;
#define LOAD(field, fn, type) ctx->field = (type)gp(info->device, fn); if (!ctx->field) { mock_destroy(ctx); return NULL; }
	LOAD(create_shader, "vkCreateShaderModule", PFN_vkCreateShaderModule)
	LOAD(destroy_shader, "vkDestroyShaderModule", PFN_vkDestroyShaderModule)
	LOAD(create_dsl, "vkCreateDescriptorSetLayout", PFN_vkCreateDescriptorSetLayout)
	LOAD(destroy_dsl, "vkDestroyDescriptorSetLayout", PFN_vkDestroyDescriptorSetLayout)
	LOAD(create_pl, "vkCreatePipelineLayout", PFN_vkCreatePipelineLayout)
	LOAD(destroy_pl, "vkDestroyPipelineLayout", PFN_vkDestroyPipelineLayout)
	LOAD(create_pipe, "vkCreateComputePipelines", PFN_vkCreateComputePipelines)
	LOAD(destroy_pipe, "vkDestroyPipeline", PFN_vkDestroyPipeline)
	LOAD(create_pool, "vkCreateDescriptorPool", PFN_vkCreateDescriptorPool)
	LOAD(destroy_pool, "vkDestroyDescriptorPool", PFN_vkDestroyDescriptorPool)
	LOAD(alloc_sets, "vkAllocateDescriptorSets", PFN_vkAllocateDescriptorSets)
	LOAD(update_sets, "vkUpdateDescriptorSets", PFN_vkUpdateDescriptorSets)
	LOAD(cmd_bind_pipe, "vkCmdBindPipeline", PFN_vkCmdBindPipeline)
	LOAD(cmd_bind_sets, "vkCmdBindDescriptorSets", PFN_vkCmdBindDescriptorSets)
	LOAD(cmd_dispatch, "vkCmdDispatch", PFN_vkCmdDispatch)
#undef LOAD
	const char *fail_env = getenv("FLINTWAKE_MOCK_FAIL_AT");
	ctx->fail_at = fail_env ? atoi(fail_env) : 0;

	VkShaderModuleCreateInfo sm_ci = { VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO };
	sm_ci.codeSize = sizeof(mock_comp_spv);
	sm_ci.pCode = mock_comp_spv;
	VkShaderModule sm = VK_NULL_HANDLE;
	if (ctx->create_shader(ctx->device, &sm_ci, NULL, &sm) != VK_SUCCESS) {
		mock_destroy(ctx);
		return NULL;
	}

	VkDescriptorSetLayoutBinding bindings[2] = {
		{ 0, VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL },
		{ 1, VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL }
	};
	VkDescriptorSetLayoutCreateInfo dsl_ci = { VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO };
	dsl_ci.bindingCount = 2;
	dsl_ci.pBindings = bindings;
	if (ctx->create_dsl(ctx->device, &dsl_ci, NULL, &ctx->dsl) != VK_SUCCESS) {
		ctx->destroy_shader(ctx->device, sm, NULL);
		mock_destroy(ctx);
		return NULL;
	}

	VkPipelineLayoutCreateInfo pl_ci = { VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO };
	pl_ci.setLayoutCount = 1;
	pl_ci.pSetLayouts = &ctx->dsl;
	if (ctx->create_pl(ctx->device, &pl_ci, NULL, &ctx->pl) != VK_SUCCESS) {
		ctx->destroy_shader(ctx->device, sm, NULL);
		mock_destroy(ctx);
		return NULL;
	}

	VkComputePipelineCreateInfo pipe_ci = { VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO };
	pipe_ci.stage.sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO;
	pipe_ci.stage.stage = VK_SHADER_STAGE_COMPUTE_BIT;
	pipe_ci.stage.module = sm;
	pipe_ci.stage.pName = "main";
	pipe_ci.layout = ctx->pl;
	VkResult pr = ctx->create_pipe(ctx->device, VK_NULL_HANDLE, 1, &pipe_ci, NULL, &ctx->pipe);
	ctx->destroy_shader(ctx->device, sm, NULL);
	if (pr != VK_SUCCESS) {
		mock_destroy(ctx);
		return NULL;
	}

	VkDescriptorPoolSize pool_sizes[2] = {
		{ VK_DESCRIPTOR_TYPE_STORAGE_IMAGE, MOCK_RING }, { VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE, MOCK_RING }
	};
	VkDescriptorPoolCreateInfo pool_ci = { VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO };
	pool_ci.maxSets = MOCK_RING;
	pool_ci.poolSizeCount = 2;
	pool_ci.pPoolSizes = pool_sizes;
	if (ctx->create_pool(ctx->device, &pool_ci, NULL, &ctx->pool) != VK_SUCCESS) {
		mock_destroy(ctx);
		return NULL;
	}

	VkDescriptorSetLayout layouts[MOCK_RING];
	for (int i = 0; i < MOCK_RING; i++) layouts[i] = ctx->dsl;
	VkDescriptorSetAllocateInfo alloc_ci = { VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO };
	alloc_ci.descriptorPool = ctx->pool;
	alloc_ci.descriptorSetCount = MOCK_RING;
	alloc_ci.pSetLayouts = layouts;
	if (ctx->alloc_sets(ctx->device, &alloc_ci, ctx->sets) != VK_SUCCESS) {
		mock_destroy(ctx);
		return NULL;
	}
	printf("MOCK_CREATE %u %u\n", info->target_width, info->target_height);
	return ctx;
}

static bool mock_dispatch(void *raw, const FlintwakeUpscalerDispatchV1 *params) {
	struct MockCtx *ctx = (struct MockCtx *)raw;
	if (!ctx || !params || params->struct_size < sizeof(*params) || !params->command_buffer ||
		!params->color.view || !params->output.view || params->exposure.view) return false;
	printf("MOCK_FRAME %llu %u %u %d %.6f %.6f %.6f %.6f %.6f %.6f\n",
		(unsigned long long)params->frame_index, params->target_width, params->target_height, params->reset,
		params->jitter_x, params->jitter_y, params->z_near, params->z_far, params->fovy_rad, params->delta_ms);
	VkDescriptorSet set = ctx->sets[ctx->dispatches % MOCK_RING];
	ctx->dispatches++;
	// Deliberately leave the output untouched on failure.
	if (ctx->fail_at > 0 && ctx->dispatches >= ctx->fail_at) return false;

	VkDescriptorImageInfo images[2] = {
		{ VK_NULL_HANDLE, params->output.view, VK_IMAGE_LAYOUT_GENERAL },
		{ VK_NULL_HANDLE, params->color.view, VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL }
	};
	VkWriteDescriptorSet writes[2] = { 0 };
	for (uint32_t i = 0; i < 2; i++) {
		writes[i].sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;
		writes[i].dstSet = set;
		writes[i].dstBinding = i;
		writes[i].descriptorCount = 1;
		writes[i].descriptorType = i ? VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE : VK_DESCRIPTOR_TYPE_STORAGE_IMAGE;
		writes[i].pImageInfo = &images[i];
	}
	ctx->update_sets(ctx->device, 2, writes, 0, NULL);

	ctx->cmd_bind_pipe(params->command_buffer, VK_PIPELINE_BIND_POINT_COMPUTE, ctx->pipe);
	ctx->cmd_bind_sets(params->command_buffer, VK_PIPELINE_BIND_POINT_COMPUTE, ctx->pl, 0, 1, &set, 0, NULL);
	ctx->cmd_dispatch(params->command_buffer, (params->target_width + 7) / 8, (params->target_height + 7) / 8, 1);

	return true;
}

static int32_t mock_phase_count(int32_t render_w, int32_t target_w) {
	(void)render_w;
	(void)target_w;
	return 8;
}

static bool mock_jitter_offset(int32_t idx, int32_t count, float *ox, float *oy) {
	if (!ox || !oy || idx < 0 || idx >= count) return false;
	*ox = reject("jitter") ? 1.01f : 0.125f + 0.0625f * idx;
	*oy = -0.25f;
	return true;
}

bool flintwake_upscaler_get_api(uint32_t abi_version, FlintwakeUpscalerApiV1 *out_api) {
	if (abi_version != FLINTWAKE_UPSCALER_ABI_VERSION || !out_api || out_api->struct_size < sizeof(*out_api)) return false;
	puts("MOCK_LOAD");
	memset(out_api, 0, sizeof(*out_api));
	out_api->struct_size = reject("api") ? sizeof(*out_api) - 1 : sizeof(*out_api);
	out_api->abi_version = FLINTWAKE_UPSCALER_ABI_VERSION;
	out_api->query_vulkan_extensions = mock_query_exts;
	out_api->create_context = mock_create;
	out_api->destroy_context = mock_destroy;
	out_api->dispatch = mock_dispatch;
	out_api->get_jitter_phase_count = mock_phase_count;
	out_api->get_jitter_offset = mock_jitter_offset;
	return true;
}
"""

# Reuse the moving foreground and camera from the TAA regression. Capture
# floating-point pixels before conversion to PNG so NaNs cannot be hidden.
PROBE = """extends "res://moving.gd"

func _ready() -> void:
	super()
	get_viewport().use_hdr_2d = true
	if OS.get_environment("FLINTWAKE_PROBE") == "exposure":
		_cam.attributes = CameraAttributesPractical.new()
		_cam.attributes.auto_exposure_enabled = true
		_cam.attributes.exposure_multiplier = 0.5
	RenderingServer.frame_post_draw.connect(capture)

func capture() -> void:
	if _frame == 3 and _cam.attributes:
		_cam.attributes.exposure_multiplier = 2.0
	var failed := _frame == 3 and OS.get_environment("FLINTWAKE_MOCK_FAIL_AT") == "3"
	if _frame != 7 and not failed:
		return
	var image := get_viewport().get_texture().get_image()
	if image.get_format() not in [Image.FORMAT_RGBH, Image.FORMAT_RGBAH]:
		get_tree().quit(2)
		return
	image.convert(Image.FORMAT_RGBH)
	var file := FileAccess.open("res://failed.rgbh" if failed else "res://capture.rgbh", FileAccess.WRITE)
	file.store_buffer(image.get_data())
	file.close()
	if failed:
		return
	image.convert(Image.FORMAT_RGB8)
	image.linear_to_srgb()
	image.save_png("res://capture.png")
"""


# Drive actual renderer RIDs so that camera and scenario identity change
# independently, and exercise multiview without an XR headset or a window.
FAMILY_PROBE = """extends "res://moving.gd"

var viewport := RID()
var camera := RID()
var alternate := RID()
var scenario := RID()
var stereo := false

func _ready() -> void:
	super()
	get_viewport().disable_3d = true
	stereo = OS.get_environment("FLINTWAKE_PROBE") == "stereo"
	viewport = RenderingServer.viewport_create()
	RenderingServer.viewport_set_size(viewport, 321, 181, 2 if stereo else 1)
	RenderingServer.viewport_set_use_hdr_2d(viewport, true)
	RenderingServer.viewport_set_scaling_3d_mode(viewport, RenderingServer.VIEWPORT_SCALING_3D_MODE_FSR2)
	RenderingServer.viewport_set_scaling_3d_scale(viewport, 1.0)
	if not stereo:
		RenderingServer.viewport_set_msaa_3d(viewport, RenderingServer.VIEWPORT_MSAA_4X)
	RenderingServer.viewport_set_scenario(viewport, get_world_3d().scenario)
	scenario = RenderingServer.scenario_create()
	camera = RenderingServer.camera_create()
	alternate = RenderingServer.camera_create()
	for cam in [camera, alternate]:
		RenderingServer.camera_set_perspective(cam, 70.0, 0.1, 100.0)
		RenderingServer.camera_set_transform(cam, _cam.global_transform)
	if stereo:
		var lenses: Array[Projection] = [
			Projection.create_perspective(64.0, 321.0 / 181.0, 0.1, 110.0),
			Projection.create_perspective(72.0, 321.0 / 181.0, 0.2, 170.0)]
		var eyes: Array[Transform3D] = [
			Transform3D(Basis(Vector3.UP, 0.03), Vector3(-0.045, 0, 0.025)),
			Transform3D(Basis(Vector3.UP, -0.03), Vector3(0.045, 0, -0.025))]
		RenderingServer.camera_set_xr_projections(camera, lenses, eyes)
	RenderingServer.viewport_attach_camera(viewport, camera)
	RenderingServer.viewport_set_active(viewport, true)
	RenderingServer.frame_post_draw.connect(capture)

func _process(_delta: float) -> void:
	_frame += 1
	if _frame < 17 and _frame not in [1, 9]:
		return
	_fg_box.position.x = -0.6 + float(_frame) * 0.04
	match _frame:
		18:
			RenderingServer.viewport_attach_camera(viewport, alternate)
		19:
			RenderingServer.viewport_set_scenario(viewport, scenario)
		20:
			RenderingServer.viewport_set_scenario(viewport, get_world_3d().scenario)
		21:
			RenderingServer.camera_set_orthogonal(alternate, 6.0, 0.1, 100.0)
		22:
			RenderingServer.camera_set_perspective(alternate, 70.0, 0.1, 100.0)
		23:
			RenderingServer.viewport_set_size(viewport, 385, 217)
		25:
			RenderingServer.viewport_set_size(viewport, 321, 181)
	RenderingServer.viewport_set_update_mode(viewport, RenderingServer.VIEWPORT_UPDATE_ONCE)

func read_layers(texture: RID, frame: int, count: int) -> void:
	var rd := RenderingServer.get_rendering_device()
	var color := RenderingServer.texture_get_rd_texture(texture)
	for layer in count:
		var data := rd.texture_get_data(color, layer)
		var file := FileAccess.open("res://frame%d-%d.rgba16f" % [frame, layer], FileAccess.WRITE)
		file.store_buffer(data)
		file.close()

func capture() -> void:
	if _frame in [17, 21, 23, 25]:
		RenderingServer.call_on_render_thread(read_layers.bind(RenderingServer.viewport_get_texture(viewport), _frame, 2 if stereo else 1))
	if _frame == (17 if stereo else 25):
		set_process(false)
		get_tree().quit()

func _exit_tree() -> void:
	for resource in [viewport, camera, alternate, scenario]:
		if resource.is_valid():
			RenderingServer.free_rid(resource)
"""


def build_mock_plugin(work: Path) -> Path:
    plugin_dir = work / "plugins"
    plugin_dir.mkdir(mode=0o700)
    comp = plugin_dir / "mock.comp"
    spv = plugin_dir / "mock.comp.spv"
    spv_h = plugin_dir / "mock_comp_spv.h"
    comp.write_text(MOCK_SHADER_GLSL)
    subprocess.run(["glslc", "-O", str(comp), "-o", str(spv)], check=True)
    words = struct.unpack(f"<{len(spv.read_bytes()) // 4}I", spv.read_bytes())
    spv_h.write_text(
        "static const uint32_t mock_comp_spv[] = {\n"
        + ", ".join(f"0x{w:08x}u" for w in words)
        + "\n};\n"
    )
    src = plugin_dir / "mock_upscaler.c"
    so = plugin_dir / "libmock_upscaler.so"
    src.write_text(MOCK_PLUGIN_C)
    abi_dir = ROOT / "servers/rendering/renderer_rd/effects"
    vk_inc = ROOT / "thirdparty/vulkan/include"
    subprocess.run(
        [
            "clang",
            "-std=c11",
            "-shared",
            "-fPIC",
            "-O2",
            "-I",
            str(plugin_dir),
            "-I",
            str(abi_dir),
            "-I",
            str(vk_inc),
            str(src),
            "-ldl",
            "-o",
            str(so),
        ],
        check=True,
    )
    (plugin_dir / "libmock_link.so").symlink_to(so)
    (work / "linked-plugins").symlink_to(plugin_dir, target_is_directory=True)
    (work / "linked-parent").symlink_to(work, target_is_directory=True)
    return plugin_dir


def check_family(project: Path, log: str, stereo: bool, plugin: bool) -> None:
    frames = [(17, 321, 181)]
    if not stereo:
        frames.extend([(21, 321, 181), (23, 385, 217), (25, 321, 181)])
    eyes = 2 if stereo else 1
    for frame, width, height in frames:
        images = []
        for eye in range(eyes):
            path = project / f"frame{frame}-{eye}.rgba16f"
            data = path.read_bytes()
            assert len(data) == width * height * 8, (path, len(data))
            pixels = [channel for (channel,) in struct.iter_unpack("<e", data)]
            assert all(map(math.isfinite, pixels)), path
            red = pixels[::4]
            assert max(red) - min(red) > 0.3, f"Missing geometry in {path}"
            if plugin:
                marked = all(abs(g - 0.75) < 0.02 for g in pixels[1::4])
                assert marked == (frame != 21), f"Unexpected temporal output in {path}"
            images.append(red)
        if stereo:
            assert sum(abs(x - y) for x, y in zip(*images)) / len(images[0]) > 0.001, "Identical stereo layers"
    if not plugin:
        return
    assert log.count("MOCK_LOAD") == 1, "Library reloaded during resize"
    assert log.count("MOCK_CREATE") == (2 if stereo else 3), log
    records = [list(map(float, row.split())) for row in re.findall(r"^MOCK_FRAME (.+)$", log, re.M)]
    # The first three renders are eight engine frames apart. An orthographic
    # render does not dispatch. Each resize restarts the sample sequence.
    expected = [(0, 321, 1), (1, 321, 0), (2, 321, 0)]
    if not stereo:
        expected += [
            (3, 321, 1), (4, 321, 1), (5, 321, 1), (6, 321, 1),
            (0, 385, 1), (1, 385, 0), (0, 321, 1),
        ]
    assert len(records) == len(expected) * eyes, records
    for i, (frame, width, reset) in enumerate(expected):
        family = sorted(records[i * eyes : (i + 1) * eyes], key=lambda row: row[6])
        for eye, row in enumerate(family):
            index, w, h, cut, x, y, near, far, fov, delta = row
            assert (index, w, h, cut) == (frame, width, 181 if width == 321 else 217, reset), records
            assert (x, y) == (0.125 + 0.0625 * (frame % 8), -0.25), row
            lens = [(0.1, 110, 64), (0.2, 170, 72)][eye] if stereo else (0.1, 100, 70)
            for actual, reference in zip((near, far, math.degrees(fov)), lens):
                assert math.isclose(actual, reference, rel_tol=0.001), (row, lens)
            assert 1.0 < delta < 1000.0, row


def render(
    editor: Path,
    work: Path,
    case_name: str,
    backend: str,
    device: str,
    *,
    gpu_index: int | None = None,
    extra_env: dict[str, str] | None = None,
    expect_fallback: list[tuple[str, str, str, str]] | None = None,
    expect_shader_prefix: str | None = None,
    expect_mock: bool = False,
    probe: str = "moving",
) -> list[float]:
    project = work / case_name
    project.mkdir()
    source = ROOT / "tools/flintwake/tests/taa_test"
    shutil.copy(source / "main.tscn", project / "main.tscn")
    shutil.copy(source / "main.gd", project / "moving.gd")
    family = probe in ("resize", "stereo")
    width, height, scale = (1920, 1080, 1.0) if probe == "exposure" else (WIDTH, HEIGHT, 0.67)
    (project / "main.gd").write_text(FAMILY_PROBE if family else PROBE)
    (project / "project.godot").write_text(
        'config_version=5\n[application]\nconfig/name="Upscaler test"\nrun/main_scene="res://main.tscn"\n'
        f"[display]\nwindow/size/viewport_width={width}\nwindow/size/viewport_height={height}\n"
        f'[rendering]\nrenderer/rendering_method="forward_plus"\nscaling_3d/mode=2\nscaling_3d/scale={scale}\n'
        f'{SETTING}="{backend}"\n'
        + ("[xr]\nshaders/enabled=true\n" if probe == "stereo" else "")
    )
    env = clean_env({f"XDG_{key}_HOME": str(work / key) for key in ("DATA", "CACHE", "CONFIG")})
    env.pop("FLINTWAKE_TAA_OUT", None)
    env.pop("FLINTWAKE_UPSCALER_PATH", None)
    env.pop("FLINTWAKE_MOCK_FAIL_AT", None)
    env.pop("FLINTWAKE_MOCK_INVALID", None)
    env.pop("FLINTWAKE_TEST_FAIL_FSR2", None)
    env.pop("FLINTWAKE_TEST_FAIL_FSR3", None)
    env["FLINTWAKE_PROBE"] = probe
    if extra_env:
        env.update(extra_env)
    if LAYERS.is_dir():
        env.setdefault("VK_ADD_LAYER_PATH", str(LAYERS / "share/vulkan/explicit_layer.d"))
        env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, [str(LAYERS / "lib"), env.get("LD_LIBRARY_PATH")]))
    log = project / "render.log"
    telemetry = project / "events.jsonl"
    with log.open("w") as output, telemetry.open("w") as events:
        cmd = [
            str(editor),
            "--path",
            str(project),
            "--display-driver",
            "offscreen",
            "--audio-driver",
            "Dummy",
            "--gpu-validation=sync",
            "--pso-telemetry",
            f"--error-fd={events.fileno()}",
            "--fixed-fps",
            "60",
            "--quit-after",
            "32" if family else "12",
        ]
        if gpu_index is not None:
            cmd.extend(["--gpu-index", str(gpu_index)])
        result = subprocess.run(
            cmd,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            pass_fds=(events.fileno(),),
            timeout=180,
        )
    text = log.read_text()
    assert result.returncode == 0, f"{log}: exit {result.returncode}\n{text[-1800:]}"
    gpu = next((line for line in text.splitlines() if "Forward+ - Using Device" in line), "")
    assert gpu, f"Missing Forward+ device in {log}"
    assert device.lower() in gpu.lower(), f"Required {device}, got {gpu}"
    assert "was leaked" not in text and "were leaked" not in text, log
    records = [json.loads(line) for line in telemetry.read_text().splitlines()]
    assert any(r["type"] == "vk_validation_layers" and r["sync"] for r in records), telemetry
    bad_vk = [
        r for r in records
        if r["type"] == "vk_validation"
        and (r.get("severity") == "error" or r.get("is_sync_hazard") or r.get("message_type") == "VALIDATION")
    ]
    assert not bad_vk, f"{telemetry}: {bad_vk}"
    non_driver_warnings = [
        r for r in records
        if r.get("type") == "warning"
        and "Failed to serialize pipeline cache object" not in str(r.get("error", ""))
    ]
    assert not non_driver_warnings, f"{telemetry}: unexpected warnings: {non_driver_warnings}"
    summary = next(r for r in records if r["type"] == "run_summary")
    assert summary["clean_shutdown"] and not any(
        summary[key]
        for key in (
            "errors",
            "shader_errors",
            "script_errors",
            "printerrs",
            "dropped_errors",
            "dropped_telemetry",
        )
    ), summary
    fallback = [(r["level"], r["from"], r["to"], r["reason"]) for r in records if r["type"] == "upscaler_fallback"]
    expected_fb = expect_fallback if expect_fallback is not None else []
    assert fallback == expected_fb, f"{case_name}: expected fallback {expected_fb}, got {fallback}"
    shaders = {r["shader"] for r in records if r["type"] == "pipeline_compile"}
    if expect_shader_prefix is not None:
        assert any(s.startswith(expect_shader_prefix + "AccumulatePassShaderRD") for s in shaders), telemetry
    if family:
        check_family(project, text, probe == "stereo", expect_mock)
        print(f"PASS {case_name} ({gpu}, finite HDR layers, {len(fallback)} fallback events)", flush=True)
        return []
    data = (project / "capture.rgbh").read_bytes()
    assert len(data) == width * height * 6, log
    if probe == "exposure":
        assert all(math.isfinite(c) for (c,) in struct.iter_unpack("<e", data)), log
        red = [r for (r,) in struct.iter_unpack("<e94x", data)]
        assert max(red) - min(red) > 0.1, log
        print(f"PASS {case_name} ({gpu}, {width}x{height}, finite HDR, exposure change)")
        return []
    if env.get("FLINTWAKE_MOCK_FAIL_AT") == "3":
        # Assert recovery on the actual failed frame, before next-frame FSR3.
        failed = (project / "failed.rgbh").read_bytes()
        assert len(failed) == len(data) and all(math.isfinite(c) for (c,) in struct.iter_unpack("<e", failed)), log
        green = [g for (g,) in struct.iter_unpack("<2xe2x", failed)]
        assert max(green) - min(green) > 0.3, "Stale plugin marker or flat image on the failed frame"
    pixels = [channel for (channel,) in struct.iter_unpack("<e", data)]
    assert all(map(math.isfinite, pixels)), log
    red = pixels[::3]
    assert max(red) - min(red) > 0.3, "Missing geometry or flat frame"
    if expect_mock:
        assert all(abs(g - 0.75) < 0.02 for g in pixels[1::3]), log
        assert all(abs(b - 0.50) < 0.02 for b in pixels[2::3]), log
    print(f"PASS {case_name} ({gpu}, {len(pixels)} finite channels, {len(fallback)} fallback events)")
    return pixels


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-device", default="", help="Required Vulkan device substring, e.g. 'RTX 4060'")
    parser.add_argument("--gpu-index", type=int, default=None, help="Optional Vulkan --gpu-index (e.g. 0 for Intel)")
    parser.add_argument("--skip-mock-plugin", action="store_true", help="Skip compiling/running the MIT mock .so plugin")
    args = parser.parse_args()
    editor = find_editor_bin().resolve()
    qa = Path("/var/tmp/flintwake-qa")
    if not os.access(qa if qa.exists() else qa.parent, os.W_OK):
        qa = ROOT / "local-data" / "qa"
        qa.mkdir(parents=True, exist_ok=True)
        (qa.parent / ".gdignore").touch()
    else:
        qa.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="upscaler-", dir=qa))
    print(f"Captures and logs in {work}", flush=True)
    plugin_dir = None if args.skip_mock_plugin else build_mock_plugin(work)
    lock_path = IGPU_LOCK if "intel" in args.require_device.lower() else GPU_LOCK
    with lock_path.open("r" if lock_path.exists() else "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stock = render(
            editor, work, "fsr2", "fsr2", args.require_device,
            gpu_index=args.gpu_index, expect_shader_prefix="Fsr2",
        )
        native = render(
            editor, work, "fsr3_1", "fsr3_1", args.require_device,
            gpu_index=args.gpu_index, expect_shader_prefix="Fsr3",
        )
        render(
            editor, work, "fsr3-1080p-exposure", "fsr3_1", args.require_device,
            gpu_index=args.gpu_index, probe="exposure", expect_shader_prefix="Fsr3",
        )
        # The editor wrapper enables test-only allocation failure injection.
        failed_fsr3 = [("warning", "fsr3_1", "fsr2", "fsr3_context")]
        recovered = render(
            editor, work, "fsr3-to-fsr2", "fsr3_1", args.require_device,
            gpu_index=args.gpu_index, extra_env={"FLINTWAKE_TEST_FAIL_FSR3": "1"},
            expect_fallback=failed_fsr3, expect_shader_prefix="Fsr2",
        )
        assert sum(abs(a - b) for a, b in zip(stock, recovered)) / len(stock) < 0.001
        render(
            editor, work, "fsr3-to-spatial", "fsr3_1", args.require_device,
            gpu_index=args.gpu_index, extra_env={"FLINTWAKE_TEST_FAIL_FSR3": "1", "FLINTWAKE_TEST_FAIL_FSR2": "1"},
            expect_fallback=failed_fsr3 + [("warning", "fsr2", "spatial", "fsr2_context")],
        )
        missing = render(
            editor, work, "plugin-nonexistent", "plugin:nonexistent", args.require_device,
            gpu_index=args.gpu_index,
            expect_fallback=[("warning", "plugin:nonexistent", "fsr3_1", "plugin_unavailable")],
            expect_shader_prefix="Fsr3",
        )
        for backend, prefix in (("fsr2", "Fsr2"), ("fsr3_1", "Fsr3")):
            for probe in ("resize", "stereo"):
                render(
                    editor, work, f"{backend}-{probe}", backend, args.require_device,
                    gpu_index=args.gpu_index, probe=probe, expect_shader_prefix=prefix,
                )
        if plugin_dir is not None:
            mock = "plugin:libmock_upscaler.so"
            mock_env = {"FLINTWAKE_UPSCALER_PATH": str(plugin_dir)}
            for probe in ("resize", "stereo"):
                render(
                    editor, work, f"mock-{probe}", mock, args.require_device,
                    gpu_index=args.gpu_index, probe=probe, expect_mock=True,
                    extra_env={"FLINTWAKE_UPSCALER_PATH": os.pathsep.join(["relative", str(work / "linked-parent/plugins")])},
                )
            for field, reason in (
                ("api", "plugin_unavailable"),
                ("extensions", "plugin_unavailable"),
                ("jitter", "plugin_jitter"),
                ("create", "plugin_dispatch"),
                ("directory", "plugin_unavailable"),
            ):
                invalid_env = {**mock_env, "FLINTWAKE_MOCK_INVALID": field}
                if field == "directory":
                    invalid_env["FLINTWAKE_UPSCALER_PATH"] = str(work / "linked-plugins")
                render(
                    editor, work, f"mock-reject-{field}", mock, args.require_device,
                    gpu_index=args.gpu_index, extra_env=invalid_env, expect_shader_prefix="Fsr3",
                    expect_fallback=[("warning", mock, "fsr3_1", reason)],
                )
            render(
                editor, work, "plugin-mock-ok", "plugin:libmock_upscaler.so", args.require_device,
                gpu_index=args.gpu_index,
                extra_env={"FLINTWAKE_UPSCALER_PATH": str(plugin_dir)},
                expect_fallback=[],
                expect_mock=True,
            )
            mid_fail = render(
                editor, work, "plugin-mock-midfail", "plugin:libmock_upscaler.so", args.require_device,
                gpu_index=args.gpu_index,
                extra_env={"FLINTWAKE_UPSCALER_PATH": str(plugin_dir), "FLINTWAKE_MOCK_FAIL_AT": "3"},
                expect_fallback=[("warning", "plugin:libmock_upscaler.so", "fsr3_1", "plugin_dispatch")],
                expect_shader_prefix="Fsr3",
            )
            symlink_rej = render(
                editor, work, "plugin-symlink-reject", "plugin:libmock_link.so", args.require_device,
                gpu_index=args.gpu_index,
                extra_env={"FLINTWAKE_UPSCALER_PATH": str(plugin_dir)},
                expect_fallback=[("warning", "plugin:libmock_link.so", "fsr3_1", "plugin_unavailable")],
                expect_shader_prefix="Fsr3",
            )
            assert sum(abs(a - b) for a, b in zip(native, symlink_rej)) / len(native) < 0.001
            assert sum(abs(a - b) for a, b in zip(native, mid_fail)) / len(native) < 0.05
    mae = sum(abs(a - b) for a, b in zip(stock, native)) / len(native)
    fallback_mae = sum(abs(a - b) for a, b in zip(native, missing)) / len(native)
    assert mae < 0.04 and fallback_mae < 0.001, (mae, fallback_mae)
    print(f"PASS linear HDR mean absolute difference vs FSR2 {mae:.6f}, vs fallback {fallback_mae:.6f}")


if __name__ == "__main__":
    main()
