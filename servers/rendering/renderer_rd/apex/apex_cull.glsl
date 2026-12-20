#[compute]

#version 450

layout(local_size_x = 64, local_size_y = 1, local_size_z = 1) in;

struct ApexCluster {
	vec4 sphere; // local xyz center, w = radius
	vec4 cone; // local outward unit cone axis xyz, w = cutoff (>= 1.0 disables)
	uvec4 refs; // x = first_meshlet_vertex, y = first_meshlet_triangle (byte ofs), z = group_id, w = refined_group_id (0xFFFFFFFF if leaf)
	uvec4 counts; // x = tri_count (1..64), y = vert_count (1..64), z = flags, w = reserved
};

struct ApexGroup {
	vec4 simplified_sphere; // local xyz center, w = radius
	float error; // local-space simplification error
	uint flags; // bit 0 = TERMINAL
	uint first_cluster;
	uint cluster_count;
};

struct ApexDrawInstance {
	vec4 transform_r0;
	vec4 transform_r1;
	vec4 transform_r2;
	vec4 prev_transform_r0;
	vec4 prev_transform_r1;
	vec4 prev_transform_r2;
	vec4 color;
	uint base_instance_index;
	uint flags;
	float lod_bias;
	uint pad;
};

struct ApexCullWorkItem {
	uint first_cluster;
	uint cluster_count;
	uint first_draw_instance;
	uint instance_count;
	uint bucket_id;
	uint flags;
	uint prefix_end;
	uint pad;
};

struct ApexBucketRange {
	uint idx_base;
	uint idx_capacity;
	uint pad0;
	uint pad1;
};

struct ApexVisibleCluster {
	uint cluster_id;
	uint draw_instance_id;
	uint bucket_id;
	uint pad;
};

layout(set = 0, binding = 0, std430) restrict readonly buffer Clusters {
	ApexCluster data[];
}
clusters;

layout(set = 0, binding = 1, std430) restrict readonly buffer Groups {
	ApexGroup data[];
}
groups;

layout(set = 0, binding = 2, std430) restrict readonly buffer MeshletTriangles {
	uint data[];
}
meshlet_triangles;

layout(set = 0, binding = 3, std430) restrict readonly buffer DrawInstances {
	ApexDrawInstance data[];
}
draw_instances;

layout(set = 0, binding = 4, std430) restrict readonly buffer WorkItems {
	ApexCullWorkItem data[];
}
work_items;

layout(set = 0, binding = 5, std430) restrict readonly buffer BucketRanges {
	ApexBucketRange data[];
}
bucket_ranges;

// counters layout:
// [0] = global visible_clusters count
// [1] = culled_lod
// [2] = culled_frustum
// [3] = culled_cone
// [4] = overflow_clusters
// [5] = visible_triangles
// [6] = total_indices_emitted
// [7] = reserved
// [8 + b] = per-bucket emitted index count
// [8 + bucket_count + b] = per-bucket valid end (initialized to idx_capacity; atomicMin on overflow guarantees zero unwritten index gaps!)
layout(set = 0, binding = 6, std430) restrict buffer Counters {
	uint data[];
}
counters;

layout(set = 0, binding = 7, std430) restrict writeonly buffer VisibleClusters {
	ApexVisibleCluster data[];
}
visible_clusters;

layout(set = 0, binding = 8, std430) restrict writeonly buffer CompactedIndices {
	uint data[];
}
compacted_indices;

layout(set = 0, binding = 9, std140) uniform CullParams {
	vec4 frustum_planes[6]; // 0=left, 1=right, 2=bottom, 3=top, 4=near, 5=far (inward normalized)
	vec4 cam_pos_znear; // pass camera (main or light) world pos xyz, w = positive z_near
	vec4 lod_cam_pos_znear; // ALWAYS main camera world pos xyz, w = positive z_near
	float lod_proj_scale; // main camera proj[1][1] * 0.5 * viewport_height_px
	float error_threshold_px; // <= 0.0 forces full-resolution leaf cut
	uint total_work_tasks;
	uint work_item_count;
	uint bucket_count;
	uint max_visible_clusters;
	uint pass_flags; // bit 0 = is_ortho, bit 1 = is_pancake, bit 2 = disable_cone_global, bit 3 = force_full_res_lod, bit 4 = lod_is_ortho
	uint pad0;
}
params;

const uint APEX_GROUP_FLAG_TERMINAL = 1u << 0;
const uint APEX_DRAW_INST_FLAG_NEGATIVE_DET = 1u << 0;
const uint APEX_DRAW_INST_FLAG_DISABLE_CONE = 1u << 1;
const uint APEX_WORK_FLAG_DISABLE_CONE = 1u << 0;

