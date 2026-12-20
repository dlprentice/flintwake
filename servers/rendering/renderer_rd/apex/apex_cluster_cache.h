/**************************************************************************/
/*  apex_cluster_cache.h                                                  */
/**************************************************************************/
/*                         This file is part of:                          */
/*                           FLINTWAKE ENGINE                             */
/*                   (MIT fork of Godot Engine 4.8)                       */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/object/worker_thread_pool.h"
#include "core/templates/hash_map.h"
#include "core/templates/local_vector.h"
#include "core/templates/rid.h"
#include "core/templates/vector.h"
#include "servers/rendering/renderer_rd/apex/apex_clusterlod_api.h"
#include "servers/rendering/renderer_rd/apex/apex_types.h"
#include "servers/rendering/rendering_device_memory_budget.h"
#include "servers/rendering/storage/utilities.h"

#include <atomic>
#include <memory>
#include <mutex>

namespace RendererRD {

struct ApexSurfaceKey {
	RID mesh_rid;
	uint32_t surface_index = 0;
	RID vertex_buffer;
	RID attribute_buffer;
	RID index_buffer;
	uint64_t format = 0;
	uint64_t mutation_generation = 0;
	uint32_t vertex_count = 0;
	uint32_t index_count = 0;
	bool is_alpha_scissor = false;

	bool operator==(const ApexSurfaceKey &p_other) const {
		return mesh_rid == p_other.mesh_rid &&
				surface_index == p_other.surface_index &&
				vertex_buffer == p_other.vertex_buffer &&
				attribute_buffer == p_other.attribute_buffer &&
				index_buffer == p_other.index_buffer &&
				format == p_other.format &&
				mutation_generation == p_other.mutation_generation &&
				vertex_count == p_other.vertex_count &&
				index_count == p_other.index_count &&
				is_alpha_scissor == p_other.is_alpha_scissor;
	}
};

struct ApexSurfaceKeyHasher {
	static _FORCE_INLINE_ uint32_t hash(const ApexSurfaceKey &p_k) {
		uint32_t h = hash_murmur3_one_64(p_k.mesh_rid.get_id());
		h = hash_murmur3_one_32(p_k.surface_index, h);
		h = hash_murmur3_one_64(p_k.vertex_buffer.get_id(), h);
		h = hash_murmur3_one_64(p_k.attribute_buffer.get_id(), h);
		h = hash_murmur3_one_64(p_k.index_buffer.get_id(), h);
		h = hash_murmur3_one_64(p_k.format, h);
		h = hash_murmur3_one_64(p_k.mutation_generation, h);
		h = hash_murmur3_one_32(p_k.vertex_count, h);
		h = hash_murmur3_one_32(p_k.index_count, h);
		h = hash_murmur3_one_32(p_k.is_alpha_scissor ? 1u : 0u, h);
		return hash_fmix32(h);
	}
};

struct ApexResidentSurface {
	uint32_t slab_index = UINT32_MAX;
	uint64_t slab_generation = 0;
	uint32_t first_vertex = 0;
	uint32_t vertex_count = 0;
	uint32_t first_meshlet_vertex = 0;
	uint32_t meshlet_vertex_count = 0;
	uint32_t first_meshlet_triangle_byte = 0;
	uint32_t meshlet_triangle_bytes = 0;
	uint32_t first_cluster = 0;
	uint32_t cluster_count = 0;
	uint32_t first_group = 0;
	uint32_t group_count = 0;
	uint32_t source_triangle_count = 0;
	uint32_t leaf_cluster_count = 0;
	uint32_t max_cut_clusters = 0;
	uint32_t max_cut_indices = 0;
	uint32_t root_cluster_count = 0;
	uint32_t root_index_count = 0;
	bool has_tangents = false;
};

struct ApexSlabBuffers {
	RID vertex_buffer; // ApexVertexGPU[] (32 B/vert)
	RID meshlet_vertex_buffer; // uint32[] (slab-relative vertex indices)
	RID meshlet_triangle_buffer; // uint32[] (packed uint8 local indices 0..63, 4B aligned per surface)
	RID cluster_buffer; // ApexClusterGPU[] (64 B/cluster)
	RID group_buffer; // ApexGroupGPU[] (32 B/group)
	uint32_t vertex_capacity = 0;
	uint32_t meshlet_vertex_capacity = 0;
	uint32_t meshlet_triangle_byte_capacity = 0;
	uint32_t cluster_capacity = 0;
	uint32_t group_capacity = 0;
	uint32_t vertex_used = 0;
	uint32_t meshlet_vertex_used = 0;
	uint32_t meshlet_triangle_bytes_used = 0;
	uint32_t cluster_used = 0;
	uint32_t group_used = 0;
	uint32_t live_surfaces = 0;
	uint64_t logical_bytes = 0;
	uint64_t dead_bytes = 0;
	uint64_t allocated_bytes = 0;
	uint64_t last_used_frame = 0;
	uint64_t generation = 0; // Bumped whenever slab buffers are recreated
	uint32_t pin_count = 0; // Prevents freeing/evicting slab during upload or prepared-pass draws
	bool pending_free = false;
	bool active = false;
};

// Asynchronous, dynamic-VRAM-budget-aware hierarchical cluster-LOD meshlet cache.
// - Never calls synchronous RD::buffer_get_data() mid-frame.
// - Uses a static mutex-guarded deep-copy readback inbox (zero RD calls or cache mutation inside RD callbacks).
// - Invokes clusterlod.h via atomic function-pointer injection registered by modules/meshoptimizer (clean ld.gold link order).
class ApexClusterCache {
public:
	// Registered by modules/meshoptimizer/register_types.cpp (atomic to avoid shutdown race with worker threads).
	static std::atomic<ApexClodBuildFunc> build_dag_func;

