/**************************************************************************/
/*  apex_cluster_cache.cpp                                                */
/**************************************************************************/
/*                         This file is part of:                          */
/*                           FLINTWAKE ENGINE                             */
/*                   (MIT fork of Godot Engine 4.8)                       */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "apex_cluster_cache.h"

#include "core/config/project_settings.h"
#include "core/math/math_defs.h"
#include "core/math/math_funcs.h"
#include "core/os/os.h"
#include "core/variant/callable.h"
#include "servers/rendering/renderer_rd/storage_rd/mesh_storage.h"
#include "servers/rendering/rendering_device.h"

#include <cfloat>
#include <cmath>
#include <cstring>

namespace RendererRD {

std::atomic<ApexClodBuildFunc> ApexClusterCache::build_dag_func{ nullptr };

namespace {

// Static process-lifetime readback & worker inbox.
// RD::_stall_for_frame() can fire during _begin_frame, OOM recovery, sync buffer_get_data,
// or RD::finalize() after renderer teardown, and reuses a thread_local PackedByteArray.
// Callbacks therefore NEVER dereference ApexClusterCache*, NEVER call RD, and ALWAYS
// perform a deep copy into a standalone LocalVector<uint8_t> guarded by a static generation.
struct CompletedChunkRecord {
	uint64_t cache_generation = 0;
	uint64_t entry_generation = 0;
	uint64_t request_id = 0;
	ApexSurfaceKey key;
	uint32_t target_kind = 0;
	uint32_t offset = 0;
	uint32_t expected_size = 0;
	LocalVector<uint8_t> bytes;
};

struct ApexStaticInbox {
	std::atomic<uint64_t> active_cache_generation{ 0 };
	std::atomic<uint64_t> next_cache_generation{ 1 };
	std::mutex chunk_mutex;
	LocalVector<CompletedChunkRecord> chunks;

	std::mutex build_mutex;
	LocalVector<std::shared_ptr<void>> builds;
};

static ApexStaticInbox &get_static_inbox() {
	static ApexStaticInbox inbox;
	return inbox;
}

class ApexReadbackCallable final : public CallableCustom {
	uint64_t cache_generation = 0;
	uint64_t entry_generation = 0;
	uint64_t request_id = 0;
	ApexSurfaceKey key;
	uint32_t target_kind = 0;
	uint32_t offset = 0;
	uint32_t expected_size = 0;

	static bool _cmp_equal(const CallableCustom *p_a, const CallableCustom *p_b) {
		return p_a == p_b;
	}
	static bool _cmp_less(const CallableCustom *p_a, const CallableCustom *p_b) {
		return p_a < p_b;
	}

public:
	ApexReadbackCallable(
			uint64_t p_cache_gen,
			uint64_t p_entry_gen,
			uint64_t p_request_id,
			const ApexSurfaceKey &p_key,
			uint32_t p_target_kind,
			uint32_t p_offset,
			uint32_t p_expected_size) :
			cache_generation(p_cache_gen),
			entry_generation(p_entry_gen),
			request_id(p_request_id),
			key(p_key),
			target_kind(p_target_kind),
			offset(p_offset),
			expected_size(p_expected_size) {}

	virtual uint32_t hash() const override {
		uint32_t h = hash_murmur3_one_64(cache_generation);
		h = hash_murmur3_one_64(entry_generation, h);
		h = hash_murmur3_one_64(request_id, h);
		h = hash_murmur3_one_32(target_kind, h);
		h = hash_murmur3_one_32(offset, h);
		return hash_fmix32(h);
	}

	virtual String get_as_text() const override {
		return "ApexReadbackCallable";
	}

	virtual CompareEqualFunc get_compare_equal_func() const override { return &_cmp_equal; }
	virtual CompareLessFunc get_compare_less_func() const override { return &_cmp_less; }

	virtual bool is_valid() const override {
		return cache_generation != 0 && get_static_inbox().active_cache_generation.load(std::memory_order_acquire) == cache_generation;
	}

	virtual ObjectID get_object() const override {
		return ObjectID();
	}

