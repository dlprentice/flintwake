#[compute]

#version 450

layout(local_size_x = 64, local_size_y = 1, local_size_z = 1) in;

struct ApexBucketRange {
	uint idx_base;
	uint idx_capacity;
	uint pad0;
	uint pad1;
};

// Matches VkDrawIndexedIndirectCommand (20 bytes = 5 uint32s).
struct ApexIndexedIndirectCmd {
	uint index_count;
	uint instance_count;
	uint first_index;
	int vertex_offset;
	uint first_instance;
};

struct ApexStats {
	uint submitted_clusters;
	uint visible_clusters;
	uint culled_lod;
	uint culled_frustum;
	uint culled_cone;
	uint overflow_clusters;
	uint visible_triangles;
	uint total_buckets;
	uint active_buckets;
	uint total_indices_emitted;
	uint max_bucket_utilization_pct;
	uint reserved0;
	uint reserved1;
	uint reserved2;
	uint reserved3;
	uint reserved4;
};

layout(set = 0, binding = 0, std430) restrict readonly buffer Counters {
	uint data[];
}
counters;

layout(set = 0, binding = 1, std430) restrict readonly buffer BucketRanges {
	ApexBucketRange data[];
}
bucket_ranges;

layout(set = 0, binding = 2, std430) restrict writeonly buffer IndirectArgs {
	ApexIndexedIndirectCmd data[];
}
indirect_args;

layout(set = 0, binding = 3, std430) restrict writeonly buffer StatsOut {
	ApexStats data;
}
stats_out;

layout(push_constant, std430) uniform PushConstant {
	uint total_work_tasks;
	uint bucket_count;
	uint max_visible_clusters;
	uint pad;
}
pc;

void main() {
	uint wg_linear = gl_WorkGroupID.y * gl_NumWorkGroups.x + gl_WorkGroupID.x;
	uint b = wg_linear * 64u + gl_LocalInvocationID.x;
	if (b < pc.bucket_count) {
		ApexBucketRange br = bucket_ranges.data[b];
		uint raw_indices = counters.data[8u + b];
		uint valid_end = counters.data[8u + pc.bucket_count + b];
		uint clamped = min(min(raw_indices, valid_end), br.idx_capacity);
		clamped -= (clamped % 3u);

		ApexIndexedIndirectCmd cmd;
		cmd.index_count = clamped;
		cmd.instance_count = (clamped > 0u) ? 1u : 0u;
		cmd.first_index = br.idx_base;
		cmd.vertex_offset = 0;
		cmd.first_instance = 0u;
		indirect_args.data[b] = cmd;
	}

	if (b == 0u) {
		uint active_count = 0u;
		uint max_util = 0u;
		for (uint i = 0u; i < pc.bucket_count; i++) {
			uint raw_i = counters.data[8u + i];
			uint cap_i = bucket_ranges.data[i].idx_capacity;
			if (raw_i > 0u && cap_i > 0u) {
				active_count++;
				uint util = uint(min(float(raw_i) * 100.0 / float(cap_i), 1000.0));
				max_util = max(max_util, util);
			}
		}

		uint vis_raw = counters.data[0];
		uint vis_clamped = min(vis_raw, pc.max_visible_clusters);
		if (pc.max_visible_clusters > 0u) {
			uint vis_util = uint(min(float(vis_raw) * 100.0 / float(pc.max_visible_clusters), 1000.0));
			max_util = max(max_util, vis_util);
		}

		stats_out.data.submitted_clusters = pc.total_work_tasks;
		stats_out.data.visible_clusters = vis_clamped;
		stats_out.data.culled_lod = counters.data[1];
		stats_out.data.culled_frustum = counters.data[2];
		stats_out.data.culled_cone = counters.data[3];
		stats_out.data.overflow_clusters = counters.data[4];
		stats_out.data.visible_triangles = counters.data[5];
		stats_out.data.total_buckets = pc.bucket_count;
		stats_out.data.active_buckets = active_count;
		stats_out.data.total_indices_emitted = counters.data[6];
		stats_out.data.max_bucket_utilization_pct = max_util;
		stats_out.data.reserved0 = 0u;
		stats_out.data.reserved1 = 0u;
		stats_out.data.reserved2 = 0u;
		stats_out.data.reserved3 = 0u;
		stats_out.data.reserved4 = 0u;
	}
}
