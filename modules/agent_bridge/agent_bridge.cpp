/**************************************************************************/
/*  agent_bridge.cpp                                                      */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_bridge.h"

#include "agent_bridge_hooks.h"
#include "agent_commands.h"
#include "agent_flip_diff.h"
#include "agent_journal.h"
#include "agent_lint_3d.h"
#include "agent_render_inspect.h"
#include "agent_render_probe.h"
#include "agent_replay.h"
#include "agent_shader_validate.h"
#include "agent_skills.h"
#include "mcp_socket_server.h"

#include "core/config/engine.h"
#include "core/crypto/crypto_core.h"
#include "core/error/error_pipe.h"
#include "core/input/input.h"
#include "core/io/json.h"
#include "core/object/object.h"
#include "core/os/os.h"
#include "main/main.h"
#include "scene/main/node.h"
#include "scene/main/scene_tree.h"
#include "scene/main/window.h"
#include "servers/audio/audio_server.h"
#include "servers/display/display_server.h"
#include "servers/rendering/rendering_server.h"

#include <algorithm>
#include <chrono>
#include <cmath>

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
#include <unistd.h>

#include <atomic>
#include <csignal>
#include <ctime>
#endif

namespace {

// The new scene didn't come. The old one stays, and so do its errors, without those of the new one.
void keep_shader_errors(uint64_t p_old) {
	ErrorPipe::reset_active_shader_errors();
	ErrorPipe::add_active_shader_errors(p_old);
}

thread_local int g_iter_depth = 0;

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
volatile sig_atomic_t g_signal_exit_requested = 0; // The signal that asked for the exit.
volatile sig_atomic_t g_exit_under_way = 0; // The main loop is shutting down, for a signal or for any other reason.
std::atomic<int64_t> g_signal_exit_time_ms{ 0 };

// How long the main loop gets to notice the request, in case a script never returns.
constexpr unsigned int SIGNAL_EXIT_TIMEOUT_SEC = 10;
// `timeout` signals the process and then its whole group, so one request often arrives twice.
constexpr int64_t SIGNAL_REPEAT_IGNORE_MS = 1000;

// Only calls functions that are safe in a signal handler.
void agent_bridge_signal_handler(int p_sig) {
	if (g_exit_under_way) {
		return; // A clean exit can take as long as it needs, for example to save.
	}
	struct timespec now = {};
	::clock_gettime(CLOCK_MONOTONIC, &now);
	const int64_t now_ms = int64_t(now.tv_sec) * 1000 + now.tv_nsec / 1000000;

	if (!g_signal_exit_requested) {
		if (p_sig != SIGALRM) {
			g_signal_exit_time_ms.store(now_ms, std::memory_order_relaxed);
			g_signal_exit_requested = p_sig;
			::alarm(SIGNAL_EXIT_TIMEOUT_SEC);
		}
	} else if (p_sig == SIGALRM || now_ms - g_signal_exit_time_ms.load(std::memory_order_relaxed) >= SIGNAL_REPEAT_IGNORE_MS) {
		// Out of time, or asked again. End the process the way the signal would have without this handler.
		const int sig = p_sig == SIGALRM ? int(g_signal_exit_requested) : p_sig;
		::signal(sig, SIG_DFL);
		::raise(sig);
	}
}

void install_termination_handlers() {
	struct sigaction sa = {};
	sa.sa_handler = agent_bridge_signal_handler;
	sigemptyset(&sa.sa_mask);
	sa.sa_flags = 0;
	::sigaction(SIGTERM, &sa, nullptr);
	::sigaction(SIGINT, &sa, nullptr);
	::sigaction(SIGALRM, &sa, nullptr);
}
#endif

struct ScopedIterDepth {
	ScopedIterDepth() { g_iter_depth++; }
	~ScopedIterDepth() { g_iter_depth--; }
};

bool read_strict_bool_arg(const Dictionary &p_args, const char *p_key, bool p_default, bool &r_val, String &r_err) {
	if (!p_args.has(p_key)) {
		r_val = p_default;
		return true;
	}
	Variant v = p_args[p_key];
	if (v.get_type() != Variant::BOOL) {
		r_err = vformat("argument '%s' must be a boolean", p_key);
		return false;
	}
	r_val = bool(v);
	return true;
}

bool read_strict_int_arg(const Dictionary &p_args, const char *p_key, int64_t p_default, int64_t p_min, int64_t p_max, int64_t &r_val, String &r_err) {
	if (!p_args.has(p_key)) {
		r_val = p_default;
		return true;
	}
	Variant v = p_args[p_key];
	int64_t iv = 0;
	if (v.get_type() == Variant::INT) {
		iv = int64_t(v);
	} else if (v.get_type() == Variant::FLOAT) {
		double d = double(v);
		if (!std::isfinite(d) || std::floor(d) != d || d < -9007199254740991.0 || d > 9007199254740991.0) {
			r_err = vformat("argument '%s' must be a finite integer", p_key);
			return false;
		}
		iv = static_cast<int64_t>(d);
	} else {
		r_err = vformat("argument '%s' must be an integer", p_key);
		return false;
	}
	if (iv < p_min || iv > p_max) {
		r_err = vformat("argument '%s' (%d) out of range [%d..%d]", p_key, iv, p_min, p_max);
		return false;
	}
	r_val = iv;
	return true;
}

std::string build_rpc_error_str(const std::string &p_id_json, int p_code, const String &p_msg) {
	String quoted = JSON::stringify(Variant(p_msg), "", false);
	CharString utf8 = quoted.utf8();
	std::string out = "{\"jsonrpc\":\"2.0\",\"id\":";
	out += p_id_json;
	out += ",\"error\":{\"code\":";
	out += std::to_string(p_code);
	out += ",\"message\":";
	out.append(utf8.get_data(), static_cast<size_t>(utf8.length()));
	out += "}}\n";
	return out;
}

std::string build_mcp_tool_reply(const std::string &p_id_json, const Dictionary &p_payload, bool p_is_error, const String &p_inline_png_b64) {
	Array content;
	Dictionary text_item;
	text_item["type"] = "text";
	text_item["text"] = JSON::stringify(p_payload, "", false);
	content.push_back(text_item);

	if (!p_inline_png_b64.is_empty()) {
		Dictionary img_item;
		img_item["type"] = "image";
		img_item["data"] = p_inline_png_b64;
		img_item["mimeType"] = "image/png";
		content.push_back(img_item);
	}

	Dictionary result;
	result["content"] = content;
	result["isError"] = p_is_error;

	String res_str = JSON::stringify(result, "", false);
	CharString utf8 = res_str.utf8();
	std::string out = "{\"jsonrpc\":\"2.0\",\"id\":";
	out += p_id_json;
	out += ",\"result\":";
	out.append(utf8.get_data(), static_cast<size_t>(utf8.length()));
	out += "}\n";
	return out;
}

} // namespace

AgentBridge *AgentBridge::get_singleton() {
	static AgentBridge instance;
	return &instance;
}

AgentBridge::AgentBridge() = default;

AgentBridge::~AgentBridge() {
	shutdown();
}

