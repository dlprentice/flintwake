/**************************************************************************/
/*  apex_renderer.h                                                       */
/**************************************************************************/
/*                         This file is part of:                          */
/*                           FLINTWAKE ENGINE                             */
/*                   (MIT fork of Godot Engine 4.8)                       */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/math/projection.h"
#include "core/math/transform_3d.h"
#include "core/templates/hash_map.h"
#include "core/templates/local_vector.h"
#include "core/templates/rid.h"
#include "servers/rendering/renderer_rd/apex/apex_cluster_cache.h"
#include "servers/rendering/renderer_rd/apex/apex_types.h"
#include "servers/rendering/renderer_rd/forward_clustered/scene_shader_forward_clustered.h"
#include "servers/rendering/rendering_device.h"

#include <cstdint>
#include <mutex>

extern void flintwake_rd_async_callback_defer_push(const RenderingDevice *p_rd);
extern void flintwake_rd_async_callback_defer_pop(const RenderingDevice *p_rd);

namespace RendererRD {

struct ApexPlainInstanceTransform {
	Transform3D transform;
	Transform3D prev_transform;
	uint32_t base_instance_index = 0;
	bool non_uniform_scale = false;
	bool negative_det = false;
	float lod_bias = 1.0f;
};

struct ApexCandidateRun {
	uint32_t element_index = 0; // Index relative to pass render-list slice start
	uint32_t repeat_count = 1; // Whole repeat run length (1 for MultiMesh)
	uint32_t base_instance_index = 0; // Index into Forward+ Set 1 binding 2 InstanceDataBuffer

	RID mesh_rid;
	uint32_t surface_index = 0;
	void *mesh_surface = nullptr;

	RendererSceneRenderImplementation::SceneShaderForwardClustered::ShaderData *shader = nullptr;
	RendererSceneRenderImplementation::SceneShaderForwardClustered::MaterialData *material = nullptr;
	RID material_uniform_set;
	RD::PolygonCullMode cull_mode = RD::POLYGON_CULL_BACK;
	RendererSceneRenderImplementation::SceneShaderForwardClustered::ShaderSpecialization specialization = {};
	uint32_t color_pass_flags = 0;

	bool is_multimesh = false;
	RID multimesh_rid;
	uint32_t multimesh_instance_count = 0;
	bool multimesh_has_color = false;
	bool multimesh_has_custom_data = false;
	uint32_t multimesh_curr_motion_offset = 0;
	uint32_t multimesh_prev_motion_offset = 0;

	bool force_disable_cone = false;
	float lod_bias = 1.0f;
	uint64_t stock_reported_tris = 0;

	// For non-MultiMesh runs: indices [plain_first .. plain_first + repeat_count) into caller's plain_instances.
	uint32_t plain_first = 0;

	// For MultiMesh runs: parent node transform.
	Transform3D parent_transform;
	Transform3D parent_prev_transform;
	bool parent_non_uniform_scale = false;
};

struct ApexPassDesc {
	bool is_shadow = false;
	bool is_ortho = false;
	bool is_pancake = false;
	bool force_full_res_lod = false;
	bool depth_pre_pass = false;
	bool force_wireframe = false;

	RendererSceneRenderImplementation::SceneShaderForwardClustered::PipelineVersion depth_pipeline_version =
			RendererSceneRenderImplementation::SceneShaderForwardClustered::PIPELINE_VERSION_DEPTH_PASS;
	RendererSceneRenderImplementation::SceneShaderForwardClustered::PipelineVersion color_pipeline_version =
			RendererSceneRenderImplementation::SceneShaderForwardClustered::PIPELINE_VERSION_COLOR_PASS;
	RD::FramebufferFormatID depth_fb_format = RD::INVALID_ID;
	RD::FramebufferFormatID color_fb_format = RD::INVALID_ID;

	Transform3D cam_transform;
	Projection cam_projection;

	// Main camera parameters for consistent DAG LOD cuts across both main view and shadow cascades.
	Transform3D lod_cam_transform;
	float lod_cam_proj_scale = 540.0f; // main_proj[1][1] * 0.5 * internal_height_px
	float lod_cam_znear = 0.05f;
	float screen_mesh_lod_threshold = 1.0f;
	uint32_t viewport_width_px = 1280u;
	bool lod_cam_is_ortho = false;

