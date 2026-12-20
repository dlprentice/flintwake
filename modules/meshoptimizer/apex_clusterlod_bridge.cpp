/**************************************************************************/
/*  apex_clusterlod_bridge.cpp                                            */
/**************************************************************************/
/*                         This file is part of:                          */
/*                           FLINTWAKE ENGINE                             */
/*                   (MIT fork of Godot Engine 4.8)                       */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "apex_clusterlod_bridge.h"

#include "core/math/math_funcs.h"
#include "servers/rendering/renderer_rd/apex/apex_types.h"

#include <cassert>
#include <cfloat>
#include <cstring>

// Pinned MIT zeux/meshoptimizer 1.3 (9e1f07b159d3cb777f1c67ed31fc11fd117986f4).
// Compiled inside modules/meshoptimizer so GNU ld.gold static archive ordering is clean.
#include <thirdparty/meshoptimizer/meshoptimizer.h>
#define CLUSTERLOD_IMPLEMENTATION
#include <thirdparty/meshoptimizer/clusterlod.h>

bool flintwake_apex_build_cluster_lod_dag(const RendererRD::ApexClodBuildInput &p_input, RendererRD::ApexClodBuildOutput &r_output) {
	if (!p_input.positions || !p_input.indices || p_input.vertex_count < 3u || p_input.vertex_count > (1u << 24) ||
			p_input.index_count < 3u || p_input.index_count > (1u << 26) || (p_input.index_count % 3u) != 0u) {
		return false;
	}
	if (p_input.max_vertices < 3u || p_input.max_vertices > 64u ||
			p_input.max_triangles == 0u || p_input.max_triangles > 64u ||
			p_input.min_triangles == 0u || p_input.min_triangles > p_input.max_triangles) {
		return false;
	}
	if (p_input.attribute_count > 32u) {
		return false;
	}
	if (p_input.attribute_count > 0u && (!p_input.attributes || !p_input.attribute_weights)) {
		return false;
	}
	// Validate indices and finite positions so clusterlod.h cannot hit OOB or NaN asserts.
	for (uint32_t i = 0; i < p_input.vertex_count; i++) {
		const float px = p_input.positions[size_t(i) * 3 + 0];
		const float py = p_input.positions[size_t(i) * 3 + 1];
		const float pz = p_input.positions[size_t(i) * 3 + 2];
		if (!Math::is_finite(px) || !Math::is_finite(py) || !Math::is_finite(pz)) {
			return false;
		}
	}
	for (uint32_t i = 0; i < p_input.index_count; i++) {
		if (p_input.indices[i] >= p_input.vertex_count) {
			return false;
		}
	}
	if (p_input.attribute_count > 0u) {
		for (uint32_t a = 0; a < p_input.attribute_count; a++) {
			if (!Math::is_finite(p_input.attribute_weights[a]) || p_input.attribute_weights[a] < 0.0f) {
				return false;
			}
		}
	}

	clodConfig cfg = clodDefaultConfig(p_input.max_triangles);
	cfg.max_vertices = p_input.max_vertices;
	cfg.min_triangles = MIN(p_input.min_triangles, p_input.max_triangles);
	cfg.max_triangles = p_input.max_triangles;
	cfg.partition_size = 16;
	cfg.partition_spatial = true;
	cfg.optimize_bounds = true;
	cfg.optimize_clusters = true;
	cfg.simplify_ratio = 0.5f;
	cfg.simplify_threshold = 0.85f;
	cfg.simplify_error_merge_previous = 1.0f;
	// Never enable sloppy simplification on silhouette-critical alpha-scissor foliage
	// because sloppy fallback discards UV/seam constraints and can collapse needle/leaf cards.
	cfg.simplify_fallback_sloppy = p_input.allow_sloppy_fallback && !p_input.is_alpha_scissor;
	cfg.simplify_permissive = !p_input.is_alpha_scissor;
	cfg.simplify_preserve_folds = p_input.is_alpha_scissor;
	cfg.simplify_dilate_borders = false;

	clodMesh cm = {};
	cm.indices = p_input.indices;
	cm.index_count = p_input.index_count;
	cm.vertex_count = p_input.vertex_count;
	cm.vertex_positions = p_input.positions;
	cm.vertex_positions_stride = sizeof(float) * 3;
	if (p_input.attributes && p_input.attribute_weights && p_input.attribute_count > 0) {
		cm.vertex_attributes = p_input.attributes;
		cm.vertex_attributes_stride = sizeof(float) * p_input.attribute_count;
		cm.attribute_weights = p_input.attribute_weights;
		cm.attribute_count = p_input.attribute_count;
		if (p_input.attribute_count >= 5) {
			// Protect UV discontinuities (attributes 3 & 4) and alpha channel (attribute 8 when present).
			cm.attribute_protect_mask = (1u << 3) | (1u << 4);
			if (p_input.attribute_count >= 9) {
				cm.attribute_protect_mask |= (1u << 8);
			}
		}
	}

	struct Collector {
		const float *positions = nullptr;
		size_t vertex_count = 0;
		RendererRD::ApexClodBuildOutput *out = nullptr;
		LocalVector<uint32_t> ccw_scratch;
		uint32_t local_verts[64];
		uint8_t local_tris[64 * 3];
		bool had_error = false;
	};

	Collector col;
	col.positions = p_input.positions;
	col.vertex_count = p_input.vertex_count;
	col.out = &r_output;
	col.ccw_scratch.reserve(p_input.max_triangles * 3);

	clodBuild(cfg, cm, &col, [](void *p_ctx, clodGroup p_group, const clodCluster *p_clusters, size_t p_cluster_count) -> int {
		Collector *c = static_cast<Collector *>(p_ctx);
		const uint32_t group_id = c->out->groups.size();
		const uint32_t first_cluster = c->out->clusters.size();

		RendererRD::ApexClodGroupOut grp = {};
		grp.simplified_center[0] = p_group.simplified.center[0];
		grp.simplified_center[1] = p_group.simplified.center[1];
		grp.simplified_center[2] = p_group.simplified.center[2];
		grp.simplified_radius = p_group.simplified.radius;
		const bool is_terminal = !Math::is_finite(p_group.simplified.error) || p_group.simplified.error >= (FLT_MAX * 0.5f);
		grp.error = is_terminal ? 0.0f : p_group.simplified.error;
		grp.flags = is_terminal ? RendererRD::APEX_GROUP_FLAG_TERMINAL : 0u;
		grp.first_cluster = first_cluster;
		grp.cluster_count = 0;

		uint32_t emitted = 0;
		for (size_t ci = 0; ci < p_cluster_count; ci++) {
			const clodCluster &src = p_clusters[ci];
			const uint32_t tri_count = uint32_t(src.index_count / 3);
			if (tri_count == 0 || tri_count > 64 || src.vertex_count == 0 || src.vertex_count > 64) {
				c->had_error = true;
				continue;
			}

			// Extract tight local meshlet vertex & uint8 triangle index tables (preserves HW vertex cache reuse!).
			size_t uverts = clodLocalIndices(c->local_verts, c->local_tris, src.indices, src.index_count);
			if (uverts == 0 || uverts > 64) {
				c->had_error = true;
				continue;
			}

			const uint32_t first_mv = c->out->meshlet_vertices.size();
			c->out->meshlet_vertices.resize(first_mv + uint32_t(uverts));
			memcpy(c->out->meshlet_vertices.ptr() + first_mv, c->local_verts, uverts * sizeof(uint32_t));

			const uint32_t first_mt = c->out->meshlet_triangles.size();
			c->out->meshlet_triangles.resize(first_mt + uint32_t(src.index_count));
			memcpy(c->out->meshlet_triangles.ptr() + first_mt, c->local_tris, src.index_count * sizeof(uint8_t));

			// Reverse Godot CW front-face winding ONLY when computing cluster cone bounds so cone_axis points outward.
			c->ccw_scratch.resize(uint32_t(src.index_count));
			for (uint32_t t = 0; t < tri_count; t++) {
				c->ccw_scratch[t * 3 + 0] = src.indices[t * 3 + 0];
				c->ccw_scratch[t * 3 + 1] = src.indices[t * 3 + 2];
				c->ccw_scratch[t * 3 + 2] = src.indices[t * 3 + 1];
			}
			meshopt_Bounds mb = meshopt_computeClusterBounds(c->ccw_scratch.ptr(), src.index_count, c->positions, c->vertex_count, sizeof(float) * 3);

			RendererRD::ApexClodClusterOut dst = {};
			dst.sphere_center[0] = mb.center[0];
			dst.sphere_center[1] = mb.center[1];
			dst.sphere_center[2] = mb.center[2];
			dst.sphere_radius = mb.radius;
			dst.cone_axis[0] = mb.cone_axis[0];
			dst.cone_axis[1] = mb.cone_axis[1];
			dst.cone_axis[2] = mb.cone_axis[2];
			dst.cone_cutoff = mb.cone_cutoff;
			dst.first_meshlet_vertex = first_mv;
			dst.vertex_count = uint32_t(uverts);
			dst.first_meshlet_triangle = first_mt;
			dst.triangle_count = tri_count;
			dst.group_id = group_id;
			dst.refined_group_id = (src.refined < 0) ? UINT32_MAX : uint32_t(src.refined);
			c->out->clusters.push_back(dst);
			emitted++;

			if (src.refined < 0) {
				c->out->leaf_cluster_count++;
			}
			if (is_terminal) {
				c->out->root_cluster_count++;
				c->out->root_index_count += tri_count * 3u;
			}
		}

		grp.cluster_count = emitted;
		c->out->groups.push_back(grp);
		return int(group_id);
	});

	if (col.had_error || r_output.clusters.is_empty() || r_output.groups.is_empty() || r_output.meshlet_vertices.is_empty() || r_output.meshlet_triangles.is_empty()) {
		return false;
	}

	// Proven unbreakable upper bound for ANY boolean group-error assignment P: G -> {0,1}:
	// Every cluster c is either a leaf (refined == UINT32_MAX, emitted only when P[group] == 1)
	// or a simplified parent (refined == r, emitted only when P[r] == 0 and P[group] == 1).
	// Partitioning every cluster into L(group) [leaves] and R(refined) [non-leaves] covers
	// every cluster exactly once, and for each group g at most one of L(g) or R(g) can be
	// active simultaneously, so sum_g max(L(g), R(g)) strictly upper-bounds EVERY valid cut!
	const uint32_t gcount = r_output.groups.size();
	LocalVector<uint32_t> leaf_c_per_group;
	LocalVector<uint32_t> ref_c_per_group;
	LocalVector<uint32_t> leaf_i_per_group;
	LocalVector<uint32_t> ref_i_per_group;
	leaf_c_per_group.resize(gcount);
	ref_c_per_group.resize(gcount);
	leaf_i_per_group.resize(gcount);
	ref_i_per_group.resize(gcount);
	memset(leaf_c_per_group.ptr(), 0, gcount * sizeof(uint32_t));
	memset(ref_c_per_group.ptr(), 0, gcount * sizeof(uint32_t));
	memset(leaf_i_per_group.ptr(), 0, gcount * sizeof(uint32_t));
	memset(ref_i_per_group.ptr(), 0, gcount * sizeof(uint32_t));

	for (uint32_t i = 0; i < r_output.clusters.size(); i++) {
		const RendererRD::ApexClodClusterOut &cl = r_output.clusters[i];
		const uint32_t ci = cl.triangle_count * 3u;
		if (cl.refined_group_id == UINT32_MAX) {
			if (cl.group_id < gcount) {
				leaf_c_per_group[cl.group_id] += 1u;
				leaf_i_per_group[cl.group_id] += ci;
			}
		} else if (cl.refined_group_id < gcount) {
			ref_c_per_group[cl.refined_group_id] += 1u;
			ref_i_per_group[cl.refined_group_id] += ci;
		}
	}

	uint32_t bound_clusters = 0;
	uint32_t bound_indices = 0;
	for (uint32_t g = 0; g < gcount; g++) {
		bound_clusters += MAX(leaf_c_per_group[g], ref_c_per_group[g]);
		bound_indices += MAX(leaf_i_per_group[g], ref_i_per_group[g]);
	}
	r_output.max_cut_clusters = MAX(bound_clusters, 1u);
	r_output.max_cut_indices = MAX(bound_indices, 3u);
	if (r_output.root_cluster_count == 0) {
		r_output.root_cluster_count = r_output.leaf_cluster_count;
		r_output.root_index_count = p_input.index_count;
	}
	return true;
}