Error AgentBridge::configure_cli(const String &p_mcp_socket, bool p_mcp_paused, const String &p_journal_dir) {
	if (p_mcp_socket.is_empty()) {
		return ERR_INVALID_PARAMETER;
	}
#if !defined(UNIX_ENABLED) || !defined(THREADS_ENABLED) || defined(WEB_ENABLED)
	(void)p_mcp_paused;
	(void)p_journal_dir;
	OS::get_singleton()->print("Error: --mcp-socket requires a Unix-domain socket host (UNIX_ENABLED && THREADS_ENABLED).\n");
	return ERR_UNAVAILABLE;
#else
	socket_path = p_mcp_socket;
	paused_mode = p_mcp_paused;
	journal_dir = p_journal_dir;
	startup_failed.store(false, std::memory_order_release);
	io_exited_unexpectedly.store(false, std::memory_order_release);
	configured.store(true, std::memory_order_release);
	SceneTree::scene_instantiated_func = AgentBridgeHooks::on_scene_instantiated;
	ErrorPipe::set_ring_enabled(true);
	return OK;
#endif
}

void AgentBridge::initialize_module() {
	if (!configured.load(std::memory_order_acquire) || started.load(std::memory_order_acquire)) {
		return;
	}
	if (Engine::get_singleton() && (Engine::get_singleton()->is_editor_hint() || Engine::get_singleton()->is_project_manager_hint())) {
		ERR_PRINT("AgentBridge: --mcp-socket cannot run in editor or project manager mode.");
		startup_failed.store(true, std::memory_order_release);
		return;
	}

	{
		std::lock_guard<std::mutex> lock(queue_mutex);
		shutting_down = false;
	}

	if (!journal) {
		journal = memnew(AgentJournal);
	}
	Error j_err = journal->initialize(journal_dir);
	if (j_err != OK) {
		ERR_PRINT("AgentBridge: failed to initialize durable journal; aborting startup.");
		memdelete(journal);
		journal = nullptr;
		startup_failed.store(true, std::memory_order_release);
		return;
	}

	AgentBridge::get_singleton()->register_lint_provider(AgentLint3D::lint);
	AgentBridge::get_singleton()->register_diff_provider(AgentFlipDiff::compare);

	if (!replay) {
		replay = memnew(AgentReplay);
	}

	// Publish started = true BEFORE spawning I/O thread so early client calls never race.
	started.store(true, std::memory_order_release);

	if (!socket_server) {
		socket_server = memnew(McpSocketServer);
	}
	Error s_err = socket_server->start(this, socket_path);
	if (s_err != OK) {
		ERR_PRINT(vformat("AgentBridge: failed to start MCP Unix socket at '%s' (err=%d); aborting startup.", socket_path, s_err));
		started.store(false, std::memory_order_release);
		memdelete(socket_server);
		socket_server = nullptr;
		if (replay) {
			replay->reset();
			memdelete(replay);
			replay = nullptr;
		}
		memdelete(journal);
		journal = nullptr;
		startup_failed.store(true, std::memory_order_release);
		return;
	}

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	g_signal_exit_requested = 0;
	g_exit_under_way = 0;
	install_termination_handlers();
#endif
}

void AgentBridge::shutdown() {
	if (!started.load(std::memory_order_acquire) && !configured.load(std::memory_order_acquire) && !socket_server && !journal && !replay) {
		return;
	}

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	g_exit_under_way = 1;
	::alarm(0);
#endif

	std::deque<AgentPendingRequest> abandoned;
	{
		std::lock_guard<std::mutex> lock(queue_mutex);
		shutting_down = true;
		started.store(false, std::memory_order_release);
		abandoned.swap(pending_queue);
	}
	queue_cv.notify_all();

	if (socket_server) {
		if (inflight.active) {
			send_rpc_error(inflight.client_id, inflight.client_gen, inflight.id_json, -32000, "engine_exiting");
			inflight.active = false;
		}
		for (const AgentPendingRequest &req : abandoned) {
			send_rpc_error(req.client_id, req.client_gen, req.id_json, -32000, "engine_exiting");
		}
		socket_server->stop();
		memdelete(socket_server);
		socket_server = nullptr;
	}

	// Clear Godot Variant containers and providers BEFORE core teardown / static destructors.
	inflight.arguments.clear();
	inflight.extra_meta.clear();
	inflight.rewind_bookmark = AgentTapeBookmark();
	inflight.restore_physics_state = AgentSnapshotPhysicsState();
	inflight.is_replay_rewind = false;
	lint_provider = nullptr;
	diff_provider = nullptr;
	pacing_ring.clear();
	current_frame_started = false;
	physics_query_sync_pending = false;
	did_draw_this_frame = false;
	pre_draw_scene_root_id = ObjectID();
	last_scene_root_id = ObjectID();
	AgentRenderInspect::reset();
	AgentRenderProbe::reset_measurement_cache();
	AgentJournal::clear_pending_physics_publishes();

	if (replay) {
		replay->reset();
		memdelete(replay);
		replay = nullptr;
	}

	{
		std::lock_guard<std::mutex> lock(artifact_mutex);
		capture_lru.clear();
		capture_lru_bytes = 0;
	}

	if (journal) {
		memdelete(journal);
		journal = nullptr;
	}

	ErrorPipe::set_ring_enabled(false);
	configured.store(false, std::memory_order_release);
}

void AgentBridge::notify_io_thread_exited() {
	io_exited_unexpectedly.store(true, std::memory_order_release);
	queue_cv.notify_all();
}

bool AgentBridge::enqueue_tool_call(AgentPendingRequest &&p_req, int &r_err_code, String &r_err_msg) {
	std::lock_guard<std::mutex> lock(queue_mutex);
	if (shutting_down || !started.load(std::memory_order_acquire)) {
		r_err_code = -32000;
		r_err_msg = "engine_exiting";
		return false;
	}
	if (pending_queue.size() >= MAX_PENDING_REQUESTS) {
		r_err_code = -32001;
		r_err_msg = "agent_bridge queue busy";
		return false;
	}
	pending_queue.push_back(std::move(p_req));
	queue_cv.notify_one();
	return true;
}

void AgentBridge::send_tool_result(uint64_t p_client_id, uint64_t p_client_gen, const std::string &p_id_json, const Dictionary &p_payload, bool p_is_error, const String &p_inline_png_b64) {
	if (!socket_server) {
		return;
	}
	std::string wire = build_mcp_tool_reply(p_id_json, p_payload, p_is_error, p_inline_png_b64);
	socket_server->post_reply(p_client_id, p_client_gen, p_id_json, std::move(wire));
}

void AgentBridge::send_rpc_error(uint64_t p_client_id, uint64_t p_client_gen, const std::string &p_id_json, int p_code, const String &p_message) {
	if (!socket_server) {
		return;
	}
	std::string wire = build_rpc_error_str(p_id_json, p_code, p_message);
	socket_server->post_reply(p_client_id, p_client_gen, p_id_json, std::move(wire));
}

