#[compute]

#version 450

layout(local_size_x = 64, local_size_y = 1, local_size_z = 1) in;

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

struct ApexMultiMeshExpandJob {
	vec4 parent_r0;
	vec4 parent_r1;
	vec4 parent_r2;
	vec4 parent_prev_r0;
	vec4 parent_prev_r1;
	vec4 parent_prev_r2;
	uint dst_first_instance;
	uint instance_count;
	uint stride_vec4;
	uint color_offset_vec4;
	uint base_instance_index;
	uint base_flags;
	uint curr_motion_offset;
	uint prev_motion_offset;
};

layout(set = 0, binding = 0, std430) restrict readonly buffer MultiMeshTransforms {
	vec4 data[];
}
mm_transforms;

layout(set = 0, binding = 1, std430) restrict readonly buffer ExpandJobs {
	ApexMultiMeshExpandJob data[];
}
expand_jobs;

layout(set = 0, binding = 2, std430) restrict writeonly buffer DrawInstances {
	ApexDrawInstance data[];
}
draw_instances;

layout(push_constant, std430) uniform PushConstant {
	uint job_index;
	float lod_bias;
	uint pad0;
	uint pad1;
}
pc;

const uint APEX_DRAW_INST_FLAG_NEGATIVE_DET = 1u << 0;
const uint APEX_DRAW_INST_FLAG_DISABLE_CONE = 1u << 1;
const uint APEX_DRAW_INST_FLAG_NON_UNIFORM_SCALE = 1u << 2;
const uint APEX_DRAW_INST_FLAG_HAS_MM_COLOR = 1u << 3;

mat4 decode_row_major_3x4(vec4 r0, vec4 r1, vec4 r2) {
	return transpose(mat4(r0, r1, r2, vec4(0.0, 0.0, 0.0, 1.0)));
}

void encode_row_major_3x4(mat4 m, out vec4 r0, out vec4 r1, out vec4 r2) {
	mat4 mt = transpose(m);
	r0 = mt[0];
	r1 = mt[1];
	r2 = mt[2];
}

void main() {
	ApexMultiMeshExpandJob job = expand_jobs.data[pc.job_index];
	uint wg_linear = gl_WorkGroupID.y * gl_NumWorkGroups.x + gl_WorkGroupID.x;
	uint idx = wg_linear * 64u + gl_LocalInvocationID.x;
	if (idx >= job.instance_count) {
		return;
	}

	uint curr_ofs = (idx + job.curr_motion_offset) * job.stride_vec4;
	mat4 local_curr = decode_row_major_3x4(
			mm_transforms.data[curr_ofs + 0u],
			mm_transforms.data[curr_ofs + 1u],
			mm_transforms.data[curr_ofs + 2u]);

	uint prev_ofs = (idx + job.prev_motion_offset) * job.stride_vec4;
	mat4 local_prev = decode_row_major_3x4(
			mm_transforms.data[prev_ofs + 0u],
			mm_transforms.data[prev_ofs + 1u],
			mm_transforms.data[prev_ofs + 2u]);

	mat4 parent_curr = decode_row_major_3x4(job.parent_r0, job.parent_r1, job.parent_r2);
	mat4 parent_prev = decode_row_major_3x4(job.parent_prev_r0, job.parent_prev_r1, job.parent_prev_r2);

	mat4 world_curr = parent_curr * local_curr;
	mat4 world_prev = parent_prev * local_prev;

	vec4 inst_color = vec4(1.0);
	uint flags = job.base_flags;
	if (job.color_offset_vec4 != 0xFFFFFFFFu) {
		inst_color = mm_transforms.data[curr_ofs + job.color_offset_vec4];
		flags |= APEX_DRAW_INST_FLAG_HAS_MM_COLOR;
	}

	mat3 basis = mat3(world_curr);
	float det = determinant(basis);
	if (det < 0.0) {
		flags |= APEX_DRAW_INST_FLAG_NEGATIVE_DET | APEX_DRAW_INST_FLAG_DISABLE_CONE;
	} else if (abs(det) < 1e-12) {
		flags |= APEX_DRAW_INST_FLAG_DISABLE_CONE;
	}
	// Preserve exact stock Forward+ MultiMesh normal-matrix parity: only inherit
	// APEX_DRAW_INST_FLAG_NON_UNIFORM_SCALE from parent job.base_flags (do NOT set
	// it from child local non-uniform scale).

	ApexDrawInstance out_inst;
	encode_row_major_3x4(world_curr, out_inst.transform_r0, out_inst.transform_r1, out_inst.transform_r2);
	encode_row_major_3x4(world_prev, out_inst.prev_transform_r0, out_inst.prev_transform_r1, out_inst.prev_transform_r2);
	out_inst.color = inst_color;
	out_inst.base_instance_index = job.base_instance_index;
	out_inst.flags = flags;
	out_inst.lod_bias = pc.lod_bias;
	out_inst.pad = 0u;

	draw_instances.data[job.dst_first_instance + idx] = out_inst;
}
