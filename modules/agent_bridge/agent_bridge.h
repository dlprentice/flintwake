/**************************************************************************/
/*  agent_bridge.h                                                        */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "agent_render_inspect.h"
#include "agent_replay.h"

#include "core/error/error_list.h"
#include "core/io/image.h"
#include "core/object/object_id.h"
#include "core/string/ustring.h"
#include "core/variant/dictionary.h"

#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <functional>
#include <mutex>
#include <string>
#include <vector>

class SceneTree;
class AgentJournal;
class McpSocketServer;

// Frozen internal artifact structure for Milestone 1C visual_diff (NVlabs/flip) integration.
struct AgentCaptureArtifact {
	String id;
	Ref<Image> image;
	String pixel_sha256;
	String file_path;
	int width = 0;
	int height = 0;
	uint64_t frame = 0;
	uint64_t sim_ticks_usec = 0;
	uint64_t scene_revision = 0;
};

struct AgentPendingRequest {
	uint64_t client_id = 0;
	uint64_t client_gen = 0;
	std::string id_json; // Exact serialized JSON-RPC id (integer or string).
	String tool_name;
	Dictionary arguments;
};

struct AgentFramePacingSample {
	uint64_t frame_index = 0;
	uint64_t start_usec = 0;
	uint64_t end_usec = 0;
	uint64_t work_usec = 0;
};

struct AgentInFlightStep {
	bool active = false;
	enum Kind {
		KIND_STEP_FRAMES,
		KIND_CAPTURE_FRAME,
		KIND_SCENE_SWAP,
		KIND_PIXEL_PROBE,
		KIND_RENDER_INSPECT,
	} kind = KIND_STEP_FRAMES;
	uint64_t client_id = 0;
	uint64_t client_gen = 0;
	std::string id_json;
	uint32_t remaining_frames = 0;
	uint64_t start_process_frame = 0;
	uint64_t start_physics_frame = 0;
	uint64_t start_time_usec = 0;
	Dictionary arguments;
	// For KIND_SCENE_SWAP:
	ObjectID expected_scene_id;
	uint64_t restore_steps_since_load = 0;
	uint64_t restore_physics_steps_since_load = 0;
	bool restore_physics_query_sync_pending = false;
	Dictionary extra_meta;
	bool is_replay_rewind = false;
	AgentTapeBookmark rewind_bookmark;
	AgentSnapshotPhysicsState restore_physics_state;
	// For KIND_RENDER_INSPECT:
	AgentRenderInspectState inspect_state;
};

using AgentLintProvider = std::function<Dictionary(SceneTree *, const Dictionary &)>;
using AgentDiffProvider = std::function<Dictionary(const Ref<Image> &, const Ref<Image> &, const Dictionary &)>;

class AgentBridge {
private:
	static constexpr size_t MAX_PENDING_REQUESTS = 64;
	static constexpr size_t MAX_CAPTURE_ARTIFACTS = 16;
	static constexpr size_t MAX_CAPTURE_CACHE_BYTES = 128 * 1024 * 1024;
	static constexpr size_t MAX_PACING_SAMPLES = 300;

	std::atomic<bool> configured{ false };
	std::atomic<bool> started{ false };
	std::atomic<bool> startup_failed{ false };
	std::atomic<bool> io_exited_unexpectedly{ false };
	bool paused_mode = false;
	String socket_path;
	String journal_dir;

	std::mutex queue_mutex;
	std::condition_variable queue_cv;
	std::deque<AgentPendingRequest> pending_queue;
	bool shutting_down = false;

	AgentInFlightStep inflight;
	uint64_t scene_revision = 1;
	uint64_t last_drawn_scene_revision = 0;
	uint64_t steps_since_load = 0;
	uint64_t physics_steps_since_load = 0;
	bool physics_query_sync_pending = false;
	bool did_draw_this_frame = false;
	ObjectID pre_draw_scene_root_id;
	ObjectID last_scene_root_id;
	uint64_t artifact_seq = 0;
	std::deque<AgentFramePacingSample> pacing_ring;
	uint64_t current_frame_start_usec = 0;
	bool current_frame_started = false;

	std::mutex artifact_mutex;
	std::deque<AgentCaptureArtifact> capture_lru;
	size_t capture_lru_bytes = 0;