AgentCaptureArtifact AgentBridge::store_capture_artifact(const Ref<Image> &p_image, const String &p_pixel_sha256, const String &p_file_path, uint64_t p_frame, uint64_t p_sim_ticks_usec) {
	AgentCaptureArtifact art;
	art.id = vformat("cap_%04d_%s", int64_t(++artifact_seq), p_pixel_sha256.substr(0, 10));
	art.image = p_image;
	art.pixel_sha256 = p_pixel_sha256;
	art.file_path = p_file_path;
	art.width = p_image.is_valid() ? p_image->get_width() : 0;
	art.height = p_image.is_valid() ? p_image->get_height() : 0;
	art.frame = p_frame;
	art.sim_ticks_usec = p_sim_ticks_usec;
	art.scene_revision = last_drawn_scene_revision;

	const size_t img_bytes = p_image.is_valid() ? static_cast<size_t>(p_image->get_data_size()) : 0;

	std::lock_guard<std::mutex> lock(artifact_mutex);
	while (!capture_lru.empty() && (capture_lru.size() >= MAX_CAPTURE_ARTIFACTS || capture_lru_bytes + img_bytes > MAX_CAPTURE_CACHE_BYTES)) {
		const AgentCaptureArtifact &evicted = capture_lru.front();
		const size_t ev_bytes = evicted.image.is_valid() ? static_cast<size_t>(evicted.image->get_data_size()) : 0;
		capture_lru_bytes = capture_lru_bytes >= ev_bytes ? (capture_lru_bytes - ev_bytes) : 0;
		capture_lru.pop_front();
	}
	capture_lru.push_back(art);
	capture_lru_bytes += img_bytes;
	return art;
}

bool AgentBridge::get_capture_artifact(const String &p_id, AgentCaptureArtifact &r_out) {
	std::lock_guard<std::mutex> lock(artifact_mutex);
	for (int i = static_cast<int>(capture_lru.size()) - 1; i >= 0; i--) {
		if (capture_lru[static_cast<size_t>(i)].id == p_id) {
			r_out = capture_lru[static_cast<size_t>(i)];
			return true;
		}
	}
	return false;
}

Dictionary AgentBridge::perform_viewport_capture(SceneTree *p_tree, const Dictionary &p_args, uint64_t p_start_usec, String &r_inline_png_b64, bool &r_is_error) {
	Dictionary out;
	r_is_error = false;
	r_inline_png_b64 = String();

	if (!p_tree || !p_tree->get_root()) {
		r_is_error = true;
		out["error"] = "no active SceneTree root viewport";
		return out;
	}
	if (!DisplayServer::get_singleton() || !DisplayServer::get_singleton()->can_any_window_draw()) {
		r_is_error = true;
		out["error"] = "capture_frame requires a rendering display driver (use --display-driver offscreen, not --headless)";
		return out;
	}

	String arg_err;
	bool want_inline = false;
	bool save_png = true;
	if (!read_strict_bool_arg(p_args, "inline", false, want_inline, arg_err) ||
			!read_strict_bool_arg(p_args, "save_png", true, save_png, arg_err)) {
		r_is_error = true;
		out["error"] = arg_err;
		return out;
	}

	RenderingServer::get_singleton()->sync();

	RID vp_rid = p_tree->get_root()->get_viewport_rid();
	RID tex_rid = RenderingServer::get_singleton()->viewport_get_texture(vp_rid);
	if (!tex_rid.is_valid()) {
		r_is_error = true;
		out["error"] = "root viewport texture RID is invalid";
		return out;
	}

	Ref<Image> img = RenderingServer::get_singleton()->texture_2d_get(tex_rid);
	if (img.is_null() || img->is_empty()) {
		r_is_error = true;
		out["error"] = "viewport texture_2d_get returned empty image (dummy rasterizer or no drawn frame yet)";
		return out;
	}

	if (RenderingServer::get_singleton()->viewport_is_using_hdr_2d(vp_rid)) {
		if (RenderingServer::get_singleton()->get_current_rendering_method() != "gl_compatibility" && !RenderingServer::get_singleton()->viewport_is_raw_display_bypass(vp_rid)) {
			img->linear_to_srgb();
		}
		img->convert(Image::FORMAT_RGBA8);
	} else if (img->get_format() != Image::FORMAT_RGBA8 && img->get_format() != Image::FORMAT_RGB8) {
		img->convert(Image::FORMAT_RGBA8);
	}

	PackedByteArray raw_pixels = img->get_data();
	String pixel_hash = AgentJournal::sha256_hex(raw_pixels.ptr(), static_cast<size_t>(raw_pixels.size()));

	String saved_path;
	Vector<uint8_t> png_buf;
	String req_name = p_args.get("name", "");
	bool want_file = save_png && (!req_name.is_empty() || !want_inline);

	String resolved_capture_path;
	if (want_file && journal && journal->is_initialized()) {
		String target_name = req_name;
		if (target_name.is_empty()) {
			target_name = vformat("frame_%06d_%s.png", int64_t(Engine::get_singleton()->get_process_frames()), pixel_hash.substr(0, 8));
		}
		String perr;
		if (journal->resolve_path(target_name, AGENT_PATH_WRITE_CAPTURE, resolved_capture_path, perr) != OK) {
			r_is_error = true;
			out["error"] = perr;
			return out;
		}
	}

	if (want_file || want_inline) {
		png_buf = img->save_png_to_buffer();
		if (png_buf.is_empty()) {
			r_is_error = true;
			out["error"] = "failed to encode PNG buffer";
			return out;
		}
	}

	if (!resolved_capture_path.is_empty()) {
		String perr;
		if (AgentJournal::write_bytes_atomic(resolved_capture_path, png_buf.ptr(), static_cast<size_t>(png_buf.size()), perr, 0600) != OK) {
			r_is_error = true;
			out["error"] = perr;
			return out;
		}
		saved_path = resolved_capture_path;
	}

	if (want_inline && !png_buf.is_empty()) {
		r_inline_png_b64 = CryptoCore::b64_encode_str(png_buf.ptr(), static_cast<int>(png_buf.size()));
	}

	uint64_t frame_now = Engine::get_singleton()->get_process_frames();
	uint64_t sim_now = Engine::get_singleton()->get_sim_clock_ticks_usec();
	AgentCaptureArtifact art = store_capture_artifact(img, pixel_hash, saved_path, frame_now, sim_now);

	uint64_t end_usec = OS::get_singleton()->get_ticks_usec();
	double capture_ms = double(end_usec - p_start_usec) / 1000.0;

	out["artifact_id"] = art.id;
	out["width"] = art.width;
	out["height"] = art.height;
	out["pixel_sha256"] = art.pixel_sha256;
	if (!saved_path.is_empty()) {
		out["path"] = saved_path;
	}
	out["frame"] = int64_t(frame_now);
	out["sim_ticks_usec"] = int64_t(sim_now);
	// Report the scene_revision actually drawn into the captured pixels (never misattribute post-edit step=0 captures).
	out["scene_revision"] = int64_t(art.scene_revision);
	out["stale_revision"] = art.scene_revision != scene_revision;
	out["capture_ms"] = capture_ms;
	const ErrorPipe::Counts err_counts = ErrorPipe::get_counts();
	out["shader_error_count"] = int64_t(err_counts.active_shader_errors);
	out["shader_error_total"] = int64_t(err_counts.shader_errors);
	out["error_count"] = int64_t(err_counts.errors);
	out["render_valid"] = (err_counts.active_shader_errors == 0);
	return out;
}