	struct CacheStats {
		uint32_t cached_surfaces = 0;
		uint32_t pending_surfaces = 0;
		uint32_t building_surfaces = 0;
		uint32_t active_workers = 0;
		uint32_t slab_count = 0;
		uint64_t logical_vram_bytes = 0;
		uint64_t slab_vram_bytes = 0;
		uint64_t evicted_surfaces_total = 0;
		FlintwakeMemoryPressureState pressure_state = FLINTWAKE_MEMORY_PRESSURE_NORMAL;
	};

private:
	enum EntryState : uint8_t {
		STATE_READING = 0,
		STATE_BUILDING = 1,
		STATE_RESIDENT = 2,
		STATE_FAILED = 3,
	};

	struct BuildPayload {
		uint64_t cache_generation = 0;
		uint64_t entry_generation = 0;
		ApexSurfaceKey key;
		AABB aabb;
		Vector4 uv_scale;
		LocalVector<uint8_t> vertex_bytes;
		LocalVector<uint8_t> attribute_bytes;
		LocalVector<uint8_t> index_bytes;

		// Worker output:
		bool build_ok = false;
		bool has_tangents = false;
		uint32_t source_triangle_count = 0;
		uint32_t leaf_cluster_count = 0;
		uint32_t max_cut_clusters = 0;
		uint32_t max_cut_indices = 0;
		uint32_t root_cluster_count = 0;
		uint32_t root_index_count = 0;
		LocalVector<ApexVertexGPU> out_vertices;
		LocalVector<uint32_t> out_meshlet_vertices;
		LocalVector<uint8_t> out_meshlet_triangles; // 4-byte padded tail
		LocalVector<ApexClusterGPU> out_clusters;
		LocalVector<ApexGroupGPU> out_groups;
	};

	struct ReadChunkJob {
		RID buffer;
		uint32_t target_kind = 0; // 0=vertex, 1=attribute, 2=index
		uint32_t offset = 0;
		uint32_t size = 0;
	};

	struct CacheEntry {
		uint64_t generation = 0;
		ApexSurfaceKey key;
		EntryState state = STATE_READING;
		uint64_t last_used_frame = 0;
		uint64_t last_progress_frame = 0;
		uint64_t logical_bytes = 0;
		uint64_t payload_cpu_bytes = 0;
		LocalVector<uint64_t> in_flight_request_ids;

		LocalVector<ReadChunkJob> pending_chunks;
		uint32_t next_chunk_to_schedule = 0;
		uint32_t chunks_completed = 0;
		uint32_t chunks_in_flight = 0;
		bool read_failed = false;
		bool build_dispatched = false;

		std::shared_ptr<BuildPayload> payload;
		WorkerThreadPool::TaskID worker_task = WorkerThreadPool::INVALID_TASK_ID;
		ApexResidentSurface resident;
	};

	struct MeshTrackerRecord {
		RID mesh_rid;
		ApexClusterCache *cache = nullptr;
		DependencyTracker tracker;
		bool marked_for_deletion = false;
	};

	struct OrphanWorkerTask {
		WorkerThreadPool::TaskID task_id = WorkerThreadPool::INVALID_TASK_ID;
		uint64_t cpu_bytes = 0;
	};

	uint32_t max_inflight_workers = 4u;

	uint64_t cache_generation = 0;
	uint64_t next_entry_generation = 1;
	uint64_t next_slab_generation = 1;
	uint64_t next_chunk_request_id = 1;
	uint64_t current_frame = 0;
	uint64_t last_oom_events = 0;
	uint64_t evicted_surfaces_total = 0;
	uint64_t in_flight_read_bytes = 0;
	uint64_t scheduled_read_bytes_this_frame = 0;
	uint64_t pending_cpu_bytes = 0;
	uint64_t max_pending_cpu_bytes = 64ULL * 1024ULL * 1024ULL;
	uint64_t reserved_transient_delta_this_frame = 0;
	uint32_t active_worker_count = 0;
	uint32_t staging_block_bytes = 256u * 1024u;
	uint64_t max_in_flight_read_bytes = 4ULL * 1024ULL * 1024ULL;
	uint32_t chunk_read_bytes = 128u * 1024u;
	uint32_t min_triangles_threshold = APEX_DEFAULT_MIN_TRIANGLES;

