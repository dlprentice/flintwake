/**************************************************************************/
/*  agent_journal.h                                                       */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "agent_scene_edits.h"

#include "core/error/error_list.h"
#include "core/string/ustring.h"
#include "core/variant/array.h"
#include "core/variant/dictionary.h"
#include "core/variant/variant.h"

#include <cstdint>

class Node;
class SceneTree;

enum AgentPathMode {
	AGENT_PATH_READ_SCENE,
	AGENT_PATH_WRITE_SCENE,
	AGENT_PATH_READ_RESOURCE,
	AGENT_PATH_WRITE_CAPTURE,
};

struct AgentSnapshotPhysicsBody {
	String rel_path;
	bool is_3d = true;
	real_t vals[18] = {}; // 3D: 12 xform + 3 lin + 3 ang; 2D: 6 xform + 2 lin + 1 ang.
	bool sleeping = false;
};

struct AgentSnapshotPhysicsState {
	bool has_sidecar = false;
	Vector<AgentSnapshotPhysicsBody> bodies;
};

struct AgentSnapshotRecord {
	String snapshot_id;
	String label;
	String scene_file_path;
	String snapshot_file;
	String sha256;
	String physics_sha256;
	uint64_t frame = 0;
	uint64_t sim_ticks_usec = 0;
	uint64_t steps_since_load = 0;
	uint64_t physics_steps_since_load = 0;
	bool physics_query_sync_pending = false;
	int node_count = 0;
	int unowned_skipped = 0;
	AgentSceneHistory history; // Unknown for snapshots of an earlier process.
};

class AgentJournal {
private:
	String root_dir;
	String snapshots_dir;
	String captures_dir;
	String tapes_dir;
	uint64_t captures_device = 0;
	uint64_t captures_inode = 0;
	uint64_t tapes_device = 0;
	uint64_t tapes_inode = 0;
	String journal_jsonl_path;
	uint64_t seq_counter = 0;
	bool initialized = false;
	Vector<AgentSnapshotRecord> snapshots;
	AgentSceneEdits scene_edits;

	bool is_protected_write_path(const String &p_res_or_rel) const;
	Error append_journal_entry(const Dictionary &p_entry);
	void load_existing_journal();

public:
	Error initialize(const String &p_override_dir);
	AgentSceneEdits &get_scene_edits() { return scene_edits; }
	bool is_initialized() const { return initialized; }

	String get_root_dir() const { return root_dir; }
	String get_captures_dir() const { return captures_dir; }
	String get_tapes_dir() const { return tapes_dir; }

	// Path confinement helper: allows only res://, user://, or journal root; rejects '..' & symlinks.
	Error resolve_path(const String &p_raw, AgentPathMode p_mode, String &r_global_path, String &r_err) const;
	Error lookup_capture_path(const String &p_name, String &r_path, String &r_err) const;
	Error read_capture_png(const String &p_name, PackedByteArray &r_data, String &r_err) const;
	Error write_tape_json(const String &p_name, const String &p_json, bool p_overwrite, String &r_path, String &r_sha256, String &r_err) const;
	Error read_tape_json(const String &p_name, String &r_json, String &r_sha256, String &r_err) const;
	Error resolve_confined_res_file(const String &p_raw, String &r_res_path, String &r_global_path, String &r_err) const;
	Error resolve_and_create_sweep_dir(const String &p_raw_dir, String &r_global_dir, String &r_display_dir, uint64_t &r_dev, uint64_t &r_ino, String &r_err) const;
	static Error write_bytes_in_pinned_dir(const String &p_dir_path, uint64_t p_expected_dev, uint64_t p_expected_ino, const String &p_bare_filename, const uint8_t *p_data, size_t p_size, String &r_err, uint32_t p_mode = 0600);
	bool has_snapshot(const String &p_snapshot_id, String *r_sha256 = nullptr, uint64_t *r_steps_since_load = nullptr) const;

	// Atomic file write via O_CREAT|O_EXCL|O_NOFOLLOW temp + fsync + rename + parent dir fsync.
	static Error write_bytes_atomic(const String &p_global_path, const uint8_t *p_data, size_t p_size, String &r_err, uint32_t p_mode = 0600, const String *p_expected_digest = nullptr);
	static String sha256_hex(const uint8_t *p_data, size_t p_size);

	Error log_mutation(const String &p_op, const Dictionary &p_details);

	Error snapshot_create(SceneTree *p_tree, const String &p_label, uint64_t p_steps_since_load, uint64_t p_physics_steps_since_load, bool p_physics_query_sync_pending, Dictionary &r_out, String &r_err);
	Error snapshot_prepare_restore(const String &p_snapshot_id, Node *&r_restored_node, AgentSnapshotRecord &r_rec, AgentSnapshotPhysicsState &r_phys_state, String &r_err);
	Error snapshot_apply_post_swap(SceneTree *p_tree, Node *p_scene_root, const AgentSnapshotPhysicsState &p_phys_state, bool p_queue_publish, String &r_err);
	static void clear_pending_physics_publishes();
	static void flush_pending_physics_publishes();
	Array list_snapshots() const;
	// What a restored scene doesn't get back, or nothing.
	static Dictionary describe_not_restored(SceneTree *p_tree, Node *p_scene_root);

	// Writes the scene as it was loaded with the edits made through the tools, or the running scene if `p_live` is true or it has
	// no file. `p_force` allows losing edits that only touch nodes of the running scene.
	Error scene_save(SceneTree *p_tree, const String &p_target_path, bool p_force, bool p_live, uint64_t p_steps_since_load, Dictionary &r_out, String &r_err);
	Error scene_prepare_load(const String &p_scene_path, Node *&r_loaded_node, String &r_resolved_res_path, String &r_err);
};