bool AgentBridge::sync_current_scene_root(SceneTree *p_tree, bool p_post_draw) {
	Node *cur = p_tree ? p_tree->get_current_scene() : nullptr;
	const ObjectID cur_id = cur ? cur->get_instance_id() : ObjectID();
	if (cur_id != last_scene_root_id) {
		if (cur && journal) {
			journal->get_scene_edits().observe(cur, false);
		}
		const bool had_prev = last_scene_root_id.is_valid();
		last_scene_root_id = cur_id;
		if (had_prev || p_post_draw || steps_since_load > 0 || physics_steps_since_load > 0 || physics_query_sync_pending) {
			steps_since_load = 0;
			physics_steps_since_load = 0;
			physics_query_sync_pending = false;
			bump_scene_revision();
			return true;
		}
	}
	return false;
}

void AgentBridge::on_active_physics_step(SceneTree *p_tree) {
	// Detect synchronous current_scene replacement (including null -> valid) before crediting this physics step.
	sync_current_scene_root(p_tree, true);
	physics_steps_since_load++;
	physics_query_sync_pending = true;
}

void AgentBridge::prepare_simulation_frame(SceneTree *p_tree) {
	sync_current_scene_root(p_tree, false);
	if (replay) {
		replay->on_pre_simulation_step(p_tree);
	} else if (Input::get_singleton()) {
		Input::get_singleton()->flush_buffered_events();
	}
}