const uint PASS_FLAG_IS_ORTHO = 1u << 0;
const uint PASS_FLAG_IS_PANCAKE = 1u << 1;
const uint PASS_FLAG_DISABLE_CONE = 1u << 2;
const uint PASS_FLAG_FORCE_FULL_RES_LOD = 1u << 3;
const uint PASS_FLAG_LOD_IS_ORTHO = 1u << 4;

mat4 decode_row_major_3x4(vec4 r0, vec4 r1, vec4 r2) {
	return transpose(mat4(r0, r1, r2, vec4(0.0, 0.0, 0.0, 1.0)));
}

// Evaluate DAG cut error against the MAIN camera (even during shadow passes so shadow
// geometry stays watertight and consistent with on-screen clusters).
// All intermediates (including the matrix-vector multiply wc4) are marked `precise`
// so SPIR-V emits OpDecorate NoContraction and parent/child evaluations cannot diverge.
bool group_over_error(uint group_id, mat4 model_mat, float max_scale, float inst_lod_bias) {
	ApexGroup g = groups.data[group_id];
	if ((g.flags & APEX_GROUP_FLAG_TERMINAL) != 0u) {
		return true;
	}
	if ((params.pass_flags & PASS_FLAG_FORCE_FULL_RES_LOD) != 0u || params.error_threshold_px <= 0.0) {
		// Force full-res leaf cut: every group's simplified error exceeds threshold,
		// so only leaf clusters (refined_group_id == 0xFFFFFFFFu) pass.
		return true;
	}
	precise vec4 wc4 = model_mat * vec4(g.simplified_sphere.xyz, 1.0);
	precise vec3 world_center = wc4.xyz;
	precise float world_radius = g.simplified_sphere.w * max_scale;
	precise float world_error = g.error * max_scale;
	precise float proj_err_px;
	if ((params.pass_flags & PASS_FLAG_LOD_IS_ORTHO) != 0u) {
		proj_err_px = world_error * params.lod_proj_scale * inst_lod_bias;
	} else {
		precise vec3 diff = world_center - params.lod_cam_pos_znear.xyz;
		precise float dist = max(sqrt(dot(diff, diff)) - world_radius, params.lod_cam_pos_znear.w);
		proj_err_px = (world_error / dist) * params.lod_proj_scale * inst_lod_bias;
	}
	return proj_err_px > params.error_threshold_px;
}

uint find_work_item(uint task_idx) {
	uint lo = 0u;
	uint hi = params.work_item_count - 1u;
	while (lo < hi) {
		uint mid = (lo + hi) >> 1u;
		if (task_idx < work_items.data[mid].prefix_end) {
			hi = mid;
		} else {
			lo = mid + 1u;
		}
	}
	return lo;
}

