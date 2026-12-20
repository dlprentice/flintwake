/**************************************************************************/
/*  apex_renderer.cpp                                                     */
/**************************************************************************/
/*                         This file is part of:                          */
/*                           FLINTWAKE ENGINE                             */
/*                   (MIT fork of Godot Engine 4.8)                       */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "apex_renderer.h"

#include "core/config/engine.h"
#include "core/config/project_settings.h"
#include "core/error/error_pipe.h"
#include "core/math/math_funcs.h"
#include "core/os/os.h"
#include "core/string/print_string.h"
#include "core/variant/callable.h"
#include "servers/rendering/renderer_rd/apex/apex_cull.glsl.gen.h"
#include "servers/rendering/renderer_rd/apex/apex_expand_multimesh.glsl.gen.h"
#include "servers/rendering/renderer_rd/apex/apex_finalize.glsl.gen.h"
#include "servers/rendering/renderer_rd/storage_rd/material_storage.h"
#include "servers/rendering/renderer_rd/storage_rd/mesh_storage.h"
#include "servers/rendering/renderer_rd/uniform_set_cache_rd.h"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstring>

using namespace RendererSceneRenderImplementation;

namespace RendererRD {

struct ApexRenderer::ComputeShaders {
	ApexExpandMultimeshShaderRD expand_shader;
	RID expand_version;
	RID expand_shader_rd;
	RID expand_pipeline;

	ApexCullShaderRD cull_shader;
	RID cull_version;
	RID cull_shader_rd;
	RID cull_pipeline;

	ApexFinalizeShaderRD finalize_shader;
	RID finalize_version;
	RID finalize_shader_rd;
	RID finalize_pipeline;
};

namespace {

struct alignas(16) ApexCullParamsUBO {
	float frustum_planes[6][4];
	float cam_pos_znear[4];
	float lod_cam_pos_znear[4];
	float lod_proj_scale;
	float error_threshold_px;
	uint32_t total_work_tasks;
	uint32_t work_item_count;
	uint32_t bucket_count;
	uint32_t max_visible_clusters;
	uint32_t pass_flags;
	uint32_t pad0;
};
static_assert(sizeof(ApexCullParamsUBO) == 160, "ApexCullParamsUBO must match std140 layout (160 bytes)");

struct ExpandPushConstant {
	uint32_t job_index;
	float lod_bias;
	uint32_t pad0;
	uint32_t pad1;
};

struct FinalizePushConstant {
	uint32_t total_work_tasks;
	uint32_t bucket_count;
	uint32_t max_visible_clusters;
	uint32_t pad;
};

struct CompletedStatsRecord {
	uint64_t renderer_generation = 0;
	uint64_t frame_id = 0;
	uint64_t pool_uid = 0;
	uint32_t stats_slot = 0;
	bool is_shadow = false;
	ApexStatsGPU stats = {};
	bool valid = false;
};

struct ApexStatsStaticInbox {
	std::atomic<uint64_t> active_generation{ 0 };
	std::atomic<uint64_t> next_generation{ 1 };
	std::mutex mutex;
	LocalVector<CompletedStatsRecord> records;
};

static ApexStatsStaticInbox &get_stats_inbox() {
	static ApexStatsStaticInbox inbox;
	return inbox;
}

class ApexStatsReadbackCallable final : public CallableCustom {
	uint64_t renderer_generation = 0;
	uint64_t frame_id = 0;
	uint64_t pool_uid = 0;
	uint32_t stats_slot = 0;
	bool is_shadow = false;

	static bool _cmp_equal(const CallableCustom *p_a, const CallableCustom *p_b) { return p_a == p_b; }
	static bool _cmp_less(const CallableCustom *p_a, const CallableCustom *p_b) { return p_a < p_b; }

public:
	ApexStatsReadbackCallable(uint64_t p_gen, uint64_t p_frame, uint64_t p_pool_uid, uint32_t p_slot, bool p_shadow) :
			renderer_generation(p_gen), frame_id(p_frame), pool_uid(p_pool_uid), stats_slot(p_slot), is_shadow(p_shadow) {}

	virtual uint32_t hash() const override {
		uint32_t h = hash_murmur3_one_64(renderer_generation);
		h = hash_murmur3_one_64(frame_id, h);
		h = hash_murmur3_one_64(pool_uid, h);
		h = hash_murmur3_one_32(stats_slot, h);
		return hash_fmix32(h);
	}

	virtual String get_as_text() const override { return "ApexStatsReadbackCallable"; }
	virtual CompareEqualFunc get_compare_equal_func() const override { return &_cmp_equal; }
	virtual CompareLessFunc get_compare_less_func() const override { return &_cmp_less; }

	virtual bool is_valid() const override {
		return renderer_generation != 0 && get_stats_inbox().active_generation.load(std::memory_order_acquire) == renderer_generation;
	}

	virtual ObjectID get_object() const override { return ObjectID(); }