void AgentBridge::execute_main_thread_request(SceneTree *p_tree, const AgentPendingRequest &p_req) {
	sync_current_scene_root(p_tree, false);
	const String &name = p_req.tool_name;
	uint64_t start_usec = OS::get_singleton()->get_ticks_usec();

	if (name == "step_frames") {
		String err;
		int64_t count = 1;
		if (!read_strict_int_arg(p_req.arguments, "count", 1, 1, 600, count, err)) {
			Dictionary d;
			d["error"] = err;
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, d, true);
			return;
		}
		inflight = AgentInFlightStep();
		inflight.active = true;
		inflight.kind = AgentInFlightStep::KIND_STEP_FRAMES;
		inflight.client_id = p_req.client_id;
		inflight.client_gen = p_req.client_gen;
		inflight.id_json = p_req.id_json;
		inflight.remaining_frames = static_cast<uint32_t>(count);
		inflight.start_process_frame = Engine::get_singleton()->get_process_frames();
		inflight.start_physics_frame = Engine::get_singleton()->get_physics_frames();
		inflight.start_time_usec = start_usec;
		inflight.arguments = p_req.arguments;
		Main::force_redraw();
		return;
	}

	if (name == "capture_frame") {
		String err;
		int64_t step = 1;
		if (!read_strict_int_arg(p_req.arguments, "step", 1, 0, 60, step, err)) {
			Dictionary d;
			d["error"] = err;
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, d, true);
			return;
		}
		const bool has_resize = p_req.arguments.has("width") || p_req.arguments.has("height");
		if (has_resize) {
			if (step == 0) {
				Dictionary d;
				d["error"] = "width/height resize requires step >= 1 so the resized viewport is drawn";
				send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, d, true);
				return;
			}
			int64_t w = 0, h = 0;
			if (!p_req.arguments.has("width") || !p_req.arguments.has("height") ||
					!read_strict_int_arg(p_req.arguments, "width", 0, 1, 8192, w, err) ||
					!read_strict_int_arg(p_req.arguments, "height", 0, 1, 8192, h, err)) {
				Dictionary d;
				d["error"] = err.is_empty() ? "both width and height must be specified (1..8192)" : err;
				send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, d, true);
				return;
			}
			if (replay && !replay->on_capture_resize(int(w), int(h), err)) {
				Dictionary d;
				d["error"] = err;
				send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, d, true);
				return;
			}
			if (DisplayServer::get_singleton()) {
				DisplayServer::get_singleton()->window_set_size(Size2i(int(w), int(h)));
			}
		}
		if (step == 0) {
			String b64;
			bool is_err = false;
			Dictionary payload = perform_viewport_capture(p_tree, p_req.arguments, start_usec, b64, is_err);
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, payload, is_err, b64);
			return;
		}
		inflight = AgentInFlightStep();
		inflight.active = true;
		inflight.kind = AgentInFlightStep::KIND_CAPTURE_FRAME;
		inflight.client_id = p_req.client_id;
		inflight.client_gen = p_req.client_gen;
		inflight.id_json = p_req.id_json;
		inflight.remaining_frames = static_cast<uint32_t>(step);
		inflight.start_process_frame = Engine::get_singleton()->get_process_frames();
		inflight.start_physics_frame = Engine::get_singleton()->get_physics_frames();
		inflight.start_time_usec = start_usec;
		inflight.arguments = p_req.arguments;
		Main::force_redraw();
		return;
	}

	if (name == "render_pixel_probe") {
		String err;
		int64_t step = 0;
		if (!read_strict_int_arg(p_req.arguments, "step", 0, 0, 60, step, err) ||
				!AgentRenderProbe::validate_probe_args(p_tree, p_req.arguments, err)) {
			Dictionary d;
			d["error"] = err;
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, d, true);
			return;
		}
		if (step == 0) {
			bool is_err = false;
			Dictionary payload = AgentRenderProbe::render_pixel_probe(p_tree, p_req.arguments, is_err, scene_revision, last_drawn_scene_revision);
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, payload, is_err);
			return;
		}
		inflight = AgentInFlightStep();
		inflight.active = true;
		inflight.kind = AgentInFlightStep::KIND_PIXEL_PROBE;
		inflight.client_id = p_req.client_id;
		inflight.client_gen = p_req.client_gen;
		inflight.id_json = p_req.id_json;
		inflight.remaining_frames = static_cast<uint32_t>(step);
		inflight.start_process_frame = Engine::get_singleton()->get_process_frames();
		inflight.start_physics_frame = Engine::get_singleton()->get_physics_frames();
		inflight.start_time_usec = start_usec;
		inflight.arguments = p_req.arguments;
		Main::force_redraw();
		return;
	}

	if (name == "render_inspect") {
		String err;
		AgentRenderInspectState state;
		if (!AgentRenderInspect::validate_and_prepare(p_tree, p_req.arguments, state, err)) {
			Dictionary d;
			d["error"] = err;
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, d, true);
			return;
		}
		if (state.step_count == 0) {
			bool is_err = false;
			Dictionary payload = AgentRenderInspect::collect(p_tree, state, is_err);
			payload["elapsed_ms"] = double(OS::get_singleton()->get_ticks_usec() - start_usec) / 1000.0;
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, payload, is_err);
			return;
		}
		inflight = AgentInFlightStep();
		inflight.active = true;
		inflight.kind = AgentInFlightStep::KIND_RENDER_INSPECT;
		inflight.client_id = p_req.client_id;
		inflight.client_gen = p_req.client_gen;
		inflight.id_json = p_req.id_json;
		inflight.remaining_frames = static_cast<uint32_t>(state.step_count);
		inflight.start_process_frame = Engine::get_singleton()->get_process_frames();
		inflight.start_physics_frame = Engine::get_singleton()->get_physics_frames();
		inflight.start_time_usec = start_usec;
		inflight.inspect_state = state;
		Main::force_redraw();
		return;
	}

	if (name == "replay_tape" && p_req.arguments.has("op") && p_req.arguments["op"].get_type() == Variant::STRING &&
			String(p_req.arguments["op"]).strip_edges().to_lower() == "rewind") {
		if (!p_tree || !journal || !replay) {
			Dictionary err;
			err["error"] = "SceneTree, AgentJournal, or AgentReplay unavailable";
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, err, true);
			return;
		}
		Node *new_scene = nullptr;
		AgentSnapshotRecord rec;
		AgentSnapshotPhysicsState phys_state;
		AgentTapeBookmark bm;
		String err_msg;
		// Loading the scene counts its broken shaders, so the count starts again before that.
		const uint64_t old_shader_errors = ErrorPipe::reset_active_shader_errors();
		if (!replay->prepare_rewind(journal, p_req.arguments, new_scene, rec, phys_state, bm, err_msg)) {
			keep_shader_errors(old_shader_errors);
			Dictionary err;
			err["error"] = err_msg;
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, err, true);
			return;
		}
		Error ch_err = p_tree->change_scene_to_node(new_scene);
		if (ch_err != OK) {
			memdelete(new_scene);
			keep_shader_errors(old_shader_errors);
			Dictionary err;
			err["error"] = vformat("change_scene_to_node failed during replay rewind (err=%d)", ch_err);
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, err, true);
			return;
		}
		replay->apply_rewind_pre_swap(p_tree, bm);
		Dictionary meta;
		meta["op"] = "rewind";
		meta["bookmark_id"] = bm.id;
		meta["label"] = bm.label;
		meta["snapshot_id"] = rec.snapshot_id;
		meta["scene_file_path"] = rec.scene_file_path;
		meta["tape_step"] = int64_t(bm.tape_step);
		meta["next_event_index"] = int64_t(bm.next_event_index);
		meta["unowned_skipped"] = bm.unowned_skipped;
		meta["rollback_scope"] = "storage_properties";
		meta["clock_rewound"] = false;

		inflight = AgentInFlightStep();
		inflight.active = true;
		inflight.kind = AgentInFlightStep::KIND_SCENE_SWAP;
		inflight.client_id = p_req.client_id;
		inflight.client_gen = p_req.client_gen;
		inflight.id_json = p_req.id_json;
		inflight.remaining_frames = 1;
		inflight.start_process_frame = Engine::get_singleton()->get_process_frames();
		inflight.start_physics_frame = Engine::get_singleton()->get_physics_frames();
		inflight.start_time_usec = start_usec;
		inflight.expected_scene_id = new_scene->get_instance_id();
		inflight.restore_steps_since_load = rec.steps_since_load;
		inflight.restore_physics_steps_since_load = rec.physics_steps_since_load;
		inflight.restore_physics_query_sync_pending = rec.physics_query_sync_pending;
		inflight.extra_meta = meta;
		inflight.is_replay_rewind = true;
		inflight.rewind_bookmark = bm;
		inflight.restore_physics_state = phys_state;
		Main::force_redraw();
		return;
	}

	if (name == "snapshot_restore" || name == "scene_load") {
		if (replay && replay->is_active_session()) {
			Dictionary err;
			err["error"] = vformat("cannot call %s while replay_tape recording or playback is active (stop session first)", name);
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, err, true);
			return;
		}
		if (!p_tree || !journal) {
			Dictionary err;
			err["error"] = "SceneTree or AgentJournal unavailable";
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, err, true);
			return;
		}
		Node *new_scene = nullptr;
		AgentSnapshotPhysicsState phys_state;
		String err_msg;
		Dictionary meta;
		uint64_t target_steps = 0;
		uint64_t target_phys_steps = 0;
		bool target_phys_sync_pending = false;
		// Reset the per-scene shader-error epoch so repaired scenes or Baku rollbacks can become render_valid again.
		const uint64_t old_shader_errors = ErrorPipe::reset_active_shader_errors();
		const auto fail = [&](const String &p_message) {
			keep_shader_errors(old_shader_errors);
			Dictionary err;
			err["error"] = p_message;
			send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, err, true);
		};
		if (name == "snapshot_restore") {
			String sid = p_req.arguments.get("snapshot_id", "");
			AgentSnapshotRecord rec;
			if (journal->snapshot_prepare_restore(sid, new_scene, rec, phys_state, err_msg) != OK) {
				fail(err_msg);
				return;
			}
			meta["snapshot_id"] = rec.snapshot_id;
			meta["scene_file_path"] = rec.scene_file_path;
			meta["rollback_scope"] = "storage_properties";
			target_steps = rec.steps_since_load;
			target_phys_steps = rec.physics_steps_since_load;
			target_phys_sync_pending = rec.physics_query_sync_pending;
		} else {
			String spath = p_req.arguments.get("path", "");
			String resolved;
			if (journal->scene_prepare_load(spath, new_scene, resolved, err_msg) != OK) {
				fail(err_msg);
				return;
			}
			meta["scene_file_path"] = resolved;
			target_steps = 0;
			target_phys_steps = 0;
			target_phys_sync_pending = false;
		}

		Error ch_err = p_tree->change_scene_to_node(new_scene);
		if (ch_err != OK) {
			memdelete(new_scene);
			fail(vformat("change_scene_to_node failed (err=%d)", ch_err));
			return;
		}

		inflight = AgentInFlightStep();
		inflight.active = true;
		inflight.kind = AgentInFlightStep::KIND_SCENE_SWAP;
		inflight.client_id = p_req.client_id;
		inflight.client_gen = p_req.client_gen;
		inflight.id_json = p_req.id_json;
		inflight.remaining_frames = 1;
		inflight.start_process_frame = Engine::get_singleton()->get_process_frames();
		inflight.start_physics_frame = Engine::get_singleton()->get_physics_frames();
		inflight.start_time_usec = start_usec;
		inflight.expected_scene_id = new_scene->get_instance_id();
		inflight.restore_steps_since_load = target_steps;
		inflight.restore_physics_steps_since_load = target_phys_steps;
		inflight.restore_physics_query_sync_pending = target_phys_sync_pending;
		inflight.extra_meta = meta;
		inflight.restore_physics_state = phys_state;
		Main::force_redraw();
		return;
	}

	bool is_err = false;
	Dictionary payload = AgentCommands::execute_main_thread_tool(this, p_tree, name, p_req.arguments, is_err);
	send_tool_result(p_req.client_id, p_req.client_gen, p_req.id_json, payload, is_err);
}