	// Stable pool routing keys (prevents multi-light shadow pool churn).
	uint64_t view_key = 0;
	uint32_t pass_ordinal = 0;

	RID default_apex_shader_rd;
	RID default_xform_buffer;
};

// Opt-in GPU-driven hierarchical cluster-LOD meshlet renderer integrated with Forward+ via APEX_VERTEX_PULLING.
// Completely inert (zero GPU allocations / zero compute dispatches / zero Forward+ deltas) unless enabled via
// ProjectSettings `rendering/flintwake/apex_meshlets` or env `FLINTWAKE_APEX=1`.
class ApexRenderer {
private:
	struct BucketKey {
		RendererSceneRenderImplementation::SceneShaderForwardClustered::ShaderData *shader = nullptr;
		RID material_uniform_set;
		RD::PolygonCullMode cull_mode = RD::POLYGON_CULL_BACK;
		uint32_t spec_packed_0 = 0;
		uint32_t spec_packed_1 = 0;
		uint32_t color_pass_flags = 0;

		bool operator==(const BucketKey &p_other) const {
			return shader == p_other.shader &&
					material_uniform_set == p_other.material_uniform_set &&
					cull_mode == p_other.cull_mode &&
					spec_packed_0 == p_other.spec_packed_0 &&
					spec_packed_1 == p_other.spec_packed_1 &&
					color_pass_flags == p_other.color_pass_flags;
		}
	};

	struct BucketKeyHasher {
		static _FORCE_INLINE_ uint32_t hash(const BucketKey &p_k) {
			uint32_t h = hash_murmur3_one_64(uintptr_t(p_k.shader));
			h = hash_murmur3_one_64(p_k.material_uniform_set.get_id(), h);
			h = hash_murmur3_one_32(uint32_t(p_k.cull_mode), h);
			h = hash_murmur3_one_32(p_k.spec_packed_0, h);
			h = hash_murmur3_one_32(p_k.spec_packed_1, h);
			h = hash_murmur3_one_32(p_k.color_pass_flags, h);
			return hash_fmix32(h);
		}
	};

	struct PreparedBucket {
		RID depth_pipeline;
		RID color_pipeline;
		RID material_uniform_set;
		bool shader_uses_time = false;

		// Retained for post-_pre_opaque_render() lighting specialization sync (area lights / soft shadows).
		RendererSceneRenderImplementation::SceneShaderForwardClustered::ShaderData *shader = nullptr;
		RD::PolygonCullMode cull_mode = RD::POLYGON_CULL_BACK;
		RendererSceneRenderImplementation::SceneShaderForwardClustered::ShaderSpecialization color_spec = {};
		uint32_t color_pass_flags = 0;
		RD::FramebufferFormatID color_fb_format = RD::INVALID_ID;
		RendererSceneRenderImplementation::SceneShaderForwardClustered::PipelineVersion color_pipeline_version =
				RendererSceneRenderImplementation::SceneShaderForwardClustered::PIPELINE_VERSION_COLOR_PASS;
		bool wireframe = false;
	};

	struct PreparedSlabDispatch {
		uint32_t slab_index = UINT32_MAX;
		uint64_t pool_uid = 0;
		RID set2_uniform_set;
		LocalVector<PreparedBucket> buckets;
	};

	struct PreparedPass {
		bool is_shadow = false;
		RID default_apex_shader_rd;
		LocalVector<PreparedSlabDispatch> dispatches;
	};

	struct PoolKey {
		uint64_t view_key = 0;
		uint32_t pass_kind = 0; // 0 = main, 1 = shadow
		uint32_t pass_ordinal = 0;
		uint32_t slab_index = 0;
		uint32_t submission_index = 0;

		bool operator==(const PoolKey &p_other) const {
			return view_key == p_other.view_key &&
					pass_kind == p_other.pass_kind &&
					pass_ordinal == p_other.pass_ordinal &&
					slab_index == p_other.slab_index &&
					submission_index == p_other.submission_index;
		}
	};

	struct PoolKeyHasher {
		static _FORCE_INLINE_ uint32_t hash(const PoolKey &p_k) {
			uint32_t h = hash_murmur3_one_64(p_k.view_key);
			h = hash_murmur3_one_32(p_k.pass_kind, h);
			h = hash_murmur3_one_32(p_k.pass_ordinal, h);
			h = hash_murmur3_one_32(p_k.slab_index, h);
			h = hash_murmur3_one_32(p_k.submission_index, h);
			return hash_fmix32(h);
		}
	};

