/**************************************************************************/
/*  agent_render_inspect.cpp                                              */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_render_inspect.h"

#include "agent_bridge_hooks.h"
#include "agent_render_probe.h"

#include "core/config/engine.h"
#include "core/config/project_settings.h"
#include "core/debugger/engine_debugger.h"
#include "core/object/callable_mp.h"
#include "core/object/object.h"
#include "core/os/os.h"
#include "core/templates/hash_map.h"
#include "scene/gui/subviewport_container.h"
#include "scene/main/canvas_item.h"
#include "scene/main/node.h"
#include "scene/main/scene_tree.h"
#include "scene/main/window.h"
#include "servers/rendering/rendering_server.h"

#ifndef _3D_DISABLED
#include "scene/3d/camera_3d.h"
#include "scene/3d/light_3d.h"
#include "scene/resources/3d/world_3d.h"
#include "scene/resources/environment.h"
#endif

#include <cmath>
#include <mutex>
#include <vector>

namespace {

struct DebugDrawEntry {
	const char *name;
	Viewport::DebugDraw mode;
	bool requires_debug_build;
};

constexpr DebugDrawEntry DEBUG_DRAW_MODES[] = {
	{ "disabled", Viewport::DEBUG_DRAW_DISABLED, false },
	{ "unshaded", Viewport::DEBUG_DRAW_UNSHADED, false },
	{ "lighting", Viewport::DEBUG_DRAW_LIGHTING, true },
	{ "overdraw", Viewport::DEBUG_DRAW_OVERDRAW, true },
	{ "wireframe", Viewport::DEBUG_DRAW_WIREFRAME, false },
	{ "normal_buffer", Viewport::DEBUG_DRAW_NORMAL_BUFFER, false },
	{ "motion_vectors", Viewport::DEBUG_DRAW_MOTION_VECTORS, false },
	{ "internal_buffer", Viewport::DEBUG_DRAW_INTERNAL_BUFFER, false },
	{ "decal_atlas", Viewport::DEBUG_DRAW_DECAL_ATLAS, false },
	{ "cluster_omni_lights", Viewport::DEBUG_DRAW_CLUSTER_OMNI_LIGHTS, false },
	{ "cluster_spot_lights", Viewport::DEBUG_DRAW_CLUSTER_SPOT_LIGHTS, false },
	{ "voxel_gi_albedo", Viewport::DEBUG_DRAW_VOXEL_GI_ALBEDO, false },
	{ "voxel_gi_lighting", Viewport::DEBUG_DRAW_VOXEL_GI_LIGHTING, false },
};

bool parse_debug_draw_name(const String &p_name, Viewport::DebugDraw &r_mode, bool &r_requires_debug) {
	const String low = p_name.strip_edges().to_lower();
	for (const DebugDrawEntry &e : DEBUG_DRAW_MODES) {
		if (low == e.name) {
			r_mode = e.mode;
			r_requires_debug = e.requires_debug_build;
			return true;
		}
	}
	return false;
}

String debug_draw_to_name(Viewport::DebugDraw p_mode) {
	for (const DebugDrawEntry &e : DEBUG_DRAW_MODES) {
		if (e.mode == p_mode) {
			return String(e.name);
		}
	}
	return vformat("mode_%d", int(p_mode));
}

bool read_strict_string_opt(const Dictionary &p_args, const char *p_key, String &r_val, String &r_err) {
	if (!p_args.has(p_key)) {
		r_val = String();
		return true;
	}
	const Variant v = p_args[p_key];
	if (v.get_type() != Variant::STRING) {
		r_err = vformat("argument '%s' must be a string", p_key);
		return false;
	}
	r_val = String(v);
	return true;
}

bool read_strict_bool_opt(const Dictionary &p_args, const char *p_key, bool p_default, bool &r_val, String &r_err) {
	if (!p_args.has(p_key)) {
		r_val = p_default;
		return true;
	}
	const Variant v = p_args[p_key];
	if (v.get_type() != Variant::BOOL) {
		r_err = vformat("argument '%s' must be a boolean", p_key);
		return false;
	}
	r_val = bool(v);
	return true;
}

bool read_strict_int_opt(const Dictionary &p_args, const char *p_key, int64_t p_default, int64_t p_min, int64_t p_max, int64_t &r_val, String &r_err) {
	if (!p_args.has(p_key)) {
		r_val = p_default;
		return true;
	}
	const Variant v = p_args[p_key];
	int64_t iv = 0;
	if (v.get_type() == Variant::INT) {
		iv = int64_t(v);
	} else if (v.get_type() == Variant::FLOAT) {
		const double d = double(v);
		if (!std::isfinite(d) || std::floor(d) != d || d < double(p_min) || d > double(p_max)) {
			r_err = vformat("argument '%s' must be an integer in [%d..%d]", p_key, p_min, p_max);
			return false;
		}
		iv = int64_t(d);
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

bool has_external_gpu_profile_enabled() {
	if (AgentBridgeHooks::is_gpu_profile_cli_enabled()) {
		return true;
	}
	if (OS::get_singleton()) {
		const List<String> cmd = OS::get_singleton()->get_cmdline_args();
		for (const String &arg : cmd) {
			if (arg == "--gpu-profile") {
				return true;
			}
		}
	}
	if (ProjectSettings::get_singleton() && ProjectSettings::get_singleton()->has_setting("debug/settings/stdout/print_gpu_profile")) {
		if (bool(ProjectSettings::get_singleton()->get_setting("debug/settings/stdout/print_gpu_profile"))) {
			return true;
		}
	}
	if (EngineDebugger::is_active()) {
		return true;
	}
	return false;
}

// Synchronized render-thread handoff for frame profiling state & timestamps (safe under --render-thread separate).
struct ProfileSnapshot {
	std::mutex mutex;
	bool target_enable = false;
	bool bridge_owns_profiling = false;
	bool bridge_ever_enabled = false;
	bool external_profiling_detected = false;
	Vector<RenderingServerTypes::FrameProfileArea> areas;
	uint64_t profile_frame = 0;
	double frame_setup_cpu_ms = 0.0;
};

struct SavedDebugDrawEntry {
	Viewport::DebugDraw original = Viewport::DEBUG_DRAW_DISABLED;
	Viewport::DebugDraw last_bridge_set = Viewport::DEBUG_DRAW_DISABLED;
};

ProfileSnapshot &get_profile_snapshot() {
	static ProfileSnapshot snap;
	return snap;
}

HashMap<ObjectID, SavedDebugDrawEntry> &get_saved_debug_draws() {
	static HashMap<ObjectID, SavedDebugDrawEntry> map;
	return map;
}

HashMap<RID, uint64_t> &get_pending_dd_change_frames() {
	static HashMap<RID, uint64_t> map;
	return map;
}

HashMap<RID, uint64_t> &get_measured_since_frames() {
	static HashMap<RID, uint64_t> map;
	return map;
}

void prune_dead_saved_debug_draws() {
	HashMap<ObjectID, SavedDebugDrawEntry> &saved = get_saved_debug_draws();
	Vector<ObjectID> dead;
	for (const KeyValue<ObjectID, SavedDebugDrawEntry> &E : saved) {
		if (!ObjectDB::get_instance(E.key)) {
			dead.push_back(E.key);
		}
	}
	for (const ObjectID &id : dead) {
		saved.erase(id);
	}
}

void rt_apply_profiling_toggle() {
	RenderingServer *rs = RenderingServer::get_singleton();
	if (!rs) {
		return;
	}
	ProfileSnapshot &snap = get_profile_snapshot();
	std::lock_guard<std::mutex> lock(snap.mutex);
	if (snap.target_enable) {
		// Detect externally enabled profiling (e.g. remote debugger visual profiler) ONLY on first enable
		// via non-empty frame profile areas (never get_frame_profile_frame() which increments even when off!).
		if (!snap.bridge_ever_enabled && !rs->get_frame_profile().is_empty()) {
			snap.external_profiling_detected = true;
		} else if (!snap.external_profiling_detected) {
			snap.bridge_owns_profiling = true;
			snap.bridge_ever_enabled = true;
		}
		rs->set_frame_profiling_enabled(true);
	} else {
		if (snap.bridge_owns_profiling && !snap.external_profiling_detected) {
			rs->set_frame_profiling_enabled(false);
		}
		snap.bridge_owns_profiling = false;
	}
}

void rt_collect_frame_profile() {
	RenderingServer *rs = RenderingServer::get_singleton();
	if (!rs) {
		return;
	}
	ProfileSnapshot &snap = get_profile_snapshot();
	Vector<RenderingServerTypes::FrameProfileArea> areas = rs->get_frame_profile();
	const uint64_t pf = rs->get_frame_profile_frame();
	const double setup_ms = rs->get_frame_setup_time_cpu();
	std::lock_guard<std::mutex> lock(snap.mutex);
	snap.areas = areas;
	snap.profile_frame = pf;
	snap.frame_setup_cpu_ms = setup_ms;
}

void sync_profiling_toggle(bool p_enable) {
	RenderingServer *rs = RenderingServer::get_singleton();
	if (!rs) {
		return;
	}
	const bool external_owned = has_external_gpu_profile_enabled();
	ProfileSnapshot &snap = get_profile_snapshot();
	bool should_call = false;
	{
		std::lock_guard<std::mutex> lock(snap.mutex);
		if (external_owned) {
			snap.external_profiling_detected = true;
		}
		if (p_enable) {
			snap.target_enable = true;
			should_call = true;
		} else if (snap.bridge_owns_profiling && !snap.external_profiling_detected) {
			snap.target_enable = false;
			should_call = true;
		}
	}
	if (should_call) {
		rs->call_on_render_thread(callable_mp_static(&rt_apply_profiling_toggle));
		rs->sync();
	}
}

Viewport *resolve_viewport(SceneTree *p_tree, const String &p_path, String &r_err) {
	if (!p_tree || !p_tree->get_root()) {
		r_err = "no active SceneTree root viewport";
		return nullptr;
	}
	const String p = p_path.strip_edges();
	if (p.is_empty() || p == "/root") {
		return p_tree->get_root();
	}
	const NodePath np(p);
	if (np.get_subname_count() > 0) {
		r_err = vformat("viewport path '%s' must not contain property subnames", p);
		return nullptr;
	}
	Node *target = nullptr;
	if (p.begins_with("/root")) {
		target = p_tree->get_root()->get_node_or_null(np);
	} else {
		Node *base = p_tree->get_current_scene() ? p_tree->get_current_scene() : static_cast<Node *>(p_tree->get_root());
		target = base->get_node_or_null(np);
	}
	if (!target) {
		r_err = vformat("viewport node not found: '%s'", p);
		return nullptr;
	}
	if (target->is_queued_for_deletion()) {
		r_err = vformat("viewport node '%s' is queued for deletion", p);
		return nullptr;
	}
	Viewport *vp = Object::cast_to<Viewport>(target);
	if (!vp) {
		r_err = vformat("node '%s' is a %s, not a Viewport", p, target->get_class());
		return nullptr;
	}
	if (vp != p_tree->get_root() && !Object::cast_to<SubViewport>(vp)) {
		r_err = vformat("node '%s' is a %s; render_inspect targets root viewport or SubViewport nodes", p, target->get_class());
		return nullptr;
	}
	return vp;
}

const char *subviewport_update_mode_str(SubViewport::UpdateMode p_m) {
	switch (p_m) {
		case SubViewport::UPDATE_DISABLED:
			return "disabled";
		case SubViewport::UPDATE_ONCE:
			return "once";
		case SubViewport::UPDATE_WHEN_VISIBLE:
			return "when_visible";
		case SubViewport::UPDATE_WHEN_PARENT_VISIBLE:
			return "when_parent_visible";
		case SubViewport::UPDATE_ALWAYS:
			return "always";
		default:
			return "unknown";
	}
}

#ifndef _3D_DISABLED
const char *bg_mode_name(Environment::BGMode p_m) {
	switch (p_m) {
		case Environment::BG_CLEAR_COLOR:
			return "clear_color";
		case Environment::BG_COLOR:
			return "color";
		case Environment::BG_SKY:
			return "sky";
		case Environment::BG_CANVAS:
			return "canvas";
		case Environment::BG_KEEP:
			return "keep";
		case Environment::BG_CAMERA_FEED:
			return "camera_feed";
		default:
			return "unknown";
	}
}

const char *tonemapper_name(Environment::ToneMapper p_tm) {
	switch (p_tm) {
		case Environment::TONE_MAPPER_LINEAR:
			return "linear";
		case Environment::TONE_MAPPER_REINHARDT:
			return "reinhardt";
		case Environment::TONE_MAPPER_FILMIC:
			return "filmic";
		case Environment::TONE_MAPPER_ACES:
			return "aces";
		case Environment::TONE_MAPPER_AGX:
			return "agx";
		default:
			return "unknown";
	}
}

const char *fog_mode_name(Environment::FogMode p_fm) {
	switch (p_fm) {
		case Environment::FOG_MODE_EXPONENTIAL:
			return "exponential";
		case Environment::FOG_MODE_DEPTH:
			return "depth";
		default:
			return "unknown";
	}
}

struct LightStats {
	int total = 0;
	int visible = 0;
	int shadow_casting = 0;
	int visible_shadow_casting = 0;
	int editor_only = 0;
	int by_type[4] = {};
	int visible_by_type[4] = {};
};

void collect_lights_for_world(Node *p_node, const Ref<World3D> &p_world, LightStats &r_stats) {
	if (!p_node) {
		return;
	}
	if (Light3D *light = Object::cast_to<Light3D>(p_node)) {
		Viewport *lvp = light->get_viewport();
		const Ref<World3D> lworld = lvp ? lvp->find_world_3d() : Ref<World3D>();
		if (lworld == p_world) {
			r_stats.total++;
			const bool vis = light->is_visible_in_tree() && !light->is_editor_only();
			if (light->is_editor_only()) {
				r_stats.editor_only++;
			}
			if (vis) {
				r_stats.visible++;
			}
			if (light->has_shadow()) {
				r_stats.shadow_casting++;
				if (vis) {
					r_stats.visible_shadow_casting++;
				}
			}
			const int t = int(light->get_light_type());
			if (t >= 0 && t < 4) {
				r_stats.by_type[t]++;
				if (vis) {
					r_stats.visible_by_type[t]++;
				}
			}
		}
	}
	const int cc = p_node->get_child_count();
	for (int i = 0; i < cc; i++) {
		collect_lights_for_world(p_node->get_child(i), p_world, r_stats);
	}
}

Dictionary build_environment_summary(Viewport *p_vp) {
	Dictionary env_d;
	Ref<World3D> w3d = p_vp ? p_vp->find_world_3d() : Ref<World3D>();
	Ref<Environment> env;
	String source = "none";

	// Match RendererSceneCull::_render_get_environment() precedence.
	if (p_vp) {
		if (Camera3D *cam = p_vp->get_camera_3d()) {
			if (cam->get_environment().is_valid()) {
				env = cam->get_environment();
				source = "camera";
			}
		}
	}
	if (env.is_null() && w3d.is_valid()) {
		if (w3d->get_environment().is_valid()) {
			env = w3d->get_environment();
			source = "world_3d";
		} else if (w3d->get_fallback_environment().is_valid()) {
			env = w3d->get_fallback_environment();
			source = "fallback";
		}
	}

	env_d["active"] = env.is_valid();
	env_d["source"] = source;
	if (env.is_null()) {
		return env_d;
	}

	env_d["background_mode"] = String(bg_mode_name(env->get_background()));
	env_d["tonemapper"] = String(tonemapper_name(env->get_tonemapper()));
	env_d["exposure"] = double(env->get_tonemap_exposure());
	env_d["white"] = double(env->get_tonemap_white());
	env_d["agx_white"] = double(env->get_tonemap_agx_white());
	env_d["agx_contrast"] = double(env->get_tonemap_agx_contrast());
	env_d["fog_enabled"] = env->is_fog_enabled();
	env_d["fog_mode"] = String(fog_mode_name(env->get_fog_mode()));
	env_d["fog_density"] = double(env->get_fog_density());
	env_d["volumetric_fog_enabled"] = env->is_volumetric_fog_enabled();
	env_d["volumetric_fog_density"] = double(env->get_volumetric_fog_density());
	env_d["glow_enabled"] = env->is_glow_enabled();
	env_d["glow_intensity"] = double(env->get_glow_intensity());
	env_d["ssr_enabled"] = env->is_ssr_enabled();
	env_d["ssao_enabled"] = env->is_ssao_enabled();
	env_d["ssil_enabled"] = env->is_ssil_enabled();
	env_d["sdfgi_enabled"] = env->is_sdfgi_enabled();
	env_d["adjustment_enabled"] = env->is_adjustment_enabled();
	return env_d;
}

Dictionary build_lights_summary(SceneTree *p_tree, Viewport *p_vp) {
	Dictionary ld;
	Ref<World3D> w3d = p_vp ? p_vp->find_world_3d() : Ref<World3D>();
	LightStats st;
	if (p_tree && p_tree->get_root() && w3d.is_valid()) {
		collect_lights_for_world(p_tree->get_root(), w3d, st);
	}
	ld["total"] = st.total;
	ld["visible"] = st.visible;
	ld["shadow_casting"] = st.shadow_casting;
	ld["visible_shadow_casting"] = st.visible_shadow_casting;
	ld["editor_only"] = st.editor_only;

	Dictionary by_type;
	by_type["directional"] = st.by_type[RSE::LIGHT_DIRECTIONAL];
	by_type["omni"] = st.by_type[RSE::LIGHT_OMNI];
	by_type["spot"] = st.by_type[RSE::LIGHT_SPOT];
	by_type["area"] = st.by_type[RSE::LIGHT_AREA];
	ld["by_type"] = by_type;

	Dictionary vis_by_type;
	vis_by_type["directional"] = st.visible_by_type[RSE::LIGHT_DIRECTIONAL];
	vis_by_type["omni"] = st.visible_by_type[RSE::LIGHT_OMNI];
	vis_by_type["spot"] = st.visible_by_type[RSE::LIGHT_SPOT];
	vis_by_type["area"] = st.visible_by_type[RSE::LIGHT_AREA];
	ld["visible_by_type"] = vis_by_type;
	return ld;
}
#endif

} // namespace

AgentRenderInspect::ScopedRestoreDebugDraw::ScopedRestoreDebugDraw() {
	HashMap<ObjectID, SavedDebugDrawEntry> &saved = get_saved_debug_draws();
	for (const KeyValue<ObjectID, SavedDebugDrawEntry> &E : saved) {
		if (Object *obj = ObjectDB::get_instance(E.key)) {
			if (Viewport *vp = Object::cast_to<Viewport>(obj)) {
				const Viewport::DebugDraw cur = vp->get_debug_draw();
				// Only revert if the viewport still holds our bridge-applied mode (respect deliberate game/node_set changes).
				if (cur == E.value.last_bridge_set && cur != E.value.original) {
					active_overrides.push_back({ E.key, cur });
					vp->set_debug_draw(E.value.original);
				}
			}
		}
	}
}

AgentRenderInspect::ScopedRestoreDebugDraw::~ScopedRestoreDebugDraw() {
	for (const Pair<ObjectID, Viewport::DebugDraw> &E : active_overrides) {
		if (Object *obj = ObjectDB::get_instance(E.first)) {
			if (Viewport *vp = Object::cast_to<Viewport>(obj)) {
				vp->set_debug_draw(E.second);
			}
		}
	}
}

bool AgentRenderInspect::validate_and_prepare(SceneTree *p_tree, const Dictionary &p_args, AgentRenderInspectState &r_state, String &r_err) {
	static const char *ALLOWED[] = { "viewport", "debug_draw", "step", "profile", "max_passes" };
	const Array keys = p_args.keys();
	for (int i = 0; i < keys.size(); i++) {
		const String k = String(keys[i]);
		bool ok = false;
		for (const char *a : ALLOWED) {
			if (k == a) {
				ok = true;
				break;
			}
		}
		if (!ok) {
			r_err = vformat("unknown argument '%s' for render_inspect", k);
			return false;
		}
	}

	String vp_path;
	String dd_name;
	int64_t step = 0;
	int64_t max_passes = 48;
	bool profile = true;
	if (!read_strict_string_opt(p_args, "viewport", vp_path, r_err) ||
			!read_strict_string_opt(p_args, "debug_draw", dd_name, r_err) ||
			!read_strict_int_opt(p_args, "step", 0, 0, 60, step, r_err) ||
			!read_strict_bool_opt(p_args, "profile", true, profile, r_err) ||
			!read_strict_int_opt(p_args, "max_passes", 48, 1, 128, max_passes, r_err)) {
		return false;
	}

	Viewport *vp = resolve_viewport(p_tree, vp_path, r_err);
	if (!vp) {
		return false;
	}

	bool dd_req = p_args.has("debug_draw");
	Viewport::DebugDraw target_dd = vp->get_debug_draw();
	if (dd_req) {
		bool requires_debug = false;
		if (!parse_debug_draw_name(dd_name, target_dd, requires_debug)) {
			r_err = vformat("unsupported debug_draw mode '%s'", dd_name);
			return false;
		}
#ifndef DEBUG_ENABLED
		if (requires_debug) {
			r_err = vformat("debug_draw mode '%s' requires a DEBUG_ENABLED build (editor or template_debug)", dd_name);
			return false;
		}
#endif
	}

	r_state = AgentRenderInspectState();
	r_state.viewport_id = vp->get_instance_id();
	r_state.viewport_rid = vp->get_viewport_rid();
	r_state.viewport_path = String(vp->get_path());
	r_state.debug_draw_requested = dd_req;
	r_state.previous_debug_draw = vp->get_debug_draw();
	r_state.applied_debug_draw = target_dd;
	r_state.profile_requested = profile;
	r_state.step_count = step;
	r_state.max_passes = max_passes;

	if (dd_req) {
		prune_dead_saved_debug_draws();
		HashMap<ObjectID, SavedDebugDrawEntry> &saved = get_saved_debug_draws();
		if (!saved.has(r_state.viewport_id)) {
			SavedDebugDrawEntry entry;
			entry.original = r_state.previous_debug_draw;
			entry.last_bridge_set = target_dd;
			saved[r_state.viewport_id] = entry;
		} else {
			saved[r_state.viewport_id].last_bridge_set = target_dd;
		}
		vp->set_debug_draw(target_dd);
		if (saved.has(r_state.viewport_id) && target_dd == saved[r_state.viewport_id].original) {
			saved.erase(r_state.viewport_id);
		}
		if (target_dd != r_state.previous_debug_draw) {
			const uint64_t df = Engine::get_singleton() ? Engine::get_singleton()->get_frames_drawn() : 0;
			get_pending_dd_change_frames()[r_state.viewport_rid] = df;
		}
	}

	const uint64_t drawn_now = Engine::get_singleton() ? Engine::get_singleton()->get_frames_drawn() : 0;
	if (!get_measured_since_frames().has(r_state.viewport_rid)) {
		get_measured_since_frames()[r_state.viewport_rid] = drawn_now;
	}
	AgentRenderProbe::ensure_viewport_measured(r_state.viewport_rid);
	sync_profiling_toggle(profile);
	return true;
}

Dictionary AgentRenderInspect::collect(SceneTree *p_tree, const AgentRenderInspectState &p_state, bool &r_is_error) {
	Dictionary out;
	r_is_error = false;

	Object *obj = ObjectDB::get_instance(p_state.viewport_id);
	Viewport *vp = Object::cast_to<Viewport>(obj);
	if (!vp || !vp->is_inside_tree()) {
		// Restore detached but still-live viewport's original debug_draw if still bridge-owned.
		if (vp) {
			HashMap<ObjectID, SavedDebugDrawEntry> &saved = get_saved_debug_draws();
			if (saved.has(p_state.viewport_id)) {
				if (vp->get_debug_draw() == saved[p_state.viewport_id].last_bridge_set) {
					vp->set_debug_draw(saved[p_state.viewport_id].original);
				}
				saved.erase(p_state.viewport_id);
			}
		}
		r_is_error = true;
		out["error"] = vformat("target viewport '%s' was freed or removed from SceneTree during step", p_state.viewport_path);
		return out;
	}

	RenderingServer *rs = RenderingServer::get_singleton();
	if (!rs) {
		r_is_error = true;
		out["error"] = "RenderingServer unavailable";
		return out;
	}

	const RID vp_rid = vp->get_viewport_rid();
	const uint64_t proc_frame = Engine::get_singleton() ? Engine::get_singleton()->get_process_frames() : 0;
	const uint64_t drawn_frame = Engine::get_singleton() ? Engine::get_singleton()->get_frames_drawn() : 0;
	if (!get_measured_since_frames().has(vp_rid)) {
		get_measured_since_frames()[vp_rid] = drawn_frame;
	}
	AgentRenderProbe::ensure_viewport_measured(vp_rid);

	Vector<RenderingServerTypes::FrameProfileArea> raw_areas;
	uint64_t profile_frame = 0;
	double frame_setup_cpu_ms = 0.0;
	if (p_state.profile_requested) {
		// Collect frame profile & timing safely on the render thread, then sync.
		rs->call_on_render_thread(callable_mp_static(&rt_collect_frame_profile));
		rs->sync();
		ProfileSnapshot &snap = get_profile_snapshot();
		std::lock_guard<std::mutex> lock(snap.mutex);
		raw_areas = snap.areas;
		profile_frame = snap.profile_frame;
		frame_setup_cpu_ms = snap.frame_setup_cpu_ms;
	}

	const Viewport::DebugDraw live_dd = vp->get_debug_draw();
	out["viewport"] = String(vp->get_path());
	const Size2i sz = Size2i(vp->get_visible_rect().size);
	Array vp_sz;
	vp_sz.push_back(sz.x);
	vp_sz.push_back(sz.y);
	out["viewport_size"] = vp_sz;
	out["debug_draw"] = debug_draw_to_name(live_dd);
	out["previous_debug_draw"] = debug_draw_to_name(p_state.previous_debug_draw);
	out["rendering_method"] = rs->get_current_rendering_method();
	out["hdr_2d"] = rs->viewport_is_using_hdr_2d(vp_rid);
	out["raw_display_bypass"] = rs->viewport_is_raw_display_bypass(vp_rid);

	// Per-viewport & global render info counters.
	auto collect_vp_pass_info = [&](RSE::ViewportRenderInfoType p_type) -> Dictionary {
		Dictionary d;
		d["objects"] = rs->viewport_get_render_info(vp_rid, p_type, RSE::VIEWPORT_RENDER_INFO_OBJECTS_IN_FRAME);
		d["primitives"] = rs->viewport_get_render_info(vp_rid, p_type, RSE::VIEWPORT_RENDER_INFO_PRIMITIVES_IN_FRAME);
		d["draw_calls"] = rs->viewport_get_render_info(vp_rid, p_type, RSE::VIEWPORT_RENDER_INFO_DRAW_CALLS_IN_FRAME);
		return d;
	};
	Dictionary ri;
	ri["visible"] = collect_vp_pass_info(RSE::VIEWPORT_RENDER_INFO_TYPE_VISIBLE);
	ri["shadow"] = collect_vp_pass_info(RSE::VIEWPORT_RENDER_INFO_TYPE_SHADOW);
	ri["canvas"] = collect_vp_pass_info(RSE::VIEWPORT_RENDER_INFO_TYPE_CANVAS);

	Dictionary global_ri;
	global_ri["total_objects"] = int64_t(rs->get_rendering_info(RSE::RENDERING_INFO_TOTAL_OBJECTS_IN_FRAME));
	global_ri["total_primitives"] = int64_t(rs->get_rendering_info(RSE::RENDERING_INFO_TOTAL_PRIMITIVES_IN_FRAME));
	global_ri["total_draw_calls"] = int64_t(rs->get_rendering_info(RSE::RENDERING_INFO_TOTAL_DRAW_CALLS_IN_FRAME));
	global_ri["texture_mem_bytes"] = int64_t(rs->get_rendering_info(RSE::RENDERING_INFO_TEXTURE_MEM_USED));
	global_ri["buffer_mem_bytes"] = int64_t(rs->get_rendering_info(RSE::RENDERING_INFO_BUFFER_MEM_USED));
	global_ri["video_mem_bytes"] = int64_t(rs->get_rendering_info(RSE::RENDERING_INFO_VIDEO_MEM_USED));
	Dictionary pso_c;
	pso_c["canvas"] = int64_t(rs->get_rendering_info(RSE::RENDERING_INFO_PIPELINE_COMPILATIONS_CANVAS));
	pso_c["mesh"] = int64_t(rs->get_rendering_info(RSE::RENDERING_INFO_PIPELINE_COMPILATIONS_MESH));
	pso_c["surface"] = int64_t(rs->get_rendering_info(RSE::RENDERING_INFO_PIPELINE_COMPILATIONS_SURFACE));
	pso_c["draw"] = int64_t(rs->get_rendering_info(RSE::RENDERING_INFO_PIPELINE_COMPILATIONS_DRAW));
	pso_c["specialization"] = int64_t(rs->get_rendering_info(RSE::RENDERING_INFO_PIPELINE_COMPILATIONS_SPECIALIZATION));
	global_ri["pipeline_compilations"] = pso_c;
	ri["global"] = global_ri;
	out["render_info"] = ri;

	// Viewport-level CPU/GPU timing and per-pass GPU/CPU breakdown.
	const double raw_vp_cpu_ms = p_state.profile_requested ? rs->viewport_get_measured_render_time_cpu(vp_rid) : 0.0;
	const double raw_vp_gpu_ms = p_state.profile_requested ? rs->viewport_get_measured_render_time_gpu(vp_rid) : 0.0;
	const bool profile_ready = p_state.profile_requested && !raw_areas.is_empty();

	struct SectionFrame {
		String name;
		String path;
		int depth = 0;
		double start_cpu_ms = 0.0;
		double start_gpu_ms = 0.0;
		bool in_target_vp = false;
	};
	std::vector<SectionFrame> stack;
	Array all_passes;
	const String target_vp_begin = "vp_begin_" + itos(vp_rid.get_id());
	const String target_vp_end = "vp_end_" + itos(vp_rid.get_id());
	bool in_target_vp = false;
	bool ordered_target_pair = false;
	int unmatched_markers = 0;
	int invalid_deltas = 0;

	const int n_areas = p_state.profile_requested ? raw_areas.size() : 0;
	for (int i = 0; i < n_areas; i++) {
		const String &raw_name = raw_areas[i].name;
		if (raw_name.is_empty()) {
			continue;
		}
		if (raw_name == target_vp_begin) {
			if (in_target_vp) {
				unmatched_markers++;
			}
			in_target_vp = true;
			continue;
		}
		if (raw_name == target_vp_end) {
			if (!in_target_vp) {
				unmatched_markers++;
			} else {
				ordered_target_pair = true;
			}
			in_target_vp = false;
			continue;
		}
		if (raw_name.begins_with("vp_begin_") || raw_name.begins_with("vp_end_")) {
			continue;
		}
		if (raw_name[0] == '>') {
			const String sec_name = raw_name.substr(1).strip_edges();
			String path = sec_name;
			if (!stack.empty()) {
				path = stack.back().path + "/" + sec_name;
			}
			SectionFrame sf;
			sf.name = sec_name;
			sf.path = path;
			sf.depth = int(stack.size());
			sf.start_cpu_ms = raw_areas[i].cpu_msec;
			sf.start_gpu_ms = raw_areas[i].gpu_msec;
			sf.in_target_vp = in_target_vp;
			stack.push_back(sf);
			continue;
		}
		if (raw_name[0] == '<') {
			if (stack.empty()) {
				unmatched_markers++;
				continue;
			}
			const String close_name = raw_name.substr(1).strip_edges();
			if (!close_name.is_empty() && close_name != stack.back().name) {
				int match_idx = -1;
				for (int s = int(stack.size()) - 2; s >= 0; s--) {
					if (stack[s].name == close_name) {
						match_idx = s;
						break;
					}
				}
				if (match_idx < 0) {
					unmatched_markers++;
					continue;
				}
				while (int(stack.size()) - 1 > match_idx) {
					stack.pop_back();
					unmatched_markers++;
				}
			}
			const SectionFrame sf = stack.back();
			stack.pop_back();
			const double dcpu = raw_areas[i].cpu_msec - sf.start_cpu_ms;
			const double dgpu = raw_areas[i].gpu_msec - sf.start_gpu_ms;
			if (dcpu < 0.0 || dgpu < 0.0) {
				invalid_deltas++;
			}
			Dictionary pd;
			pd["kind"] = "section";
			pd["name"] = sf.name;
			pd["path"] = sf.path;
			pd["depth"] = sf.depth;
			pd["cpu_ms"] = MAX(0.0, dcpu);
			pd["gpu_ms"] = MAX(0.0, dgpu);
			pd["in_target_viewport"] = sf.in_target_vp || in_target_vp;
			all_passes.push_back(pd);
			continue;
		}

		// Leaf pass: duration is next raw timestamp minus current timestamp.
		if (i + 1 < n_areas) {
			const double dcpu = raw_areas[i + 1].cpu_msec - raw_areas[i].cpu_msec;
			const double dgpu = raw_areas[i + 1].gpu_msec - raw_areas[i].gpu_msec;
			if (dcpu < 0.0 || dgpu < 0.0) {
				invalid_deltas++;
			}
			String path = raw_name;
			if (!stack.empty()) {
				path = stack.back().path + "/" + raw_name;
			}
			Dictionary pd;
			pd["kind"] = "pass";
			pd["name"] = raw_name;
			pd["path"] = path;
			pd["depth"] = int(stack.size());
			pd["cpu_ms"] = MAX(0.0, dcpu);
			pd["gpu_ms"] = MAX(0.0, dgpu);
			pd["in_target_viewport"] = in_target_vp;
			all_passes.push_back(pd);
		}
	}
	unmatched_markers += int(stack.size());
	if (in_target_vp) {
		unmatched_markers++;
	}

	const bool target_vp_profiled = ordered_target_pair && !in_target_vp;
	const bool measured_prior_frame = get_measured_since_frames().has(vp_rid) && get_measured_since_frames()[vp_rid] < drawn_frame;

	bool is_disabled_svp = false;
	bool render_info_fresh = (sz.x > 1 && sz.y > 1);
	if (SubViewport *svp = Object::cast_to<SubViewport>(vp)) {
		const SubViewport::UpdateMode um = svp->get_update_mode();
		out["update_mode"] = String(subviewport_update_mode_str(um));
		if (um == SubViewport::UPDATE_DISABLED) {
			is_disabled_svp = true;
			render_info_fresh = false;
		} else if (um == SubViewport::UPDATE_ONCE) {
			// UPDATE_ONCE auto-disables on RenderingServer after one draw; require proof in the active profile frame.
			render_info_fresh = render_info_fresh && profile_ready && target_vp_profiled;
		} else if (um == SubViewport::UPDATE_WHEN_PARENT_VISIBLE) {
			// Walk parent chain checking both CanvasItem visibility and enclosing SubViewport update modes/sizes.
			bool parent_active = true;
			Node *anc = svp->get_parent();
			while (anc) {
				if (CanvasItem *pci = Object::cast_to<CanvasItem>(anc)) {
					if (!pci->is_visible_in_tree()) {
						parent_active = false;
						break;
					}
				}
				if (SubViewport *psvp = Object::cast_to<SubViewport>(anc)) {
					const Size2i psz = Size2i(psvp->get_visible_rect().size);
					if (psvp->get_update_mode() == SubViewport::UPDATE_DISABLED || psz.x <= 1 || psz.y <= 1) {
						parent_active = false;
						break;
					}
				}
				if (p_tree && anc == p_tree->get_root()) {
					break;
				}
				anc = anc->get_parent();
			}
			render_info_fresh = render_info_fresh && parent_active && profile_ready && target_vp_profiled;
		} else if (um == SubViewport::UPDATE_WHEN_VISIBLE) {
			// Actual drawing depends on render-target usage; only claim fresh when verified in the active profile frame.
			render_info_fresh = render_info_fresh && profile_ready && target_vp_profiled;
		} else {
			// UPDATE_ALWAYS
			render_info_fresh = render_info_fresh && (!profile_ready || !measured_prior_frame || target_vp_profiled);
		}
	} else {
		out["update_mode"] = "window";
		render_info_fresh = render_info_fresh && (!profile_ready || !measured_prior_frame || target_vp_profiled);
	}
	out["render_info_fresh"] = render_info_fresh;

	// Only clear stale_debug_draw once a subsequent frame has actually drawn this viewport.
	bool stale_dd = false;
	HashMap<RID, uint64_t> &pending_dd = get_pending_dd_change_frames();
	if (pending_dd.has(vp_rid)) {
		if (drawn_frame <= pending_dd[vp_rid] || !render_info_fresh) {
			stale_dd = true;
		} else {
			pending_dd.erase(vp_rid);
		}
	}
	out["stale_debug_draw"] = stale_dd;

	bool bridge_profiling_active = false;
	{
		ProfileSnapshot &snap = get_profile_snapshot();
		std::lock_guard<std::mutex> lock(snap.mutex);
		bridge_profiling_active = snap.bridge_owns_profiling;
	}

	// Require an ordered current-frame vp_begin_/vp_end_ marker pair AND fresh draw proof;
	// never let stale cached nonzero timings report ready when target_viewport_profiled or render_info_fresh is false.
	const bool vp_timing_ready = p_state.profile_requested && !is_disabled_svp && profile_ready && target_vp_profiled && render_info_fresh;
	const double vp_cpu_ms = vp_timing_ready ? raw_vp_cpu_ms : 0.0;
	const double vp_gpu_ms = vp_timing_ready ? raw_vp_gpu_ms : 0.0;

	out["process_frame"] = int64_t(proc_frame);
	out["profile_frame"] = int64_t(p_state.profile_requested ? profile_frame : 0);
	out["profile_ready"] = profile_ready;
	out["bridge_profiling_active"] = bridge_profiling_active;
	out["profile_scope"] = "global";
	out["frame_setup_cpu_ms"] = p_state.profile_requested ? frame_setup_cpu_ms : 0.0;
	out["viewport_cpu_ms"] = vp_cpu_ms;
	out["viewport_gpu_ms"] = vp_gpu_ms;
	out["target_viewport_profiled"] = target_vp_profiled;
	out["viewport_timing_ready"] = vp_timing_ready;

	double total_cpu_ms = 0.0;
	double total_gpu_ms = 0.0;
	if (p_state.profile_requested && n_areas >= 2) {
		total_cpu_ms = MAX(0.0, raw_areas[n_areas - 1].cpu_msec - raw_areas[0].cpu_msec);
		total_gpu_ms = MAX(0.0, raw_areas[n_areas - 1].gpu_msec - raw_areas[0].gpu_msec);
	}
	out["total_cpu_ms"] = total_cpu_ms;
	out["total_gpu_ms"] = total_gpu_ms;
	out["pass_count"] = all_passes.size();
	out["unmatched_markers"] = unmatched_markers;
	out["invalid_deltas"] = invalid_deltas;

	const bool truncated = all_passes.size() > int(p_state.max_passes);
	Array sliced;
	const int take = MIN(all_passes.size(), int(p_state.max_passes));
	for (int i = 0; i < take; i++) {
		sliced.push_back(all_passes[i]);
	}
	out["truncated"] = truncated;
	out["passes"] = sliced;

#ifndef _3D_DISABLED
	out["environment"] = build_environment_summary(vp);
	out["lights"] = build_lights_summary(p_tree, vp);
#else
	Dictionary env_disabled;
	env_disabled["active"] = false;
	env_disabled["source"] = "3d_disabled";
	out["environment"] = env_disabled;
	Dictionary lights_disabled;
	lights_disabled["total"] = 0;
	lights_disabled["visible"] = 0;
	out["lights"] = lights_disabled;
#endif
	return out;
}

void AgentRenderInspect::reset() {
	HashMap<ObjectID, SavedDebugDrawEntry> &saved = get_saved_debug_draws();
	for (const KeyValue<ObjectID, SavedDebugDrawEntry> &E : saved) {
		if (Object *obj = ObjectDB::get_instance(E.key)) {
			if (Viewport *vp = Object::cast_to<Viewport>(obj)) {
				if (vp->get_debug_draw() == E.value.last_bridge_set) {
					vp->set_debug_draw(E.value.original);
				}
			}
		}
	}
	saved.clear();
	get_pending_dd_change_frames().clear();
	get_measured_since_frames().clear();

	sync_profiling_toggle(false);
	ProfileSnapshot &snap = get_profile_snapshot();
	std::lock_guard<std::mutex> lock(snap.mutex);
	snap.areas.clear();
	snap.profile_frame = 0;
	snap.frame_setup_cpu_ms = 0.0;
	snap.bridge_ever_enabled = false;
	snap.external_profiling_detected = false;
}