void AgentBridge::finish_inflight_step(SceneTree *p_tree, bool p_drew_current_scene) {
	AgentInFlightStep done = inflight;
	inflight.active = false;
	uint64_t end_usec = OS::get_singleton()->get_ticks_usec();

	if (done.kind == AgentInFlightStep::KIND_STEP_FRAMES) {
		uint64_t proc_now = Engine::get_singleton()->get_process_frames();
		uint64_t phys_now = Engine::get_singleton()->get_physics_frames();
		Dictionary out;
		out["process_frames_stepped"] = int64_t(proc_now - done.start_process_frame);
		out["physics_steps_executed"] = int64_t(phys_now - done.start_physics_frame);
		out["frame"] = int64_t(proc_now);
		out["sim_ticks_usec"] = int64_t(Engine::get_singleton()->get_sim_clock_ticks_usec());
		out["elapsed_ms"] = double(end_usec - done.start_time_usec) / 1000.0;
		send_tool_result(done.client_id, done.client_gen, done.id_json, out, false);
		return;
	}

	if (done.kind == AgentInFlightStep::KIND_CAPTURE_FRAME) {
		String b64;
		bool is_err = false;
		Dictionary payload = perform_viewport_capture(p_tree, done.arguments, done.start_time_usec, b64, is_err);
		send_tool_result(done.client_id, done.client_gen, done.id_json, payload, is_err, b64);
		return;
	}

	if (done.kind == AgentInFlightStep::KIND_PIXEL_PROBE) {
		bool is_err = false;
		Dictionary payload = AgentRenderProbe::render_pixel_probe(p_tree, done.arguments, is_err, scene_revision, last_drawn_scene_revision);
		payload["elapsed_ms"] = double(end_usec - done.start_time_usec) / 1000.0;
		send_tool_result(done.client_id, done.client_gen, done.id_json, payload, is_err);
		return;
	}

	if (done.kind == AgentInFlightStep::KIND_RENDER_INSPECT) {
		bool is_err = false;
		Dictionary payload = AgentRenderInspect::collect(p_tree, done.inspect_state, is_err);
		payload["elapsed_ms"] = double(end_usec - done.start_time_usec) / 1000.0;
		send_tool_result(done.client_id, done.client_gen, done.id_json, payload, is_err);
		return;
	}

	if (done.kind == AgentInFlightStep::KIND_SCENE_SWAP) {
		// SceneTree::_flush_scene_change() has already freed the outgoing scene (marking its
		// AudioStreamPlayers' voices FADE_OUT_TO_DELETION); flush them immediately and discard
		// queued mix frames across rewind/snapshot_restore/scene_load/error-after-swap paths.
		if (AudioServer *as = AudioServer::get_singleton()) {
			as->fw_flush_stopped_playbacks(true);
		}
		Node *cur = p_tree ? p_tree->get_current_scene() : nullptr;
		if (!cur || cur->get_instance_id() != done.expected_scene_id) {
			AgentJournal::clear_pending_physics_publishes();
			last_scene_root_id = cur ? cur->get_instance_id() : ObjectID();
			reset_steps_since_load();
			bump_scene_revision();
			if (replay) {
				replay->on_external_scene_swap();
			}
			Dictionary err;
			err["error"] = "scene swap did not install expected root (superseded or freed)";
			send_tool_result(done.client_id, done.client_gen, done.id_json, err, true);
			return;
		}
		bump_scene_revision();
		if (p_drew_current_scene) {
			last_drawn_scene_revision = scene_revision;
		}
		last_scene_root_id = cur->get_instance_id();
		set_steps_since_load(done.restore_steps_since_load);
		set_physics_steps_since_load(done.restore_physics_steps_since_load);
		set_physics_query_sync_pending(done.restore_physics_query_sync_pending);
		pacing_ring.clear();
		current_frame_started = false;
		Dictionary out = done.extra_meta.duplicate(false);
		if (journal && journal->is_initialized() && done.restore_physics_state.has_sidecar) {
			String phys_err;
			if (journal->snapshot_apply_post_swap(p_tree, cur, done.restore_physics_state, done.restore_physics_query_sync_pending, phys_err) != OK) {
				AgentJournal::clear_pending_physics_publishes();
				physics_query_sync_pending = false;
				if (replay) {
					replay->on_external_scene_swap();
				}
				Dictionary fail_meta = done.extra_meta.duplicate(false);
				fail_meta["scene_replaced"] = true;
				fail_meta["physics_restore_error"] = phys_err;
				journal->log_mutation("scene_swap_physics_restore_failed", fail_meta);
				Dictionary err;
				err["error"] = "scene was replaced, but post-swap physics restore failed (tape unaligned): " + (phys_err.is_empty() ? String("unknown error") : phys_err);
				err["scene_replaced"] = true;
				send_tool_result(done.client_id, done.client_gen, done.id_json, err, true);
				return;
			}
		} else {
			AgentJournal::clear_pending_physics_publishes();
		}
		if (done.extra_meta.has("snapshot_id")) { // A rewind or snapshot_restore.
			const Dictionary not_restored = AgentJournal::describe_not_restored(p_tree, cur);
			if (!not_restored.is_empty()) {
				out["not_restored"] = not_restored;
			}
		}
		if (replay) {
			if (done.is_replay_rewind) {
				replay->commit_rewind_post_swap(p_tree, done.rewind_bookmark, out);
			} else {
				replay->on_external_scene_swap();
			}
		}
		if (journal && journal->is_initialized()) {
			const char *op_name = done.is_replay_rewind ? "replay_tape_rewind" : (done.extra_meta.has("snapshot_id") ? "snapshot_restore" : "scene_load");
			if (journal->log_mutation(op_name, done.extra_meta) != OK) {
				out["journal_warning"] = vformat("failed to append %s record to durable journal", op_name);
			}
		}
		out["root_name"] = String(cur->get_name());
		out["root_class"] = cur->get_class();
		out["scene_revision"] = int64_t(scene_revision);
		out["elapsed_ms"] = double(end_usec - done.start_time_usec) / 1000.0;
		send_tool_result(done.client_id, done.client_gen, done.id_json, out, false);
	}
}

bool AgentBridge::on_pre_iteration() {
	if (!started.load(std::memory_order_acquire)) {
		return false;
	}
	ScopedIterDepth depth_guard;
	if (g_iter_depth != 1) {
		return false;
	}
	did_draw_this_frame = false;
	pre_draw_scene_root_id = ObjectID();

	SceneTree *tree = SceneTree::get_singleton();

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	if (g_signal_exit_requested) {
		shutdown();
		return true;
	}
#endif
	if (io_exited_unexpectedly.load(std::memory_order_acquire)) {
		shutdown();
		return true;
	}
	if (tree && tree->is_quit_requested()) {
		return false; // Let this final iteration run so SceneTree returns true cleanly.
	}

	if (inflight.active) {
		if (inflight.kind != AgentInFlightStep::KIND_SCENE_SWAP) {
			prepare_simulation_frame(tree);
		}
		Main::force_redraw();
		current_frame_start_usec = OS::get_singleton()->get_ticks_usec();
		current_frame_started = true;
		return false;
	}

	for (;;) {
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
		if (g_signal_exit_requested) {
			shutdown();
			return true;
		}
#endif
		if (io_exited_unexpectedly.load(std::memory_order_acquire)) {
			shutdown();
			return true;
		}

		AgentPendingRequest req;
		bool have_req = false;
		{
			std::unique_lock<std::mutex> lock(queue_mutex);
			if (!pending_queue.empty()) {
				req = std::move(pending_queue.front());
				pending_queue.pop_front();
				have_req = true;
			} else if (paused_mode && !shutting_down) {
				queue_cv.wait_for(lock, std::chrono::milliseconds(50), [this]() {
					return shutting_down || io_exited_unexpectedly.load(std::memory_order_acquire) || !pending_queue.empty();
				});
				if (!pending_queue.empty()) {
					req = std::move(pending_queue.front());
					pending_queue.pop_front();
					have_req = true;
				}
			}
		}

		if (shutting_down) {
			return false;
		}

		if (have_req) {
			execute_main_thread_request(tree, req);
			if (inflight.active) {
				if (inflight.kind != AgentInFlightStep::KIND_SCENE_SWAP) {
					prepare_simulation_frame(tree);
				}
				current_frame_start_usec = OS::get_singleton()->get_ticks_usec();
				current_frame_started = true;
				return false;
			}
			continue;
		}

		if (!paused_mode) {
			prepare_simulation_frame(tree);
			current_frame_start_usec = OS::get_singleton()->get_ticks_usec();
			current_frame_started = true;
			return false;
		}

		// Notice SceneTree::quit() or display close requests cleanly during paused waits.
		if (tree && tree->is_quit_requested()) {
			return false;
		}
	}
}