	virtual void call(const Variant **p_arguments, int p_argcount, Variant &r_return_value, Callable::CallError &r_call_error) const override {
		r_call_error.error = Callable::CallError::CALL_OK;
		r_return_value = Variant();
		ApexStatsStaticInbox &inbox = get_stats_inbox();
		if (renderer_generation == 0 || inbox.active_generation.load(std::memory_order_acquire) != renderer_generation) {
			return;
		}
		CompletedStatsRecord rec;
		rec.renderer_generation = renderer_generation;
		rec.frame_id = frame_id;
		rec.pool_uid = pool_uid;
		rec.stats_slot = stats_slot;
		rec.is_shadow = is_shadow;
		if (p_argcount >= 1 && p_arguments[0] && p_arguments[0]->get_type() == Variant::PACKED_BYTE_ARRAY) {
			const PackedByteArray src = *p_arguments[0];
			if (uint32_t(src.size()) >= sizeof(ApexStatsGPU)) {
				memcpy(&rec.stats, src.ptr(), sizeof(ApexStatsGPU));
				rec.valid = true;
			}
		}
		std::lock_guard<std::mutex> lock(inbox.mutex);
		if (inbox.active_generation.load(std::memory_order_acquire) == renderer_generation) {
			inbox.records.push_back(rec);
		}
	}
};

static _FORCE_INLINE_ uint32_t _next_pow2_u32(uint32_t v, uint32_t min_v) {
	uint32_t res = MAX(min_v, 1u);
	while (res < v && res < (1u << 30)) {
		res <<= 1u;
	}
	return MAX(res, v);
}

static _FORCE_INLINE_ uint32_t _align_up_quantum_u32(uint32_t v, uint32_t min_v, uint32_t quantum) {
	const uint64_t base = MAX(uint64_t(v), uint64_t(min_v));
	// Add 12.5% growth headroom rounded up to quantum to avoid frequent reallocations without 2x pow2 bloat.
	const uint64_t padded = base + (base >> 3);
	const uint64_t aligned = ((padded + uint64_t(quantum) - 1ULL) / uint64_t(quantum)) * uint64_t(quantum);
	return (aligned > UINT32_MAX) ? UINT32_MAX : uint32_t(aligned);
}

static _FORCE_INLINE_ void _store_inward_plane(const Plane &p_pl, float r_out[4]) {
	// Godot Projection::get_projection_planes() returns outward-pointing planes where
	// normal.dot(p) - d <= 0 means INSIDE. Negating gives inward (-normal).dot(p) + d >= 0.
	r_out[0] = float(-p_pl.normal.x);
	r_out[1] = float(-p_pl.normal.y);
	r_out[2] = float(-p_pl.normal.z);
	r_out[3] = float(p_pl.d);
}

} // namespace

bool ApexRenderer::is_enabled() {
	if (OS *os = OS::get_singleton()) {
		String env = os->get_environment("FLINTWAKE_APEX").strip_edges().to_lower();
		if (!env.is_empty()) {
			return env == "1" || env == "true" || env == "on" || env == "yes";
		}
	}
	if (ProjectSettings *ps = ProjectSettings::get_singleton()) {
		if (ps->has_setting("rendering/flintwake/apex_meshlets")) {
			return bool(ps->get_setting("rendering/flintwake/apex_meshlets"));
		}
	}
	return false;
}

ApexRenderer::ApexRenderer() {
}

ApexRenderer::~ApexRenderer() {
	shutdown();
}

bool ApexRenderer::_ensure_initialized() {
	if (initialized) {
		return true;
	}
	if (init_failed) {
		return false;
	}

	RD *rd = RD::get_singleton();
	if (!rd) {
		return false;
	}

	// Verify GPU descriptor & dispatch limits before enabling Apex.
	// Forward+ graphics shaders with APEX_VERTEX_PULLING bind up to 17 SSBOs across Sets 0/1/2.
	const uint64_t ssbo_per_stage = uint64_t(rd->limit_get(RD::LIMIT_MAX_STORAGE_BUFFERS_PER_SHADER_STAGE));
	const uint64_t ssbo_per_set = uint64_t(rd->limit_get(RD::LIMIT_MAX_STORAGE_BUFFERS_PER_UNIFORM_SET));
	const uint64_t ubo_max = uint64_t(rd->limit_get(RD::LIMIT_MAX_UNIFORM_BUFFER_SIZE));
	if ((ssbo_per_stage > 0 && ssbo_per_stage < 17) || (ssbo_per_set > 0 && ssbo_per_set < 17) || (ubo_max > 0 && ubo_max < sizeof(ApexCullParamsUBO))) {
		WARN_PRINT("ApexRenderer: GPU storage/uniform descriptor limits are below Apex minimums (17 SSBOs); disabling Apex.");
		init_failed = true;
		return false;
	}

	const uint64_t raw_wg_x = uint64_t(rd->limit_get(RD::LIMIT_MAX_COMPUTE_WORKGROUP_COUNT_X));
	const uint64_t raw_wg_y = uint64_t(rd->limit_get(RD::LIMIT_MAX_COMPUTE_WORKGROUP_COUNT_Y));
	const uint64_t raw_max_draw_idx = uint64_t(rd->limit_get(RD::LIMIT_MAX_DRAW_INDEXED_INDEX));
	max_wg_x = (raw_wg_x > 0) ? uint32_t(MIN(raw_wg_x, uint64_t(UINT32_MAX))) : 65535u;
	max_wg_y = (raw_wg_y > 0) ? uint32_t(MIN(raw_wg_y, uint64_t(UINT32_MAX))) : 65535u;
	// Enforce Vulkan spec guaranteed minimum maxStorageBufferRange (128 MiB) so no SSBO
	// can ever violate VUID-VkWriteDescriptorSet-descriptorType-00333 on any Vulkan GPU.
	max_ssbo_range = 128ULL * 1024ULL * 1024ULL;
	const uint64_t draw_idx_slots = (raw_max_draw_idx > 63ULL) ? (raw_max_draw_idx >> APEX_LOCAL_VERT_BITS) : uint64_t(APEX_MAX_VISIBLE_CLUSTERS_HARD);
	max_vis_clusters_device = uint32_t(MIN(uint64_t(APEX_MAX_VISIBLE_CLUSTERS_HARD), MIN(draw_idx_slots, max_ssbo_range / sizeof(ApexVisibleClusterGPU))));
	max_compacted_indices_device = uint32_t(MIN(16777216ULL, max_ssbo_range / sizeof(uint32_t)));
	max_draw_instances_device = uint32_t(MIN(1048576ULL, max_ssbo_range / sizeof(ApexDrawInstanceGPU)));
	const uint64_t wg_2d = uint64_t(max_wg_x) * uint64_t(max_wg_y);
	max_2d_tasks = MIN(uint64_t(0x3FFFFFFFULL), (wg_2d > (0x3FFFFFFFULL / 64ULL)) ? 0x3FFFFFFFULL : (wg_2d * 64ULL));

	ApexStatsStaticInbox &inbox = get_stats_inbox();
	renderer_generation = inbox.next_generation.fetch_add(1, std::memory_order_acq_rel);
	inbox.active_generation.store(renderer_generation, std::memory_order_release);

	cluster_cache.initialize();

	shaders = memnew(ComputeShaders);
	Vector<String> modes;
	modes.push_back("\n");

	shaders->expand_shader.initialize(modes);
	shaders->expand_version = shaders->expand_shader.version_create();
	shaders->expand_shader_rd = shaders->expand_shader.version_get_shader(shaders->expand_version, 0);
	if (shaders->expand_shader_rd.is_valid()) {
		shaders->expand_pipeline = rd->compute_pipeline_create(shaders->expand_shader_rd);
	}

	shaders->cull_shader.initialize(modes);
	shaders->cull_version = shaders->cull_shader.version_create();
	shaders->cull_shader_rd = shaders->cull_shader.version_get_shader(shaders->cull_version, 0);
	if (shaders->cull_shader_rd.is_valid()) {
		shaders->cull_pipeline = rd->compute_pipeline_create(shaders->cull_shader_rd);
	}

	shaders->finalize_shader.initialize(modes);
	shaders->finalize_version = shaders->finalize_shader.version_create();
	shaders->finalize_shader_rd = shaders->finalize_shader.version_get_shader(shaders->finalize_version, 0);
	if (shaders->finalize_shader_rd.is_valid()) {
		shaders->finalize_pipeline = rd->compute_pipeline_create(shaders->finalize_shader_rd);
	}

	if (shaders->expand_pipeline.is_null() || shaders->cull_pipeline.is_null() || shaders->finalize_pipeline.is_null()) {
		ERR_PRINT("ApexRenderer: failed to compile one or more Apex compute pipelines; disabling Apex.");
		init_failed = true;
		shutdown();
		return false;
	}

	initialized = true;
	return true;
}

void ApexRenderer::_free_pool(PassBufferSet &p_pool) {
	RD *rd = RD::get_singleton();
	if (rd) {
		auto free_if = [&](RID &r) {
			if (r.is_valid()) {
				rd->free_rid(r);
				r = RID();
			}
		};
		free_if(p_pool.compacted_index_array);
		free_if(p_pool.compacted_indices_buf);
		free_if(p_pool.draw_instances_buf);
		free_if(p_pool.work_items_buf);
		free_if(p_pool.bucket_ranges_buf);
		free_if(p_pool.counters_buf);
		free_if(p_pool.indirect_args_buf);
		free_if(p_pool.expand_jobs_buf);
		free_if(p_pool.visible_clusters_buf);
		free_if(p_pool.cull_params_ubo);
		for (uint32_t s = 0; s < STATS_RING_SLOTS; s++) {
			free_if(p_pool.stats_bufs[s]);
		}
	}
	p_pool = PassBufferSet();
}

void ApexRenderer::_unpin_and_clear_prepared_passes() {
	for (uint32_t pi = 0; pi < prepared_passes.size(); pi++) {
		const PreparedPass &pass = prepared_passes[pi];
		for (uint32_t di = 0; di < pass.dispatches.size(); di++) {
			cluster_cache.unpin_slab(pass.dispatches[di].slab_index);
		}
	}
	prepared_passes.clear();
}

void ApexRenderer::shutdown() {
	ApexStatsStaticInbox &inbox = get_stats_inbox();
	if (renderer_generation != 0) {
		uint64_t expected = renderer_generation;
		inbox.active_generation.compare_exchange_strong(expected, 0, std::memory_order_acq_rel);
		std::lock_guard<std::mutex> lock(inbox.mutex);
		inbox.records.clear();
		renderer_generation = 0;
	}

	_unpin_and_clear_prepared_passes();
	for (const KeyValue<PoolKey, PassBufferSet *> &E : pass_pools) {
		if (E.value) {
			_free_pool(*E.value);
			memdelete(E.value);
		}
	}
	pass_pools.clear();
	pools_by_uid.clear();
	pending_frame_stats.clear();
	current_drawn_frame = 0;
	cumulative_overflow_total = 0;
	cached_main_view_key = 0;
	has_cached_main_cam = false;

	cluster_cache.shutdown();

	if (shaders) {
		RD *rd = RD::get_singleton();
		if (rd) {
			if (shaders->expand_pipeline.is_valid()) {
				rd->free_rid(shaders->expand_pipeline);
			}
			if (shaders->cull_pipeline.is_valid()) {
				rd->free_rid(shaders->cull_pipeline);
			}
			if (shaders->finalize_pipeline.is_valid()) {
				rd->free_rid(shaders->finalize_pipeline);
			}
		}
		if (shaders->expand_version.is_valid()) {
			shaders->expand_shader.version_free(shaders->expand_version);
		}
		if (shaders->cull_version.is_valid()) {
			shaders->cull_shader.version_free(shaders->cull_version);
		}
		if (shaders->finalize_version.is_valid()) {
			shaders->finalize_shader.version_free(shaders->finalize_version);
		}
		memdelete(shaders);
		shaders = nullptr;
	}

	initialized = false;
}

void ApexRenderer::_retire_idle_pools(bool p_under_pressure) {
	const uint64_t idle_threshold = p_under_pressure ? 1ULL : 30ULL;
	LocalVector<PoolKey> to_retire;
	for (const KeyValue<PoolKey, PassBufferSet *> &E : pass_pools) {
		PassBufferSet *p = E.value;
		if (!p) {
			to_retire.push_back(E.key);
			continue;
		}
		bool has_live_readback = false;
		for (uint32_t s = 0; s < STATS_RING_SLOTS; s++) {
			if (p->stats_slot_in_flight[s]) {
				if (current_frame > p->stats_slot_frame[s] + 8ULL) {
					p->stats_slot_in_flight[s] = false;
				} else {
					has_live_readback = true;
				}
			}
		}
		if (!has_live_readback && p->last_used_frame != UINT64_MAX && current_frame > p->last_used_frame + idle_threshold) {
			to_retire.push_back(E.key);
		}
	}
	for (const PoolKey &k : to_retire) {
		if (PassBufferSet **pp = pass_pools.getptr(k)) {
			PassBufferSet *p = *pp;
			pass_pools.erase(k);
			if (p) {
				pools_by_uid.erase(p->pool_uid);
				_free_pool(*p);
				memdelete(p);
			}
		}
	}
}

void ApexRenderer::_dispatch_2d(RD *p_rd, RD::ComputeListID p_cl, uint64_t p_invocations) const {
	const uint64_t groups = (p_invocations + 63ULL) / 64ULL;
	if (groups == 0) {
		return;
	}
	const uint32_t gx = uint32_t(MIN(groups, uint64_t(max_wg_x)));
	const uint64_t gy64 = (groups + uint64_t(gx) - 1ULL) / uint64_t(gx);
	if (gy64 == 0 || gy64 > uint64_t(max_wg_y)) {
		ERR_PRINT_ONCE("ApexRenderer: compute dispatch exceeds device maxComputeWorkGroupCount.y; skipping dispatch.");
		return;
	}
	p_rd->compute_list_dispatch(p_cl, gx, uint32_t(gy64), 1);
}

void ApexRenderer::_recompute_pool_allocated_bytes(PassBufferSet &p_pool) {
	uint64_t stats_bytes = 0;
	for (uint32_t s = 0; s < STATS_RING_SLOTS; s++) {
		if (p_pool.stats_bufs[s].is_valid()) {
			stats_bytes += sizeof(ApexStatsGPU);
		}
	}
	p_pool.allocated_bytes =
			(p_pool.draw_instances_buf.is_valid() ? uint64_t(p_pool.draw_instances_cap) * sizeof(ApexDrawInstanceGPU) : 0ULL) +
			(p_pool.work_items_buf.is_valid() ? uint64_t(p_pool.work_items_cap) * sizeof(ApexCullWorkItemGPU) : 0ULL) +
			(p_pool.bucket_ranges_buf.is_valid() ? uint64_t(p_pool.bucket_ranges_cap) * sizeof(ApexBucketRangeGPU) : 0ULL) +
			(p_pool.counters_buf.is_valid() ? uint64_t(p_pool.counters_u32_cap) * sizeof(uint32_t) : 0ULL) +
			(p_pool.indirect_args_buf.is_valid() ? uint64_t(p_pool.indirect_args_cap) * sizeof(ApexIndexedIndirectCmd) : 0ULL) +
			(p_pool.expand_jobs_buf.is_valid() ? uint64_t(p_pool.expand_jobs_cap) * sizeof(ApexMultiMeshExpandJobGPU) : 0ULL) +
			(p_pool.visible_clusters_buf.is_valid() ? uint64_t(p_pool.visible_clusters_cap) * sizeof(ApexVisibleClusterGPU) : 0ULL) +
			(p_pool.compacted_indices_buf.is_valid() ? uint64_t(p_pool.compacted_indices_cap) * sizeof(uint32_t) : 0ULL) +
			(p_pool.cull_params_ubo.is_valid() ? sizeof(ApexCullParamsUBO) : 0ULL) +
			stats_bytes;
}

uint64_t ApexRenderer::_compute_transient_vram_bytes() const {
	uint64_t total = 0;
	for (const KeyValue<PoolKey, PassBufferSet *> &E : pass_pools) {
		if (E.value) {
			total += E.value->allocated_bytes;
		}
	}
	return total;
}

float ApexRenderer::_read_lod_error_px(bool p_is_shadow) const {
	const char *env_name = p_is_shadow ? "FLINTWAKE_APEX_SHADOW_LOD_ERROR" : "FLINTWAKE_APEX_LOD_ERROR";
	if (OS *os = OS::get_singleton()) {
		String env = os->get_environment(env_name).strip_edges();
		if (!env.is_empty() && env.is_valid_float()) {
			return MAX(0.0f, float(env.to_float()));
		}
		if (p_is_shadow) {
			// Also allow FLINTWAKE_APEX_LOD_ERROR=0 to force full-res in both main and shadow passes.
			String main_env = os->get_environment("FLINTWAKE_APEX_LOD_ERROR").strip_edges();
			if (!main_env.is_empty() && main_env.is_valid_float() && float(main_env.to_float()) <= 0.0f) {
				return 0.0f;
			}
		}
	}
	const char *setting = p_is_shadow ? "rendering/flintwake/apex_shadow_lod_error_px" : "rendering/flintwake/apex_lod_error_px";
	if (ProjectSettings *ps = ProjectSettings::get_singleton()) {
		if (ps->has_setting(setting)) {
			return MAX(0.0f, float(ps->get_setting(setting)));
		}
	}
	return 1.25f;
}

void ApexRenderer::_publish_completed_frame_stats(uint64_t p_frame_id, const FrameStatsAccum &p_acc) {
	{
		std::lock_guard<std::mutex> tlock(telemetry_mutex);
		current_telemetry.gpu_stats_frame_id = p_frame_id;
		current_telemetry.gpu_stats_drawn_frame = p_acc.drawn_frame;
		current_telemetry.gpu_stats_suppressed_tris_main = p_acc.suppressed_tris_main;
		current_telemetry.gpu_submitted_clusters_main = p_acc.submitted_main;
		current_telemetry.gpu_visible_clusters_main = p_acc.visible_main;
		current_telemetry.gpu_culled_lod_main = p_acc.culled_lod_main;
		current_telemetry.gpu_culled_frustum_main = p_acc.culled_frustum_main;
		current_telemetry.gpu_culled_cone_main = p_acc.culled_cone_main;
		current_telemetry.gpu_overflow_clusters_main = p_acc.overflow_main;
		current_telemetry.gpu_visible_triangles_main = p_acc.visible_tris_main;
		current_telemetry.gpu_submitted_clusters_shadow = p_acc.submitted_shadow;
		current_telemetry.gpu_visible_clusters_shadow = p_acc.visible_shadow;
		current_telemetry.gpu_overflow_clusters_shadow = p_acc.overflow_shadow;
		current_telemetry.gpu_visible_triangles_shadow = p_acc.visible_tris_shadow;
		current_telemetry.gpu_overflow_total = cumulative_overflow_total;
	}

	// Emit lossless per-completed-frame GPU stats record so multi-frame drain bursts never overwrite an earlier frame.
	if (ErrorPipe::is_enabled()) {
		char buf[768];
		snprintf(buf, sizeof(buf),
				"\"render_frame\":%llu,\"drawn_frame\":%llu,\"suppressed_tris_main\":%llu,"
				"\"gpu_submitted_main\":%llu,\"gpu_visible_main\":%llu,"
				"\"gpu_culled_lod_main\":%llu,\"gpu_culled_frustum_main\":%llu,\"gpu_culled_cone_main\":%llu,"
				"\"gpu_overflow_main\":%llu,\"gpu_visible_tris_main\":%llu,"
				"\"gpu_submitted_shadow\":%llu,\"gpu_visible_shadow\":%llu,\"gpu_overflow_shadow\":%llu,"
				"\"gpu_visible_tris_shadow\":%llu,\"gpu_overflow_total\":%llu",
				(unsigned long long)p_frame_id,
				(unsigned long long)p_acc.drawn_frame,
				(unsigned long long)p_acc.suppressed_tris_main,
				(unsigned long long)p_acc.submitted_main,
				(unsigned long long)p_acc.visible_main,
				(unsigned long long)p_acc.culled_lod_main,
				(unsigned long long)p_acc.culled_frustum_main,
				(unsigned long long)p_acc.culled_cone_main,
				(unsigned long long)p_acc.overflow_main,
				(unsigned long long)p_acc.visible_tris_main,
				(unsigned long long)p_acc.submitted_shadow,
				(unsigned long long)p_acc.visible_shadow,
				(unsigned long long)p_acc.overflow_shadow,
				(unsigned long long)p_acc.visible_tris_shadow,
				(unsigned long long)cumulative_overflow_total);
		ErrorPipe::emit_event("apex_gpu_stats", "info", buf);
	}
}

void ApexRenderer::_drain_stats_inbox() {
	ApexStatsStaticInbox &inbox = get_stats_inbox();
	LocalVector<CompletedStatsRecord> local;
	{
		std::lock_guard<std::mutex> lock(inbox.mutex);
		if (!inbox.records.is_empty()) {
			local = std::move(inbox.records);
			inbox.records.clear();
		}
	}
	if (local.is_empty()) {
		return;
	}

	LocalVector<uint64_t> completed_frames;

	for (uint32_t i = 0; i < local.size(); i++) {
		const CompletedStatsRecord &r = local[i];
		if (r.renderer_generation != renderer_generation) {
			continue;
		}
		if (PassBufferSet **pp = pools_by_uid.getptr(r.pool_uid)) {
			if (*pp && r.stats_slot < STATS_RING_SLOTS && (*pp)->stats_slot_frame[r.stats_slot] == r.frame_id) {
				(*pp)->stats_slot_in_flight[r.stats_slot] = false;
			}
		}
		FrameStatsAccum *acc = pending_frame_stats.getptr(r.frame_id);
		if (!acc) {
			if (r.valid) {
				cumulative_overflow_total += r.stats.overflow_clusters;
			}
			continue;
		}
		if (r.is_shadow) {
			acc->received_shadow_pools++;
		} else {
			acc->received_main_pools++;
		}
		if (r.valid) {
			cumulative_overflow_total += r.stats.overflow_clusters;
			if (r.is_shadow) {
				acc->submitted_shadow += r.stats.submitted_clusters;
				acc->visible_shadow += r.stats.visible_clusters;
				acc->overflow_shadow += r.stats.overflow_clusters;
				acc->visible_tris_shadow += r.stats.visible_triangles;
			} else {
				acc->submitted_main += r.stats.submitted_clusters;
				acc->visible_main += r.stats.visible_clusters;
				acc->culled_lod_main += r.stats.culled_lod;
				acc->culled_frustum_main += r.stats.culled_frustum;
				acc->culled_cone_main += r.stats.culled_cone;
				acc->overflow_main += r.stats.overflow_clusters;
				acc->visible_tris_main += r.stats.visible_triangles;
			}
		} else {
			// Invalid/empty readback payload: reject the entire frame sample instead of publishing partial totals.
			acc->incomplete = true;
		}
		if (!acc->published && acc->finalized_submission &&
				acc->received_main_pools >= acc->expected_main_pools &&
				acc->received_shadow_pools >= acc->expected_shadow_pools) {
			acc->published = true;
			completed_frames.push_back(r.frame_id);
		}
	}

	if (completed_frames.size() > 1) {
		std::sort(completed_frames.ptr(), completed_frames.ptr() + completed_frames.size());
	}
	for (uint64_t fid : completed_frames) {
		if (FrameStatsAccum *acc = pending_frame_stats.getptr(fid)) {
			FrameStatsAccum done = *acc;
			pending_frame_stats.erase(fid);
			if (!done.incomplete) {
				_publish_completed_frame_stats(fid, done);
			}
		}
	}

	// Prune stale frame accumulators (>16 frames old) so memory stays O(1).
	LocalVector<uint64_t> old_frames;
	for (const KeyValue<uint64_t, FrameStatsAccum> &E : pending_frame_stats) {
		if (current_frame != UINT64_MAX && current_frame > E.key + 16ULL) {
			old_frames.push_back(E.key);
		}
	}
	for (uint64_t fid : old_frames) {
		pending_frame_stats.erase(fid);
	}
}

void ApexRenderer::begin_frame(uint64_t p_render_frame) {
	if (!is_enabled()) {
		return;
	}
	if (!_ensure_initialized()) {
		return;
	}
	if (current_frame == p_render_frame) {
		return; // Already initialized for this render frame (multiple shadow batches / viewports share frame).
	}

	// Finalize previous render frame's multi-viewport stats accumulator now that ALL viewports
	// and shadow passes of that render frame have finished submitting.
	if (current_frame != UINT64_MAX) {
		if (FrameStatsAccum *prev_acc = pending_frame_stats.getptr(current_frame)) {
			if (prev_acc->expected_main_pools + prev_acc->expected_shadow_pools > 0) {
				prev_acc->finalized_submission = true;
				{
					std::lock_guard<std::mutex> tlock(telemetry_mutex);
					prev_acc->suppressed_tris_main = current_telemetry.cpu_suppressed_tris_main;
				}
				if (!prev_acc->published &&
						prev_acc->received_main_pools >= prev_acc->expected_main_pools &&
						prev_acc->received_shadow_pools >= prev_acc->expected_shadow_pools) {
					FrameStatsAccum completed = *prev_acc;
					pending_frame_stats.erase(current_frame);
					if (!completed.incomplete) {
						_publish_completed_frame_stats(current_frame, completed);
					}
				}
			} else {
				pending_frame_stats.erase(current_frame);
			}
		}
	}

	// Unpin slabs held by previous frame's prepared passes now that all draw lists have completed.
	_unpin_and_clear_prepared_passes();

	current_frame = p_render_frame;
	// Match Main::iteration()'s post-draw Engine::increment_frames_drawn() value read on the next _process().
	current_drawn_frame = Engine::get_singleton() ? (uint64_t(Engine::get_singleton()->get_frames_drawn()) + 1ULL) : 0ULL;
	main_views_emitted_this_frame = 0;
	cached_lod_error_main_px = _read_lod_error_px(false);
	cached_lod_error_shadow_px = _read_lod_error_px(true);

	_drain_stats_inbox();

	bool under_pressure = false;
	if (RD *rd = RD::get_singleton()) {
		const FlintwakeMemoryBudgetStatus st = rd->get_memory_budget_status();
		under_pressure = st.adaptive_enabled && st.pressure != FLINTWAKE_MEMORY_PRESSURE_NORMAL;
	}
	_retire_idle_pools(under_pressure);

	cluster_cache.begin_frame(p_render_frame, _compute_transient_vram_bytes());

	std::lock_guard<std::mutex> tlock(telemetry_mutex);
	current_telemetry.enabled = true;
	current_telemetry.frame_id = p_render_frame;
	current_telemetry.drawn_frame = current_drawn_frame;
	current_telemetry.cpu_admitted_elements = 0;
	current_telemetry.cpu_admitted_instances = 0;
	current_telemetry.cpu_admitted_runs = 0;
	current_telemetry.cpu_suppressed_stock_draws = 0;
	current_telemetry.cpu_stock_fallback_draws = 0;
	current_telemetry.cpu_skip_not_resident = 0;
	current_telemetry.cpu_skip_pso_compiling = 0;
	current_telemetry.cpu_skip_cap_or_budget = 0;
	current_telemetry.cpu_suppressed_tris_main = 0;
	current_telemetry.cpu_indirect_draws_main = 0;
	current_telemetry.cpu_indirect_draws_shadow = 0;
	current_telemetry.cpu_active_slabs = 0;
}

void ApexRenderer::note_main_camera(float p_proj_scale_px, float p_znear, uint32_t p_viewport_width_px, bool p_is_ortho, uint64_t p_view_key) {
	if (Math::is_finite(p_proj_scale_px) && p_proj_scale_px > 1e-6f) {
		cached_main_proj_scale = p_proj_scale_px;
	}
	if (Math::is_finite(p_znear) && p_znear > 1e-6f) {
		cached_main_znear = p_znear;
	}
	cached_main_viewport_width_px = MAX(p_viewport_width_px, 1u);
	cached_main_view_key = p_view_key;
	cached_main_is_ortho = p_is_ortho;
	has_cached_main_cam = true;
}

bool ApexRenderer::_ensure_pool_capacities(
		PassBufferSet &p_pool,
		uint32_t p_draw_instances,
		uint32_t p_work_items,
		uint32_t p_buckets,
		uint32_t p_expand_jobs,
		uint32_t p_req_vis_cap,
		uint32_t p_req_idx_cap) {
	RD *rd = RD::get_singleton();
	if (!rd) {
		return false;
	}

	const uint32_t req_counters = 8u + 2u * MAX(p_buckets, 1u);
	const uint32_t want_di = MAX(p_draw_instances, 1u);
	const uint32_t want_wi = MAX(p_work_items, 1u);
	const uint32_t want_bk = MAX(p_buckets, 1u);
	const uint32_t want_ej = MAX(p_expand_jobs, 1u);
	const uint32_t want_vis = MAX(p_req_vis_cap, 1024u);
	const uint32_t want_idx = MAX(p_req_idx_cap, 3072u);

	auto plan_cap = [&](bool p_valid, uint32_t p_cur_cap, uint32_t p_needed, uint32_t p_min_cap, uint32_t p_elem_bytes, uint32_t p_quantum, uint32_t &r_next_cap, uint64_t &r_new_alloc_bytes) -> bool {
		if (p_needed <= p_cur_cap && p_valid) {
			r_next_cap = p_cur_cap;
			return true;
		}
		uint32_t nc = (p_quantum > 0) ? _align_up_quantum_u32(p_needed, p_min_cap, p_quantum) : _next_pow2_u32(p_needed, p_min_cap);
		uint64_t bytes = uint64_t(nc) * uint64_t(p_elem_bytes);
		if (bytes > max_ssbo_range) {
			// Fall back to exact needed size if padding overshoots max_ssbo_range.
			nc = p_needed;
			bytes = uint64_t(nc) * uint64_t(p_elem_bytes);
		}
		if (bytes == 0 || bytes > max_ssbo_range) {
			return false;
		}
		// Charge FULL new allocation size (not delta) because the old buffer remains alive until deferred-free retires.
		r_new_alloc_bytes += bytes;
		r_next_cap = nc;
		return true;
	};

	uint64_t total_new_alloc_bytes = 0;
	uint32_t nc_di = 0, nc_wi = 0, nc_bk = 0, nc_ct = 0, nc_ia = 0, nc_ej = 0, nc_vis = 0, nc_idx = 0;
	if (!plan_cap(p_pool.draw_instances_buf.is_valid(), p_pool.draw_instances_cap, want_di, 256u, sizeof(ApexDrawInstanceGPU), 0u, nc_di, total_new_alloc_bytes) ||
			!plan_cap(p_pool.work_items_buf.is_valid(), p_pool.work_items_cap, want_wi, 256u, sizeof(ApexCullWorkItemGPU), 0u, nc_wi, total_new_alloc_bytes) ||
			!plan_cap(p_pool.bucket_ranges_buf.is_valid(), p_pool.bucket_ranges_cap, want_bk, 32u, sizeof(ApexBucketRangeGPU), 0u, nc_bk, total_new_alloc_bytes) ||
			!plan_cap(p_pool.counters_buf.is_valid(), p_pool.counters_u32_cap, req_counters, 128u, sizeof(uint32_t), 0u, nc_ct, total_new_alloc_bytes) ||
			!plan_cap(p_pool.indirect_args_buf.is_valid(), p_pool.indirect_args_cap, want_bk, 32u, sizeof(ApexIndexedIndirectCmd), 0u, nc_ia, total_new_alloc_bytes) ||
			!plan_cap(p_pool.expand_jobs_buf.is_valid(), p_pool.expand_jobs_cap, want_ej, 16u, sizeof(ApexMultiMeshExpandJobGPU), 0u, nc_ej, total_new_alloc_bytes) ||
			!plan_cap(p_pool.visible_clusters_buf.is_valid(), p_pool.visible_clusters_cap, want_vis, 4096u, sizeof(ApexVisibleClusterGPU), 4096u, nc_vis, total_new_alloc_bytes) ||
			!plan_cap(p_pool.compacted_indices_buf.is_valid() && p_pool.compacted_index_array.is_valid(), p_pool.compacted_indices_cap, want_idx, 65536u, sizeof(uint32_t), 65536u, nc_idx, total_new_alloc_bytes)) {
		return false;
	}
	if (p_pool.cull_params_ubo.is_null()) {
		total_new_alloc_bytes += sizeof(ApexCullParamsUBO);
	}
	for (uint32_t s = 0; s < STATS_RING_SLOTS; s++) {
		if (p_pool.stats_bufs[s].is_null()) {
			total_new_alloc_bytes += sizeof(ApexStatsGPU);
		}
	}
	if (total_new_alloc_bytes > 0 && !cluster_cache.try_reserve_transient(total_new_alloc_bytes, _compute_transient_vram_bytes())) {
		return false;
	}

	uint64_t spent_bytes = 0;
	auto finish_pool_growth = [&](bool p_ok) -> bool {
		_recompute_pool_allocated_bytes(p_pool);
		if (total_new_alloc_bytes > spent_bytes) {
			cluster_cache.release_transient_reservation(total_new_alloc_bytes - spent_bytes);
		}
		return p_ok;
	};

	auto grow_ssbo = [&](RID &r_buf, uint32_t &r_cap, uint32_t p_new_cap, uint32_t p_elem_bytes, BitField<RD::StorageBufferUsage> p_usage = 0) -> bool {
		if (p_new_cap <= r_cap && r_buf.is_valid()) {
			return true;
		}
		const uint64_t bytes = uint64_t(p_new_cap) * uint64_t(p_elem_bytes);
		RID nb = rd->storage_buffer_create(uint32_t(bytes), Span<uint8_t>(), p_usage);
		if (nb.is_null()) {
			return false;
		}
		if (r_buf.is_valid()) {
			rd->free_rid(r_buf);
		}
		r_buf = nb;
		r_cap = p_new_cap;
		spent_bytes += bytes;
		return true;
	};

	if (!grow_ssbo(p_pool.draw_instances_buf, p_pool.draw_instances_cap, nc_di, sizeof(ApexDrawInstanceGPU)) ||
			!grow_ssbo(p_pool.work_items_buf, p_pool.work_items_cap, nc_wi, sizeof(ApexCullWorkItemGPU)) ||
			!grow_ssbo(p_pool.bucket_ranges_buf, p_pool.bucket_ranges_cap, nc_bk, sizeof(ApexBucketRangeGPU)) ||
			!grow_ssbo(p_pool.counters_buf, p_pool.counters_u32_cap, nc_ct, sizeof(uint32_t)) ||
			!grow_ssbo(p_pool.indirect_args_buf, p_pool.indirect_args_cap, nc_ia, sizeof(ApexIndexedIndirectCmd), RD::STORAGE_BUFFER_USAGE_DISPATCH_INDIRECT) ||
			!grow_ssbo(p_pool.expand_jobs_buf, p_pool.expand_jobs_cap, nc_ej, sizeof(ApexMultiMeshExpandJobGPU)) ||
			!grow_ssbo(p_pool.visible_clusters_buf, p_pool.visible_clusters_cap, nc_vis, sizeof(ApexVisibleClusterGPU))) {
		return finish_pool_growth(false);
	}

	// Keep physical compacted_indices_cap at exact quantum-aligned capacity (never round down mod 3).
	if (nc_idx > p_pool.compacted_indices_cap || p_pool.compacted_indices_buf.is_null() || p_pool.compacted_index_array.is_null()) {
		RID nb = rd->index_buffer_create(nc_idx, RD::INDEX_BUFFER_FORMAT_UINT32, Span<uint8_t>(), false, RD::BUFFER_CREATION_AS_STORAGE_BIT);
		if (nb.is_null()) {
			return finish_pool_growth(false);
		}
		// Charge buffer bytes immediately: if index_array_create() fails, nb stays physically allocated until deferred disposal.
		spent_bytes += uint64_t(nc_idx) * sizeof(uint32_t);
		RID na = rd->index_array_create(nb, 0, nc_idx);
		if (na.is_null()) {
			rd->free_rid(nb);
			return finish_pool_growth(false);
		}
		if (p_pool.compacted_index_array.is_valid()) {
			rd->free_rid(p_pool.compacted_index_array);
		}
		if (p_pool.compacted_indices_buf.is_valid()) {
			rd->free_rid(p_pool.compacted_indices_buf);
		}
		p_pool.compacted_indices_buf = nb;
		p_pool.compacted_index_array = na;
		p_pool.compacted_indices_cap = nc_idx;
	}

	if (p_pool.cull_params_ubo.is_null()) {
		p_pool.cull_params_ubo = rd->uniform_buffer_create(sizeof(ApexCullParamsUBO));
		if (p_pool.cull_params_ubo.is_null()) {
			return finish_pool_growth(false);
		}
		spent_bytes += sizeof(ApexCullParamsUBO);
	}

	for (uint32_t s = 0; s < STATS_RING_SLOTS; s++) {
		if (p_pool.stats_bufs[s].is_null()) {
			p_pool.stats_bufs[s] = rd->storage_buffer_create(sizeof(ApexStatsGPU));
			if (p_pool.stats_bufs[s].is_null()) {
				return finish_pool_growth(false);
			}
			spent_bytes += sizeof(ApexStatsGPU);
		}
	}

	return finish_pool_growth(true);
}

uint32_t ApexRenderer::prepare_pass(
		const ApexPassDesc &p_desc,
		const LocalVector<ApexCandidateRun> &p_candidates,
		const LocalVector<ApexPlainInstanceTransform> &p_plain_instances,
		uint32_t p_element_count,
		LocalVector<uint8_t> &r_owned_mask,
		uint32_t &r_suppressed_stock_draws,
		uint32_t &r_apex_indirect_draws) {
	r_owned_mask.clear();
	r_suppressed_stock_draws = 0;
	r_apex_indirect_draws = 0;

	if (!initialized || p_candidates.is_empty() || p_element_count == 0 || p_desc.default_apex_shader_rd.is_null()) {
		return UINT32_MAX;
	}

	RD *rd = RD::get_singleton();
	MeshStorage *ms = MeshStorage::get_singleton();
	UniformSetCacheRD *usc = UniformSetCacheRD::get_singleton();
	if (!rd || !ms || !usc) {
		return UINT32_MAX;
	}

	// Stage 1: Preflight residency + pipelines for every candidate BEFORE suppressing any stock draw.
	struct AdmittedRun {
		uint32_t candidate_idx = 0;
		ApexResidentSurface resident;
		RID depth_pipeline;
		RID color_pipeline;
		RID multimesh_buffer;
		uint32_t multimesh_stride_vec4 = 3;
	};

	// Group admitted runs by slab_index.
	HashMap<uint32_t, LocalVector<AdmittedRun>> slab_runs;
	uint32_t skip_not_resident = 0;
	uint32_t skip_pso_compiling = 0;
	uint32_t skip_cap_or_budget = 0;

	for (uint32_t ci = 0; ci < p_candidates.size(); ci++) {
		const ApexCandidateRun &cand = p_candidates[ci];
		if (!cand.shader || !cand.shader->is_valid() || !cand.mesh_surface || !cand.mesh_rid.is_valid()) {
			skip_cap_or_budget++;
			continue;
		}
		if (cand.material_uniform_set.is_valid() && !rd->uniform_set_is_valid(cand.material_uniform_set)) {
			skip_cap_or_budget++;
			continue;
		}

		RID mm_buf;
		uint32_t mm_stride = 3;
		if (cand.is_multimesh) {
			if (!cand.multimesh_rid.is_valid() || cand.multimesh_instance_count == 0) {
				skip_cap_or_budget++;
				continue;
			}
			mm_buf = ms->_multimesh_get_buffer_rd_rid(cand.multimesh_rid);
			if (mm_buf.is_null()) {
				skip_cap_or_budget++;
				continue;
			}
			mm_stride = 3u + (cand.multimesh_has_color ? 1u : 0u) + (cand.multimesh_has_custom_data ? 1u : 0u);
			const uint64_t mm_bytes = ms->multimesh_get_buffer_byte_size(cand.multimesh_rid);
			const uint64_t elem_bytes = uint64_t(mm_stride) * 16ULL;
			const uint64_t curr_end = (uint64_t(cand.multimesh_curr_motion_offset) + uint64_t(cand.multimesh_instance_count)) * elem_bytes;
			const uint64_t prev_end = (uint64_t(cand.multimesh_prev_motion_offset) + uint64_t(cand.multimesh_instance_count)) * elem_bytes;
			if (mm_bytes == 0 || mm_bytes > max_ssbo_range || curr_end > mm_bytes || prev_end > mm_bytes) {
				skip_cap_or_budget++;
				continue;
			}
		}

		ApexResidentSurface resident;
		const bool is_alpha_scissor = cand.shader->uses_alpha_clip || cand.shader->uses_discard;
		const bool requires_normals = !p_desc.is_shadow && (cand.shader->uses_normal || !cand.shader->unshaded);
		const bool requires_tangents = cand.shader->uses_tangent && !cand.shader->writes_tangent;
		if (!cluster_cache.request_surface(cand.mesh_rid, cand.surface_index, cand.mesh_surface, is_alpha_scissor, requires_normals, requires_tangents, resident)) {
			skip_not_resident++;
			continue;
		}
		if (!cluster_cache.get_slab_checked(resident.slab_index, resident.slab_generation)) {
			skip_not_resident++;
			continue;
		}

		// Build exact PipelineKey(s) with apex_vertex_pulling = 1 and vertex_format_id = RD::INVALID_ID.
		// Using wait=false triggers non-blocking background compilation on WorkerThreadPool;
		// until BOTH required pipelines are compiled, this run stays cleanly on stock Forward+ (zero hitch, zero equal-depth mismatch!).
		SceneShaderForwardClustered::ShaderData::PipelineKey pkey;
		pkey.vertex_format_id = RD::INVALID_ID;
		pkey.cull_mode = cand.cull_mode;
		pkey.primitive_type = RSE::PRIMITIVE_TRIANGLES;
		pkey.shader_specialization = cand.specialization;
		pkey.shader_specialization.multimesh = 0;
		pkey.shader_specialization.multimesh_format_2d = 0;
		pkey.shader_specialization.multimesh_has_color = 0;
		pkey.shader_specialization.multimesh_has_custom_data = 0;
		pkey.wireframe = p_desc.force_wireframe ? 1u : 0u;
		pkey.ubershader = 0;
		pkey.forced_transparent = 0;
		pkey.apex_vertex_pulling = 1;

		RID depth_pipe;
		RID color_pipe;
		if (p_desc.is_shadow || p_desc.depth_pre_pass) {
			pkey.framebuffer_format_id = p_desc.depth_fb_format;
			pkey.version = p_desc.depth_pipeline_version;
			pkey.color_pass_flags = 0;
			// Match Forward+ depth pass specialization (lighting flags are 0 in depth prepass).
			SceneShaderForwardClustered::ShaderSpecialization depth_spec = pkey.shader_specialization;
			depth_spec.use_light_soft_shadows = 0;
			depth_spec.use_light_projector = 0;
			depth_spec.use_directional_soft_shadows = 0;
			depth_spec.use_lightmap_specular = 0;
			depth_spec.use_forward_gi = 0;
			depth_spec.cluster_has_area_light = 0;
			pkey.shader_specialization = depth_spec;
			depth_pipe = cand.shader->pipeline_hash_map.get_pipeline(pkey, pkey.hash(), false, RSE::PIPELINE_SOURCE_SPECIALIZATION);
			if (depth_pipe.is_null()) {
				skip_pso_compiling++;
				continue;
			}
		}

		if (!p_desc.is_shadow) {
			pkey.framebuffer_format_id = p_desc.color_fb_format;
			pkey.version = p_desc.color_pipeline_version;
			pkey.color_pass_flags = cand.color_pass_flags;
			pkey.shader_specialization = cand.specialization;
			pkey.shader_specialization.multimesh = 0;
			pkey.shader_specialization.multimesh_format_2d = 0;
			pkey.shader_specialization.multimesh_has_color = 0;
			pkey.shader_specialization.multimesh_has_custom_data = 0;
			color_pipe = cand.shader->pipeline_hash_map.get_pipeline(pkey, pkey.hash(), false, RSE::PIPELINE_SOURCE_SPECIALIZATION);
			if (color_pipe.is_null()) {
				skip_pso_compiling++;
				continue;
			}
		}

		AdmittedRun ar;
		ar.candidate_idx = ci;
		ar.resident = resident;
		ar.depth_pipeline = depth_pipe;
		ar.color_pipeline = color_pipe;
		ar.multimesh_buffer = mm_buf;
		ar.multimesh_stride_vec4 = mm_stride;
		slab_runs[resident.slab_index].push_back(ar);
	}

	if (slab_runs.is_empty()) {
		std::lock_guard<std::mutex> tlock(telemetry_mutex);
		current_telemetry.cpu_stock_fallback_draws += p_candidates.size();
		current_telemetry.cpu_skip_not_resident += skip_not_resident;
		current_telemetry.cpu_skip_pso_compiling += skip_pso_compiling;
		current_telemetry.cpu_skip_cap_or_budget += skip_cap_or_budget;
		return UINT32_MAX;
	}

	// Compute world-space inward frustum planes (Left, Right, Bottom, Top, Near, Far).
	Vector<Plane> godot_planes = p_desc.cam_projection.get_projection_planes(p_desc.cam_transform);
	if (godot_planes.size() < 6) {
		return UINT32_MAX;
	}
	float inward_planes[6][4];
	_store_inward_plane(godot_planes[2], inward_planes[0]); // Left
	_store_inward_plane(godot_planes[4], inward_planes[1]); // Right
	_store_inward_plane(godot_planes[5], inward_planes[2]); // Bottom
	_store_inward_plane(godot_planes[3], inward_planes[3]); // Top
	_store_inward_plane(godot_planes[0], inward_planes[4]); // Near (skipped for pancake)
	_store_inward_plane(godot_planes[1], inward_planes[5]); // Far

	// Undo renderer_viewport.cpp's `/ viewport.size.width` normalization so default
	// Viewport.mesh_lod_threshold == 1.0 produces exact base_error_px at every resolution,
	// while preserving mesh_lod_threshold == 0.0 as full-resolution disable.
	const float base_error_px = p_desc.is_shadow ? cached_lod_error_shadow_px : cached_lod_error_main_px;
	const float viewport_lod_scale = p_desc.screen_mesh_lod_threshold * float(MAX(p_desc.viewport_width_px, 1u));
	const bool force_full_res = p_desc.force_full_res_lod || viewport_lod_scale <= 0.0f || base_error_px <= 0.0f;
	const float eff_error_px = force_full_res ? 0.0f : (base_error_px * viewport_lod_scale);
	const float cam_znear = MAX(Math::abs(float(p_desc.cam_projection.get_z_near())), 1e-4f);
	const float lod_znear = MAX(p_desc.lod_cam_znear, 1e-4f);
	const float lod_proj_scale = MAX(p_desc.lod_cam_proj_scale, 1e-6f);

	uint32_t pass_flags = 0;
	if (p_desc.is_ortho) {
		pass_flags |= 1u;
	}
	if (p_desc.is_pancake) {
		pass_flags |= 2u;
	}
	if (force_full_res) {
		pass_flags |= 8u;
	}
	if (p_desc.lod_cam_is_ortho) {
		pass_flags |= 16u;
	}

	r_owned_mask.resize(p_element_count);
	memset(r_owned_mask.ptr(), 0, p_element_count);

	PreparedPass prep_pass;
	prep_pass.is_shadow = p_desc.is_shadow;
	prep_pass.default_apex_shader_rd = p_desc.default_apex_shader_rd;

	uint32_t total_admitted_elements = 0;
	uint32_t total_admitted_instances = 0;
	uint32_t total_admitted_runs = 0;
	uint64_t total_suppressed_tris = 0;
	const uint64_t cap_idx_aligned = uint64_t(max_compacted_indices_device - (max_compacted_indices_device % 3u));

	// Stage 2: For each active slab, pin the slab for the lifetime of this prepared pass (preventing
	// mid-frame eviction between depth prepass and color pass), admit only runs that fit mathematically
	// inside worst-case device/pool caps, preflight ALL uploads and descriptor sets, then dispatch.
	struct SlabPinGuard {
		ApexClusterCache *cache = nullptr;
		uint32_t slab_idx = UINT32_MAX;
		SlabPinGuard(ApexClusterCache *p_cache, uint32_t p_idx) :
				cache(p_cache), slab_idx(p_idx) {
			if (cache) {
				cache->pin_slab(slab_idx);
			}
		}
		SlabPinGuard(const SlabPinGuard &) = delete;
		SlabPinGuard &operator=(const SlabPinGuard &) = delete;
		void release() { cache = nullptr; }
		~SlabPinGuard() {
			if (cache) {
				cache->unpin_slab(slab_idx);
			}
		}
	};

	for (const KeyValue<uint32_t, LocalVector<AdmittedRun>> &E : slab_runs) {
		const uint32_t slab_idx = E.key;
		const LocalVector<AdmittedRun> &runs = E.value;
		if (runs.is_empty()) {
			continue;
		}
		const ApexSlabBuffers *slab = cluster_cache.get_slab_checked(slab_idx, runs[0].resident.slab_generation);
		if (!slab) {
			continue;
		}
		SlabPinGuard slab_pin(&cluster_cache, slab_idx);

		// Pass 2a: Exact worst-case admission against device caps so overflow is mathematically impossible.
		LocalVector<uint32_t> admitted_run_indices;
		admitted_run_indices.reserve(runs.size());
		uint32_t total_plain_count = 0;
		uint64_t total_inst_count_slab = 0;
		uint64_t prefix_tasks_64 = 0;
		uint64_t slab_max_cut_clusters = 0;
		uint64_t slab_max_cut_indices = 0;

		for (uint32_t ri = 0; ri < runs.size(); ri++) {
			const AdmittedRun &ar = runs[ri];
			const ApexCandidateRun &cand = p_candidates[ar.candidate_idx];
			const uint32_t inst_count = cand.is_multimesh ? cand.multimesh_instance_count : cand.repeat_count;
			if (inst_count == 0) {
				skip_cap_or_budget++;
				continue;
			}
			if (cand.is_multimesh && uint64_t(inst_count) > max_2d_tasks) {
				skip_cap_or_budget++;
				continue;
			}
			const uint64_t task_add = uint64_t(ar.resident.cluster_count) * uint64_t(inst_count);
			if (task_add == 0 || prefix_tasks_64 + task_add > max_2d_tasks) {
				skip_cap_or_budget++;
				continue;
			}
			const uint64_t run_max_cut_c = uint64_t(ar.resident.max_cut_clusters) * uint64_t(inst_count);
			const uint64_t run_max_cut_i = ((uint64_t(ar.resident.max_cut_indices) * uint64_t(inst_count) + 2ULL) / 3ULL) * 3ULL;
			if (run_max_cut_c == 0 || run_max_cut_i == 0) {
				skip_cap_or_budget++;
				continue;
			}
			if (slab_max_cut_clusters + run_max_cut_c > uint64_t(max_vis_clusters_device) ||
					slab_max_cut_indices + run_max_cut_i > cap_idx_aligned ||
					total_inst_count_slab + uint64_t(inst_count) > uint64_t(max_draw_instances_device)) {
				skip_cap_or_budget++;
				continue;
			}

			prefix_tasks_64 += task_add;
			slab_max_cut_clusters += run_max_cut_c;
			slab_max_cut_indices += run_max_cut_i;
			total_inst_count_slab += uint64_t(inst_count);
			if (!cand.is_multimesh) {
				total_plain_count += cand.repeat_count;
			}
			admitted_run_indices.push_back(ri);
		}

		if (admitted_run_indices.is_empty() || prefix_tasks_64 == 0) {
			continue;
		}

		struct BucketAccum {
			PreparedBucket prepared;
			uint64_t max_cut_indices = 0;
		};

		HashMap<BucketKey, uint32_t, BucketKeyHasher> bucket_map;
		LocalVector<BucketAccum> buckets;
		LocalVector<ApexDrawInstanceGPU> plain_draw_instances;
		LocalVector<ApexMultiMeshExpandJobGPU> expand_jobs;
		LocalVector<RID> expand_mm_buffers;
		LocalVector<float> expand_lod_biases;
		LocalVector<ApexCullWorkItemGPU> work_items;

		plain_draw_instances.reserve(total_plain_count);
		work_items.reserve(admitted_run_indices.size());
		uint32_t next_mm_dst_idx = total_plain_count;
		uint32_t prefix_tasks = 0;

		for (uint32_t ai = 0; ai < admitted_run_indices.size(); ai++) {
			const AdmittedRun &ar = runs[admitted_run_indices[ai]];
			const ApexCandidateRun &cand = p_candidates[ar.candidate_idx];
			const uint32_t inst_count = cand.is_multimesh ? cand.multimesh_instance_count : cand.repeat_count;
			const uint32_t task_add = uint32_t(uint64_t(ar.resident.cluster_count) * uint64_t(inst_count));
			const uint64_t run_max_cut_i = ((uint64_t(ar.resident.max_cut_indices) * uint64_t(inst_count) + 2ULL) / 3ULL) * 3ULL;

			BucketKey bk;
			bk.shader = cand.shader;
			bk.material_uniform_set = cand.material_uniform_set;
			bk.cull_mode = cand.cull_mode;
			bk.spec_packed_0 = cand.specialization.packed_0;
			// Mask out multimesh bits (0..3) so plain meshes and MultiMeshes sharing a material share ONE bucket.
			bk.spec_packed_1 = cand.specialization.packed_1 & ~0xFu;
			bk.color_pass_flags = p_desc.is_shadow ? 0u : cand.color_pass_flags;

			uint32_t bucket_id = 0;
			if (uint32_t *bp = bucket_map.getptr(bk)) {
				bucket_id = *bp;
			} else {
				bucket_id = buckets.size();
				bucket_map.insert(bk, bucket_id);
				BucketAccum ba;
				ba.prepared.depth_pipeline = ar.depth_pipeline;
				ba.prepared.color_pipeline = ar.color_pipeline;
				ba.prepared.material_uniform_set = cand.material_uniform_set;
				ba.prepared.shader_uses_time = cand.shader->uses_time;
				ba.prepared.shader = cand.shader;
				ba.prepared.cull_mode = cand.cull_mode;
				ba.prepared.color_spec = cand.specialization;
				ba.prepared.color_spec.multimesh = 0;
				ba.prepared.color_spec.multimesh_format_2d = 0;
				ba.prepared.color_spec.multimesh_has_color = 0;
				ba.prepared.color_spec.multimesh_has_custom_data = 0;
				ba.prepared.color_pass_flags = cand.color_pass_flags;
				ba.prepared.color_fb_format = p_desc.color_fb_format;
				ba.prepared.color_pipeline_version = p_desc.color_pipeline_version;
				ba.prepared.wireframe = p_desc.force_wireframe;
				buckets.push_back(ba);
			}

			uint32_t first_draw_inst = 0;
			if (cand.is_multimesh) {
				first_draw_inst = next_mm_dst_idx;
				next_mm_dst_idx += inst_count;

				ApexMultiMeshExpandJobGPU job = {};
				MaterialStorage::store_transform_transposed_3x4(cand.parent_transform, job.parent_transform);
				MaterialStorage::store_transform_transposed_3x4(cand.parent_prev_transform, job.parent_prev_transform);
				job.dst_first_instance = first_draw_inst;
				job.instance_count = inst_count;
				job.stride_vec4 = ar.multimesh_stride_vec4;
				job.color_offset_vec4 = cand.multimesh_has_color ? 3u : UINT32_MAX;
				job.base_instance_index = cand.base_instance_index;
				job.base_flags = cand.parent_non_uniform_scale ? APEX_DRAW_INST_FLAG_NON_UNIFORM_SCALE : 0u;
				job.curr_motion_offset = cand.multimesh_curr_motion_offset;
				job.prev_motion_offset = cand.multimesh_prev_motion_offset;
				expand_jobs.push_back(job);
				expand_mm_buffers.push_back(ar.multimesh_buffer);
				expand_lod_biases.push_back(cand.lod_bias);
			} else {
				first_draw_inst = plain_draw_instances.size();
				for (uint32_t k = 0; k < cand.repeat_count; k++) {
					const ApexPlainInstanceTransform &pt = p_plain_instances[cand.plain_first + k];
					ApexDrawInstanceGPU di = {};
					MaterialStorage::store_transform_transposed_3x4(pt.transform, di.transform);
					MaterialStorage::store_transform_transposed_3x4(pt.prev_transform, di.prev_transform);
					di.color[0] = 1.0f;
					di.color[1] = 1.0f;
					di.color[2] = 1.0f;
					di.color[3] = 1.0f;
					di.base_instance_index = pt.base_instance_index;
					di.flags = 0u;
					if (pt.negative_det) {
						di.flags |= APEX_DRAW_INST_FLAG_NEGATIVE_DET | APEX_DRAW_INST_FLAG_DISABLE_CONE;
					}
					if (pt.non_uniform_scale) {
						di.flags |= APEX_DRAW_INST_FLAG_NON_UNIFORM_SCALE;
					}
					di.lod_bias = pt.lod_bias;
					plain_draw_instances.push_back(di);
				}
			}

			prefix_tasks += task_add;

			ApexCullWorkItemGPU wi = {};
			wi.first_cluster = ar.resident.first_cluster;
			wi.cluster_count = ar.resident.cluster_count;
			wi.first_draw_instance = first_draw_inst;
			wi.instance_count = inst_count;
			wi.bucket_id = bucket_id;
			wi.flags = cand.force_disable_cone ? APEX_WORK_FLAG_DISABLE_CONE : 0u;
			wi.prefix_end = prefix_tasks;
			work_items.push_back(wi);

			buckets[bucket_id].max_cut_indices += run_max_cut_i;
		}

		const uint32_t total_draw_instances = next_mm_dst_idx;
		const uint32_t bucket_count = buckets.size();
		if (bucket_count == 0 || uint64_t(bucket_count) > max_2d_tasks) {
			skip_cap_or_budget += admitted_run_indices.size();
			continue;
		}

		// Stable pool lookup keyed by (view_key, pass_kind, pass_ordinal, slab_index, submission_index).
		// Advancing submission_index when a pool was already used in current_frame eliminates intra-frame
		// buffer or stats aliasing across multiple viewports or repeated shadow batches.
		PoolKey pkey;
		pkey.view_key = p_desc.view_key;
		pkey.pass_kind = p_desc.is_shadow ? 1u : 0u;
		pkey.pass_ordinal = p_desc.pass_ordinal;
		pkey.slab_index = slab_idx;
		pkey.submission_index = 0;

		PassBufferSet *pool = nullptr;
		bool created_pool = false;
		while (PassBufferSet **existing = pass_pools.getptr(pkey)) {
			if (*existing && (*existing)->last_used_frame != current_frame) {
				pool = *existing;
				break;
			}
			pkey.submission_index++;
		}
		if (!pool) {
			pool = memnew(PassBufferSet);
			pool->pool_uid = next_pool_uid++;
			pass_pools.insert(pkey, pool);
			pools_by_uid.insert(pool->pool_uid, pool);
			created_pool = true;
		}

		// Size pool to the exact worst-case DAG cut for all admitted runs -> mathematically 0% overflow.
		const uint32_t req_vis_cap = uint32_t(MAX(slab_max_cut_clusters, 1ULL));
		const uint32_t req_idx_cap = uint32_t(MAX(slab_max_cut_indices, 3ULL));

		if (!_ensure_pool_capacities(*pool, total_draw_instances, work_items.size(), bucket_count, expand_jobs.size(), req_vis_cap, req_idx_cap)) {
			if (created_pool) {
				pass_pools.erase(pkey);
				pools_by_uid.erase(pool->pool_uid);
				_free_pool(*pool);
				memdelete(pool);
			}
			skip_cap_or_budget += admitted_run_indices.size();
			continue;
		}
		pool->last_used_frame = current_frame;

		// Assign each bucket its exact triangle-aligned worst-case index capacity.
		LocalVector<ApexBucketRangeGPU> bucket_ranges;
		bucket_ranges.resize(bucket_count);
		uint32_t idx_cursor = 0;
		for (uint32_t b = 0; b < bucket_count; b++) {
			const uint32_t cap_b = uint32_t(buckets[b].max_cut_indices);
			bucket_ranges[b].idx_base = idx_cursor;
			bucket_ranges[b].idx_capacity = cap_b;
			bucket_ranges[b].pad0 = 0;
			bucket_ranges[b].pad1 = 0;
			idx_cursor += cap_b;
		}

		// Preflight ALL compute AND graphics Set 2 descriptor sets BEFORE touching uploads or r_owned_mask.
		bool descriptors_ok = true;
		LocalVector<RID> expand_usets;
		expand_usets.resize(expand_jobs.size());
		for (uint32_t j = 0; j < expand_jobs.size(); j++) {
			LocalVector<RD::Uniform> uniforms;
			uniforms.resize(3);
			uniforms[0].uniform_type = RD::UNIFORM_TYPE_STORAGE_BUFFER;
			uniforms[0].binding = 0;
			uniforms[0].append_id(expand_mm_buffers[j]);
			uniforms[1].uniform_type = RD::UNIFORM_TYPE_STORAGE_BUFFER;
			uniforms[1].binding = 1;
			uniforms[1].append_id(pool->expand_jobs_buf);
			uniforms[2].uniform_type = RD::UNIFORM_TYPE_STORAGE_BUFFER;
			uniforms[2].binding = 2;
			uniforms[2].append_id(pool->draw_instances_buf);
			expand_usets[j] = usc->get_cache_vec(shaders->expand_shader_rd, 0, uniforms);
			if (expand_usets[j].is_null()) {
				descriptors_ok = false;
				break;
			}
		}

		RID cull_uset;
		if (descriptors_ok) {
			LocalVector<RD::Uniform> uniforms;
			uniforms.resize(10);
			auto set_ssbo = [&](uint32_t b, RID id) {
				uniforms[b].uniform_type = RD::UNIFORM_TYPE_STORAGE_BUFFER;
				uniforms[b].binding = b;
				uniforms[b].append_id(id);
			};
			set_ssbo(0, slab->cluster_buffer);
			set_ssbo(1, slab->group_buffer);
			set_ssbo(2, slab->meshlet_triangle_buffer);
			set_ssbo(3, pool->draw_instances_buf);
			set_ssbo(4, pool->work_items_buf);
			set_ssbo(5, pool->bucket_ranges_buf);
			set_ssbo(6, pool->counters_buf);
			set_ssbo(7, pool->visible_clusters_buf);
			set_ssbo(8, pool->compacted_indices_buf);
			uniforms[9].uniform_type = RD::UNIFORM_TYPE_UNIFORM_BUFFER;
			uniforms[9].binding = 9;
			uniforms[9].append_id(pool->cull_params_ubo);
			cull_uset = usc->get_cache_vec(shaders->cull_shader_rd, 0, uniforms);
			if (cull_uset.is_null()) {
				descriptors_ok = false;
			}
		}

		// Pick a free slot from the 4-slot stats ring so EVERY frame can schedule async stats readback.
		uint32_t readback_slot = UINT32_MAX;
		for (uint32_t off = 0; off < STATS_RING_SLOTS; off++) {
			const uint32_t cand_slot = (pool->next_stats_slot + off) % STATS_RING_SLOTS;
			if (!pool->stats_slot_in_flight[cand_slot]) {
				readback_slot = cand_slot;
				break;
			}
		}
		const uint32_t stats_write_slot = (readback_slot != UINT32_MAX) ? readback_slot : (pool->next_stats_slot % STATS_RING_SLOTS);
		pool->next_stats_slot = (stats_write_slot + 1u) % STATS_RING_SLOTS;

		RID fin_uset;
		if (descriptors_ok) {
			LocalVector<RD::Uniform> uniforms;
			uniforms.resize(4);
			auto set_ssbo = [&](uint32_t b, RID id) {
				uniforms[b].uniform_type = RD::UNIFORM_TYPE_STORAGE_BUFFER;
				uniforms[b].binding = b;
				uniforms[b].append_id(id);
			};
			set_ssbo(0, pool->counters_buf);
			set_ssbo(1, pool->bucket_ranges_buf);
			set_ssbo(2, pool->indirect_args_buf);
			set_ssbo(3, pool->stats_bufs[stats_write_slot]);
			fin_uset = usc->get_cache_vec(shaders->finalize_shader_rd, 0, uniforms);
			if (fin_uset.is_null()) {
				descriptors_ok = false;
			}
		}

		RID set2_uset;
		if (descriptors_ok) {
			// Preflight Graphics Set 2 (TRANSFORMS_UNIFORM_SET = 2) before suppressing stock draws!
			LocalVector<RD::Uniform> set2_uniforms;
			set2_uniforms.resize(6);
			auto set_b = [&](uint32_t b, RID id) {
				set2_uniforms[b].uniform_type = RD::UNIFORM_TYPE_STORAGE_BUFFER;
				set2_uniforms[b].binding = b;
				set2_uniforms[b].append_id(id);
			};
			set_b(0, p_desc.default_xform_buffer);
			set_b(1, slab->vertex_buffer);
			set_b(2, slab->meshlet_vertex_buffer);
			set_b(3, slab->cluster_buffer);
			set_b(4, pool->visible_clusters_buf);
			set_b(5, pool->draw_instances_buf);
			set2_uset = usc->get_cache_vec(p_desc.default_apex_shader_rd, 2, set2_uniforms);
			if (set2_uset.is_null()) {
				descriptors_ok = false;
			}
		}

		if (!descriptors_ok) {
			skip_cap_or_budget += admitted_run_indices.size();
			continue;
		}

		// Mark materials used BEFORE any potentially re-entrant RD::buffer_update() calls.
		if (!p_desc.is_shadow) {
			for (uint32_t ai = 0; ai < admitted_run_indices.size(); ai++) {
				const AdmittedRun &ar = runs[admitted_run_indices[ai]];
				const ApexCandidateRun &cand = p_candidates[ar.candidate_idx];
				if (cand.material) {
					cand.material->set_as_used();
				}
			}
		}

		// Upload CPU-prepared buffers BEFORE opening any compute list; abort slab on ANY upload failure.
		Error up_err = OK;
		if (!plain_draw_instances.is_empty()) {
			up_err = rd->buffer_update(pool->draw_instances_buf, 0, plain_draw_instances.size() * sizeof(ApexDrawInstanceGPU), plain_draw_instances.ptr());
		}
		if (up_err == OK) {
			up_err = rd->buffer_update(pool->work_items_buf, 0, work_items.size() * sizeof(ApexCullWorkItemGPU), work_items.ptr());
		}
		if (up_err == OK) {
			up_err = rd->buffer_update(pool->bucket_ranges_buf, 0, bucket_count * sizeof(ApexBucketRangeGPU), bucket_ranges.ptr());
		}

		LocalVector<uint32_t> counters_init;
		counters_init.resize(8u + 2u * bucket_count);
		memset(counters_init.ptr(), 0, (8u + bucket_count) * sizeof(uint32_t));
		for (uint32_t b = 0; b < bucket_count; b++) {
			counters_init[8u + bucket_count + b] = bucket_ranges[b].idx_capacity;
		}
		if (up_err == OK) {
			up_err = rd->buffer_update(pool->counters_buf, 0, counters_init.size() * sizeof(uint32_t), counters_init.ptr());
		}

		ApexCullParamsUBO ubo = {};
		memcpy(ubo.frustum_planes, inward_planes, sizeof(inward_planes));
		ubo.cam_pos_znear[0] = float(p_desc.cam_transform.origin.x);
		ubo.cam_pos_znear[1] = float(p_desc.cam_transform.origin.y);
		ubo.cam_pos_znear[2] = float(p_desc.cam_transform.origin.z);
		ubo.cam_pos_znear[3] = cam_znear;
		ubo.lod_cam_pos_znear[0] = float(p_desc.lod_cam_transform.origin.x);
		ubo.lod_cam_pos_znear[1] = float(p_desc.lod_cam_transform.origin.y);
		ubo.lod_cam_pos_znear[2] = float(p_desc.lod_cam_transform.origin.z);
		ubo.lod_cam_pos_znear[3] = lod_znear;
		ubo.lod_proj_scale = lod_proj_scale;
		ubo.error_threshold_px = eff_error_px;
		ubo.total_work_tasks = prefix_tasks;
		ubo.work_item_count = work_items.size();
		ubo.bucket_count = bucket_count;
		ubo.max_visible_clusters = MIN(pool->visible_clusters_cap, max_vis_clusters_device);
		ubo.pass_flags = pass_flags;
		if (up_err == OK) {
			up_err = rd->buffer_update(pool->cull_params_ubo, 0, sizeof(ApexCullParamsUBO), &ubo);
		}
		if (up_err == OK && !expand_jobs.is_empty()) {
			up_err = rd->buffer_update(pool->expand_jobs_buf, 0, expand_jobs.size() * sizeof(ApexMultiMeshExpandJobGPU), expand_jobs.ptr());
		}
		if (up_err != OK) {
			skip_cap_or_budget += admitted_run_indices.size();
			continue;
		}

		// Compute List 1: Expand MultiMesh transforms into unified ApexDrawInstances buffer.
		if (!expand_jobs.is_empty()) {
			RD::ComputeListID cl_expand = rd->compute_list_begin();
			rd->compute_list_bind_compute_pipeline(cl_expand, shaders->expand_pipeline);
			for (uint32_t j = 0; j < expand_jobs.size(); j++) {
				if (j > 0) {
					// Explicit compute barrier between MultiMesh expand jobs writing to the same VkBuffer
					// eliminates SYNC-HAZARD-WRITE-AFTER-WRITE under Vulkan sync validation.
					rd->compute_list_add_barrier(cl_expand);
				}
				rd->compute_list_bind_uniform_set(cl_expand, expand_usets[j], 0);
				ExpandPushConstant epc = { j, expand_lod_biases[j], 0u, 0u };
				rd->compute_list_set_push_constant(cl_expand, &epc, sizeof(epc));
				_dispatch_2d(rd, cl_expand, expand_jobs[j].instance_count);
			}
			rd->compute_list_end();
		}

		// Compute List 2: Hierarchical Cluster-LOD cut + Frustum + Cone culling + Indexed Compaction.
		{
			RD::ComputeListID cl_cull = rd->compute_list_begin();
			rd->compute_list_bind_compute_pipeline(cl_cull, shaders->cull_pipeline);
			rd->compute_list_bind_uniform_set(cl_cull, cull_uset, 0);
			_dispatch_2d(rd, cl_cull, prefix_tasks);
			rd->compute_list_end();
		}

		// Compute List 3 (strictly separate list for clean RDG barrier transitions!):
		// Finalize 20-byte VkDrawIndexedIndirectCommand per bucket + 64-byte ApexStatsGPU.
		{
			RD::ComputeListID cl_fin = rd->compute_list_begin();
			rd->compute_list_bind_compute_pipeline(cl_fin, shaders->finalize_pipeline);
			rd->compute_list_bind_uniform_set(cl_fin, fin_uset, 0);
			FinalizePushConstant fpc = { prefix_tasks, bucket_count, MIN(pool->visible_clusters_cap, max_vis_clusters_device), 0u };
			rd->compute_list_set_push_constant(cl_fin, &fpc, sizeof(fpc));
			_dispatch_2d(rd, cl_fin, bucket_count);
			rd->compute_list_end();
		}

		// Schedule per-frame 64-byte async stats readback via the 4-slot ring so EVERY frame's
		// main + shadow pools arrive and publish together (zero alternating-frame sampling gaps).
		if (renderer_generation != 0) {
			FrameStatsAccum *acc_ptr = pending_frame_stats.getptr(current_frame);
			if (!acc_ptr) {
				FrameStatsAccum init_acc;
				init_acc.drawn_frame = current_drawn_frame;
				pending_frame_stats.insert(current_frame, init_acc);
				acc_ptr = pending_frame_stats.getptr(current_frame);
			}
			FrameStatsAccum &acc = *acc_ptr;
			if (readback_slot == UINT32_MAX) {
				acc.incomplete = true;
			} else {
				ApexStatsReadbackCallable *cb_obj = memnew(ApexStatsReadbackCallable(renderer_generation, current_frame, pool->pool_uid, readback_slot, p_desc.is_shadow));
				Callable cb(cb_obj);
				if (rd->buffer_get_data_async(pool->stats_bufs[readback_slot], cb, 0, sizeof(ApexStatsGPU)) == OK) {
					pool->stats_slot_in_flight[readback_slot] = true;
					pool->stats_slot_frame[readback_slot] = current_frame;
					if (p_desc.is_shadow) {
						acc.expected_shadow_pools++;
					} else {
						acc.expected_main_pools++;
					}
				} else {
					acc.incomplete = true;
				}
			}
		}

		// Mark all admitted runs in r_owned_mask ONLY AFTER all preflights, uploads, and dispatches succeeded.
		for (uint32_t ai = 0; ai < admitted_run_indices.size(); ai++) {
			const AdmittedRun &ar = runs[admitted_run_indices[ai]];
			const ApexCandidateRun &cand = p_candidates[ar.candidate_idx];
			for (uint32_t k = 0; k < cand.repeat_count; k++) {
				if (cand.element_index + k < p_element_count) {
					r_owned_mask[cand.element_index + k] = 1;
				}
			}
			r_suppressed_stock_draws++;
			total_admitted_runs++;
			total_admitted_elements += cand.repeat_count;
			const uint32_t run_insts = cand.is_multimesh ? cand.multimesh_instance_count : cand.repeat_count;
			total_admitted_instances += run_insts;
			total_suppressed_tris += (cand.stock_reported_tris > 0) ? cand.stock_reported_tris : (uint64_t(ar.resident.source_triangle_count) * uint64_t(run_insts));
		}

		PreparedSlabDispatch sd;
		sd.slab_index = slab_idx;
		sd.pool_uid = pool->pool_uid;
		sd.set2_uniform_set = set2_uset;
		sd.buckets.resize(bucket_count);
		for (uint32_t b = 0; b < bucket_count; b++) {
			sd.buckets[b] = buckets[b].prepared;
		}
		prep_pass.dispatches.push_back(std::move(sd));
		// Ownership of slab pin transfers to prepared_passes until _unpin_and_clear_prepared_passes() on next begin_frame/shutdown.
		slab_pin.release();
		r_apex_indirect_draws += bucket_count;
	}

	const uint32_t fallback_draws = (p_candidates.size() > total_admitted_runs) ? (p_candidates.size() - total_admitted_runs) : 0u;
	if (prep_pass.dispatches.is_empty()) {
		r_owned_mask.clear();
		std::lock_guard<std::mutex> tlock(telemetry_mutex);
		current_telemetry.cpu_stock_fallback_draws += fallback_draws;
		current_telemetry.cpu_skip_not_resident += skip_not_resident;
		current_telemetry.cpu_skip_pso_compiling += skip_pso_compiling;
		current_telemetry.cpu_skip_cap_or_budget += skip_cap_or_budget;
		return UINT32_MAX;
	}

	const uint32_t handle = prepared_passes.size();
	prepared_passes.push_back(std::move(prep_pass));

	{
		std::lock_guard<std::mutex> tlock(telemetry_mutex);
		current_telemetry.cpu_admitted_elements += total_admitted_elements;
		current_telemetry.cpu_admitted_instances += total_admitted_instances;
		current_telemetry.cpu_admitted_runs += total_admitted_runs;
		current_telemetry.cpu_suppressed_stock_draws += r_suppressed_stock_draws;
		current_telemetry.cpu_stock_fallback_draws += fallback_draws;
		current_telemetry.cpu_skip_not_resident += skip_not_resident;
		current_telemetry.cpu_skip_pso_compiling += skip_pso_compiling;
		current_telemetry.cpu_skip_cap_or_budget += skip_cap_or_budget;
		if (p_desc.is_shadow) {
			current_telemetry.cpu_indirect_draws_shadow += r_apex_indirect_draws;
		} else {
			current_telemetry.cpu_indirect_draws_main += r_apex_indirect_draws;
			current_telemetry.cpu_suppressed_tris_main += total_suppressed_tris;
		}
		current_telemetry.cpu_active_slabs = MAX(current_telemetry.cpu_active_slabs, uint32_t(slab_runs.size()));
	}

	return handle;
}

void ApexRenderer::finalize_main_color_pipelines(uint32_t p_pass_handle, bool p_cluster_has_area_light, bool p_directional_soft_shadows) {
	if (!initialized || p_pass_handle >= prepared_passes.size()) {
		return;
	}
	PreparedPass &pass = prepared_passes[p_pass_handle];
	if (pass.is_shadow) {
		return;
	}
	for (uint32_t di = 0; di < pass.dispatches.size(); di++) {
		PreparedSlabDispatch &sd = pass.dispatches[di];
		for (uint32_t b = 0; b < sd.buckets.size(); b++) {
			PreparedBucket &bk = sd.buckets[b];
			if (!bk.shader || !bk.shader->is_valid()) {
				continue;
			}
			const uint32_t want_area = p_cluster_has_area_light ? 1u : 0u;
			const uint32_t want_dsoft = p_directional_soft_shadows ? 1u : 0u;
			if (bk.color_spec.cluster_has_area_light == want_area &&
					bk.color_spec.use_directional_soft_shadows == want_dsoft) {
				continue;
			}
			bk.color_spec.cluster_has_area_light = want_area;
			bk.color_spec.use_directional_soft_shadows = want_dsoft;

			SceneShaderForwardClustered::ShaderData::PipelineKey pkey;
			pkey.vertex_format_id = RD::INVALID_ID;
			pkey.framebuffer_format_id = bk.color_fb_format;
			pkey.cull_mode = bk.cull_mode;
			pkey.primitive_type = RSE::PRIMITIVE_TRIANGLES;
			pkey.version = bk.color_pipeline_version;
			pkey.color_pass_flags = bk.color_pass_flags;
			pkey.shader_specialization = bk.color_spec;
			pkey.wireframe = bk.wireframe ? 1u : 0u;
			pkey.ubershader = 0;
			pkey.forced_transparent = 0;
			pkey.apex_vertex_pulling = 1;

			// Synchronous compile ONLY on the single frame lighting flags change post-depth-prepass
			// so opaque color pass never skips geometry that already wrote to the depth buffer.
			RID updated_pipe = bk.shader->pipeline_hash_map.get_pipeline(pkey, pkey.hash(), true, RSE::PIPELINE_SOURCE_SPECIALIZATION);
			if (updated_pipe.is_valid()) {
				bk.color_pipeline = updated_pipe;
			}
		}
	}
}

void ApexRenderer::draw_pass(
		RD::DrawListID p_draw_list,
		uint32_t p_pass_handle,
		bool p_is_depth_phase,
		RID p_render_base_uniform_set,
		RID p_render_pass_uniform_set,
		bool &r_should_request_redraw) {
	if (!initialized || p_pass_handle >= prepared_passes.size()) {
		return;
	}

	RD *rd = RD::get_singleton();
	if (!rd) {
		return;
	}

	const PreparedPass &pass = prepared_passes[p_pass_handle];
	if (pass.dispatches.is_empty() || pass.default_apex_shader_rd.is_null()) {
		return;
	}

	// Rebind global sets cleanly for our post-_render_list Apex block.
	rd->draw_list_bind_uniform_set(p_draw_list, p_render_base_uniform_set, 0);
	rd->draw_list_bind_uniform_set(p_draw_list, p_render_pass_uniform_set, 1);

	const uint32_t zero_pc[4] = { 0u, 0u, 0u, 0u };
	RID prev_pipeline;
	RID prev_material_set;

	for (uint32_t di = 0; di < pass.dispatches.size(); di++) {
		const PreparedSlabDispatch &sd = pass.dispatches[di];
		PassBufferSet **pp = pools_by_uid.getptr(sd.pool_uid);
		if (!pp || !*pp) {
			continue;
		}
		const PassBufferSet &pool = **pp;
		if (pool.compacted_index_array.is_null() || pool.indirect_args_buf.is_null()) {
			continue;
		}
		if (sd.set2_uniform_set.is_null() || !rd->uniform_set_is_valid(sd.set2_uniform_set)) {
			continue;
		}

		rd->draw_list_bind_uniform_set(p_draw_list, sd.set2_uniform_set, 2);
		rd->draw_list_bind_index_array(p_draw_list, pool.compacted_index_array);

		for (uint32_t b = 0; b < sd.buckets.size(); b++) {
			const PreparedBucket &bk = sd.buckets[b];
			RID pipe = p_is_depth_phase ? bk.depth_pipeline : bk.color_pipeline;
			if (pipe.is_null()) {
				continue;
			}
			if (pipe != prev_pipeline) {
				rd->draw_list_bind_render_pipeline(p_draw_list, pipe);
				prev_pipeline = pipe;
			}
			if (bk.material_uniform_set != prev_material_set) {
				if (bk.material_uniform_set.is_valid() && rd->uniform_set_is_valid(bk.material_uniform_set)) {
					rd->draw_list_bind_uniform_set(p_draw_list, bk.material_uniform_set, 3);
				}
				prev_material_set = bk.material_uniform_set;
			}

			rd->draw_list_set_push_constant(p_draw_list, zero_pc, sizeof(zero_pc));
			rd->draw_list_draw_indirect(p_draw_list, true, pool.indirect_args_buf, b * uint32_t(sizeof(ApexIndexedIndirectCmd)), 1, uint32_t(sizeof(ApexIndexedIndirectCmd)));

			if (bk.shader_uses_time) {
				r_should_request_redraw = true;
			}
		}
	}
}

void ApexRenderer::end_main_view() {
	if (!initialized) {
		return;
	}
	const uint32_t view_idx = main_views_emitted_this_frame++;

	// Keep per-frame stats accumulator open across all viewports sharing current_frame;
	// finalization happens in begin_frame(next_frame) once every viewport and shadow pass has submitted.
	if (FrameStatsAccum *acc = pending_frame_stats.getptr(current_frame)) {
		std::lock_guard<std::mutex> tlock(telemetry_mutex);
		acc->suppressed_tris_main = current_telemetry.cpu_suppressed_tris_main;
	}

	const ApexClusterCache::CacheStats cs = cluster_cache.get_stats();
	const uint64_t transient_bytes = _compute_transient_vram_bytes();

	ApexTelemetrySnapshot snap;
	{
		std::lock_guard<std::mutex> tlock(telemetry_mutex);
		current_telemetry.cpu_cached_surfaces = cs.cached_surfaces;
		current_telemetry.cpu_pending_surfaces = cs.pending_surfaces;
		current_telemetry.cpu_building_surfaces = cs.building_surfaces;
		current_telemetry.cpu_active_workers = cs.active_workers;
		current_telemetry.vram_slab_bytes = cs.slab_vram_bytes;
		current_telemetry.vram_transient_bytes = transient_bytes;
		current_telemetry.evicted_surfaces_total = cs.evicted_surfaces_total;
		published_telemetry = current_telemetry;
		snap = published_telemetry;
	}

	if (ErrorPipe::is_enabled()) {
		char buf[1664];
		snprintf(buf, sizeof(buf),
				"\"render_frame\":%llu,\"drawn_frame\":%llu,\"view_index\":%u,\"admitted_elements\":%u,\"admitted_instances\":%u,\"admitted_runs\":%u,"
				"\"suppressed_stock_draws\":%u,\"stock_fallback_draws\":%u,"
				"\"skip_not_resident\":%u,\"skip_pso_compiling\":%u,\"skip_cap_or_budget\":%u,"
				"\"suppressed_tris_main\":%llu,\"indirect_draws_main\":%u,\"indirect_draws_shadow\":%u,"
				"\"cached_surfaces\":%u,\"pending_surfaces\":%u,\"building_surfaces\":%u,\"active_workers\":%u,\"active_slabs\":%u,"
				"\"vram_slab_bytes\":%llu,\"vram_transient_bytes\":%llu,\"evicted_surfaces_total\":%llu,"
				"\"gpu_stats_frame\":%llu,\"gpu_stats_drawn_frame\":%llu,\"gpu_stats_suppressed_tris_main\":%llu,"
				"\"gpu_submitted_main\":%llu,\"gpu_visible_main\":%llu,"
				"\"gpu_culled_lod_main\":%llu,\"gpu_culled_frustum_main\":%llu,\"gpu_culled_cone_main\":%llu,"
				"\"gpu_overflow_main\":%llu,\"gpu_visible_tris_main\":%llu,"
				"\"gpu_submitted_shadow\":%llu,\"gpu_visible_shadow\":%llu,\"gpu_overflow_shadow\":%llu,"
				"\"gpu_visible_tris_shadow\":%llu,\"gpu_overflow_total\":%llu",
				(unsigned long long)snap.frame_id,
				(unsigned long long)snap.drawn_frame,
				view_idx,
				snap.cpu_admitted_elements,
				snap.cpu_admitted_instances,
				snap.cpu_admitted_runs,
				snap.cpu_suppressed_stock_draws,
				snap.cpu_stock_fallback_draws,
				snap.cpu_skip_not_resident,
				snap.cpu_skip_pso_compiling,
				snap.cpu_skip_cap_or_budget,
				(unsigned long long)snap.cpu_suppressed_tris_main,
				snap.cpu_indirect_draws_main,
				snap.cpu_indirect_draws_shadow,
				snap.cpu_cached_surfaces,
				snap.cpu_pending_surfaces,
				snap.cpu_building_surfaces,
				snap.cpu_active_workers,
				snap.cpu_active_slabs,
				(unsigned long long)snap.vram_slab_bytes,
				(unsigned long long)snap.vram_transient_bytes,
				(unsigned long long)snap.evicted_surfaces_total,
				(unsigned long long)snap.gpu_stats_frame_id,
				(unsigned long long)snap.gpu_stats_drawn_frame,
				(unsigned long long)snap.gpu_stats_suppressed_tris_main,
				(unsigned long long)snap.gpu_submitted_clusters_main,
				(unsigned long long)snap.gpu_visible_clusters_main,
				(unsigned long long)snap.gpu_culled_lod_main,
				(unsigned long long)snap.gpu_culled_frustum_main,
				(unsigned long long)snap.gpu_culled_cone_main,
				(unsigned long long)snap.gpu_overflow_clusters_main,
				(unsigned long long)snap.gpu_visible_triangles_main,
				(unsigned long long)snap.gpu_submitted_clusters_shadow,
				(unsigned long long)snap.gpu_visible_clusters_shadow,
				(unsigned long long)snap.gpu_overflow_clusters_shadow,
				(unsigned long long)snap.gpu_visible_triangles_shadow,
				(unsigned long long)snap.gpu_overflow_total);
		ErrorPipe::emit_event("apex_telemetry", "info", buf);
	}
}

ApexTelemetrySnapshot ApexRenderer::get_last_telemetry() const {
	std::lock_guard<std::mutex> tlock(telemetry_mutex);
	return published_telemetry;
}

} // namespace RendererRD