	AgentLintProvider lint_provider;
	AgentDiffProvider diff_provider;

	AgentJournal *journal = nullptr;
	AgentReplay *replay = nullptr;
	McpSocketServer *socket_server = nullptr;

	void send_tool_result(uint64_t p_client_id, uint64_t p_client_gen, const std::string &p_id_json, const Dictionary &p_payload, bool p_is_error, const String &p_inline_png_b64 = String());
	void send_rpc_error(uint64_t p_client_id, uint64_t p_client_gen, const std::string &p_id_json, int p_code, const String &p_message);
	void execute_main_thread_request(SceneTree *p_tree, const AgentPendingRequest &p_req);
	bool sync_current_scene_root(SceneTree *p_tree, bool p_post_draw = false);
	void prepare_simulation_frame(SceneTree *p_tree);
	void finish_inflight_step(SceneTree *p_tree, bool p_drew_current_scene);
	Dictionary perform_viewport_capture(SceneTree *p_tree, const Dictionary &p_args, uint64_t p_start_usec, String &r_inline_png_b64, bool &r_is_error);

public:
	static AgentBridge *get_singleton();

	Error configure_cli(const String &p_mcp_socket, bool p_mcp_paused, const String &p_journal_dir);
	void initialize_module();
	void shutdown();

	bool is_active() const { return configured.load(std::memory_order_acquire); }
	bool is_scene_swap_iteration() const { return inflight.active && inflight.kind == AgentInFlightStep::KIND_SCENE_SWAP; }
	bool has_startup_error() const { return startup_failed.load(std::memory_order_acquire); }
	bool is_paused_mode() const { return paused_mode; }
	bool wants_empty_scene() const { return configured.load(std::memory_order_acquire); }

	// Enqueued by McpSocketServer I/O thread; returns false if busy/shutting down.
	bool enqueue_tool_call(AgentPendingRequest &&p_req, int &r_err_code, String &r_err_msg);
	void notify_io_thread_exited();

	// Called from Main::iteration() (main thread only, guarded against re-entrancy).
	bool on_pre_iteration();
	void on_pre_draw();
	void on_post_draw();

	// Scene revision & step tracking.
	uint64_t get_scene_revision() const { return scene_revision; }
	uint64_t get_last_drawn_scene_revision() const { return last_drawn_scene_revision; }
	void bump_scene_revision() { scene_revision++; }
	void mark_scene_drawn() { last_drawn_scene_revision = scene_revision; }
	uint64_t get_steps_since_load() const { return steps_since_load; }
	void set_steps_since_load(uint64_t p_steps) { steps_since_load = p_steps; }
	uint64_t get_physics_steps_since_load() const { return physics_steps_since_load; }
	void set_physics_steps_since_load(uint64_t p_steps) { physics_steps_since_load = p_steps; }
	bool is_physics_query_sync_pending() const { return physics_query_sync_pending; }
	void set_physics_query_sync_pending(bool p_pending) { physics_query_sync_pending = p_pending; }
	void on_active_physics_flush_queries() { physics_query_sync_pending = false; }
	void on_active_physics_step(SceneTree *p_tree);
	void reset_steps_since_load() {
		steps_since_load = 0;
		physics_steps_since_load = 0;
		physics_query_sync_pending = false;
	}
	Dictionary get_frame_pacing_stats() const;

	// Frozen Milestone 1C extension seams.
	AgentCaptureArtifact store_capture_artifact(const Ref<Image> &p_image, const String &p_pixel_sha256, const String &p_file_path, uint64_t p_frame, uint64_t p_sim_ticks_usec);
	bool get_capture_artifact(const String &p_id, AgentCaptureArtifact &r_out);
	void register_lint_provider(AgentLintProvider p_provider) { lint_provider = p_provider; }
	void register_diff_provider(AgentDiffProvider p_provider) { diff_provider = p_provider; }
	const AgentLintProvider &get_lint_provider() const { return lint_provider; }
	const AgentDiffProvider &get_diff_provider() const { return diff_provider; }
	AgentJournal *get_journal() const { return journal; }
	AgentReplay *get_replay() const { return replay; }

	AgentBridge();
	~AgentBridge();
};