void AgentBridge::on_pre_draw() {
	if (!started.load(std::memory_order_acquire)) {
		return;
	}
	SceneTree *tree = SceneTree::get_singleton();
	Node *cur = tree ? tree->get_current_scene() : nullptr;
	pre_draw_scene_root_id = cur ? cur->get_instance_id() : ObjectID();
	did_draw_this_frame = true;
}

void AgentBridge::on_post_draw() {
	if (!started.load(std::memory_order_acquire)) {
		return;
	}
	ScopedIterDepth depth_guard;
	if (g_iter_depth != 1) {
		return;
	}

	SceneTree *tree = SceneTree::get_singleton();
	const bool is_scene_swap = inflight.active && inflight.kind == AgentInFlightStep::KIND_SCENE_SWAP;
	if (!is_scene_swap) {
		if (!sync_current_scene_root(tree, true)) {
			steps_since_load++;
		}
		if (replay) {
			replay->on_post_simulation_step();
		}
	}
	Node *cur_post = tree ? tree->get_current_scene() : nullptr;
	const ObjectID post_root_id = cur_post ? cur_post->get_instance_id() : ObjectID();
	const bool drew_current_scene = did_draw_this_frame && (post_root_id == pre_draw_scene_root_id);
	if (drew_current_scene) {
		last_drawn_scene_revision = scene_revision;
	}
	did_draw_this_frame = false;
	pre_draw_scene_root_id = ObjectID();

	const uint64_t now_usec = OS::get_singleton()->get_ticks_usec();
	if (current_frame_started) {
		AgentFramePacingSample sample;
		sample.frame_index = Engine::get_singleton() ? Engine::get_singleton()->get_process_frames() : steps_since_load;
		sample.start_usec = current_frame_start_usec;
		sample.end_usec = now_usec;
		sample.work_usec = (now_usec >= current_frame_start_usec) ? (now_usec - current_frame_start_usec) : 0ULL;
		if (pacing_ring.size() >= MAX_PACING_SAMPLES) {
			pacing_ring.pop_front();
		}
		pacing_ring.push_back(sample);
		current_frame_started = false;
	}

	if (!inflight.active) {
		return;
	}

	if (inflight.remaining_frames > 0) {
		inflight.remaining_frames--;
	}
	if (inflight.remaining_frames == 0) {
		finish_inflight_step(tree, drew_current_scene);
	}
}

Dictionary AgentBridge::get_frame_pacing_stats() const {
	Dictionary out;
	const size_t n = pacing_ring.size();
	out["window_frames"] = int64_t(n);
	out["window_capacity"] = int64_t(MAX_PACING_SAMPLES);
	if (n == 0) {
		out["p50_ms"] = 0.0;
		out["p95_ms"] = 0.0;
		out["p99_ms"] = 0.0;
		out["max_ms"] = 0.0;
		out["mean_ms"] = 0.0;
		out["worst_frame_index"] = int64_t(0);
		out["over_budget_16_7ms_count"] = int64_t(0);
		out["longest_over_budget_streak"] = int64_t(0);
		out["worst_second_frames"] = int64_t(0);
		out["worst_second_start_frame"] = int64_t(0);
		out["pacing_basis"] = "none";
		return out;
	}

	constexpr uint64_t ONE_SEC_USEC = 1000000ULL;
	constexpr uint64_t ONE_SEC_TICKS60 = 60000000ULL; // 1 s in 1/60 us units (exact 60 Hz budget = 1,000,000 ticks).
	std::vector<uint64_t> works_us;
	works_us.reserve(n);
	uint64_t sum_work_us = 0;
	uint64_t max_work_us = 0;
	size_t worst_idx = 0;
	int64_t over_budget = 0;
	int64_t cur_streak = 0;
	int64_t max_streak = 0;
	for (size_t i = 0; i < n; i++) {
		const uint64_t w = pacing_ring[i].work_usec;
		works_us.push_back(w);
		sum_work_us += w;
		if (i == 0 || w > max_work_us) {
			max_work_us = w;
			worst_idx = i;
		}
		if (w * 60ULL > ONE_SEC_USEC) {
			over_budget++;
			cur_streak++;
			if (cur_streak > max_streak) {
				max_streak = cur_streak;
			}
		} else {
			cur_streak = 0;
		}
	}
	std::sort(works_us.begin(), works_us.end());
	auto pct_ms = [&](double p) -> double {
		const size_t rank = static_cast<size_t>(std::ceil(p * double(n)));
		const size_t idx = rank > 0 ? std::min(n - 1, rank - 1) : 0;
		return double(works_us[idx]) / 1000.0;
	};

	out["p50_ms"] = pct_ms(0.50);
	out["p95_ms"] = pct_ms(0.95);
	out["p99_ms"] = pct_ms(0.99);
	out["max_ms"] = double(works_us.back()) / 1000.0;
	out["mean_ms"] = (double(sum_work_us) / double(n)) / 1000.0;
	out["worst_frame_index"] = int64_t(pacing_ring[worst_idx].frame_index);
	out["over_budget_16_7ms_count"] = over_budget;
	out["longest_over_budget_streak"] = max_streak;

	int64_t worst_sec_frames = int64_t(n);
	uint64_t worst_sec_start = pacing_ring.front().frame_index;
	const uint64_t wall_span = (pacing_ring.back().end_usec >= pacing_ring.front().end_usec)
			? (pacing_ring.back().end_usec - pacing_ring.front().end_usec)
			: 0;
	if (!paused_mode && n >= 2 && wall_span >= ONE_SEC_USEC) {
		int64_t min_cnt = INT64_MAX;
		size_t j_left = 0;
		size_t j_right = 0;
		for (size_t i = 0; i < n; i++) {
			const uint64_t t_i = pacing_ring[i].end_usec;
			if (pacing_ring.back().end_usec < t_i + ONE_SEC_USEC) {
				break;
			}
			// Half-open [t_i, t_i + 1s): exact 60 for steady 60 fps.
			while (j_left < n && pacing_ring[j_left].end_usec < t_i + ONE_SEC_USEC) {
				j_left++;
			}
			const int64_t cnt_left = int64_t(j_left - i);
			if (cnt_left < min_cnt) {
				min_cnt = cnt_left;
				worst_sec_start = pacing_ring[i].frame_index;
			}
			// Right-shifted (t_i, t_i + 1s]: catches 0-frame >1s stalls and post-frame valleys.
			if (j_right <= i) {
				j_right = i + 1;
			}
			while (j_right < n && pacing_ring[j_right].end_usec <= t_i + ONE_SEC_USEC) {
				j_right++;
			}
			const int64_t cnt_right = int64_t(j_right - (i + 1));
			if (cnt_right < min_cnt) {
				min_cnt = cnt_right;
				worst_sec_start = pacing_ring[i].frame_index;
			}
		}
		worst_sec_frames = (min_cnt == INT64_MAX) ? int64_t(n) : min_cnt;
		out["pacing_basis"] = "wall_clock";
	} else {
		std::vector<uint64_t> cum(n + 1, 0ULL);
		uint64_t max_dur_ticks60 = ONE_SEC_USEC;
		for (size_t i = 0; i < n; i++) {
			const uint64_t w60 = pacing_ring[i].work_usec <= (UINT64_MAX / 60ULL)
					? (pacing_ring[i].work_usec * 60ULL)
					: UINT64_MAX;
			const uint64_t dur = std::max<uint64_t>(w60, ONE_SEC_USEC);
			if (dur > max_dur_ticks60) {
				max_dur_ticks60 = dur;
			}
			cum[i + 1] = (cum[i] <= UINT64_MAX - dur) ? (cum[i] + dur) : UINT64_MAX;
		}
		if (cum[n] >= ONE_SEC_TICKS60) {
			size_t j = 0;
			int64_t min_cnt = INT64_MAX;
			for (size_t i = 0; i < n; i++) {
				if (cum[n] - cum[i] < ONE_SEC_TICKS60) {
					break;
				}
				if (j < i) {
					j = i;
				}
				// Count strictly COMPLETED frames finishing within <= 1.0s (no crossing-frame inflation).
				while (j < n && (cum[j + 1] - cum[i]) <= ONE_SEC_TICKS60) {
					j++;
				}
				const int64_t cnt = int64_t(j - i);
				if (cnt < min_cnt) {
					min_cnt = cnt;
					worst_sec_start = pacing_ring[i].frame_index;
				}
			}
			worst_sec_frames = (min_cnt == INT64_MAX) ? int64_t(n) : min_cnt;
		} else {
			worst_sec_frames = std::min<int64_t>(60, int64_t(ONE_SEC_TICKS60 / max_dur_ticks60));
			worst_sec_start = pacing_ring[worst_idx].frame_index;
		}
		out["pacing_basis"] = "work_budget_60hz";
	}
	out["worst_second_frames"] = worst_sec_frames;
	out["worst_second_start_frame"] = int64_t(worst_sec_start);
	return out;
}

