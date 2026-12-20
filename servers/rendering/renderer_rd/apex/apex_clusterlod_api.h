/**************************************************************************/
/*  apex_clusterlod_api.h                                                 */
/**************************************************************************/
/*                         This file is part of:                          */
/*                           FLINTWAKE ENGINE                             */
/*                   (MIT fork of Godot Engine 4.8)                       */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/templates/local_vector.h"

#include <cstdint>

namespace RendererRD {

// Pure data-transfer interface between servers/rendering/renderer_rd/apex/ and
// modules/meshoptimizer/ (injected via function pointer in register_types.cpp
// so GNU ld.gold static archive link order stays 100% clean).

struct ApexClodBuildInput {
	const float *positions = nullptr; // 3 floats per vertex (local space)
	uint32_t vertex_count = 0;
	const uint32_t *indices = nullptr; // triangle list (index_count % 3 == 0)
	uint32_t index_count = 0;
	const float *attributes = nullptr; // 5 floats per vertex: nx, ny, nz, u, v
	uint32_t attribute_count = 5;
	const float *attribute_weights = nullptr; // attribute_count floats
	uint32_t max_vertices = 64;
	uint32_t max_triangles = 64;
	uint32_t min_triangles = 32;
	bool is_alpha_scissor = false;
	bool allow_sloppy_fallback = false;
};

struct ApexClodClusterOut {
	float sphere_center[3] = { 0.0f, 0.0f, 0.0f };
	float sphere_radius = 0.0f;
	float cone_axis[3] = { 0.0f, 0.0f, 0.0f };
	float cone_cutoff = 1.0f; // >= 1.0 disables cone culling
	uint32_t first_meshlet_vertex = 0; // offset into meshlet_vertices[]
	uint32_t vertex_count = 0; // 1..64
	uint32_t first_meshlet_triangle = 0; // byte offset into meshlet_triangles[] (3 * tri_count)
	uint32_t triangle_count = 0; // 1..64
	uint32_t group_id = 0; // local group index in groups[]
	uint32_t refined_group_id = UINT32_MAX; // local group index in groups[], or UINT32_MAX for leaf
};

struct ApexClodGroupOut {
	float simplified_center[3] = { 0.0f, 0.0f, 0.0f };
	float simplified_radius = 0.0f;
	float error = 0.0f; // FLT_MAX for terminal groups
	uint32_t flags = 0; // APEX_GROUP_FLAG_*
	uint32_t first_cluster = 0; // local cluster index in clusters[]
	uint32_t cluster_count = 0;
};

struct ApexClodBuildOutput {
	LocalVector<ApexClodClusterOut> clusters;
	LocalVector<ApexClodGroupOut> groups;
	LocalVector<uint32_t> meshlet_vertices; // original vertex indices (0..vertex_count-1)
	LocalVector<uint8_t> meshlet_triangles; // local vertex indices (0..63), 3 bytes per triangle
	uint32_t max_cut_clusters = 0; // proven upper bound on simultaneously active clusters in any valid cut
	uint32_t max_cut_indices = 0; // proven upper bound on simultaneously emitted indices in any valid cut
	uint32_t leaf_cluster_count = 0;
	uint32_t root_cluster_count = 0;
	uint32_t root_index_count = 0;
};

typedef bool (*ApexClodBuildFunc)(const ApexClodBuildInput &p_input, ApexClodBuildOutput &r_output);

} // namespace RendererRD