	static constexpr uint32_t STATS_RING_SLOTS = 4u;

	struct PassBufferSet {
		uint64_t pool_uid = 0;
		uint64_t last_used_frame = UINT64_MAX;

		RID draw_instances_buf;
		uint32_t draw_instances_cap = 0;

		RID work_items_buf;
		uint32_t work_items_cap = 0;

		RID bucket_ranges_buf;
		uint32_t bucket_ranges_cap = 0;

		RID counters_buf;
		uint32_t counters_u32_cap = 0;

		RID indirect_args_buf;
		uint32_t indirect_args_cap = 0;

		RID expand_jobs_buf;
		uint32_t expand_jobs_cap = 0;

		RID visible_clusters_buf;
		uint32_t visible_clusters_cap = 0;

		RID compacted_indices_buf;
		RID compacted_index_array;
		uint32_t compacted_indices_cap = 0;

		RID cull_params_ubo;
		RID stats_bufs[STATS_RING_SLOTS];
		bool stats_slot_in_flight[STATS_RING_SLOTS] = {};
		uint64_t stats_slot_frame[STATS_RING_SLOTS] = {};
		uint32_t next_stats_slot = 0;

		uint64_t allocated_bytes = 0;
	};

	struct FrameStatsAccum {
		uint64_t drawn_frame = 0;
		uint64_t suppressed_tris_main = 0;
		uint32_t expected_main_pools = 0;
		uint32_t received_main_pools = 0;
		uint32_t expected_shadow_pools = 0;
		uint32_t received_shadow_pools = 0;
		bool finalized_submission = false;
		bool incomplete = false;
		bool published = false;
		uint64_t submitted_main = 0;
		uint64_t visible_main = 0;
		uint64_t culled_lod_main = 0;
		uint64_t culled_frustum_main = 0;
		uint64_t culled_cone_main = 0;
		uint64_t overflow_main = 0;
		uint64_t visible_tris_main = 0;
		uint64_t submitted_shadow = 0;
		uint64_t visible_shadow = 0;
		uint64_t overflow_shadow = 0;
		uint64_t visible_tris_shadow = 0;
	};

	struct ComputeShaders;
	ComputeShaders *shaders = nullptr;

	ApexClusterCache cluster_cache;

	bool initialized = false;
	bool init_failed = false;
	uint64_t renderer_generation = 0;
	uint64_t current_frame = UINT64_MAX;
	uint64_t current_drawn_frame = 0;
	uint64_t next_pool_uid = 1;
	uint32_t main_views_emitted_this_frame = 0;

	// Device limits cached once on initialization.
	uint32_t max_wg_x = 65535u;
	uint32_t max_wg_y = 65535u;
	uint64_t max_ssbo_range = 128ULL * 1024ULL * 1024ULL;
	uint32_t max_vis_clusters_device = APEX_MAX_VISIBLE_CLUSTERS_HARD;
	uint32_t max_compacted_indices_device = 16777216u;
	uint32_t max_draw_instances_device = 1048576u;
	uint64_t max_2d_tasks = 0x3FFFFFFFULL;

	// Per-frame cached LOD error thresholds (avoids repeated env/ProjectSettings lookups per pass).
	float cached_lod_error_main_px = 1.25f;
	float cached_lod_error_shadow_px = 1.25f;

	// Cached main-camera projection parameters for shadow passes on the current frame.
	float cached_main_proj_scale = 540.0f;
	float cached_main_znear = 0.05f;
	uint32_t cached_main_viewport_width_px = 1280u;
	uint64_t cached_main_view_key = 0;
	bool cached_main_is_ortho = false;
	bool has_cached_main_cam = false;

	HashMap<PoolKey, PassBufferSet *, PoolKeyHasher> pass_pools;
	HashMap<uint64_t, PassBufferSet *> pools_by_uid;
	LocalVector<PreparedPass> prepared_passes;

	HashMap<uint64_t, FrameStatsAccum> pending_frame_stats;
	uint64_t cumulative_overflow_total = 0;