	virtual void call(const Variant **p_arguments, int p_argcount, Variant &r_return_value, Callable::CallError &r_call_error) const override {
		r_call_error.error = Callable::CallError::CALL_OK;
		r_return_value = Variant();
		ApexStaticInbox &inbox = get_static_inbox();
		if (cache_generation == 0 || inbox.active_cache_generation.load(std::memory_order_acquire) != cache_generation) {
			return;
		}
		CompletedChunkRecord rec;
		rec.cache_generation = cache_generation;
		rec.entry_generation = entry_generation;
		rec.request_id = request_id;
		rec.key = key;
		rec.target_kind = target_kind;
		rec.offset = offset;
		rec.expected_size = expected_size;
		if (p_argcount >= 1 && p_arguments[0] && p_arguments[0]->get_type() == Variant::PACKED_BYTE_ARRAY) {
			const PackedByteArray src = *p_arguments[0];
			const int64_t sz = src.size();
			if (sz > 0) {
				// Explicit deep copy so we NEVER share COW storage with RD's reused thread_local buffer.
				rec.bytes.resize(uint32_t(sz));
				memcpy(rec.bytes.ptr(), src.ptr(), size_t(sz));
			}
		}
		std::lock_guard<std::mutex> lock(inbox.chunk_mutex);
		if (inbox.active_cache_generation.load(std::memory_order_acquire) == cache_generation) {
			inbox.chunks.push_back(std::move(rec));
		}
	}
};

static _FORCE_INLINE_ float _glsl_sign(float x) {
	return (x > 0.0f) ? 1.0f : ((x < 0.0f) ? -1.0f : 0.0f);
}

// Matches servers/rendering/renderer_rd/shaders/oct_inc.glsl:oct_to_vec3 exactly (including sign(0.0) == 0.0).
static _FORCE_INLINE_ Vector3 _oct_to_vec3(float ex, float ey) {
	Vector3 v(ex, ey, 1.0f - Math::abs(ex) - Math::abs(ey));
	float t = MAX(-v.z, 0.0f);
	v.x += t * -_glsl_sign(v.x);
	v.y += t * -_glsl_sign(v.y);
	float len = v.length();
	return len > 1e-7f ? (v / len) : Vector3(0.0f, 1.0f, 0.0f);
}

// Encodes unit vector into [-1, 1] x [-1, 1] octahedral coordinates matching oct_inc.glsl:oct_to_vec3.
static _FORCE_INLINE_ Vector2 _vec3_to_oct_signed(Vector3 n) {
	float len = n.length();
	if (len <= 1e-7f) {
		return Vector2(0.0f, 0.0f);
	}
	n /= len;
	float sum = Math::abs(n.x) + Math::abs(n.y) + Math::abs(n.z);
	if (sum <= 1e-7f) {
		return Vector2(0.0f, 0.0f);
	}
	n /= sum;
	if (n.z < 0.0f) {
		float ox = (1.0f - Math::abs(n.y)) * (n.x >= 0.0f ? 1.0f : -1.0f);
		float oy = (1.0f - Math::abs(n.x)) * (n.y >= 0.0f ? 1.0f : -1.0f);
		n.x = ox;
		n.y = oy;
	}
	return Vector2(CLAMP(n.x, -1.0f, 1.0f), CLAMP(n.y, -1.0f, 1.0f));
}

static _FORCE_INLINE_ uint32_t _pack_snorm2x16(float x, float y) {
	int32_t ix = int32_t(Math::round(CLAMP(x, -1.0f, 1.0f) * 32767.0f));
	int32_t iy = int32_t(Math::round(CLAMP(y, -1.0f, 1.0f) * 32767.0f));
	return (uint32_t(uint16_t(int16_t(ix)))) | (uint32_t(uint16_t(int16_t(iy))) << 16u);
}

static _FORCE_INLINE_ uint32_t _pack_unorm4x8(float r, float g, float b, float a) {
	uint32_t cr = uint32_t(Math::round(CLAMP(r, 0.0f, 1.0f) * 255.0f));
	uint32_t cg = uint32_t(Math::round(CLAMP(g, 0.0f, 1.0f) * 255.0f));
	uint32_t cb = uint32_t(Math::round(CLAMP(b, 0.0f, 1.0f) * 255.0f));
	uint32_t ca = uint32_t(Math::round(CLAMP(a, 0.0f, 1.0f) * 255.0f));
	return cr | (cg << 8u) | (cb << 16u) | (ca << 24u);
}

static _FORCE_INLINE_ Vector3 _make_orthonormal_tangent(const Vector3 &p_normal) {
	Vector3 up = (Math::abs(p_normal.y) < 0.99f) ? Vector3(0.0f, 1.0f, 0.0f) : Vector3(1.0f, 0.0f, 0.0f);
	Vector3 t = up.cross(p_normal);
	float len = t.length();
	return len > 1e-6f ? (t / len) : Vector3(1.0f, 0.0f, 0.0f);
}

// Matches scene_forward_clustered.glsl:79-87 axis_angle_to_tbn exactly.
static _FORCE_INLINE_ void _axis_angle_to_tbn(const Vector3 &p_axis, float p_angle, Vector3 &r_tangent, Vector3 &r_binormal, Vector3 &r_normal) {
	const float c = Math::cos(p_angle);
	const float s = Math::sin(p_angle);
	const Vector3 omc = p_axis * (1.0f - c);
	const Vector3 sa = p_axis * s;
	r_tangent = Vector3(omc.x * p_axis.x + c, omc.x * p_axis.y - sa.z, omc.x * p_axis.z + sa.y);
	r_binormal = Vector3(omc.y * p_axis.x + sa.z, omc.y * p_axis.y + c, omc.y * p_axis.z - sa.x);
	r_normal = Vector3(omc.z * p_axis.x - sa.y, omc.z * p_axis.y + sa.x, omc.z * p_axis.z + c);
}

static _FORCE_INLINE_ uint32_t _align_up_u32(uint32_t v, uint32_t a) {
	return (v + (a - 1u)) & ~(a - 1u);
}

static uint32_t _compute_attribute_layout(
		uint64_t p_format,
		uint32_t &r_stride,
		uint32_t &r_color_off,
		uint32_t &r_uv_off,
		bool &r_uv_compressed) {
	uint32_t off = 0;
	r_color_off = UINT32_MAX;
	r_uv_off = UINT32_MAX;
	r_uv_compressed = (p_format & RSE::ARRAY_FLAG_COMPRESS_ATTRIBUTES) != 0;

	if (p_format & RSE::ARRAY_FORMAT_COLOR) {
		r_color_off = off;
		off += 4u;
	}
	if (p_format & RSE::ARRAY_FORMAT_TEX_UV) {
		r_uv_off = off;
		off += r_uv_compressed ? 4u : 8u;
	}
	if (p_format & RSE::ARRAY_FORMAT_TEX_UV2) {
		off += r_uv_compressed ? 4u : 8u;
	}
	static const uint32_t CUSTOM_SHIFTS[RSE::ARRAY_CUSTOM_COUNT] = {
		RSE::ARRAY_FORMAT_CUSTOM0_SHIFT,
		RSE::ARRAY_FORMAT_CUSTOM1_SHIFT,
		RSE::ARRAY_FORMAT_CUSTOM2_SHIFT,
		RSE::ARRAY_FORMAT_CUSTOM3_SHIFT,
	};
	static const uint32_t CUSTOM_SIZES[RSE::ARRAY_CUSTOM_MAX] = { 4, 4, 4, 8, 4, 8, 12, 16 };
	for (uint32_t c = 0; c < RSE::ARRAY_CUSTOM_COUNT; c++) {
		if (p_format & (1ULL << (RSE::ARRAY_CUSTOM0 + c))) {
			uint32_t fmt = (p_format >> CUSTOM_SHIFTS[c]) & RSE::ARRAY_FORMAT_CUSTOM_MASK;
			if (fmt >= RSE::ARRAY_CUSTOM_MAX) {
				return 0;
			}
			off += CUSTOM_SIZES[fmt];
		}
	}
	r_stride = off;
	return off;
}

} // namespace

ApexClusterCache::ApexClusterCache() {
}

ApexClusterCache::~ApexClusterCache() {
	shutdown();
}

void ApexClusterCache::initialize() {
	ApexStaticInbox &inbox = get_static_inbox();
	cache_generation = inbox.next_cache_generation.fetch_add(1, std::memory_order_acq_rel);
	inbox.active_cache_generation.store(cache_generation, std::memory_order_release);

	uint32_t block_kb = 256;
	uint32_t max_mb = 128;
	if (ProjectSettings *ps = ProjectSettings::get_singleton()) {
		if (ps->has_setting("rendering/rendering_device/staging_buffer/block_size_kb")) {
			block_kb = MAX(4u, uint32_t(int(ps->get_setting("rendering/rendering_device/staging_buffer/block_size_kb"))));
		}
		if (ps->has_setting("rendering/rendering_device/staging_buffer/max_size_mb")) {
			max_mb = MAX(1u, uint32_t(int(ps->get_setting("rendering/rendering_device/staging_buffer/max_size_mb"))));
		}
	}
	staging_block_bytes = block_kb * 1024u;
	chunk_read_bytes = _align_up_u32(MIN(MAX(staging_block_bytes / 2u, 2048u), 131072u), 32u);
	if (chunk_read_bytes > staging_block_bytes / 2u && staging_block_bytes >= 4096u) {
		chunk_read_bytes = (staging_block_bytes / 2u) & ~31u;
	}
	max_in_flight_read_bytes = MIN(uint64_t(max_mb) * 1024ULL * 1024ULL / 4ULL, 8ULL * 1024ULL * 1024ULL);
	if (max_in_flight_read_bytes < chunk_read_bytes) {
		max_in_flight_read_bytes = chunk_read_bytes;
	}

	if (OS *os = OS::get_singleton()) {
		String min_tris_env = os->get_environment("FLINTWAKE_APEX_MIN_TRIS");
		if (!min_tris_env.is_empty() && min_tris_env.is_valid_int()) {
			min_triangles_threshold = uint32_t(MAX(1, int(min_tris_env.to_int())));
		}
	}
	max_inflight_workers = 4u;
	if (WorkerThreadPool *wtp = WorkerThreadPool::get_singleton()) {
		const int tc = wtp->get_thread_count();
		if (tc > 0) {
			max_inflight_workers = MIN(4u, MAX(1u, uint32_t(tc) / 4u));
		}
	}
}

void ApexClusterCache::shutdown() {
	ApexStaticInbox &inbox = get_static_inbox();
	if (cache_generation != 0) {
		uint64_t expected = cache_generation;
		inbox.active_cache_generation.compare_exchange_strong(expected, 0, std::memory_order_acq_rel);
		{
			std::lock_guard<std::mutex> lock(inbox.chunk_mutex);
			inbox.chunks.clear();
		}
		{
			std::lock_guard<std::mutex> lock(inbox.build_mutex);
			inbox.builds.clear();
		}
		cache_generation = 0;
	}

	// Join all outstanding worker tasks before releasing entries.
	LocalVector<CacheEntry *> to_destroy;
	for (const KeyValue<ApexSurfaceKey, CacheEntry *> &E : entries) {
		to_destroy.push_back(E.value);
	}
	entries.clear();
	entries_by_mesh.clear();
	refused_backoff_until.clear();
	active_read_credits.clear();
	for (CacheEntry *e : to_destroy) {
		_destroy_entry(e, true);
	}
	_reap_orphan_worker_tasks(true);

	// Release all dependency trackers cleanly.
	for (const KeyValue<RID, MeshTrackerRecord *> &E : mesh_trackers) {
		if (E.value) {
			E.value->tracker.clear();
			memdelete(E.value);
		}
	}
	mesh_trackers.clear();
	_flush_deferred_tracker_deletes();

	// Free all GPU slabs immediately via RD.
	for (uint32_t i = 0; i < slabs.size(); i++) {
		_free_slab(slabs[i]);
	}
	slabs.clear();
	in_flight_read_bytes = 0;
	pending_cpu_bytes = 0;
	reserved_transient_delta_this_frame = 0;
	active_worker_count = 0;
}

void ApexClusterCache::release_all_resources() {
	shutdown();
	initialize();
}

void ApexClusterCache::_insert_entry(const ApexSurfaceKey &p_key, CacheEntry *p_entry) {
	entries.insert(p_key, p_entry);
	entries_by_mesh[p_key.mesh_rid].push_back(p_key);
}

ApexClusterCache::CacheEntry *ApexClusterCache::_erase_entry(const ApexSurfaceKey &p_key) {
	CacheEntry **ep = entries.getptr(p_key);
	if (!ep) {
		return nullptr;
	}
	CacheEntry *e = *ep;
	entries.erase(p_key);
	if (LocalVector<ApexSurfaceKey> *list = entries_by_mesh.getptr(p_key.mesh_rid)) {
		for (uint32_t i = 0; i < list->size(); i++) {
			if ((*list)[i] == p_key) {
				list->remove_at_unordered(i);
				break;
			}
		}
		if (list->is_empty()) {
			entries_by_mesh.erase(p_key.mesh_rid);
		}
	}
	return e;
}

void ApexClusterCache::_release_entry_payload(CacheEntry *p_entry) {
	if (!p_entry) {
		return;
	}
	if (pending_cpu_bytes >= p_entry->payload_cpu_bytes) {
		pending_cpu_bytes -= p_entry->payload_cpu_bytes;
	} else {
		pending_cpu_bytes = 0;
	}
	p_entry->payload_cpu_bytes = 0;
	p_entry->payload.reset();
}

void ApexClusterCache::_orphan_worker_if_active(CacheEntry *p_entry) {
	if (!p_entry || p_entry->worker_task == WorkerThreadPool::INVALID_TASK_ID) {
		return;
	}
	OrphanWorkerTask ot;
	ot.task_id = p_entry->worker_task;
	ot.cpu_bytes = p_entry->payload_cpu_bytes;
	orphan_worker_tasks.push_back(ot);
	p_entry->worker_task = WorkerThreadPool::INVALID_TASK_ID;
	// Keep pending_cpu_bytes reserved until the orphaned worker completes and releases its shared_ptr<BuildPayload>.
	p_entry->payload_cpu_bytes = 0;
}

void ApexClusterCache::_evict_surface_entries(RID p_mesh_rid, uint32_t p_surface_index, bool p_only_different_gen, uint64_t p_keep_gen) {
	LocalVector<ApexSurfaceKey> *list = entries_by_mesh.getptr(p_mesh_rid);
	if (list && !list->is_empty()) {
		LocalVector<ApexSurfaceKey> to_remove;
		for (uint32_t i = 0; i < list->size(); i++) {
			const ApexSurfaceKey &k = (*list)[i];
			if (k.surface_index != p_surface_index) {
				continue;
			}
			if (p_only_different_gen && k.mutation_generation == p_keep_gen) {
				continue;
			}
			to_remove.push_back(k);
		}
		for (const ApexSurfaceKey &k : to_remove) {
			CacheEntry *old = _erase_entry(k);
			if (!old) {
				continue;
			}
			_release_entry_slab_occupancy(old);
			_orphan_worker_if_active(old);
			_destroy_entry(old, false);
		}
	}
	LocalVector<ApexSurfaceKey> backoff_remove;
	for (const KeyValue<ApexSurfaceKey, uint64_t> &B : refused_backoff_until) {
		if (B.key.mesh_rid == p_mesh_rid && B.key.surface_index == p_surface_index &&
				(!p_only_different_gen || B.key.mutation_generation != p_keep_gen)) {
			backoff_remove.push_back(B.key);
		}
	}
	for (const ApexSurfaceKey &bk : backoff_remove) {
		refused_backoff_until.erase(bk);
	}
}

void ApexClusterCache::_evict_slab(uint32_t p_slab_index) {
	if (p_slab_index >= slabs.size() || !slabs[p_slab_index].active) {
		return;
	}
	LocalVector<ApexSurfaceKey> slab_keys;
	for (const KeyValue<ApexSurfaceKey, CacheEntry *> &E : entries) {
		if (E.value && E.value->state == STATE_RESIDENT && E.value->resident.slab_index == p_slab_index) {
			slab_keys.push_back(E.key);
		}
	}
	for (const ApexSurfaceKey &k : slab_keys) {
		CacheEntry *e = _erase_entry(k);
		if (e) {
			_destroy_entry(e, false);
			evicted_surfaces_total++;
		}
	}
	_free_slab(slabs[p_slab_index]);
}

bool ApexClusterCache::_try_evict_one_idle_slab(bool p_allow_recent) {
	uint32_t best_slab = UINT32_MAX;
	uint64_t best_frame = UINT64_MAX;
	uint32_t best_live = UINT32_MAX;
	for (uint32_t s = 0; s < slabs.size(); s++) {
		const ApexSlabBuffers &sb = slabs[s];
		if (!sb.active || sb.pin_count > 0) {
			continue;
		}
		// Never evict a slab touched this frame; prefer slabs idle >= 2 frames unless p_allow_recent (OOM).
		if (sb.last_used_frame >= current_frame) {
			continue;
		}
		if (!p_allow_recent && sb.last_used_frame + 1 >= current_frame) {
			continue;
		}
		if (best_slab == UINT32_MAX || sb.last_used_frame < best_frame ||
				(sb.last_used_frame == best_frame && sb.live_surfaces < best_live)) {
			best_slab = s;
			best_frame = sb.last_used_frame;
			best_live = sb.live_surfaces;
		}
	}
	if (best_slab == UINT32_MAX) {
		return false;
	}
	_evict_slab(best_slab);
	return true;
}

void ApexClusterCache::_dependency_changed(Dependency::DependencyChangedNotification p_notification, DependencyTracker *p_tracker) {
	if (!p_tracker || !p_tracker->userdata) {
		return;
	}
	// React ONLY to structural mesh mutations; ignore custom AABB / material / skeleton notifications.
	if (p_notification != Dependency::DEPENDENCY_CHANGED_MESH) {
		return;
	}
	MeshTrackerRecord *rec = static_cast<MeshTrackerRecord *>(p_tracker->userdata);
	if (rec->cache) {
		rec->cache->_on_mesh_invalidated(rec->mesh_rid, false);
	}
}

void ApexClusterCache::_dependency_deleted(const RID &p_dependency, DependencyTracker *p_tracker) {
	if (!p_tracker || !p_tracker->userdata) {
		return;
	}
	MeshTrackerRecord *rec = static_cast<MeshTrackerRecord *>(p_tracker->userdata);
	if (rec->cache) {
		rec->cache->_on_mesh_invalidated(p_dependency, true);
	}
}

void ApexClusterCache::_on_mesh_invalidated(RID p_mesh_rid, bool p_deleted) {
	LocalVector<ApexSurfaceKey> keys_to_remove;
	if (LocalVector<ApexSurfaceKey> *list = entries_by_mesh.getptr(p_mesh_rid)) {
		keys_to_remove = *list;
	}
	for (const ApexSurfaceKey &k : keys_to_remove) {
		CacheEntry *e = _erase_entry(k);
		if (!e) {
			continue;
		}
		_release_entry_slab_occupancy(e);
		// Do not block inside dependency callback; move any active worker task to orphan list for safe reaping.
		_orphan_worker_if_active(e);
		_destroy_entry(e, false);
	}
	LocalVector<ApexSurfaceKey> backoff_remove;
	for (const KeyValue<ApexSurfaceKey, uint64_t> &B : refused_backoff_until) {
		if (B.key.mesh_rid == p_mesh_rid) {
			backoff_remove.push_back(B.key);
		}
	}
	for (const ApexSurfaceKey &bk : backoff_remove) {
		refused_backoff_until.erase(bk);
	}

	if (p_deleted) {
		if (MeshTrackerRecord **rec_ptr = mesh_trackers.getptr(p_mesh_rid)) {
			MeshTrackerRecord *rec = *rec_ptr;
			mesh_trackers.erase(p_mesh_rid);
			if (rec && !rec->marked_for_deletion) {
				rec->marked_for_deletion = true;
				rec->cache = nullptr;
				deferred_tracker_deletes.push_back(rec);
			}
		}
	}
}

void ApexClusterCache::_flush_deferred_tracker_deletes() {
	for (MeshTrackerRecord *rec : deferred_tracker_deletes) {
		if (rec) {
			rec->tracker.clear();
			memdelete(rec);
		}
	}
	deferred_tracker_deletes.clear();
}

void ApexClusterCache::_reap_orphan_worker_tasks(bool p_wait_all) {
	if (orphan_worker_tasks.is_empty()) {
		return;
	}
	WorkerThreadPool *wtp = WorkerThreadPool::get_singleton();
	if (!wtp) {
		for (const OrphanWorkerTask &ot : orphan_worker_tasks) {
			pending_cpu_bytes = (pending_cpu_bytes >= ot.cpu_bytes) ? (pending_cpu_bytes - ot.cpu_bytes) : 0;
			if (ot.task_id != WorkerThreadPool::INVALID_TASK_ID && active_worker_count > 0) {
				active_worker_count--;
			}
		}
		orphan_worker_tasks.clear();
		return;
	}
	LocalVector<OrphanWorkerTask> still_running;
	for (const OrphanWorkerTask &ot : orphan_worker_tasks) {
		if (ot.task_id == WorkerThreadPool::INVALID_TASK_ID) {
			pending_cpu_bytes = (pending_cpu_bytes >= ot.cpu_bytes) ? (pending_cpu_bytes - ot.cpu_bytes) : 0;
			continue;
		}
		if (p_wait_all || wtp->is_task_completed(ot.task_id)) {
			wtp->wait_for_task_completion(ot.task_id);
			if (active_worker_count > 0) {
				active_worker_count--;
			}
			pending_cpu_bytes = (pending_cpu_bytes >= ot.cpu_bytes) ? (pending_cpu_bytes - ot.cpu_bytes) : 0;
		} else {
			still_running.push_back(ot);
		}
	}
	orphan_worker_tasks = std::move(still_running);
}

void ApexClusterCache::_register_mesh_tracker(RID p_mesh_rid) {
	if (mesh_trackers.has(p_mesh_rid)) {
		return;
	}
	MeshStorage *ms = MeshStorage::get_singleton();
	if (!ms) {
		return;
	}
	Dependency *dep = ms->mesh_get_dependency(p_mesh_rid);
	if (!dep) {
		return;
	}
	MeshTrackerRecord *rec = memnew(MeshTrackerRecord);
	rec->mesh_rid = p_mesh_rid;
	rec->cache = this;
	rec->tracker.userdata = rec;
	rec->tracker.changed_callback = &_dependency_changed;
	rec->tracker.deleted_callback = &_dependency_deleted;
	rec->tracker.update_begin();
	rec->tracker.update_dependency(dep);
	rec->tracker.update_end();
	mesh_trackers.insert(p_mesh_rid, rec);
}

void ApexClusterCache::_release_read_credit(uint64_t p_request_id) {
	if (uint32_t *sz = active_read_credits.getptr(p_request_id)) {
		const uint32_t bytes = *sz;
		active_read_credits.erase(p_request_id);
		if (in_flight_read_bytes >= bytes) {
			in_flight_read_bytes -= bytes;
		} else {
			in_flight_read_bytes = 0;
		}
	}
}

void ApexClusterCache::_schedule_read_chunks(CacheEntry *p_entry) {
	if (!p_entry || p_entry->state != STATE_READING || p_entry->read_failed || cache_generation == 0) {
		return;
	}
	RD *rd = RD::get_singleton();
	if (!rd) {
		return;
	}

	const ApexSurfaceKey key = p_entry->key;
	const uint64_t entry_gen = p_entry->generation;
	const uint64_t per_frame_budget = MAX(uint64_t(chunk_read_bytes), MIN(max_in_flight_read_bytes / 2ULL, 4ULL * 1024ULL * 1024ULL));

	while (p_entry->next_chunk_to_schedule < p_entry->pending_chunks.size()) {
		// Copy job by value BEFORE potentially re-entrant RD::buffer_get_data_async().
		const ReadChunkJob job = p_entry->pending_chunks[p_entry->next_chunk_to_schedule];
		if (in_flight_read_bytes + job.size > max_in_flight_read_bytes) {
			break;
		}
		if (scheduled_read_bytes_this_frame > 0 && scheduled_read_bytes_this_frame + job.size > per_frame_budget) {
			break;
		}

		const uint64_t req_id = next_chunk_request_id++;
		ApexReadbackCallable *cb_obj = memnew(ApexReadbackCallable(
				cache_generation, entry_gen, req_id, key, job.target_kind, job.offset, job.size));
		Callable cb(cb_obj);
		Error err = rd->buffer_get_data_async(job.buffer, cb, job.offset, job.size);
		if (err == OK) {
			active_read_credits.insert(req_id, job.size);
			in_flight_read_bytes += job.size;
			scheduled_read_bytes_this_frame += job.size;
		}

		// Revalidate cache entry by key & generation after RD call (a staging flush may drain user callbacks).
		CacheEntry **ep = entries.getptr(key);
		if (!ep || !*ep || (*ep)->generation != entry_gen || (*ep)->state != STATE_READING) {
			return;
		}
		p_entry = *ep;

		if (err != OK) {
			p_entry->read_failed = true;
			p_entry->state = STATE_FAILED;
			_release_entry_payload(p_entry);
			return;
		}

		p_entry->next_chunk_to_schedule++;
		p_entry->chunks_in_flight++;
		p_entry->in_flight_request_ids.push_back(req_id);
		p_entry->last_progress_frame = current_frame;
	}
}

void ApexClusterCache::_dispatch_queued_builds() {
	if (active_worker_count >= max_inflight_workers) {
		return;
	}
	WorkerThreadPool *wtp = WorkerThreadPool::get_singleton();
	for (const KeyValue<ApexSurfaceKey, CacheEntry *> &E : entries) {
		if (active_worker_count >= max_inflight_workers) {
			break;
		}
		CacheEntry *entry = E.value;
		if (!entry || entry->state != STATE_BUILDING || entry->build_dispatched || !entry->payload) {
			continue;
		}
		entry->build_dispatched = true;
		std::shared_ptr<BuildPayload> *wjob = memnew(std::shared_ptr<BuildPayload>(entry->payload));
		if (wtp) {
			// Self-throttle to <= max_inflight_workers high-priority native tasks so Apex never
			// floods WorkerThreadPool and never overflows into low_priority_task_queue.
			entry->worker_task = wtp->add_native_task(&_worker_build_entry, wjob, true, "ApexClusterBuild");
			active_worker_count++;
		} else {
			_worker_build_entry(wjob);
		}
	}
}

void ApexClusterCache::_process_completed_chunks() {
	ApexStaticInbox &inbox = get_static_inbox();
	LocalVector<CompletedChunkRecord> local_chunks;
	{
		std::lock_guard<std::mutex> lock(inbox.chunk_mutex);
		if (!inbox.chunks.is_empty()) {
			local_chunks = std::move(inbox.chunks);
			inbox.chunks.clear();
		}
	}

	bool queued_any_build = false;
	for (uint32_t i = 0; i < local_chunks.size(); i++) {
		const CompletedChunkRecord &cc = local_chunks[i];
		if (cc.cache_generation != cache_generation) {
			continue;
		}
		// Release each chunk's in-flight byte credit at most once (safe against late expired callbacks).
		_release_read_credit(cc.request_id);

		CacheEntry **ep = entries.getptr(cc.key);
		if (!ep || !*ep) {
			continue;
		}
		CacheEntry *entry = *ep;
		if (entry->generation != cc.entry_generation || entry->state != STATE_READING || !entry->payload) {
			continue;
		}

		if (entry->chunks_in_flight > 0) {
			entry->chunks_in_flight--;
		}
		for (uint32_t r = 0; r < entry->in_flight_request_ids.size(); r++) {
			if (entry->in_flight_request_ids[r] == cc.request_id) {
				entry->in_flight_request_ids.remove_at_unordered(r);
				break;
			}
		}
		entry->last_progress_frame = current_frame;

		if (cc.bytes.size() != cc.expected_size) {
			entry->read_failed = true;
			entry->state = STATE_FAILED;
			_release_entry_payload(entry);
			continue;
		}

		LocalVector<uint8_t> *dst = nullptr;
		if (cc.target_kind == 0) {
			dst = &entry->payload->vertex_bytes;
		} else if (cc.target_kind == 1) {
			dst = &entry->payload->attribute_bytes;
		} else if (cc.target_kind == 2) {
			dst = &entry->payload->index_bytes;
		}

		if (!dst || uint64_t(cc.offset) + uint64_t(cc.expected_size) > uint64_t(dst->size())) {
			entry->read_failed = true;
			entry->state = STATE_FAILED;
			_release_entry_payload(entry);
			continue;
		}

		memcpy(dst->ptr() + cc.offset, cc.bytes.ptr(), cc.expected_size);
		entry->chunks_completed++;

		if (entry->chunks_completed == entry->pending_chunks.size()) {
			entry->state = STATE_BUILDING;
			entry->build_dispatched = false;
			queued_any_build = true;
		}
	}

	if (queued_any_build) {
		_dispatch_queued_builds();
	}
}

void ApexClusterCache::_worker_build_entry(void *p_userdata) {
	std::shared_ptr<BuildPayload> *holder = static_cast<std::shared_ptr<BuildPayload> *>(p_userdata);
	std::shared_ptr<BuildPayload> payload = std::move(*holder);
	memdelete(holder);

	ApexStaticInbox &inbox = get_static_inbox();
	if (!payload || inbox.active_cache_generation.load(std::memory_order_acquire) != payload->cache_generation) {
		return;
	}

	payload->build_ok = _decode_and_build_dag(*payload);

	if (inbox.active_cache_generation.load(std::memory_order_acquire) != payload->cache_generation) {
		return;
	}
	std::lock_guard<std::mutex> lock(inbox.build_mutex);
	if (inbox.active_cache_generation.load(std::memory_order_acquire) == payload->cache_generation) {
		inbox.builds.push_back(std::static_pointer_cast<void>(std::move(payload)));
	}
}

bool ApexClusterCache::_decode_and_build_dag(BuildPayload &p_payload) {
	const ApexClodBuildFunc fn = build_dag_func.load(std::memory_order_acquire);
	if (!fn) {
		return false;
	}

	const uint64_t fmt = p_payload.key.format;
	const uint32_t vcount = p_payload.key.vertex_count;
	const uint32_t icount_raw = p_payload.key.index_count;

	if (vcount < 3u || vcount > (1u << 24)) {
		return false;
	}
	if (!(fmt & RSE::ARRAY_FORMAT_VERTEX) || (fmt & RSE::ARRAY_FLAG_USE_2D_VERTICES)) {
		return false;
	}

	const bool compressed = (fmt & RSE::ARRAY_FLAG_COMPRESS_ATTRIBUTES) != 0;
	const bool has_normal = (fmt & RSE::ARRAY_FORMAT_NORMAL) != 0;
	const bool has_tangent = (fmt & RSE::ARRAY_FORMAT_TANGENT) != 0;
	const uint32_t pos_stride = compressed ? 8u : 12u;
	uint32_t nt_stride = 0;
	if (has_normal) {
		if (compressed) {
			nt_stride = 4u; // RG16_UNORM axis
		} else {
			nt_stride = has_tangent ? 8u : 4u; // RG16 or RGBA16
		}
	}

	const uint64_t pos_bytes = uint64_t(pos_stride) * uint64_t(vcount);
	const uint64_t nt_bytes = uint64_t(nt_stride) * uint64_t(vcount);
	if (pos_bytes + nt_bytes > uint64_t(p_payload.vertex_bytes.size())) {
		return false;
	}

	uint32_t attr_stride = 0;
	uint32_t color_off = UINT32_MAX;
	uint32_t uv_off = UINT32_MAX;
	bool uv_compressed = false;
	_compute_attribute_layout(fmt, attr_stride, color_off, uv_off, uv_compressed);
	if (attr_stride > 0 && uint64_t(attr_stride) * uint64_t(vcount) > uint64_t(p_payload.attribute_bytes.size())) {
		return false;
	}

	// Decode & validate triangle indices first.
	uint32_t icount = icount_raw;
	LocalVector<uint32_t> indices;
	if (icount > 0) {
		if ((icount % 3u) != 0u || icount > (1u << 26)) {
			return false;
		}
		const bool idx16 = (vcount <= 65536u);
		const uint64_t needed_ib = uint64_t(icount) * (idx16 ? 2ULL : 4ULL);
		if (needed_ib > uint64_t(p_payload.index_bytes.size())) {
			return false;
		}
		indices.resize(icount);
		const uint8_t *ib = p_payload.index_bytes.ptr();
		if (idx16) {
			const uint16_t *src = reinterpret_cast<const uint16_t *>(ib);
			for (uint32_t i = 0; i < icount; i++) {
				uint32_t idx = src[i];
				if (idx >= vcount) {
					return false;
				}
				indices[i] = idx;
			}
		} else {
			const uint32_t *src = reinterpret_cast<const uint32_t *>(ib);
			for (uint32_t i = 0; i < icount; i++) {
				uint32_t idx = src[i];
				if (idx >= vcount) {
					return false;
				}
				indices[i] = idx;
			}
		}
	} else {
		if ((vcount % 3u) != 0u) {
			return false;
		}
		icount = vcount;
		indices.resize(icount);
		for (uint32_t i = 0; i < icount; i++) {
			indices[i] = i;
		}
	}

	// Unpack vertices matching scene_forward_clustered.glsl:_unpack_vertex_attributes bit-for-bit,
	// then pack into compact 32-byte ApexVertexGPU.
	const bool has_vcolor = (color_off != UINT32_MAX);
	const uint32_t simpl_attr_count = has_vcolor ? 9u : 5u;
	LocalVector<ApexVertexGPU> vertices;
	vertices.resize(vcount);
	LocalVector<float> positions_xyz;
	positions_xyz.resize(uint32_t(size_t(vcount) * 3));
	LocalVector<float> simpl_attribs;
	simpl_attribs.resize(uint32_t(size_t(vcount) * simpl_attr_count)); // nx, ny, nz, u, v [, r, g, b, a]

	const uint8_t *vb = p_payload.vertex_bytes.ptr();
	const uint8_t *nt_base = vb + pos_bytes;
	const uint8_t *ab = p_payload.attribute_bytes.ptr();
	const Vector3 aabb_pos = p_payload.aabb.position;
	const Vector3 aabb_size = p_payload.aabb.size;
	const Vector4 uv_scale = p_payload.uv_scale;
	const bool apply_uv_scale = (uv_scale != Vector4(0.0f, 0.0f, 0.0f, 0.0f));
	constexpr float INV_U16 = 1.0f / 65535.0f;
	constexpr float INV_U8 = 1.0f / 255.0f;

	for (uint32_t i = 0; i < vcount; i++) {
		Vector3 pos;
		float pos_w = 1.0f;
		if (compressed) {
			const uint16_t *p = reinterpret_cast<const uint16_t *>(vb + size_t(i) * 8u);
			pos.x = float(p[0]) * INV_U16 * aabb_size.x + aabb_pos.x;
			pos.y = float(p[1]) * INV_U16 * aabb_size.y + aabb_pos.y;
			pos.z = float(p[2]) * INV_U16 * aabb_size.z + aabb_pos.z;
			pos_w = float(p[3]) * INV_U16;
		} else {
			const float *p = reinterpret_cast<const float *>(vb + size_t(i) * 12u);
			pos.x = p[0];
			pos.y = p[1];
			pos.z = p[2];
		}

		if (!Math::is_finite(pos.x) || !Math::is_finite(pos.y) || !Math::is_finite(pos.z)) {
			return false;
		}

		Vector3 normal(0.0f, 1.0f, 0.0f);
		Vector3 tangent(1.0f, 0.0f, 0.0f);
		float tangent_sign = 1.0f;
		bool tangent_valid = false;

		if (has_normal) {
			const uint16_t *nt = reinterpret_cast<const uint16_t *>(nt_base + size_t(i) * nt_stride);
			const float nx_oct = float(nt[0]) * INV_U16 * 2.0f - 1.0f;
			const float ny_oct = float(nt[1]) * INV_U16 * 2.0f - 1.0f;
			normal = _oct_to_vec3(nx_oct, ny_oct);

			if (compressed) {
				const float b_sign = (pos_w > 0.5f) ? 1.0f : -1.0f;
				const float angle = Math::abs(pos_w * 2.0f - 1.0f) * float(Math::PI);
				Vector3 b_unused;
				_axis_angle_to_tbn(normal, angle, tangent, b_unused, normal);
				tangent_sign = b_sign;
				tangent_valid = has_tangent;
			} else if (has_tangent) {
				const float tz = float(nt[2]) * INV_U16;
				const float tw = float(nt[3]) * INV_U16;
				if (tz > 0.0f || tw < 1.0f) {
					const float stx = tz * 2.0f - 1.0f;
					const float sty = tw * 2.0f - 1.0f;
					tangent = _oct_to_vec3(stx, Math::abs(sty) * 2.0f - 1.0f);
					tangent_sign = (sty >= 0.0f) ? 1.0f : -1.0f;
					tangent_valid = true;
				}
			}
		}

		if (!tangent_valid) {
			tangent = _make_orthonormal_tangent(normal);
			tangent_sign = 1.0f;
		}

		Vector2 uv(0.0f, 0.0f);
		if (uv_off != UINT32_MAX) {
			const uint8_t *uptr = ab + size_t(i) * attr_stride + uv_off;
			if (uv_compressed) {
				const uint16_t *u = reinterpret_cast<const uint16_t *>(uptr);
				uv.x = float(u[0]) * INV_U16;
				uv.y = float(u[1]) * INV_U16;
				if (apply_uv_scale) {
					uv.x = (uv.x - 0.5f) * uv_scale.x;
					uv.y = (uv.y - 0.5f) * uv_scale.y;
				}
			} else {
				const float *u = reinterpret_cast<const float *>(uptr);
				uv.x = Math::is_finite(u[0]) ? u[0] : 0.0f;
				uv.y = Math::is_finite(u[1]) ? u[1] : 0.0f;
			}
		}

		float cr = 1.0f, cg = 1.0f, cb = 1.0f, ca = 1.0f;
		if (color_off != UINT32_MAX) {
			const uint8_t *cptr = ab + size_t(i) * attr_stride + color_off;
			cr = float(cptr[0]) * INV_U8;
			cg = float(cptr[1]) * INV_U8;
			cb = float(cptr[2]) * INV_U8;
			ca = float(cptr[3]) * INV_U8;
		}

		Vector2 oct_n = _vec3_to_oct_signed(normal);
		Vector2 oct_t = _vec3_to_oct_signed(tangent);
		float ty_pos = CLAMP(oct_t.y * 0.5f + 0.5f, 1.0f / 32767.0f, 1.0f);
		float ty_signed = (tangent_sign >= 0.0f) ? ty_pos : -ty_pos;

		ApexVertexGPU &dst = vertices[i];
		dst.px = pos.x;
		dst.py = pos.y;
		dst.pz = pos.z;
		dst.oct_normal = _pack_snorm2x16(oct_n.x, oct_n.y);
		dst.oct_tangent = _pack_snorm2x16(oct_t.x, ty_signed);
		dst.color_rgba8 = _pack_unorm4x8(cr, cg, cb, ca);
		dst.u = uv.x;
		dst.v = uv.y;

		positions_xyz[uint32_t(size_t(i) * 3 + 0)] = pos.x;
		positions_xyz[uint32_t(size_t(i) * 3 + 1)] = pos.y;
		positions_xyz[uint32_t(size_t(i) * 3 + 2)] = pos.z;

		const size_t abase = size_t(i) * simpl_attr_count;
		simpl_attribs[uint32_t(abase + 0)] = normal.x;
		simpl_attribs[uint32_t(abase + 1)] = normal.y;
		simpl_attribs[uint32_t(abase + 2)] = normal.z;
		simpl_attribs[uint32_t(abase + 3)] = uv.x;
		simpl_attribs[uint32_t(abase + 4)] = uv.y;
		if (has_vcolor) {
			simpl_attribs[uint32_t(abase + 5)] = cr;
			simpl_attribs[uint32_t(abase + 6)] = cg;
			simpl_attribs[uint32_t(abase + 7)] = cb;
			simpl_attribs[uint32_t(abase + 8)] = ca;
		}
	}

	const float attr_weights[9] = { 0.5f, 0.5f, 0.5f, 0.5f, 0.5f, 0.25f, 0.25f, 0.25f, 0.5f };

	ApexClodBuildInput in = {};
	in.positions = positions_xyz.ptr();
	in.vertex_count = vcount;
	in.indices = indices.ptr();
	in.index_count = indices.size();
	in.attributes = simpl_attribs.ptr();
	in.attribute_count = simpl_attr_count;
	in.attribute_weights = attr_weights;
	in.max_vertices = APEX_MAX_CLUSTER_VERTS;
	in.max_triangles = APEX_MAX_CLUSTER_TRIS;
	in.min_triangles = APEX_MIN_CLUSTER_TRIS;
	in.is_alpha_scissor = p_payload.key.is_alpha_scissor;
	// Disable sloppy fallback so silhouette-critical foliage & meshes never drop UV/alpha seam constraints.
	in.allow_sloppy_fallback = false;

	ApexClodBuildOutput out;
	if (!fn(in, out)) {
		return false;
	}
	if (out.clusters.is_empty() || out.groups.is_empty() || out.meshlet_vertices.is_empty() || out.meshlet_triangles.is_empty()) {
		return false;
	}

	p_payload.source_triangle_count = icount / 3u;
	p_payload.has_tangents = has_tangent;
	p_payload.leaf_cluster_count = out.leaf_cluster_count;
	p_payload.max_cut_clusters = MAX(out.max_cut_clusters, 1u);
	p_payload.max_cut_indices = MAX(out.max_cut_indices, 3u);
	p_payload.root_cluster_count = MAX(out.root_cluster_count, 1u);
	p_payload.root_index_count = MAX(out.root_index_count, 3u);

	p_payload.out_groups.resize(out.groups.size());
	for (uint32_t i = 0; i < out.groups.size(); i++) {
		const ApexClodGroupOut &sg = out.groups[i];
		ApexGroupGPU &dg = p_payload.out_groups[i];
		dg.simplified_sphere[0] = sg.simplified_center[0];
		dg.simplified_sphere[1] = sg.simplified_center[1];
		dg.simplified_sphere[2] = sg.simplified_center[2];
		dg.simplified_sphere[3] = sg.simplified_radius;
		dg.error = sg.error;
		dg.flags = sg.flags;
		dg.first_cluster = sg.first_cluster;
		dg.cluster_count = sg.cluster_count;
	}

	p_payload.out_clusters.resize(out.clusters.size());
	for (uint32_t i = 0; i < out.clusters.size(); i++) {
		const ApexClodClusterOut &sc = out.clusters[i];
		ApexClusterGPU &dc = p_payload.out_clusters[i];
		dc.sphere[0] = sc.sphere_center[0];
		dc.sphere[1] = sc.sphere_center[1];
		dc.sphere[2] = sc.sphere_center[2];
		dc.sphere[3] = sc.sphere_radius;
		dc.cone[0] = sc.cone_axis[0];
		dc.cone[1] = sc.cone_axis[1];
		dc.cone[2] = sc.cone_axis[2];
		dc.cone[3] = sc.cone_cutoff;
		dc.refs[0] = sc.first_meshlet_vertex;
		dc.refs[1] = sc.first_meshlet_triangle;
		dc.refs[2] = sc.group_id;
		dc.refs[3] = sc.refined_group_id;
		dc.counts[0] = sc.triangle_count;
		dc.counts[1] = sc.vertex_count;
		dc.counts[2] = 0u;
		dc.counts[3] = 0u;
	}

	p_payload.out_meshlet_vertices = std::move(out.meshlet_vertices);
	// Pad meshlet_triangles byte array to 4-byte multiple for aligned uint32 SSBO reads.
	const uint32_t padded_tri_bytes = _align_up_u32(out.meshlet_triangles.size(), 4u);
	p_payload.out_meshlet_triangles = std::move(out.meshlet_triangles);
	while (p_payload.out_meshlet_triangles.size() < padded_tri_bytes) {
		p_payload.out_meshlet_triangles.push_back(0);
	}
	p_payload.out_vertices = std::move(vertices);

	// Free raw readback byte buffers on the worker thread immediately.
	p_payload.vertex_bytes.reset();
	p_payload.attribute_bytes.reset();
	p_payload.index_bytes.reset();
	return true;
}

void ApexClusterCache::_compute_vram_limits(
		uint64_t p_transient_vram_bytes,
		uint64_t &r_available_headroom,
		bool &r_over_apex_share,
		FlintwakeMemoryPressureState &r_pressure,
		bool &r_adaptive_enabled) const {
	r_available_headroom = 0;
	r_over_apex_share = false;
	r_pressure = FLINTWAKE_MEMORY_PRESSURE_NORMAL;
	r_adaptive_enabled = false;

	RD *rd = RD::get_singleton();
	if (!rd) {
		return;
	}

	const FlintwakeMemoryBudgetStatus st = rd->get_memory_budget_status();
	r_pressure = st.pressure;
	r_adaptive_enabled = st.adaptive_enabled;
	if (!st.adaptive_enabled) {
		// When adaptive VRAM residency is disabled, do not impose an artificial Apex share cap.
		r_available_headroom = UINT64_MAX;
		r_over_apex_share = false;
		return;
	}

	uint64_t current_slab_bytes = 0;
	for (uint32_t s = 0; s < slabs.size(); s++) {
		if (slabs[s].active) {
			current_slab_bytes += slabs[s].allocated_bytes;
		}
	}
	const uint64_t apex_total = current_slab_bytes + p_transient_vram_bytes;

	// Dynamic adaptive ceiling from live per-heap VK_EXT_memory_budget (NEVER hardcode fixed GB!).
	if (st.primary_heap_index >= 0 && uint32_t(st.primary_heap_index) < st.snapshot.heap_count && st.effective_budget_bytes > 0) {
		const FlintwakeMemoryHeapBudget &primary = st.snapshot.heaps[st.primary_heap_index];
		double eff_ratio = 0.0;
		if (st.snapshot.supported && !primary.estimated) {
			eff_ratio = CLAMP(double(st.target_ratio) * double(st.quality_scale), 0.25, 0.85);
		} else {
			// Mirror rendering_device_memory_budget.cpp without double-discounting estimated fallback budgets.
			eff_ratio = CLAMP(0.84 * double(st.quality_scale), 0.30, double(st.high_watermark) - 0.02);
		}
		const uint64_t ceiling = uint64_t(double(st.effective_budget_bytes) * eff_ratio);
		// Do NOT subtract st.pending_free_bytes from physical heap usage: deferred frees remain physically
		// allocated in Vulkan until frames retire, and same-frame allocations are tracked separately.
		const uint64_t live_usage = primary.usage_bytes + reserved_transient_delta_this_frame;
		const uint64_t reserved_margin = MIN(uint64_t(64ULL * 1024ULL * 1024ULL), st.effective_budget_bytes / 16ULL);
		const uint64_t heap_headroom = (live_usage + reserved_margin < ceiling) ? (ceiling - live_usage - reserved_margin) : 0;
		// Explicit Apex share (~35% of effective heap budget, scaled by quality_scale) so Apex never starves TextureStreaming.
		const uint64_t apex_share_cap = uint64_t(double(st.effective_budget_bytes) * CLAMP(0.35 * double(st.quality_scale), 0.15, 0.45));
		const uint64_t share_headroom = (apex_total < apex_share_cap) ? (apex_share_cap - apex_total) : 0;
		r_available_headroom = MIN(heap_headroom, share_headroom);
		r_over_apex_share = (apex_total > apex_share_cap);
		return;
	}

	// Fallback if adaptive is enabled before a primary heap snapshot is populated: derive purely from heap sizes.
	uint64_t device_heap_size = 0;
	uint64_t any_heap_size = 0;
	for (uint32_t h = 0; h < st.snapshot.heap_count; h++) {
		any_heap_size += st.snapshot.heaps[h].size_bytes;
		if (st.snapshot.heaps[h].device_local) {
			device_heap_size += st.snapshot.heaps[h].size_bytes;
		}
	}
	const uint64_t ref_size = (device_heap_size > 0) ? device_heap_size : any_heap_size;
	if (ref_size == 0) {
		r_available_headroom = UINT64_MAX;
		r_over_apex_share = false;
		return;
	}
	const uint64_t eff_budget = uint64_t(double(ref_size) * 0.80);
	const uint64_t live_usage = rd->get_memory_usage(RD::MEMORY_TOTAL);
	const uint64_t ceiling = uint64_t(double(eff_budget) * CLAMP(0.84 * double(st.quality_scale), 0.30, 0.85));
	const uint64_t reserved_margin = MIN(uint64_t(64ULL * 1024ULL * 1024ULL), eff_budget / 16ULL);
	const uint64_t heap_headroom = (live_usage + reserved_margin < ceiling) ? (ceiling - live_usage - reserved_margin) : 0;
	const uint64_t apex_share_cap = uint64_t(double(eff_budget) * CLAMP(0.35 * double(st.quality_scale), 0.15, 0.45));
	const uint64_t share_headroom = (apex_total < apex_share_cap) ? (apex_share_cap - apex_total) : 0;
	r_available_headroom = MIN(heap_headroom, share_headroom);
	r_over_apex_share = (apex_total > apex_share_cap);
}

bool ApexClusterCache::try_reserve_transient(uint64_t p_new_alloc_bytes, uint64_t p_current_transient_bytes) {
	if (p_new_alloc_bytes == 0) {
		return true;
	}
	uint64_t avail_headroom = 0;
	bool over_share = false;
	FlintwakeMemoryPressureState pressure = FLINTWAKE_MEMORY_PRESSURE_NORMAL;
	bool adaptive_enabled = false;
	_compute_vram_limits(p_current_transient_bytes, avail_headroom, over_share, pressure, adaptive_enabled);
	if (!adaptive_enabled) {
		reserved_transient_delta_this_frame += p_new_alloc_bytes;
		return true;
	}
	if (pressure == FLINTWAKE_MEMORY_PRESSURE_CRITICAL || over_share || p_new_alloc_bytes > avail_headroom) {
		return false;
	}
	reserved_transient_delta_this_frame += p_new_alloc_bytes;
	return true;
}

void ApexClusterCache::release_transient_reservation(uint64_t p_bytes) {
	if (p_bytes == 0) {
		return;
	}
	if (reserved_transient_delta_this_frame >= p_bytes) {
		reserved_transient_delta_this_frame -= p_bytes;
	} else {
		reserved_transient_delta_this_frame = 0;
	}
}

void ApexClusterCache::_apply_vram_budget(
		uint64_t p_transient_vram_bytes,
		uint64_t &r_available_headroom,
		bool &r_allow_admissions,
		FlintwakeMemoryPressureState &r_pressure) {
	r_available_headroom = 0;
	r_allow_admissions = true;
	r_pressure = FLINTWAKE_MEMORY_PRESSURE_NORMAL;

	RD *rd = RD::get_singleton();
	if (!rd) {
		r_allow_admissions = false;
		return;
	}

	const FlintwakeMemoryBudgetStatus st = rd->get_memory_budget_status();
	const bool oom_triggered = (st.oom_events > last_oom_events);
	last_oom_events = st.oom_events;

	bool over_apex_share = false;
	bool adaptive_enabled = false;
	_compute_vram_limits(p_transient_vram_bytes, r_available_headroom, over_apex_share, r_pressure, adaptive_enabled);

	if (adaptive_enabled) {
		if (r_pressure == FLINTWAKE_MEMORY_PRESSURE_HIGH || r_available_headroom == 0) {
			r_allow_admissions = false;
		}
		if (r_pressure == FLINTWAKE_MEMORY_PRESSURE_CRITICAL || oom_triggered || over_apex_share) {
			r_allow_admissions = false;
			// Whole-slab LRU eviction: freeing an entire slab immediately reclaims ~13.25 MiB VRAM
			// rather than fragmenting live slabs without freeing GPU memory.
			bool evicted_any = false;
			while (over_apex_share || (!evicted_any && (r_pressure == FLINTWAKE_MEMORY_PRESSURE_CRITICAL || oom_triggered))) {
				if (!_try_evict_one_idle_slab(oom_triggered)) {
					break;
				}
				evicted_any = true;
				_compute_vram_limits(p_transient_vram_bytes, r_available_headroom, over_apex_share, r_pressure, adaptive_enabled);
				if (!over_apex_share) {
					break;
				}
			}
		}
	}
}

bool ApexClusterCache::_allocate_in_slab(
		const BuildPayload &p_payload,
		uint64_t p_available_vram_headroom,
		ApexResidentSurface &r_out,
		uint64_t &r_logical_bytes,
		uint64_t &r_allocated_delta) {
	r_allocated_delta = 0;
	RD *rd = RD::get_singleton();
	if (!rd) {
		return false;
	}

	const uint32_t req_v = p_payload.out_vertices.size();
	const uint32_t req_mv = p_payload.out_meshlet_vertices.size();
	const uint32_t req_mt_bytes = p_payload.out_meshlet_triangles.size(); // already 4-byte aligned
	const uint32_t req_c = p_payload.out_clusters.size();
	const uint32_t req_g = p_payload.out_groups.size();
	const uint64_t req_v_bytes = uint64_t(req_v) * sizeof(ApexVertexGPU);
	const uint64_t req_mv_bytes = uint64_t(req_mv) * sizeof(uint32_t);
	const uint64_t req_c_bytes = uint64_t(req_c) * sizeof(ApexClusterGPU);
	const uint64_t req_g_bytes = uint64_t(req_g) * sizeof(ApexGroupGPU);
	const uint64_t needed_bytes = req_v_bytes + req_mv_bytes + uint64_t(req_mt_bytes) + req_c_bytes + req_g_bytes;

	// Enforce the Vulkan spec guaranteed minimum maxStorageBufferRange (128 MiB) so
	// no slab SSBO can violate VUID-VkWriteDescriptorSet-descriptorType-00333 on any GPU.
	constexpr uint64_t max_ssbo_range = 128ULL * 1024ULL * 1024ULL;
	if (req_v_bytes > max_ssbo_range || req_mv_bytes > max_ssbo_range || uint64_t(req_mt_bytes) > max_ssbo_range ||
			req_c_bytes > max_ssbo_range || req_g_bytes > max_ssbo_range) {
		return false;
	}

	uint32_t chosen_slab = UINT32_MAX;
	for (uint32_t s = 0; s < slabs.size(); s++) {
		const ApexSlabBuffers &sb = slabs[s];
		if (!sb.active || sb.pending_free) {
			continue;
		}
		// Avoid refilling heavily fragmented slabs (>50% dead) so they naturally drain or get whole-slab evicted.
		if (sb.dead_bytes * 2ULL > sb.allocated_bytes) {
			continue;
		}
		if (sb.vertex_used + req_v <= sb.vertex_capacity &&
				sb.meshlet_vertex_used + req_mv <= sb.meshlet_vertex_capacity &&
				sb.meshlet_triangle_bytes_used + req_mt_bytes <= sb.meshlet_triangle_byte_capacity &&
				sb.cluster_used + req_c <= sb.cluster_capacity &&
				sb.group_used + req_g <= sb.group_capacity) {
			chosen_slab = s;
			break;
		}
	}

	bool created_new_slab = false;
	if (chosen_slab == UINT32_MAX) {
		// Compact independently reclaimable slab (~13.25 MiB default; scales up if a single huge mesh exceeds it, clamped to maxStorageBufferRange).
		const uint32_t cap_v = MAX(req_v, uint32_t(MIN(uint64_t(196608u), max_ssbo_range / sizeof(ApexVertexGPU))));
		const uint32_t cap_mv = MAX(req_mv, uint32_t(MIN(uint64_t(786432u), max_ssbo_range / sizeof(uint32_t))));
		const uint32_t cap_mt = _align_up_u32(MAX(req_mt_bytes, uint32_t(MIN(uint64_t(2097152u), max_ssbo_range & ~3ULL))), 4u);
		const uint32_t cap_c = MAX(req_c, uint32_t(MIN(uint64_t(32768u), max_ssbo_range / sizeof(ApexClusterGPU))));
		const uint32_t cap_g = MAX(req_g, uint32_t(MIN(uint64_t(8192u), max_ssbo_range / sizeof(ApexGroupGPU))));
		const uint64_t cap_v_bytes = uint64_t(cap_v) * sizeof(ApexVertexGPU);
		const uint64_t cap_mv_bytes = uint64_t(cap_mv) * sizeof(uint32_t);
		const uint64_t cap_c_bytes = uint64_t(cap_c) * sizeof(ApexClusterGPU);
		const uint64_t cap_g_bytes = uint64_t(cap_g) * sizeof(ApexGroupGPU);
		if (cap_v_bytes > max_ssbo_range || cap_mv_bytes > max_ssbo_range || uint64_t(cap_mt) > max_ssbo_range ||
				cap_c_bytes > max_ssbo_range || cap_g_bytes > max_ssbo_range) {
			return false;
		}
		const uint64_t slab_bytes = cap_v_bytes + cap_mv_bytes + uint64_t(cap_mt) + cap_c_bytes + cap_g_bytes;

		if (slab_bytes > p_available_vram_headroom) {
			return false;
		}

		ApexSlabBuffers sb;
		sb.vertex_capacity = cap_v;
		sb.meshlet_vertex_capacity = cap_mv;
		sb.meshlet_triangle_byte_capacity = cap_mt;
		sb.cluster_capacity = cap_c;
		sb.group_capacity = cap_g;
		sb.allocated_bytes = slab_bytes;
		sb.last_used_frame = current_frame;
		sb.generation = next_slab_generation++;
		uint64_t created_bytes = 0;
		sb.vertex_buffer = rd->storage_buffer_create(uint32_t(cap_v_bytes));
		if (sb.vertex_buffer.is_valid()) {
			created_bytes += cap_v_bytes;
		}
		sb.meshlet_vertex_buffer = rd->storage_buffer_create(uint32_t(cap_mv_bytes));
		if (sb.meshlet_vertex_buffer.is_valid()) {
			created_bytes += cap_mv_bytes;
		}
		sb.meshlet_triangle_buffer = rd->storage_buffer_create(cap_mt);
		if (sb.meshlet_triangle_buffer.is_valid()) {
			created_bytes += uint64_t(cap_mt);
		}
		sb.cluster_buffer = rd->storage_buffer_create(uint32_t(cap_c_bytes));
		if (sb.cluster_buffer.is_valid()) {
			created_bytes += cap_c_bytes;
		}
		sb.group_buffer = rd->storage_buffer_create(uint32_t(cap_g_bytes));
		if (sb.group_buffer.is_valid()) {
			created_bytes += cap_g_bytes;
		}
		if (created_bytes > 0) {
			// Charge all physically created Vulkan buffers against in-frame headroom even if deferred-freed on failure.
			reserved_transient_delta_this_frame += created_bytes;
			r_allocated_delta = created_bytes;
		}
		if (sb.vertex_buffer.is_null() || sb.meshlet_vertex_buffer.is_null() || sb.meshlet_triangle_buffer.is_null() || sb.cluster_buffer.is_null() || sb.group_buffer.is_null()) {
			_free_slab(sb);
			return false;
		}
		sb.active = true;
		created_new_slab = true;

		for (uint32_t s = 0; s < slabs.size(); s++) {
			if (!slabs[s].active) {
				slabs[s] = sb;
				chosen_slab = s;
				break;
			}
		}
		if (chosen_slab == UINT32_MAX) {
			chosen_slab = slabs.size();
			slabs.push_back(sb);
		}
	}

	ApexSlabBuffers &slab = slabs[chosen_slab];
	const uint32_t v_off = slab.vertex_used;
	const uint32_t mv_off = slab.meshlet_vertex_used;
	const uint32_t mt_off = slab.meshlet_triangle_bytes_used;
	const uint32_t c_off = slab.cluster_used;
	const uint32_t g_off = slab.group_used;

	// Rebase meshlet vertex indices, cluster offsets, and group offsets to slab-local coordinates.
	LocalVector<uint32_t> rebased_mv;
	rebased_mv.resize(req_mv);
	for (uint32_t i = 0; i < req_mv; i++) {
		rebased_mv[i] = p_payload.out_meshlet_vertices[i] + v_off;
	}

	LocalVector<ApexClusterGPU> rebased_clusters;
	rebased_clusters.resize(req_c);
	for (uint32_t i = 0; i < req_c; i++) {
		ApexClusterGPU cl = p_payload.out_clusters[i];
		cl.refs[0] += mv_off;
		cl.refs[1] += mt_off;
		cl.refs[2] += g_off;
		if (cl.refs[3] != UINT32_MAX) {
			cl.refs[3] += g_off;
		}
		rebased_clusters[i] = cl;
	}

	LocalVector<ApexGroupGPU> rebased_groups;
	rebased_groups.resize(req_g);
	for (uint32_t i = 0; i < req_g; i++) {
		ApexGroupGPU gr = p_payload.out_groups[i];
		gr.first_cluster += c_off;
		rebased_groups[i] = gr;
	}

	// Pin slab and save its generation across all 5 potentially re-entrant RD::buffer_update() calls
	// so draining a user callback that evicts the last existing surface cannot free or reset this slab mid-upload.
	const uint64_t saved_slab_gen = slab.generation;
	const RID v_buf = slab.vertex_buffer;
	const RID mv_buf = slab.meshlet_vertex_buffer;
	const RID mt_buf = slab.meshlet_triangle_buffer;
	const RID c_buf = slab.cluster_buffer;
	const RID g_buf = slab.group_buffer;
	slab.pin_count++;

	Error e1 = rd->buffer_update(v_buf, uint32_t(uint64_t(v_off) * sizeof(ApexVertexGPU)), uint32_t(req_v_bytes), p_payload.out_vertices.ptr());
	Error e2 = rd->buffer_update(mv_buf, uint32_t(uint64_t(mv_off) * sizeof(uint32_t)), uint32_t(req_mv_bytes), rebased_mv.ptr());
	Error e3 = rd->buffer_update(mt_buf, mt_off, req_mt_bytes, p_payload.out_meshlet_triangles.ptr());
	Error e4 = rd->buffer_update(c_buf, uint32_t(uint64_t(c_off) * sizeof(ApexClusterGPU)), uint32_t(req_c_bytes), rebased_clusters.ptr());
	Error e5 = rd->buffer_update(g_buf, uint32_t(uint64_t(g_off) * sizeof(ApexGroupGPU)), uint32_t(req_g_bytes), rebased_groups.ptr());

	const bool slab_valid = (chosen_slab < slabs.size() && slabs[chosen_slab].active && slabs[chosen_slab].generation == saved_slab_gen);
	if (slab_valid && slabs[chosen_slab].pin_count > 0) {
		slabs[chosen_slab].pin_count--;
	}
	if (e1 != OK || e2 != OK || e3 != OK || e4 != OK || e5 != OK || !slab_valid) {
		if (slab_valid && (created_new_slab || (slabs[chosen_slab].pending_free && slabs[chosen_slab].live_surfaces == 0 && slabs[chosen_slab].pin_count == 0))) {
			_free_slab(slabs[chosen_slab]);
		}
		return false;
	}

	ApexSlabBuffers &committed_slab = slabs[chosen_slab];
	committed_slab.pending_free = false;
	committed_slab.vertex_used += req_v;
	committed_slab.meshlet_vertex_used += req_mv;
	committed_slab.meshlet_triangle_bytes_used += req_mt_bytes;
	committed_slab.cluster_used += req_c;
	committed_slab.group_used += req_g;
	committed_slab.live_surfaces++;
	committed_slab.logical_bytes += needed_bytes;
	committed_slab.last_used_frame = current_frame;

	r_out.slab_index = chosen_slab;
	r_out.slab_generation = saved_slab_gen;
	r_out.first_vertex = v_off;
	r_out.vertex_count = req_v;
	r_out.first_meshlet_vertex = mv_off;
	r_out.meshlet_vertex_count = req_mv;
	r_out.first_meshlet_triangle_byte = mt_off;
	r_out.meshlet_triangle_bytes = req_mt_bytes;
	r_out.first_cluster = c_off;
	r_out.cluster_count = req_c;
	r_out.first_group = g_off;
	r_out.group_count = req_g;
	r_out.source_triangle_count = p_payload.source_triangle_count;
	r_out.leaf_cluster_count = p_payload.leaf_cluster_count;
	r_out.max_cut_clusters = p_payload.max_cut_clusters;
	r_out.max_cut_indices = p_payload.max_cut_indices;
	r_out.root_cluster_count = p_payload.root_cluster_count;
	r_out.root_index_count = p_payload.root_index_count;
	r_out.has_tangents = p_payload.has_tangents;
	r_logical_bytes = needed_bytes;
	return true;
}

void ApexClusterCache::_process_completed_builds(uint64_t p_transient_vram_bytes, uint64_t p_available_vram_headroom, bool p_allow_admissions) {
	ApexStaticInbox &inbox = get_static_inbox();
	LocalVector<std::shared_ptr<void>> ready_raw;
	{
		std::lock_guard<std::mutex> lock(inbox.build_mutex);
		if (!inbox.builds.is_empty()) {
			ready_raw = std::move(inbox.builds);
			inbox.builds.clear();
		}
	}

	uint64_t headroom = p_available_vram_headroom;
	for (uint32_t i = 0; i < ready_raw.size(); i++) {
		std::shared_ptr<BuildPayload> pl = std::static_pointer_cast<BuildPayload>(ready_raw[i]);
		if (!pl || pl->cache_generation != cache_generation) {
			continue;
		}
		const ApexSurfaceKey key = pl->key;
		const uint64_t entry_gen = pl->entry_generation;
		CacheEntry **ep = entries.getptr(key);
		if (!ep || !*ep) {
			continue;
		}
		CacheEntry *entry = *ep;
		if (entry->generation != entry_gen || entry->state != STATE_BUILDING) {
			continue;
		}
		if (entry->worker_task != WorkerThreadPool::INVALID_TASK_ID) {
			if (WorkerThreadPool *wtp = WorkerThreadPool::get_singleton()) {
				wtp->wait_for_task_completion(entry->worker_task);
			}
			entry->worker_task = WorkerThreadPool::INVALID_TASK_ID;
			if (active_worker_count > 0) {
				active_worker_count--;
			}
		}
		if (!pl->build_ok) {
			entry->state = STATE_FAILED;
			_release_entry_payload(entry);
			continue;
		}
		if (!p_allow_admissions) {
			refused_backoff_until[key] = current_frame + 60ULL;
			_erase_entry(key);
			_destroy_entry(entry, false);
			continue;
		}
		ApexResidentSurface res;
		uint64_t log_bytes = 0;
		uint64_t alloc_delta = 0;
		bool allocated = _allocate_in_slab(*pl, headroom, res, log_bytes, alloc_delta);
		if (headroom != UINT64_MAX) {
			headroom = (headroom > alloc_delta) ? (headroom - alloc_delta) : 0;
		}
		if (!allocated && _try_evict_one_idle_slab(false)) {
			// Whole-slab LRU eviction reclaimed an idle slab; recompute live headroom and retry once.
			bool over_share = false;
			FlintwakeMemoryPressureState p_state = FLINTWAKE_MEMORY_PRESSURE_NORMAL;
			bool adaptive_on = false;
			_compute_vram_limits(p_transient_vram_bytes, headroom, over_share, p_state, adaptive_on);
			if (!adaptive_on || (!over_share && p_state != FLINTWAKE_MEMORY_PRESSURE_CRITICAL)) {
				uint64_t retry_delta = 0;
				allocated = _allocate_in_slab(*pl, headroom, res, log_bytes, retry_delta);
				if (headroom != UINT64_MAX) {
					headroom = (headroom > retry_delta) ? (headroom - retry_delta) : 0;
				}
			}
		}
		// Revalidate cache entry after potentially re-entrant RD::buffer_update() uploads inside _allocate_in_slab().
		CacheEntry **ep2 = entries.getptr(key);
		if (!ep2 || !*ep2 || (*ep2)->generation != entry_gen || (*ep2)->state != STATE_BUILDING) {
			if (allocated) {
				_release_slab_occupancy(res.slab_index, log_bytes);
			}
			continue;
		}
		entry = *ep2;
		if (allocated) {
			entry->resident = res;
			entry->logical_bytes = log_bytes;
			entry->state = STATE_RESIDENT;
			_release_entry_payload(entry);
		} else {
			// Back off refused admissions so memory-tight scenes do not livelock readback/build loops.
			refused_backoff_until[key] = current_frame + 60ULL;
			_erase_entry(key);
			_destroy_entry(entry, false);
		}
	}
}

void ApexClusterCache::_release_slab_occupancy(uint32_t p_slab_index, uint64_t p_logical_bytes) {
	if (p_slab_index >= slabs.size() || !slabs[p_slab_index].active) {
		return;
	}
	ApexSlabBuffers &slab = slabs[p_slab_index];
	if (slab.live_surfaces > 0) {
		slab.live_surfaces--;
	}
	if (slab.logical_bytes >= p_logical_bytes) {
		slab.logical_bytes -= p_logical_bytes;
	} else {
		slab.logical_bytes = 0;
	}
	if (slab.live_surfaces == 0) {
		if (slab.pin_count > 0) {
			// Defer freeing until active upload / prepared-pass draws finish unpinning this slab,
			// while preserving accurate dead_bytes if a concurrent upload revives this slab.
			slab.dead_bytes += p_logical_bytes;
			slab.pending_free = true;
		} else {
			_free_slab(slab);
		}
	} else {
		slab.dead_bytes += p_logical_bytes;
	}
}

void ApexClusterCache::_release_entry_slab_occupancy(CacheEntry *p_entry) {
	if (!p_entry || p_entry->state != STATE_RESIDENT) {
		return;
	}
	_release_slab_occupancy(p_entry->resident.slab_index, p_entry->logical_bytes);
}

void ApexClusterCache::_free_slab(ApexSlabBuffers &p_slab) {
	RD *rd = RD::get_singleton();
	if (rd) {
		if (p_slab.vertex_buffer.is_valid()) {
			rd->free_rid(p_slab.vertex_buffer);
		}
		if (p_slab.meshlet_vertex_buffer.is_valid()) {
			rd->free_rid(p_slab.meshlet_vertex_buffer);
		}
		if (p_slab.meshlet_triangle_buffer.is_valid()) {
			rd->free_rid(p_slab.meshlet_triangle_buffer);
		}
		if (p_slab.cluster_buffer.is_valid()) {
			rd->free_rid(p_slab.cluster_buffer);
		}
		if (p_slab.group_buffer.is_valid()) {
			rd->free_rid(p_slab.group_buffer);
		}
	}
	p_slab = ApexSlabBuffers();
}

void ApexClusterCache::_destroy_entry(CacheEntry *p_entry, bool p_wait_worker) {
	if (!p_entry) {
		return;
	}
	if (p_wait_worker && p_entry->worker_task != WorkerThreadPool::INVALID_TASK_ID) {
		if (WorkerThreadPool *wtp = WorkerThreadPool::get_singleton()) {
			wtp->wait_for_task_completion(p_entry->worker_task);
		}
		p_entry->worker_task = WorkerThreadPool::INVALID_TASK_ID;
		if (active_worker_count > 0) {
			active_worker_count--;
		}
	}
	_release_entry_payload(p_entry);
	memdelete(p_entry);
}

void ApexClusterCache::begin_frame(uint64_t p_render_frame, uint64_t p_transient_vram_bytes) {
	current_frame = p_render_frame;
	scheduled_read_bytes_this_frame = 0;
	reserved_transient_delta_this_frame = 0;
	_flush_deferred_tracker_deletes();
	_reap_orphan_worker_tasks(false);
	_process_completed_chunks();

	// Prune expired backoff entries and fail any stalled STATE_READING entries (>120 frames without callback progress).
	if (!refused_backoff_until.is_empty()) {
		LocalVector<ApexSurfaceKey> expired_backoff;
		for (const KeyValue<ApexSurfaceKey, uint64_t> &B : refused_backoff_until) {
			if (current_frame >= B.value) {
				expired_backoff.push_back(B.key);
			}
		}
		for (const ApexSurfaceKey &bk : expired_backoff) {
			refused_backoff_until.erase(bk);
		}
	}
	for (const KeyValue<ApexSurfaceKey, CacheEntry *> &E : entries) {
		CacheEntry *entry = E.value;
		if (entry && entry->state == STATE_READING && entry->chunks_in_flight > 0 &&
				current_frame > entry->last_progress_frame + 120ULL) {
			for (uint64_t rid : entry->in_flight_request_ids) {
				_release_read_credit(rid);
			}
			entry->in_flight_request_ids.clear();
			entry->chunks_in_flight = 0;
			entry->read_failed = true;
			entry->state = STATE_FAILED;
			_release_entry_payload(entry);
		}
	}

	uint64_t available_headroom = 0;
	bool allow_admissions = true;
	FlintwakeMemoryPressureState pressure = FLINTWAKE_MEMORY_PRESSURE_NORMAL;
	_apply_vram_budget(p_transient_vram_bytes, available_headroom, allow_admissions, pressure);

	_process_completed_builds(p_transient_vram_bytes, available_headroom, allow_admissions);
	_dispatch_queued_builds();

	if (allow_admissions) {
		// Snapshot reading keys first so re-entrant callbacks during buffer_get_data_async() never invalidate the HashMap iterator.
		LocalVector<ApexSurfaceKey> reading_keys;
		for (const KeyValue<ApexSurfaceKey, CacheEntry *> &E : entries) {
			if (E.value && E.value->state == STATE_READING) {
				reading_keys.push_back(E.key);
			}
		}
		for (const ApexSurfaceKey &rk : reading_keys) {
			if (CacheEntry **ep = entries.getptr(rk)) {
				if (*ep && (*ep)->state == STATE_READING) {
					_schedule_read_chunks(*ep);
				}
			}
		}
	}
}

bool ApexClusterCache::request_surface(
		RID p_mesh_rid,
		uint32_t p_surface_index,
		void *p_mesh_surface_ptr,
		bool p_is_alpha_scissor,
		bool p_requires_normals,
		bool p_requires_tangents,
		ApexResidentSurface &r_out) {
	if (!p_mesh_rid.is_valid() || !p_mesh_surface_ptr || !build_dag_func.load(std::memory_order_acquire)) {
		return false;
	}

	MeshStorage *ms = MeshStorage::get_singleton();
	if (!ms) {
		return false;
	}

	// If user code extracted a raw RD buffer RID for this surface, RD::buffer_update can
	// mutate GPU geometry directly without bumping apex_mutation_generation. Evict & fall back.
	if (ms->mesh_surface_is_apex_external_buffer_exposed(p_mesh_surface_ptr)) {
		_evict_surface_entries(p_mesh_rid, p_surface_index, false, 0);
		return false;
	}

	if (ms->mesh_surface_get_primitive(p_mesh_surface_ptr) != RSE::PRIMITIVE_TRIANGLES) {
		return false;
	}

	const uint64_t fmt = ms->mesh_surface_get_format(p_mesh_surface_ptr);
	if (!(fmt & RSE::ARRAY_FORMAT_VERTEX) || (fmt & RSE::ARRAY_FLAG_USE_2D_VERTICES)) {
		return false;
	}
	if ((fmt & RSE::ARRAY_FLAG_USE_DYNAMIC_UPDATE) || (fmt & RSE::ARRAY_FLAG_USE_STORAGE_BUFFER) || (fmt & RSE::ARRAY_FLAG_USES_EMPTY_VERTEX_ARRAY)) {
		return false;
	}
	if ((fmt & RSE::ARRAY_FORMAT_BONES) || (fmt & RSE::ARRAY_FORMAT_WEIGHTS)) {
		return false;
	}
	if (p_requires_normals && !(fmt & RSE::ARRAY_FORMAT_NORMAL)) {
		return false;
	}
	if (p_requires_tangents && !(fmt & RSE::ARRAY_FORMAT_TANGENT)) {
		return false;
	}

	const uint32_t vcount = ms->mesh_surface_get_vertex_count(p_mesh_surface_ptr);
	const uint32_t drawn_verts = ms->mesh_surface_get_vertices_drawn_count(p_mesh_surface_ptr);
	if (vcount < 3u || drawn_verts < 3u || (drawn_verts % 3u) != 0u) {
		return false;
	}
	if ((drawn_verts / 3u) < min_triangles_threshold) {
		return false;
	}

	const RID vb = ms->mesh_surface_get_vertex_buffer_rd_rid_internal(p_mesh_surface_ptr);
	const RID ab = ms->mesh_surface_get_attribute_buffer_rd_rid_internal(p_mesh_surface_ptr);
	const RID ib = ms->mesh_surface_get_index_buffer_rd_rid_internal(p_mesh_surface_ptr);
	if (!vb.is_valid()) {
		return false;
	}

	const uint32_t icount = ib.is_valid() ? drawn_verts : 0u;
	const uint64_t mut_gen = ms->mesh_surface_get_apex_mutation_generation(p_mesh_surface_ptr);

	ApexSurfaceKey key;
	key.mesh_rid = p_mesh_rid;
	key.surface_index = p_surface_index;
	key.vertex_buffer = vb;
	key.attribute_buffer = ab;
	key.index_buffer = ib;
	key.format = fmt;
	key.mutation_generation = mut_gen;
	key.vertex_count = vcount;
	key.index_count = icount;
	key.is_alpha_scissor = p_is_alpha_scissor;

	if (CacheEntry **ep = entries.getptr(key)) {
		CacheEntry *entry = *ep;
		entry->last_used_frame = current_frame;
		if (entry->state == STATE_RESIDENT) {
			if (p_requires_tangents && !entry->resident.has_tangents) {
				return false;
			}
			if (entry->resident.slab_index >= slabs.size() ||
					!slabs[entry->resident.slab_index].active ||
					slabs[entry->resident.slab_index].generation != entry->resident.slab_generation) {
				return false;
			}
			slabs[entry->resident.slab_index].last_used_frame = current_frame;
			r_out = entry->resident;
			return true;
		}
		return false;
	}

	// Evict any stale entries for this (mesh_rid, surface_index) whose mutation_generation changed (O(surfaces_of_mesh)).
	_evict_surface_entries(p_mesh_rid, p_surface_index, true, mut_gen);

	if (uint64_t *until = refused_backoff_until.getptr(key)) {
		if (current_frame < *until) {
			return false;
		}
		refused_backoff_until.erase(key);
	}

	RD *rd = RD::get_singleton();
	if (!rd) {
		return false;
	}
	const FlintwakeMemoryBudgetStatus vram = rd->get_memory_budget_status();
	if (vram.adaptive_enabled && vram.pressure != FLINTWAKE_MEMORY_PRESSURE_NORMAL) {
		return false;
	}

	// Compute exact byte sizes and verify against actual MeshStorage buffer sizes.
	const bool compressed = (fmt & RSE::ARRAY_FLAG_COMPRESS_ATTRIBUTES) != 0;
	const bool has_normal = (fmt & RSE::ARRAY_FORMAT_NORMAL) != 0;
	const bool has_tangent = (fmt & RSE::ARRAY_FORMAT_TANGENT) != 0;
	const uint32_t pos_stride = compressed ? 8u : 12u;
	const uint32_t nt_stride = has_normal ? (compressed ? 4u : (has_tangent ? 8u : 4u)) : 0u;
	const uint64_t vb_bytes_64 = (uint64_t(pos_stride) + uint64_t(nt_stride)) * uint64_t(vcount);
	uint32_t attr_stride = 0, color_off = 0, uv_off = 0;
	bool uv_comp = false;
	_compute_attribute_layout(fmt, attr_stride, color_off, uv_off, uv_comp);
	const uint64_t ab_bytes_64 = ab.is_valid() ? uint64_t(attr_stride) * uint64_t(vcount) : 0ULL;
	const uint64_t ib_bytes_64 = (icount > 0) ? (uint64_t(icount) * (vcount <= 65536u ? 2ULL : 4ULL)) : 0ULL;

	if (vb_bytes_64 == 0 || vb_bytes_64 > (64ULL << 20) || ab_bytes_64 > (64ULL << 20) || ib_bytes_64 > (64ULL << 20)) {
		return false;
	}
	if (vb_bytes_64 > ms->mesh_surface_get_vertex_buffer_size(p_mesh_surface_ptr)) {
		return false;
	}
	if (ab_bytes_64 > 0 && ab_bytes_64 > ms->mesh_surface_get_attribute_buffer_size(p_mesh_surface_ptr)) {
		return false;
	}
	if (ib_bytes_64 > 0 && ib_bytes_64 > ms->mesh_surface_get_index_buffer_size(p_mesh_surface_ptr)) {
		return false;
	}

	// Bound total pending CPU readback payload RAM so bursts of large unseen meshes cannot spike host RSS.
	const uint64_t payload_bytes = vb_bytes_64 + ab_bytes_64 + ib_bytes_64;
	if (pending_cpu_bytes + payload_bytes > max_pending_cpu_bytes) {
		return false;
	}

	_register_mesh_tracker(p_mesh_rid);

	CacheEntry *entry = memnew(CacheEntry);
	entry->generation = next_entry_generation++;
	entry->key = key;
	entry->state = STATE_READING;
	entry->last_used_frame = current_frame;
	entry->last_progress_frame = current_frame;
	entry->payload_cpu_bytes = payload_bytes;
	pending_cpu_bytes += payload_bytes;
	entry->payload = std::make_shared<BuildPayload>();
	entry->payload->cache_generation = cache_generation;
	entry->payload->entry_generation = entry->generation;
	entry->payload->key = key;
	entry->payload->aabb = ms->mesh_surface_get_aabb(p_mesh_surface_ptr);
	entry->payload->uv_scale = ms->mesh_surface_get_uv_scale(p_mesh_surface_ptr);
	entry->payload->vertex_bytes.resize(uint32_t(vb_bytes_64));
	if (ab_bytes_64 > 0) {
		entry->payload->attribute_bytes.resize(uint32_t(ab_bytes_64));
	}
	if (ib_bytes_64 > 0) {
		entry->payload->index_bytes.resize(uint32_t(ib_bytes_64));
	}

	auto enqueue_buffer_chunks = [&](RID p_buf, uint32_t p_kind, uint32_t p_total) {
		uint32_t off = 0;
		while (off < p_total) {
			uint32_t len = MIN(chunk_read_bytes, p_total - off);
			ReadChunkJob job;
			job.buffer = p_buf;
			job.target_kind = p_kind;
			job.offset = off;
			job.size = len;
			entry->pending_chunks.push_back(job);
			off += len;
		}
	};

	enqueue_buffer_chunks(vb, 0, uint32_t(vb_bytes_64));
	if (ab_bytes_64 > 0) {
		enqueue_buffer_chunks(ab, 1, uint32_t(ab_bytes_64));
	}
	if (ib_bytes_64 > 0) {
		enqueue_buffer_chunks(ib, 2, uint32_t(ib_bytes_64));
	}

	_insert_entry(key, entry);
	// Newly queued readback chunks are submitted cleanly on the next RendererCompositorRD::begin_frame() before any draws.
	return false;
}

void ApexClusterCache::pin_slab(uint32_t p_slab_index) {
	if (p_slab_index < slabs.size() && slabs[p_slab_index].active) {
		slabs[p_slab_index].pin_count++;
	}
}

void ApexClusterCache::unpin_slab(uint32_t p_slab_index) {
	if (p_slab_index >= slabs.size()) {
		return;
	}
	ApexSlabBuffers &slab = slabs[p_slab_index];
	if (slab.pin_count > 0) {
		slab.pin_count--;
	}
	if (slab.active && slab.pin_count == 0 && slab.pending_free && slab.live_surfaces == 0) {
		_free_slab(slab);
	}
}

const ApexSlabBuffers *ApexClusterCache::get_slab(uint32_t p_slab_index) const {
	if (p_slab_index >= slabs.size() || !slabs[p_slab_index].active) {
		return nullptr;
	}
	return &slabs[p_slab_index];
}

const ApexSlabBuffers *ApexClusterCache::get_slab_checked(uint32_t p_slab_index, uint64_t p_expected_generation) const {
	if (p_slab_index >= slabs.size() || !slabs[p_slab_index].active || slabs[p_slab_index].generation != p_expected_generation) {
		return nullptr;
	}
	return &slabs[p_slab_index];
}

ApexClusterCache::CacheStats ApexClusterCache::get_stats() const {
	CacheStats st;
	for (const KeyValue<ApexSurfaceKey, CacheEntry *> &E : entries) {
		if (!E.value) {
			continue;
		}
		if (E.value->state == STATE_RESIDENT) {
			st.cached_surfaces++;
		} else if (E.value->state == STATE_READING) {
			st.pending_surfaces++;
		} else if (E.value->state == STATE_BUILDING) {
			st.pending_surfaces++;
			st.building_surfaces++;
		}
	}
	st.active_workers = active_worker_count;
	for (uint32_t s = 0; s < slabs.size(); s++) {
		if (slabs[s].active) {
			st.slab_count++;
			st.logical_vram_bytes += slabs[s].logical_bytes;
			st.slab_vram_bytes += slabs[s].allocated_bytes;
		}
	}
	st.evicted_surfaces_total = evicted_surfaces_total;
	if (RD *rd = RD::get_singleton()) {
		st.pressure_state = rd->get_memory_budget_status().pressure;
	}
	return st;
}

} // namespace RendererRD