void main() {
	uint wg_linear = gl_WorkGroupID.y * gl_NumWorkGroups.x + gl_WorkGroupID.x;
	uint task_idx = wg_linear * 64u + gl_LocalInvocationID.x;
	if (task_idx >= params.total_work_tasks || params.work_item_count == 0u) {
		return;
	}

	uint item_idx = find_work_item(task_idx);
	ApexCullWorkItem item = work_items.data[item_idx];
	uint item_base = (item_idx > 0u) ? work_items.data[item_idx - 1u].prefix_end : 0u;
	uint local_task = task_idx - item_base;

	uint local_inst = local_task / item.cluster_count;
	uint local_cluster = local_task - local_inst * item.cluster_count;
	if (local_inst >= item.instance_count || item.bucket_id >= params.bucket_count) {
		return;
	}

	uint draw_inst_id = item.first_draw_instance + local_inst;
	uint cluster_id = item.first_cluster + local_cluster;

	ApexDrawInstance inst = draw_instances.data[draw_inst_id];
	ApexCluster cl = clusters.data[cluster_id];

	mat4 model_mat = decode_row_major_3x4(inst.transform_r0, inst.transform_r1, inst.transform_r2);
	mat3 basis = mat3(model_mat);
	// Gershgorin spectral-norm upper bound on G = B^T B: exact for orthogonal/diagonal
	// scales and guaranteed >= sigma_max(B) for arbitrary sheared affine matrices.
	float g00 = dot(basis[0], basis[0]);
	float g11 = dot(basis[1], basis[1]);
	float g22 = dot(basis[2], basis[2]);
	float g01 = abs(dot(basis[0], basis[1]));
	float g02 = abs(dot(basis[0], basis[2]));
	float g12 = abs(dot(basis[1], basis[2]));
	float max_eig_bound = max(g00 + g01 + g02, max(g11 + g01 + g12, g22 + g02 + g12));
	float max_scale = sqrt(max(max_eig_bound, 0.0));
	if (max_scale <= 1e-12) {
		atomicAdd(counters.data[2], 1u);
		return;
	}

	// 1. Hierarchical Cluster-LOD DAG cut selection (watertight by construction).
	uint group_id = cl.refs.z;
	uint refined_group_id = cl.refs.w;
	bool self_over = group_over_error(group_id, model_mat, max_scale, inst.lod_bias);
	if (!self_over) {
		atomicAdd(counters.data[1], 1u);
		return;
	}
	if (refined_group_id != 0xFFFFFFFFu) {
		bool refined_over = group_over_error(refined_group_id, model_mat, max_scale, inst.lod_bias);
		if (refined_over) {
			atomicAdd(counters.data[1], 1u);
			return;
		}
	}

	// 2. Exact affine-transformed sphere support frustum culling (Reverse-Z; skip near plane on pancake shadows).
	// For any affine basis B and plane normal n, max_{||u||<=1} dot(n, B*(r*u)) = r * ||transpose(B) * n||.
	vec3 world_center = (model_mat * vec4(cl.sphere.xyz, 1.0)).xyz;
	mat3 basis_t = transpose(basis);
	bool skip_near = (params.pass_flags & PASS_FLAG_IS_PANCAKE) != 0u;
	for (uint p = 0u; p < 6u; p++) {
		if (skip_near && p == 4u) {
			continue;
		}
		vec4 plane = params.frustum_planes[p];
		float plane_radius = cl.sphere.w * length(basis_t * plane.xyz);
		if (dot(plane.xyz, world_center) + plane.w < -plane_radius) {
			atomicAdd(counters.data[2], 1u);
			return;
		}
	}

	// 3. Conservative object-space perspective backface cone culling.
	// Strictly disabled on all orthographic passes, double-sided/front-culled materials,
	// mirrored/negative-determinant/singular instances, and degenerate cones.
	bool allow_cone = ((params.pass_flags & (PASS_FLAG_IS_ORTHO | PASS_FLAG_DISABLE_CONE)) == 0u) &&
			((item.flags & APEX_WORK_FLAG_DISABLE_CONE) == 0u) &&
			((inst.flags & (APEX_DRAW_INST_FLAG_NEGATIVE_DET | APEX_DRAW_INST_FLAG_DISABLE_CONE)) == 0u) &&
			(cl.cone.w < 0.9999);

	if (allow_cone) {
		float det = determinant(basis);
		if (det > 1e-12) {
			mat3 inv_basis = inverse(basis);
			vec3 cam_obj = inv_basis * (params.cam_pos_znear.xyz - model_mat[3].xyz);
			vec3 to_center = cl.sphere.xyz - cam_obj;
			float dist = length(to_center);
			if (dist > cl.sphere.w) {
				float cutoff = max(cl.cone.w, 0.0);
				if (dot(to_center, cl.cone.xyz) >= cutoff * (dist + cl.sphere.w) + cl.sphere.w) {
					atomicAdd(counters.data[3], 1u);
					return;
				}
			}
		}
	}

	// 4. Compact visible cluster and emit tight 32-bit meshlet index stream ((vis_slot << 6) | local_v).
	uint tri_count = cl.counts.x;
	uint idx_needed = tri_count * 3u;
	if (tri_count == 0u || tri_count > 64u) {
		return;
	}

	ApexBucketRange br = bucket_ranges.data[item.bucket_id];
	uint vis_slot = atomicAdd(counters.data[0], 1u);
	if (vis_slot >= params.max_visible_clusters) {
		atomicAdd(counters.data[4], 1u);
		return;
	}

	uint local_idx_ofs = atomicAdd(counters.data[8u + item.bucket_id], idx_needed);
	if (local_idx_ofs + idx_needed > br.idx_capacity) {
		atomicMin(counters.data[8u + params.bucket_count + item.bucket_id], local_idx_ofs);
		atomicAdd(counters.data[4], 1u);
		return;
	}

	ApexVisibleCluster vis;
	vis.cluster_id = cluster_id;
	vis.draw_instance_id = draw_inst_id;
	vis.bucket_id = item.bucket_id;
	vis.pad = 0u;
	visible_clusters.data[vis_slot] = vis;

	uint slot_shifted = vis_slot << 6u;
	uint tri_byte_base = cl.refs.y;
	uint dst_base = br.idx_base + local_idx_ofs;
	for (uint t = 0u; t < idx_needed; t++) {
		uint byte_idx = tri_byte_base + t;
		uint word = meshlet_triangles.data[byte_idx >> 2u];
		uint local_v = (word >> ((byte_idx & 3u) * 8u)) & 63u;
		compacted_indices.data[dst_base + t] = slot_shifted | local_v;
	}

	atomicAdd(counters.data[5], tri_count);
	atomicAdd(counters.data[6], idx_needed);
}