	mutable std::mutex telemetry_mutex;
	ApexTelemetrySnapshot current_telemetry;
	ApexTelemetrySnapshot published_telemetry;

	bool _ensure_initialized();
	void _free_pool(PassBufferSet &p_pool);
	void _unpin_and_clear_prepared_passes();
	void _retire_idle_pools(bool p_under_pressure);
	void _dispatch_2d(RD *p_rd, RD::ComputeListID p_cl, uint64_t p_invocations) const;
	bool _ensure_pool_capacities(
			PassBufferSet &p_pool,
			uint32_t p_draw_instances,
			uint32_t p_work_items,
			uint32_t p_buckets,
			uint32_t p_expand_jobs,
			uint32_t p_req_vis_cap,
			uint32_t p_req_idx_cap);
	uint64_t _compute_transient_vram_bytes() const;
	static void _recompute_pool_allocated_bytes(PassBufferSet &p_pool);
	void _publish_completed_frame_stats(uint64_t p_frame_id, const FrameStatsAccum &p_acc);
	void _drain_stats_inbox();
	float _read_lod_error_px(bool p_is_shadow) const;

public:
	ApexRenderer();
	~ApexRenderer();

	// Evaluates opt-in activation (env FLINTWAKE_APEX or ProjectSettings rendering/flintwake/apex_meshlets).
	static bool is_enabled();

	// Clean teardown called from ~RenderForwardClustered() or when toggled off at runtime.
	void shutdown();

	// Called once per unique render frame (outside any draw/compute list) whenever Apex is enabled.
	void begin_frame(uint64_t p_render_frame);

	// Returns true ONLY after runtime device limits (17 SSBOs) and compute pipelines initialized cleanly.
	bool is_runtime_supported() const { return initialized && !init_failed; }

	// Cache main camera projection metrics so shadow cascades evaluate watertight LOD cuts from the main view.
	void note_main_camera(float p_proj_scale_px, float p_znear, uint32_t p_viewport_width_px, bool p_is_ortho, uint64_t p_view_key);
	void clear_main_camera_cache() { has_cached_main_cam = false; }
	bool has_valid_main_camera() const { return has_cached_main_cam; }
	float get_cached_main_proj_scale() const { return cached_main_proj_scale; }
	float get_cached_main_znear() const { return cached_main_znear; }
	uint32_t get_cached_main_viewport_width_px() const { return cached_main_viewport_width_px; }
	uint64_t get_cached_main_view_key() const { return cached_main_view_key; }
	bool get_cached_main_is_ortho() const { return cached_main_is_ortho; }

	// Filters candidates, requests async residency, preflights pipelines & descriptor sets, runs GPU
	// expand/cull/finalize compute passes (strictly outside any draw list), and populates r_owned_mask
	// for all admitted runs. Returns pass handle (or UINT32_MAX if nothing admitted for Apex in this pass).
	uint32_t prepare_pass(
			const ApexPassDesc &p_desc,
			const LocalVector<ApexCandidateRun> &p_candidates,
			const LocalVector<ApexPlainInstanceTransform> &p_plain_instances,
			uint32_t p_element_count,
			LocalVector<uint8_t> &r_owned_mask,
			uint32_t &r_suppressed_stock_draws,
			uint32_t &r_apex_indirect_draws);

	// Called AFTER _pre_opaque_render() (light buffer & cluster bake) so color pipelines match
	// current-frame cluster_has_area_light and directional_light_soft_shadows specialization.
	void finalize_main_color_pipelines(uint32_t p_pass_handle, bool p_cluster_has_area_light, bool p_directional_soft_shadows);

	// Emits all Apex indirect draws for a prepared pass as ONE contiguous block AFTER _render_list()
	// and BEFORE RD::draw_list_end(), rebinding Set 0/1/2/3 cleanly so stock state caches are untouched.
	void draw_pass(
			RD::DrawListID p_draw_list,
			uint32_t p_pass_handle,
			bool p_is_depth_phase,
			RID p_render_base_uniform_set,
			RID p_render_pass_uniform_set,
			bool &r_should_request_redraw);

	// Publishes current frame telemetry to ErrorPipe (if enabled) and snapshots get_last_telemetry().
	void end_main_view();

	ApexTelemetrySnapshot get_last_telemetry() const;
};

} // namespace RendererRD