namespace AgentBridgeHooks {

static std::atomic<int> g_configured_fixed_fps{ -1 };
static std::atomic<bool> g_gpu_profile_cli{ false };
static std::atomic<uint64_t> g_sim_physics_phase{ 0 };
static void (*g_edge_clear_cb)(bool, bool) = nullptr;

Error configure_cli(const String &p_mcp_socket, bool p_mcp_paused, const String &p_journal_dir) {
	return AgentBridge::get_singleton()->configure_cli(p_mcp_socket, p_mcp_paused, p_journal_dir);
}

void set_runtime_config(int p_fixed_fps, bool p_gpu_profile_cli) {
	g_configured_fixed_fps.store(p_fixed_fps, std::memory_order_release);
	g_gpu_profile_cli.store(p_gpu_profile_cli, std::memory_order_release);
}

void set_edge_clear_callback(void (*p_cb)(bool p_bump_physics, bool p_bump_process)) {
	g_edge_clear_cb = p_cb;
}

void bump_input_edge_frames_sync(bool p_bump_physics, bool p_bump_process) {
	if (g_edge_clear_cb) {
		g_edge_clear_cb(p_bump_physics, p_bump_process);
	}
}

bool is_physics_step_active() {
	SceneTree *tree = SceneTree::get_singleton();
	return !tree || (!tree->is_paused() && !tree->is_suspended());
}

void on_physics_flush_queries(bool p_pre_flush_active) {
	if (!p_pre_flush_active) {
		return;
	}
	AgentJournal::flush_pending_physics_publishes();
	AgentBridge *b = AgentBridge::get_singleton();
	if (b && b->is_active() && !b->is_scene_swap_iteration()) {
		b->on_active_physics_flush_queries();
	}
}

void on_physics_step() {
	if (!is_physics_step_active()) {
		return;
	}
	SceneTree *tree = SceneTree::get_singleton();
	AgentBridge *b = AgentBridge::get_singleton();
	if (b && b->is_active() && !b->is_scene_swap_iteration()) {
		b->on_active_physics_step(tree);
	}
}

int get_configured_fixed_fps() {
	return g_configured_fixed_fps.load(std::memory_order_acquire);
}

bool is_gpu_profile_cli_enabled() {
	return g_gpu_profile_cli.load(std::memory_order_acquire);
}

void set_sim_physics_phase(uint64_t p_phase) {
	g_sim_physics_phase.store(p_phase, std::memory_order_release);
}

uint64_t get_sim_physics_phase() {
	return g_sim_physics_phase.load(std::memory_order_acquire);
}

bool is_scene_swap_iteration() {
	AgentBridge *b = AgentBridge::get_singleton();
	return b && b->is_active() && b->is_scene_swap_iteration();
}

bool consume_pending_physics_phase_sync(uint64_t &r_target_phase) {
	AgentBridge *b = AgentBridge::get_singleton();
	AgentReplay *r = b ? b->get_replay() : nullptr;
	return r ? r->consume_pending_physics_phase_sync(r_target_phase) : false;
}

bool is_active() {
	return AgentBridge::get_singleton()->is_active();
}

void on_scene_instantiated(Node *p_root) {
	if (AgentJournal *journal = AgentBridge::get_singleton()->get_journal()) {
		journal->get_scene_edits().observe(p_root, true);
	}
}

bool has_startup_error() {
	return AgentBridge::get_singleton()->has_startup_error();
}

bool wants_empty_scene() {
	return AgentBridge::get_singleton()->wants_empty_scene();
}

String dump_mcp_schema_json() {
	return AgentCommands::build_tools_list_json();
}

Error dump_skills_to_dir(const String &p_dir, String &r_err) {
	return AgentSkills::dump_to_dir(p_dir, r_err);
}

Error validate_shaders(const String &p_target_path) {
	return AgentShaderValidate::run_cli(p_target_path);
}

void emit_validate_shaders_error(const String &p_target_path, const String &p_message) {
	AgentShaderValidate::emit_early_error(p_target_path, p_message);
}

bool on_pre_iteration() {
	return AgentBridge::get_singleton()->on_pre_iteration();
}

void on_pre_draw() {
	AgentBridge::get_singleton()->on_pre_draw();
}

void on_post_draw() {
	AgentBridge::get_singleton()->on_post_draw();
}

void on_shutdown() {
	AgentBridge::get_singleton()->shutdown();
}

} // namespace AgentBridgeHooks
