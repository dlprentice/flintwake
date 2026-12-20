/**************************************************************************/
/*  agent_replay.h                                                        */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "agent_journal.h"

#include "core/input/input_enums.h"
#include "core/math/vector2.h"
#include "core/math/vector2i.h"
#include "core/os/keyboard.h"
#include "core/string/ustring.h"
#include "core/templates/pair.h"
#include "core/templates/vector.h"
#include "core/variant/array.h"
#include "core/variant/dictionary.h"

#include <cstdint>

class AgentBridge;
class Node;
class SceneTree;

struct AgentInputBaseline {
	static constexpr int MAX_GAMEPADS = 16;
	static constexpr int MAX_HELD_KEYS = 64;
	static constexpr int MAX_HELD_ACTIONS = 64;

	struct GamepadState {
		bool connected = false;
		String name;
		String guid;
		uint32_t buttons_mask = 0;
		float axes[int(JoyAxis::MAX)] = {};
	};

	bool has_mouse_pos = false;
	Vector2 last_mouse_pos;
	BitField<MouseButtonMask> mouse_button_mask = {};
	Size2i window_size;
	bool focused = true;
	Vector<Pair<Key, Key>> held_keys;
	Vector<String> held_actions;
	GamepadState gamepads[MAX_GAMEPADS];

	Dictionary to_json() const;
	static bool from_json(const Dictionary &p_dict, AgentInputBaseline &r_out, String &r_err);
};

struct AgentTapeEvent {
	uint64_t step = 0;
	uint64_t seq = 0;
	uint64_t sim_usec = 0;
	Dictionary args;
};

struct AgentTapeBookmark {
	String id;
	String label;
	String snapshot_id;
	String snapshot_sha256;
	String tape_id;
	uint64_t tape_step = 0;
	uint64_t next_event_index = 0;
	uint64_t physics_observed_event_index = 0;
	uint64_t steps_since_load = 0;
	uint64_t sim_ticks_usec = 0;
	uint64_t physics_frames = 0;
	uint64_t physics_phase = 0;
	uint64_t scene_revision = 0;
	uint64_t input_revision = 0;
	int unowned_skipped = 0;
	AgentInputBaseline baseline;
};

class AgentReplay {
private:
	static constexpr uint64_t MAX_TAPE_EVENTS = 100000;
	static constexpr uint64_t MAX_DURATION_STEPS = 10000000;
	static constexpr uint64_t MAX_RECORDING_EST_BYTES = 14 * 1024 * 1024;
	static constexpr int MAX_BOOKMARKS = 64;

	bool recording = false;
	bool playing = false;
	bool completed = false;
	bool baseline_applied_by_rewind = false;
	bool live_input_matches_cursor = false;
	bool has_unobserved_physics_input_edge = false;
	bool tape_aligned = false;
	bool pending_phase_sync = false;
	uint64_t pending_phase_target = 0;
	String last_playback_error;

	String tape_id;
	String scene_file_path;
	uint64_t tape_seq_counter = 0;
	uint64_t bookmark_seq_counter = 0;
	uint64_t event_seq_counter = 0;
	uint64_t live_input_revision = 0;
	uint64_t pending_unflushed_inputs = 0;
	uint64_t running_est_bytes = 0;

	uint64_t record_cursor = 0;
	uint64_t record_start_sim_usec = 0;
	uint64_t record_start_physics_frames = 0;
	uint64_t record_physics_observed_event_index = 0;
	uint64_t recorded_physics_steps = 0;

	uint64_t play_cursor = 0;
	uint64_t play_next_event_index = 0;
	uint64_t play_physics_observed_event_index = 0;
	uint64_t play_start_physics_frames = 0;
	uint64_t observed_physics_steps = 0;
	uint64_t pre_step_physics_frames = 0;

	uint64_t duration_steps = 0;
	int64_t recorded_fixed_fps = 0;
	int64_t recorded_physics_tps = 60;
	Size2i initial_window_size;
	AgentInputBaseline initial_baseline;

	AgentInputBaseline live_input;
	Vector<AgentTapeEvent> events;
	Vector<AgentTapeBookmark> bookmarks;
	Vector<AgentTapeBookmark> pending_pre_bookmarks;

	static bool validate_and_canonicalize_input(const Dictionary &p_args, Dictionary &r_canon, String &r_err);
	static void apply_canonical_event_to_baseline(AgentInputBaseline &r_base, const Dictionary &p_canon);
	static int64_t detect_configured_fixed_fps();
	static uint64_t compute_current_physics_phase(int64_t p_fixed_fps, int64_t p_physics_tps);
	void dispatch_canonical_input(SceneTree *p_tree, const Dictionary &p_canon, Dictionary &r_out, bool &r_is_error);
	void note_dispatched_input_kind(const Dictionary &p_canon);
	void restore_full_input_baseline(SceneTree *p_tree, const AgentInputBaseline &p_target);
	void capture_live_window_and_focus();
	void finalize_recording();
	String allocate_unique_bookmark_id();
	bool is_bookmark_id_used(const String &p_id) const;
	bool find_bookmark(const String &p_query, AgentTapeBookmark &r_bm, String &r_err) const;
	uint64_t lower_bound_event_index(const Vector<AgentTapeEvent> &p_events, uint64_t p_step) const;
	uint64_t upper_bound_event_index(const Vector<AgentTapeEvent> &p_events, uint64_t p_step) const;
	Dictionary build_status_dict() const;
	Array build_bookmarks_array() const;

public:
	void reset();

	bool is_recording() const { return recording; }
	bool is_playing() const { return playing; }
	bool is_active_session() const { return recording || playing; }

	// Shared canonical input_inject implementation (external MCP calls & internal replay).
	Dictionary execute_input_inject(SceneTree *p_tree, const Dictionary &p_args, bool p_external_call, bool &r_is_error);

	// Records a resize initiated by capture_frame(width, height) while recording; rejects if playing.
	bool on_capture_resize(int p_width, int p_height, String &r_err);

	// Non-rewind replay_tape operations (record_start, record_stop, save, load, play, play_stop, status, bookmark).
	Dictionary execute_replay_tape(AgentBridge *p_bridge, SceneTree *p_tree, const Dictionary &p_args, bool &r_is_error);

	// Async rewind helpers coordinated with AgentBridge KIND_SCENE_SWAP.
	bool prepare_rewind(AgentJournal *p_journal, const Dictionary &p_args, Node *&r_new_scene, AgentSnapshotRecord &r_snap, AgentSnapshotPhysicsState &r_phys_state, AgentTapeBookmark &r_bm, String &r_err);
	void apply_rewind_pre_swap(SceneTree *p_tree, const AgentTapeBookmark &p_bm);
	void commit_rewind_post_swap(SceneTree *p_tree, const AgentTapeBookmark &p_bm, Dictionary &r_out);

	// Frame-boundary hooks invoked by AgentBridge.
	void on_pre_simulation_step(SceneTree *p_tree);
	void on_post_simulation_step();
	void on_external_scene_swap();
	void on_scene_mutated();
	bool consume_pending_physics_phase_sync(uint64_t &r_target_phase);
};
