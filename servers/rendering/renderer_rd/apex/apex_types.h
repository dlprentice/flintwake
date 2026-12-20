/**************************************************************************/
/*  apex_types.h                                                          */
/**************************************************************************/
/*                         This file is part of:                          */
/*                           FLINTWAKE ENGINE                             */
/*                   (MIT fork of Godot Engine 4.8)                       */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/math/aabb.h"
#include "core/math/vector3.h"
#include "core/math/vector4.h"
#include "core/templates/rid.h"
#include "servers/rendering/rendering_server_enums.h"

#include <cstddef>
#include <cstdint>

namespace RendererRD {

// Opt-in Apex GPU-driven cluster-LOD meshlet renderer constants.
// Uses APEX_VERTEX_PULLING inside Forward+'s scene_forward_clustered.glsl with
// GPU-compacted 32-bit indexed indirect draws ((vis_slot << 6) | local_v).
static constexpr uint32_t APEX_MAX_CLUSTER_TRIS = 64;
static constexpr uint32_t APEX_MIN_CLUSTER_TRIS = 32;
static constexpr uint32_t APEX_MAX_CLUSTER_VERTS = 64;
static constexpr uint32_t APEX_LOCAL_VERT_BITS = 6;
static constexpr uint32_t APEX_LOCAL_VERT_MASK = (1u << APEX_LOCAL_VERT_BITS) - 1u; // 63
static constexpr uint32_t APEX_MAX_VISIBLE_CLUSTERS_HARD = (1u << 24) - 1u; // Fits cleanly inside 26 bits (< 0x03FFFFFF).

// Minimum triangle threshold to admit a static surface into Apex by default
// (tiny meshes like 2-tri quads already batch optimally on Forward+; still allow
// lowering via env/testing if desired).
static constexpr uint32_t APEX_DEFAULT_MIN_TRIANGLES = 64;

// ApexGroupGPU::flags
static constexpr uint32_t APEX_GROUP_FLAG_TERMINAL = 1u << 0;

// ApexDrawInstanceGPU::flags
static constexpr uint32_t APEX_DRAW_INST_FLAG_NEGATIVE_DET = 1u << 0;
static constexpr uint32_t APEX_DRAW_INST_FLAG_DISABLE_CONE = 1u << 1;
static constexpr uint32_t APEX_DRAW_INST_FLAG_NON_UNIFORM_SCALE = 1u << 2;
static constexpr uint32_t APEX_DRAW_INST_FLAG_HAS_MM_COLOR = 1u << 3;

// ApexCullWorkItemGPU::flags
static constexpr uint32_t APEX_WORK_FLAG_DISABLE_CONE = 1u << 0;

// ---------------- GPU POD Structures (std430, 16-byte aligned) ----------------

// Compact 32-byte quantized vertex in unified slab pool:
// - Full float32 position & UV (zero spatial or high-tiling UV precision loss).
// - 16-bit/axis octahedral normal (<0.004 deg error) & sign-folded octahedral tangent (~0.006 deg error).
// - 8-bit UNORM RGBA vertex color.
struct alignas(16) ApexVertexGPU {
	float px;
	float py;
	float pz;
	uint32_t oct_normal; // packSnorm2x16(vec3_to_oct(normal))
	uint32_t oct_tangent; // packSnorm2x16(vec2(oct_t.x, sign_folded_oct_t.y))
	uint32_t color_rgba8; // packUnorm4x8(color)
	float u; // exact float32 UV.x (pre-decompressed if ARRAY_FLAG_COMPRESS_ATTRIBUTES)
	float v; // exact float32 UV.y
};
static_assert(sizeof(ApexVertexGPU) == 32, "ApexVertexGPU must be 32 bytes");
static_assert(offsetof(ApexVertexGPU, px) == 0);
static_assert(offsetof(ApexVertexGPU, oct_normal) == 12);
static_assert(offsetof(ApexVertexGPU, oct_tangent) == 16);
static_assert(offsetof(ApexVertexGPU, color_rgba8) == 20);
static_assert(offsetof(ApexVertexGPU, u) == 24);
static_assert(offsetof(ApexVertexGPU, v) == 28);

// 48-byte GPU cluster descriptor.
struct alignas(16) ApexClusterGPU {
	float sphere[4]; // local xyz center, w = radius
	float cone[4]; // local outward unit cone axis xyz, w = cutoff (>= 1.0 disables cone cull)
	// refs.x = first_meshlet_vertex (slab-local index into uint32 meshlet_vertices[])
	// refs.y = first_meshlet_triangle (slab-local byte offset into packed uint8 meshlet_triangles[])
	// refs.z = group_id (slab-local index into ApexGroupGPU[])
	// refs.w = refined_group_id (slab-local index into ApexGroupGPU[], or 0xFFFFFFFFu if leaf)
	uint32_t refs[4];
	// counts.x = triangle_count (1..64)
	// counts.y = vertex_count (1..64)
	// counts.z = flags
	// counts.w = reserved
	uint32_t counts[4];
};
static_assert(sizeof(ApexClusterGPU) == 64, "ApexClusterGPU must be 64 bytes");
static_assert(offsetof(ApexClusterGPU, sphere) == 0);
static_assert(offsetof(ApexClusterGPU, cone) == 16);
static_assert(offsetof(ApexClusterGPU, refs) == 32);
static_assert(offsetof(ApexClusterGPU, counts) == 48);

// 32-byte GPU LOD group descriptor.
struct alignas(16) ApexGroupGPU {
	float simplified_sphere[4]; // local xyz center, w = radius
	float error; // local-space simplification error (FLT_MAX for terminal groups)
	uint32_t flags; // APEX_GROUP_FLAG_*
	uint32_t first_cluster; // slab-local index into ApexClusterGPU[]
	uint32_t cluster_count;
};
static_assert(sizeof(ApexGroupGPU) == 32, "ApexGroupGPU must be 32 bytes");
static_assert(offsetof(ApexGroupGPU, simplified_sphere) == 0);
static_assert(offsetof(ApexGroupGPU, error) == 16);
static_assert(offsetof(ApexGroupGPU, flags) == 20);
static_assert(offsetof(ApexGroupGPU, first_cluster) == 24);
static_assert(offsetof(ApexGroupGPU, cluster_count) == 28);

// 16-byte visible cluster record emitted by apex_cull.glsl and pulled by vertex shader.
struct alignas(16) ApexVisibleClusterGPU {
	uint32_t cluster_id; // slab-local index into ApexClusterGPU[]
	uint32_t draw_instance_id; // index into ApexDrawInstanceGPU[]
	uint32_t bucket_id; // bucket index in pass
	uint32_t pad;
};
static_assert(sizeof(ApexVisibleClusterGPU) == 16, "ApexVisibleClusterGPU must be 16 bytes");

// 128-byte per-instance GPU transform & Forward+ link record.
// MultiMesh instances are expanded on GPU into this unified array so plain meshes
// and MultiMeshes sharing a material collapse into ONE indexed indirect draw call.
struct alignas(16) ApexDrawInstanceGPU {
	float transform[12]; // row-major 3x4 model-to-world (matches Forward+ InstanceData)
	float prev_transform[12]; // row-major 3x4 previous model-to-world
	float color[4]; // instance/MultiMesh RGBA color multiplier (1,1,1,1 for plain MeshInstance3D)
	uint32_t base_instance_index; // index into Forward+ Set 1 binding 2 instances.data[]
	uint32_t flags; // APEX_DRAW_INST_FLAG_*
	float lod_bias; // effective LOD error multiplier (viewport + instance scale)
	uint32_t pad;
};
static_assert(sizeof(ApexDrawInstanceGPU) == 128, "ApexDrawInstanceGPU must be 128 bytes");
static_assert(offsetof(ApexDrawInstanceGPU, transform) == 0);
static_assert(offsetof(ApexDrawInstanceGPU, prev_transform) == 48);
static_assert(offsetof(ApexDrawInstanceGPU, color) == 96);
static_assert(offsetof(ApexDrawInstanceGPU, base_instance_index) == 112);

// 32-byte compute work item mapping (cluster_range x instance_range) to a draw bucket.
struct alignas(16) ApexCullWorkItemGPU {
	uint32_t first_cluster; // slab-local first cluster index
	uint32_t cluster_count; // number of clusters in this surface
	uint32_t first_draw_instance; // first index in ApexDrawInstanceGPU[]
	uint32_t instance_count; // 1 for single MeshInstance3D, N for repeat run or MultiMesh
	uint32_t bucket_id; // index into ApexBucketRangeGPU[] and indirect_args[]
	uint32_t flags; // APEX_WORK_FLAG_*
	uint32_t prefix_end; // inclusive-end prefix sum of (cluster_count * instance_count)
	uint32_t pad;
};
static_assert(sizeof(ApexCullWorkItemGPU) == 32, "ApexCullWorkItemGPU must be 32 bytes");

// 16-byte per-bucket compacted index buffer slice.
struct alignas(16) ApexBucketRangeGPU {
	uint32_t idx_base; // first uint32 index in compacted_indices[]
	uint32_t idx_capacity; // max uint32 indices reserved for this bucket (multiple of 3)
	uint32_t pad0;
	uint32_t pad1;
};
static_assert(sizeof(ApexBucketRangeGPU) == 16, "ApexBucketRangeGPU must be 16 bytes");

// 20-byte VkDrawIndexedIndirectCommand (exact Vulkan spec layout).
struct ApexIndexedIndirectCmd {
	uint32_t index_count;
	uint32_t instance_count;
	uint32_t first_index;
	int32_t vertex_offset;
	uint32_t first_instance;
};
static_assert(sizeof(ApexIndexedIndirectCmd) == 20, "ApexIndexedIndirectCmd must be 20 bytes");

// 64-byte GPU stats struct written by apex_finalize.glsl (16 uint32s).
struct alignas(16) ApexStatsGPU {
	uint32_t submitted_clusters;
	uint32_t visible_clusters;
	uint32_t culled_lod;
	uint32_t culled_frustum;
	uint32_t culled_cone;
	uint32_t overflow_clusters;
	uint32_t visible_triangles;
	uint32_t total_buckets;
	uint32_t active_buckets;
	uint32_t total_indices_emitted;
	uint32_t max_bucket_utilization_pct; // 0..100+ for adaptive pool growth
	uint32_t reserved[5];
};
static_assert(sizeof(ApexStatsGPU) == 64, "ApexStatsGPU must be 64 bytes");

// 128-byte MultiMesh GPU expansion job descriptor for apex_expand_multimesh.glsl.
struct alignas(16) ApexMultiMeshExpandJobGPU {
	float parent_transform[12]; // row-major 3x4 parent model-to-world
	float parent_prev_transform[12]; // row-major 3x4 parent prev model-to-world
	uint32_t dst_first_instance;
	uint32_t instance_count;
	uint32_t stride_vec4; // 3 + has_color + has_custom_data (3D MultiMesh only)
	uint32_t color_offset_vec4; // 3 if has_color else 0xFFFFFFFFu
	uint32_t base_instance_index; // Forward+ Set 1 binding 2 instance index
	uint32_t base_flags; // APEX_DRAW_INST_FLAG_*
	uint32_t curr_motion_offset; // MultiMesh motion vector current offset (elements)
	uint32_t prev_motion_offset; // MultiMesh motion vector previous offset (elements)
};
static_assert(sizeof(ApexMultiMeshExpandJobGPU) == 128, "ApexMultiMeshExpandJobGPU must be 128 bytes");

// CPU + delayed frame-tagged GPU telemetry snapshot exposed to RenderInfo / ErrorPipe / diagnostics.
struct ApexTelemetrySnapshot {
	bool enabled = false;
	uint64_t frame_id = 0;
	uint64_t drawn_frame = 0;