	HashMap<ApexSurfaceKey, CacheEntry *, ApexSurfaceKeyHasher> entries;
	HashMap<RID, LocalVector<ApexSurfaceKey>> entries_by_mesh;
	HashMap<ApexSurfaceKey, uint64_t, ApexSurfaceKeyHasher> refused_backoff_until;
	HashMap<uint64_t, uint32_t> active_read_credits;
	HashMap<RID, MeshTrackerRecord *> mesh_trackers;
	LocalVector<MeshTrackerRecord *> deferred_tracker_deletes;
	LocalVector<OrphanWorkerTask> orphan_worker_tasks;
	LocalVector<ApexSlabBuffers> slabs;

	static void _dependency_changed(Dependency::DependencyChangedNotification p_notification, DependencyTracker *p_tracker);
	static void _dependency_deleted(const RID &p_dependency, DependencyTracker *p_tracker);
	static void _worker_build_entry(void *p_userdata);

	void _insert_entry(const ApexSurfaceKey &p_key, CacheEntry *p_entry);
	CacheEntry *_erase_entry(const ApexSurfaceKey &p_key);
	void _release_entry_payload(CacheEntry *p_entry);
	void _orphan_worker_if_active(CacheEntry *p_entry);
	void _evict_surface_entries(RID p_mesh_rid, uint32_t p_surface_index, bool p_only_different_gen, uint64_t p_keep_gen);
	void _evict_slab(uint32_t p_slab_index);
	bool _try_evict_one_idle_slab(bool p_allow_recent);
	void _on_mesh_invalidated(RID p_mesh_rid, bool p_deleted);
	void _flush_deferred_tracker_deletes();
	void _reap_orphan_worker_tasks(bool p_wait_all);
	void _register_mesh_tracker(RID p_mesh_rid);
	void _release_read_credit(uint64_t p_request_id);
	void _schedule_read_chunks(CacheEntry *p_entry);
	void _process_completed_chunks();
	void _dispatch_queued_builds();
	void _process_completed_builds(uint64_t p_transient_vram_bytes, uint64_t p_available_vram_headroom, bool p_allow_admissions);
	bool _allocate_in_slab(const BuildPayload &p_payload, uint64_t p_available_vram_headroom, ApexResidentSurface &r_out, uint64_t &r_logical_bytes, uint64_t &r_allocated_delta);
	void _release_slab_occupancy(uint32_t p_slab_index, uint64_t p_logical_bytes);
	void _release_entry_slab_occupancy(CacheEntry *p_entry);
	void _destroy_entry(CacheEntry *p_entry, bool p_wait_worker);
	void _free_slab(ApexSlabBuffers &p_slab);
	void _compute_vram_limits(uint64_t p_transient_vram_bytes, uint64_t &r_available_headroom, bool &r_over_apex_share, FlintwakeMemoryPressureState &r_pressure, bool &r_adaptive_enabled) const;
	void _apply_vram_budget(uint64_t p_transient_vram_bytes, uint64_t &r_available_headroom, bool &r_allow_admissions, FlintwakeMemoryPressureState &r_pressure);

	static bool _decode_and_build_dag(BuildPayload &p_payload);

public:
	ApexClusterCache();
	~ApexClusterCache();

	void initialize();
	void shutdown();
	void release_all_resources();

	// Called strictly OUTSIDE any draw/compute list at frame begin.
	void begin_frame(uint64_t p_render_frame, uint64_t p_transient_vram_bytes);

	// Transactional dynamic VRAM reservation for transient pass pools (deducts full new allocation
	// bytes against this frame's live budget snapshot so consecutive pools cannot double-spend headroom).
	bool try_reserve_transient(uint64_t p_new_alloc_bytes, uint64_t p_current_transient_bytes);
	void release_transient_reservation(uint64_t p_bytes);

	// Checks eligibility & residency for a static mesh surface WITHOUT invoking RD readbacks inline
	// (safe while caller holds raw Mesh::Surface* pointers across a candidate loop).
	// Newly queued entries submit readback chunks on the next RendererCompositorRD::begin_frame() before any draws.
	bool request_surface(
			RID p_mesh_rid,
			uint32_t p_surface_index,
			void *p_mesh_surface_ptr,
			bool p_is_alpha_scissor,
			bool p_requires_normals,
			bool p_requires_tangents,
			ApexResidentSurface &r_out);

	// Pins/unpins a slab so active uploads and prepared-pass descriptor sets cannot be freed mid-frame.
	void pin_slab(uint32_t p_slab_index);
	void unpin_slab(uint32_t p_slab_index);

	const ApexSlabBuffers *get_slab(uint32_t p_slab_index) const;
	const ApexSlabBuffers *get_slab_checked(uint32_t p_slab_index, uint64_t p_expected_generation) const;
	uint32_t get_slab_count() const { return slabs.size(); }
	CacheStats get_stats() const;
};

} // namespace RendererRD