	// Immediate CPU-side counters for current frame:
	uint32_t cpu_admitted_elements = 0;
	uint32_t cpu_admitted_instances = 0;
	uint32_t cpu_admitted_runs = 0;
	uint32_t cpu_suppressed_stock_draws = 0;
	uint32_t cpu_stock_fallback_draws = 0;
	uint32_t cpu_skip_not_resident = 0;
	uint32_t cpu_skip_pso_compiling = 0;
	uint32_t cpu_skip_cap_or_budget = 0;
	uint64_t cpu_suppressed_tris_main = 0;
	uint32_t cpu_indirect_draws_main = 0;
	uint32_t cpu_indirect_draws_shadow = 0;
	uint32_t cpu_active_slabs = 0;
	uint32_t cpu_cached_surfaces = 0;
	uint32_t cpu_pending_surfaces = 0;
	uint32_t cpu_building_surfaces = 0;
	uint32_t cpu_active_workers = 0;
	uint64_t vram_slab_bytes = 0;
	uint64_t vram_transient_bytes = 0;
	uint64_t evicted_surfaces_total = 0;

	// Frame-tagged delayed GPU counters (from frame-synchronized async readback of ALL pools):
	uint64_t gpu_stats_frame_id = 0;
	uint64_t gpu_stats_drawn_frame = 0;
	uint64_t gpu_stats_suppressed_tris_main = 0;
	uint64_t gpu_submitted_clusters_main = 0;
	uint64_t gpu_visible_clusters_main = 0;
	uint64_t gpu_culled_lod_main = 0;
	uint64_t gpu_culled_frustum_main = 0;
	uint64_t gpu_culled_cone_main = 0;
	uint64_t gpu_overflow_clusters_main = 0;
	uint64_t gpu_visible_triangles_main = 0;
	uint64_t gpu_submitted_clusters_shadow = 0;
	uint64_t gpu_visible_clusters_shadow = 0;
	uint64_t gpu_overflow_clusters_shadow = 0;
	uint64_t gpu_visible_triangles_shadow = 0;
	uint64_t gpu_overflow_total = 0;
};

} // namespace RendererRD
