/**************************************************************************/
/*  agent_replay.cpp                                                      */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_replay.h"

#include "agent_bridge.h"
#include "agent_bridge_hooks.h"
#include "agent_commands.h"

#include "core/config/engine.h"
#include "core/input/input.h"
#include "core/input/input_event.h"
#include "core/io/json.h"
#include "core/os/keyboard.h"
#include "core/os/os.h"
#include "core/templates/hash_set.h"
#include "scene/main/node.h"
#include "scene/main/scene_tree.h"
#include "scene/main/window.h"
#include "servers/display/display_server.h"
#include "servers/display/display_server_headless.h"

#include <cmath>

namespace {

bool read_strict_string_arg(const Dictionary &p_args, const char *p_key, bool p_required, String &r_val, String &r_err) {
	if (!p_args.has(p_key)) {
		if (p_required) {
			r_err = vformat("missing required string argument '%s'", p_key);
			return false;
		}
		r_val = String();
		return true;
	}
	const Variant v = p_args[p_key];
	if (v.get_type() != Variant::STRING || (p_required && String(v).strip_edges().is_empty())) {
		r_err = vformat("argument '%s' must be %s", p_key, p_required ? "a non-empty string" : "a string");
		return false;
	}
	r_val = String(v);
	return true;
}

bool read_strict_bool_arg(const Dictionary &p_args, const char *p_key, bool p_default, bool &r_val, String &r_err) {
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

bool parse_strict_int_value(const Variant &p_v, const char *p_key, int64_t p_min, int64_t p_max, int64_t &r_val, String &r_err) {
	int64_t iv = 0;
	if (p_v.get_type() == Variant::INT) {
		iv = int64_t(p_v);
	} else if (p_v.get_type() == Variant::FLOAT) {
		const double d = double(p_v);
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

bool read_required_int_arg(const Dictionary &p_args, const char *p_key, int64_t p_min, int64_t p_max, int64_t &r_val, String &r_err) {
	if (!p_args.has(p_key)) {
		r_err = vformat("missing required integer field '%s'", p_key);
		return false;
	}
	return parse_strict_int_value(p_args[p_key], p_key, p_min, p_max, r_val, r_err);
}

bool read_strict_int_arg(const Dictionary &p_args, const char *p_key, int64_t p_default, int64_t p_min, int64_t p_max, int64_t &r_val, String &r_err) {
	if (!p_args.has(p_key)) {
		if (p_default < p_min || p_default > p_max) {
			r_err = vformat("missing required integer field '%s'", p_key);
			return false;
		}
		r_val = p_default;
		return true;
	}
	return parse_strict_int_value(p_args[p_key], p_key, p_min, p_max, r_val, r_err);
}

bool read_strict_number_arg(const Dictionary &p_args, const char *p_key, double p_default, double p_min, double p_max, double &r_val, String &r_err) {
	if (!p_args.has(p_key)) {
		r_val = p_default;
		return true;
	}
	const Variant v = p_args[p_key];
	if (v.get_type() != Variant::INT && v.get_type() != Variant::FLOAT) {
		r_err = vformat("argument '%s' must be a number", p_key);
		return false;
	}
	r_val = double(v);
	if (!std::isfinite(r_val) || r_val < p_min || r_val > p_max) {
		r_err = vformat("argument '%s' must be finite and in [%s..%s]", p_key, p_min, p_max);
		return false;
	}
	return true;
}

bool read_finite_vec2(const Variant &p_v, Vector2 &r_out) {
	if (p_v.get_type() != Variant::ARRAY) {
		return false;
	}
	const Array arr = p_v;
	if (arr.size() != 2) {
		return false;
	}
	double vals[2] = {};
	for (int i = 0; i < 2; i++) {
		const Variant elem = arr[i];
		if (elem.get_type() != Variant::INT && elem.get_type() != Variant::FLOAT) {
			return false;
		}
		vals[i] = double(elem);
		if (!std::isfinite(vals[i]) || !std::isfinite(real_t(vals[i]))) {
			return false;
		}
	}
	r_out = Vector2(real_t(vals[0]), real_t(vals[1]));
	return true;
}

bool read_window_size_vec2(const Variant &p_v, const char *p_field, Size2i &r_out, String &r_err) {
	Vector2 ws;
	if (!read_finite_vec2(p_v, ws)) {
		r_err = vformat("%s must be [w,h]", p_field);
		return false;
	}
	const double dw = Math::round(double(ws.x));
	const double dh = Math::round(double(ws.y));
	if (!std::isfinite(dw) || !std::isfinite(dh) || dw < 0.0 || dw > 8192.0 || dh < 0.0 || dh > 8192.0) {
		r_err = vformat("%s out of range [0..8192]", p_field);
		return false;
	}
	r_out = Size2i(int(dw), int(dh));
	return true;
}

bool validate_allowed_keys(const Dictionary &p_args, const char *const *p_allowed, size_t p_count, String &r_err) {
	const Array keys = p_args.keys();
	for (int i = 0; i < keys.size(); i++) {
		const String k = String(keys[i]);
		bool ok = false;
		for (size_t j = 0; j < p_count; j++) {
			if (k == p_allowed[j]) {
				ok = true;
				break;
			}
		}
		if (!ok) {
			r_err = vformat("unknown argument '%s'", k);
			return false;
		}
	}
	return true;
}

} // namespace

Dictionary AgentInputBaseline::to_json() const {
	Dictionary d;
	d["has_mouse_pos"] = has_mouse_pos;
	Array mp;
	mp.push_back(double(last_mouse_pos.x));
	mp.push_back(double(last_mouse_pos.y));
	d["last_mouse_pos"] = mp;
	d["mouse_button_mask"] = int64_t(uint64_t(mouse_button_mask));
	Array ws;
	ws.push_back(window_size.x);
	ws.push_back(window_size.y);
	d["window_size"] = ws;
	d["focused"] = focused;

	Array keys;
	for (const Pair<Key, Key> &kv : held_keys) {
		Dictionary kd;
		kd["key"] = keycode_get_string(kv.first);
		kd["physical_key"] = keycode_get_string(kv.second);
		keys.push_back(kd);
	}
	d["held_keys"] = keys;

	Array acts;
	for (const String &a : held_actions) {
		acts.push_back(a);
	}
	d["held_actions"] = acts;

	Array pads;
	for (int i = 0; i < MAX_GAMEPADS; i++) {
		const GamepadState &gp = gamepads[i];
		bool has_axes = false;
		for (int a = 0; a < int(JoyAxis::MAX); a++) {
			if (gp.axes[a] != 0.0f) {
				has_axes = true;
				break;
			}
		}
		if (!gp.connected && gp.buttons_mask == 0 && !has_axes) {
			continue;
		}
		Dictionary pd;
		pd["device"] = i;
		pd["connected"] = gp.connected;
		pd["name"] = gp.name;
		pd["guid"] = gp.guid;
		pd["buttons_mask"] = int64_t(gp.buttons_mask);
		Array axes;
		for (int a = 0; a < int(JoyAxis::MAX); a++) {
			axes.push_back(double(gp.axes[a]));
		}
		pd["axes"] = axes;
		pads.push_back(pd);
	}
	d["gamepads"] = pads;
	return d;
}

bool AgentInputBaseline::from_json(const Dictionary &p_dict, AgentInputBaseline &r_out, String &r_err) {
	AgentInputBaseline out;
	if (!read_strict_bool_arg(p_dict, "has_mouse_pos", false, out.has_mouse_pos, r_err) ||
			!read_strict_bool_arg(p_dict, "focused", true, out.focused, r_err)) {
		return false;
	}
	if (p_dict.has("last_mouse_pos")) {
		if (!read_finite_vec2(p_dict["last_mouse_pos"], out.last_mouse_pos)) {
			r_err = "baseline.last_mouse_pos must be [x,y]";
			return false;
		}
	}
	int64_t mb_mask = 0;
	if (!read_strict_int_arg(p_dict, "mouse_button_mask", 0, 0, 511, mb_mask, r_err)) {
		return false;
	}
	out.mouse_button_mask = BitField<MouseButtonMask>(mb_mask);
	if (p_dict.has("window_size")) {
		if (!read_window_size_vec2(p_dict["window_size"], "baseline.window_size", out.window_size, r_err)) {
			return false;
		}
	}
	if (p_dict.has("held_keys")) {
		if (p_dict["held_keys"].get_type() != Variant::ARRAY) {
			r_err = "baseline.held_keys must be an array";
			return false;
		}
		const Array arr = p_dict["held_keys"];
		if (arr.size() > MAX_HELD_KEYS) {
			r_err = "baseline.held_keys exceeds limit";
			return false;
		}
		for (int i = 0; i < arr.size(); i++) {
			if (arr[i].get_type() != Variant::DICTIONARY) {
				r_err = "baseline.held_keys entry must be an object";
				return false;
			}
			const Dictionary kd = arr[i];
			String kname, pname;
			if (!read_strict_string_arg(kd, "key", true, kname, r_err) ||
					!read_strict_string_arg(kd, "physical_key", false, pname, r_err)) {
				return false;
			}
			const Key k = find_keycode(kname);
			const Key pk = pname.is_empty() ? k : find_keycode(pname);
			if (k == Key::NONE || pk == Key::NONE ||
					(uint32_t(k) & uint32_t(KeyModifierMask::MODIFIER_MASK)) != 0 ||
					(uint32_t(pk) & uint32_t(KeyModifierMask::MODIFIER_MASK)) != 0) {
				r_err = vformat("invalid or modifier-combined key in baseline.held_keys: '%s'", kname);
				return false;
			}
			const Pair<Key, Key> pair{ k, pk };
			if (!out.held_keys.has(pair)) {
				out.held_keys.push_back(pair);
			}
		}
	}
	if (p_dict.has("held_actions")) {
		if (p_dict["held_actions"].get_type() != Variant::ARRAY) {
			r_err = "baseline.held_actions must be an array";
			return false;
		}
		const Array arr = p_dict["held_actions"];
		if (arr.size() > MAX_HELD_ACTIONS) {
			r_err = "baseline.held_actions exceeds limit";
			return false;
		}
		for (int i = 0; i < arr.size(); i++) {
			if (arr[i].get_type() != Variant::STRING || String(arr[i]).is_empty() || String(arr[i]).length() > 128) {
				r_err = "baseline.held_actions entry must be a 1..128-char string";
				return false;
			}
			const String act = String(arr[i]);
			if (!out.held_actions.has(act)) {
				out.held_actions.push_back(act);
			}
		}
	}
	if (p_dict.has("gamepads")) {
		if (p_dict["gamepads"].get_type() != Variant::ARRAY) {
			r_err = "baseline.gamepads must be an array";
			return false;
		}
		const Array pads = p_dict["gamepads"];
		if (pads.size() > MAX_GAMEPADS) {
			r_err = "baseline.gamepads exceeds limit";
			return false;
		}
		bool seen_devices[MAX_GAMEPADS] = {};
		for (int i = 0; i < pads.size(); i++) {
			if (pads[i].get_type() != Variant::DICTIONARY) {
				r_err = "baseline.gamepads entry must be an object";
				return false;
			}
			const Dictionary pd = pads[i];
			int64_t dev = -1;
			int64_t bmask = 0;
			bool conn = false;
			String gname, gguid;
			if (!read_required_int_arg(pd, "device", 0, MAX_GAMEPADS - 1, dev, r_err) ||
					!read_strict_bool_arg(pd, "connected", false, conn, r_err) ||
					!read_strict_string_arg(pd, "name", false, gname, r_err) ||
					!read_strict_string_arg(pd, "guid", false, gguid, r_err) ||
					!read_strict_int_arg(pd, "buttons_mask", 0, 0, 0xFFFFFFFFLL, bmask, r_err)) {
				return false;
			}
			if (dev < 0 || dev >= MAX_GAMEPADS) {
				r_err = vformat("baseline.gamepads[%d].device out of range", i);
				return false;
			}
			if (seen_devices[dev]) {
				r_err = vformat("duplicate gamepad device %d in baseline.gamepads", dev);
				return false;
			}
			seen_devices[dev] = true;
			GamepadState &gp = out.gamepads[dev];
			gp.connected = conn;
			gp.name = gname.substr(0, 128);
			gp.guid = gguid.substr(0, 128);
			gp.buttons_mask = static_cast<uint32_t>(bmask);
			if (pd.has("axes")) {
				if (pd["axes"].get_type() != Variant::ARRAY) {
					r_err = "baseline.gamepads.axes must be an array";
					return false;
				}
				const Array axes = pd["axes"];
				if (axes.size() > int(JoyAxis::MAX)) {
					r_err = "baseline.gamepads.axes exceeds JoyAxis::MAX";
					return false;
				}
				for (int a = 0; a < axes.size(); a++) {
					const Variant av = axes[a];
					if (av.get_type() != Variant::INT && av.get_type() != Variant::FLOAT) {
						r_err = "baseline.gamepads.axes element must be numeric";
						return false;
					}
					const double d = double(av);
					if (!std::isfinite(d) || d < -1.0 || d > 1.0) {
						r_err = "baseline.gamepads.axes element out of [-1, 1]";
						return false;
					}
					gp.axes[a] = float(d);
				}
			}
		}
	}
	r_out = out;
	return true;
}

void AgentReplay::reset() {
	recording = false;
	playing = false;
	completed = false;
	baseline_applied_by_rewind = false;
	live_input_matches_cursor = false;
	has_unobserved_physics_input_edge = false;
	tape_aligned = false;
	pending_phase_sync = false;
	pending_phase_target = 0;
	last_playback_error = String();
	tape_id = String();
	scene_file_path = String();
	live_input_revision = 0;
	pending_unflushed_inputs = 0;
	running_est_bytes = 0;
	record_cursor = 0;
	record_start_sim_usec = 0;
	record_start_physics_frames = 0;
	record_physics_observed_event_index = 0;
	recorded_physics_steps = 0;
	play_cursor = 0;
	play_next_event_index = 0;
	play_physics_observed_event_index = 0;
	play_start_physics_frames = 0;
	observed_physics_steps = 0;
	pre_step_physics_frames = 0;
	duration_steps = 0;
	recorded_fixed_fps = 0;
	recorded_physics_tps = 60;
	initial_window_size = Size2i();
	initial_baseline = AgentInputBaseline();
	live_input = AgentInputBaseline();
	events.clear();
	bookmarks.clear();
	pending_pre_bookmarks.clear();
}

int64_t AgentReplay::detect_configured_fixed_fps() {
	const int cli_fps = AgentBridgeHooks::get_configured_fixed_fps();
	if (cli_fps > 0) {
		return int64_t(cli_fps);
	}
	if (OS::get_singleton()) {
		const List<String> args = OS::get_singleton()->get_cmdline_args();
		for (const List<String>::Element *E = args.front(); E; E = E->next()) {
			const String &a = E->get();
			if (a.begins_with("--fixed-fps=")) {
				const String v = a.substr(12).strip_edges();
				if (v.is_valid_int() && v.to_int() > 0) {
					return v.to_int();
				}
			} else if (a == "--fixed-fps" && E->next()) {
				const String v = E->next()->get().strip_edges();
				if (v.is_valid_int() && v.to_int() > 0) {
					return v.to_int();
				}
			}
		}
	}
	if (Engine::get_singleton()) {
		if (Engine::get_singleton()->is_sim_clock_enabled()) {
			return 60;
		}
		const double step_s = Engine::get_singleton()->get_process_step();
		if (step_s > 0.0) {
			return int64_t(Math::round(1.0 / step_s));
		}
	}
	return 0;
}

uint64_t AgentReplay::compute_current_physics_phase(int64_t p_fixed_fps, int64_t p_physics_tps) {
	if (p_fixed_fps <= 0 || p_physics_tps <= 0 || !Engine::get_singleton()) {
		return 0;
	}
	if (Engine::get_singleton()->is_sim_clock_enabled()) {
		return AgentBridgeHooks::get_sim_physics_phase() % uint64_t(p_fixed_fps);
	}
	const uint64_t f = AgentBridge::get_singleton() ? AgentBridge::get_singleton()->get_steps_since_load() : Engine::get_singleton()->get_frames_drawn();
	return (f * uint64_t(p_physics_tps)) % uint64_t(p_fixed_fps);
}

void AgentReplay::capture_live_window_and_focus() {
	if (DisplayServer *ds = DisplayServer::get_singleton()) {
		live_input.window_size = ds->window_get_size(DisplayServerEnums::MAIN_WINDOW_ID);
		live_input.focused = ds->window_is_focused(DisplayServerEnums::MAIN_WINDOW_ID);
	}
}

void AgentReplay::finalize_recording() {
	if (!recording) {
		return;
	}
	recording = false;
	uint64_t min_dur = record_cursor;
	if (!events.is_empty()) {
		min_dur = MAX(min_dur, events[events.size() - 1].step + 1);
	}
	duration_steps = MIN(MAX_DURATION_STEPS, MAX(duration_steps, min_dur));
}

bool AgentReplay::is_bookmark_id_used(const String &p_id) const {
	for (const AgentTapeBookmark &bm : bookmarks) {
		if (bm.id == p_id) {
			return true;
		}
	}
	for (const AgentTapeBookmark &bm : pending_pre_bookmarks) {
		if (bm.id == p_id) {
			return true;
		}
	}
	return false;
}

String AgentReplay::allocate_unique_bookmark_id() {
	while (true) {
		const String cand = vformat("bm_%04d", int64_t(++bookmark_seq_counter));
		if (!is_bookmark_id_used(cand)) {
			return cand;
		}
	}
}

bool AgentReplay::validate_and_canonicalize_input(const Dictionary &p_args, Dictionary &r_canon, String &r_err) {
	String kind_raw;
	if (!read_strict_string_arg(p_args, "kind", true, kind_raw, r_err)) {
		return false;
	}
	const String kind = kind_raw.strip_edges().to_lower();
	Dictionary canon;
	canon["kind"] = kind;

	if (kind == "key") {
		String key_name;
		if (!read_strict_string_arg(p_args, "key", true, key_name, r_err)) {
			return false;
		}
		const Key k = find_keycode(key_name);
		if (k == Key::NONE || (uint32_t(k) & uint32_t(KeyModifierMask::MODIFIER_MASK)) != 0) {
			r_err = vformat("unknown or modifier-combined key '%s' (inject modifier keys separately)", key_name);
			return false;
		}
		String phys_name;
		if (p_args.has("physical_key")) {
			if (!read_strict_string_arg(p_args, "physical_key", true, phys_name, r_err)) {
				return false;
			}
			const Key pk = find_keycode(phys_name);
			if (pk == Key::NONE || (uint32_t(pk) & uint32_t(KeyModifierMask::MODIFIER_MASK)) != 0) {
				r_err = vformat("unknown or modifier-combined physical_key '%s'", phys_name);
				return false;
			}
			canon["physical_key"] = phys_name;
		}
		bool pressed = true;
		if (!read_strict_bool_arg(p_args, "pressed", true, pressed, r_err)) {
			return false;
		}
		canon["key"] = key_name;
		canon["pressed"] = pressed;
		r_canon = canon;
		return true;
	}

	if (kind == "action") {
		String act;
		bool pressed = true;
		if (!read_strict_string_arg(p_args, "action", true, act, r_err) ||
				!read_strict_bool_arg(p_args, "pressed", true, pressed, r_err)) {
			return false;
		}
		if (act.length() > 128) {
			r_err = "action name exceeds 128 characters";
			return false;
		}
		canon["action"] = act;
		canon["pressed"] = pressed;
		r_canon = canon;
		return true;
	}

	if (kind == "focus_in" || kind == "focus_out") {
		r_canon = canon;
		return true;
	}

	if (kind == "window_resize") {
		int64_t rw = 0;
		int64_t rh = 0;
		if (p_args.has("position")) {
			Vector2 sz;
			if (!read_finite_vec2(p_args["position"], sz)) {
				r_err = "position must be [width,height]";
				return false;
			}
			const double dw = Math::round(double(sz.x));
			const double dh = Math::round(double(sz.y));
			if (!std::isfinite(dw) || !std::isfinite(dh) || dw < 1.0 || dw > 8192.0 || dh < 1.0 || dh > 8192.0) {
				r_err = "window_resize dimensions must be within 1..8192";
				return false;
			}
			rw = int64_t(dw);
			rh = int64_t(dh);
		} else {
			if (!p_args.has("width") || !p_args.has("height") ||
					!read_required_int_arg(p_args, "width", 1, 8192, rw, r_err) ||
					!read_required_int_arg(p_args, "height", 1, 8192, rh, r_err)) {
				if (r_err.is_empty()) {
					r_err = "missing width/height or position=[w,h]";
				}
				return false;
			}
		}
		Array pos;
		pos.push_back(rw);
		pos.push_back(rh);
		canon["position"] = pos;
		r_canon = canon;
		return true;
	}

	if (kind == "gamepad") {
		int64_t device = 0;
		if (!read_strict_int_arg(p_args, "device", 0, 0, AgentInputBaseline::MAX_GAMEPADS - 1, device, r_err)) {
			return false;
		}
		String op_raw;
		if (!read_strict_string_arg(p_args, "action", true, op_raw, r_err)) {
			return false;
		}
		const String op = op_raw.strip_edges().to_lower();
		canon["device"] = device;
		canon["action"] = op;
		if (op == "connect" || op == "disconnect") {
			String name = "Flintwake Virtual Gamepad";
			String guid;
			if (p_args.has("name") && !read_strict_string_arg(p_args, "name", false, name, r_err)) {
				return false;
			}
			if (p_args.has("guid") && !read_strict_string_arg(p_args, "guid", false, guid, r_err)) {
				return false;
			}
			if (op == "connect") {
				canon["name"] = name.substr(0, 128);
				if (!guid.is_empty()) {
					canon["guid"] = guid.substr(0, 128);
				}
			}
			r_canon = canon;
			return true;
		}
		if (op == "button") {
			int64_t btn = 0;
			bool pressed = true;
			if (!read_strict_int_arg(p_args, "button", 0, 0, 31, btn, r_err) ||
					!read_strict_bool_arg(p_args, "pressed", true, pressed, r_err)) {
				return false;
			}
			canon["button"] = btn;
			canon["pressed"] = pressed;
			r_canon = canon;
			return true;
		}
		if (op == "axis") {
			int64_t axis_idx = 0;
			double val = 0.0;
			if (!read_strict_int_arg(p_args, "axis", 0, 0, int64_t(JoyAxis::MAX) - 1, axis_idx, r_err)) {
				return false;
			}
			if (!p_args.has("value") || !read_strict_number_arg(p_args, "value", 0.0, -1.0, 1.0, val, r_err)) {
				if (r_err.is_empty()) {
					r_err = "gamepad axis requires finite 'value' in [-1.0, 1.0]";
				}
				return false;
			}
			canon["axis"] = axis_idx;
			canon["value"] = val;
			r_canon = canon;
			return true;
		}
		r_err = vformat("unsupported gamepad action '%s' (expected connect|disconnect|button|axis)", op);
		return false;
	}

	if (kind == "mouse_button" || kind == "mouse_motion") {
		if (p_args.has("position")) {
			Vector2 pt;
			if (!read_finite_vec2(p_args["position"], pt)) {
				r_err = "position must be [x,y] finite floats";
				return false;
			}
			Array pos;
			pos.push_back(double(pt.x));
			pos.push_back(double(pt.y));
			canon["position"] = pos;
		}
		if (kind == "mouse_button") {
			int64_t btn_idx = 1;
			bool pressed = true;
			if (!read_strict_int_arg(p_args, "button", 1, 1, 9, btn_idx, r_err) ||
					!read_strict_bool_arg(p_args, "pressed", true, pressed, r_err)) {
				return false;
			}
			canon["button"] = btn_idx;
			canon["pressed"] = pressed;
		}
		r_canon = canon;
		return true;
	}

	r_err = vformat("unsupported input kind '%s'", kind);
	return false;
}

void AgentReplay::apply_canonical_event_to_baseline(AgentInputBaseline &r_base, const Dictionary &p_canon) {
	const String kind = p_canon.get("kind", "");
	if (kind == "key") {
		const Key k = find_keycode(String(p_canon.get("key", "")));
		const Key pk = p_canon.has("physical_key") ? find_keycode(String(p_canon["physical_key"])) : k;
		const bool pressed = bool(p_canon.get("pressed", true));
		const Pair<Key, Key> pair{ k, pk };
		if (pressed) {
			if (!r_base.held_keys.has(pair) && r_base.held_keys.size() < AgentInputBaseline::MAX_HELD_KEYS) {
				r_base.held_keys.push_back(pair);
			}
		} else if (!p_canon.has("physical_key")) {
			// Logical-only release removes ONLY pairs matching logical key k (never unrelated physical keys).
			for (int i = r_base.held_keys.size() - 1; i >= 0; i--) {
				if (r_base.held_keys[i].first == k) {
					r_base.held_keys.remove_at(i);
				}
			}
		} else {
			for (int i = r_base.held_keys.size() - 1; i >= 0; i--) {
				if (r_base.held_keys[i] == pair) {
					r_base.held_keys.remove_at(i);
				}
			}
		}
	} else if (kind == "action") {
		const String act = p_canon.get("action", "");
		const bool pressed = bool(p_canon.get("pressed", true));
		if (pressed) {
			if (!r_base.held_actions.has(act) && r_base.held_actions.size() < AgentInputBaseline::MAX_HELD_ACTIONS) {
				r_base.held_actions.push_back(act);
			}
		} else {
			r_base.held_actions.erase(act);
		}
	} else if (kind == "focus_in") {
		r_base.focused = true;
	} else if (kind == "focus_out") {
		r_base.focused = false;
		r_base.mouse_button_mask = {};
		r_base.held_keys.clear();
		r_base.held_actions.clear();
		if (Input::get_singleton() && Input::get_singleton()->is_ignoring_joypad_on_unfocused_application()) {
			for (int d = 0; d < AgentInputBaseline::MAX_GAMEPADS; d++) {
				r_base.gamepads[d].buttons_mask = 0;
				for (int a = 0; a < int(JoyAxis::MAX); a++) {
					r_base.gamepads[d].axes[a] = 0.0f;
				}
			}
		}
	} else if (kind == "window_resize") {
		const Array pos = p_canon["position"];
		r_base.window_size = Size2i(int(int64_t(pos[0])), int(int64_t(pos[1])));
	} else if (kind == "gamepad") {
		const int dev = int(int64_t(p_canon.get("device", 0)));
		if (dev >= 0 && dev < AgentInputBaseline::MAX_GAMEPADS) {
			AgentInputBaseline::GamepadState &gp = r_base.gamepads[dev];
			const String op = p_canon.get("action", "");
			if (op == "connect") {
				gp.connected = true;
				gp.name = p_canon.get("name", "Flintwake Virtual Gamepad");
				gp.guid = p_canon.get("guid", "");
			} else if (op == "disconnect") {
				gp.connected = false;
				gp.name = String();
				gp.guid = String();
				gp.buttons_mask = 0;
				for (int a = 0; a < int(JoyAxis::MAX); a++) {
					gp.axes[a] = 0.0f;
				}
			} else if (op == "button") {
				const int btn = int(int64_t(p_canon.get("button", 0)));
				const bool pressed = bool(p_canon.get("pressed", true));
				if (pressed) {
					gp.buttons_mask |= (uint32_t(1) << btn);
				} else {
					gp.buttons_mask &= ~(uint32_t(1) << btn);
				}
			} else if (op == "axis") {
				const int ax = int(int64_t(p_canon.get("axis", 0)));
				gp.axes[ax] = float(double(p_canon.get("value", 0.0)));
			}
		}
	} else if (kind == "mouse_button" || kind == "mouse_motion") {
		if (p_canon.has("position")) {
			const Array pos = p_canon["position"];
			r_base.last_mouse_pos = Vector2(real_t(double(pos[0])), real_t(double(pos[1])));
			r_base.has_mouse_pos = true;
		}
		if (kind == "mouse_button") {
			const MouseButton mb = MouseButton(int(int64_t(p_canon.get("button", 1))));
			const MouseButtonMask bit = mouse_button_to_mask(mb);
			if (bool(p_canon.get("pressed", true))) {
				r_base.mouse_button_mask.set_flag(bit);
			} else {
				r_base.mouse_button_mask.clear_flag(bit);
			}
		}
	}
}

void AgentReplay::dispatch_canonical_input(SceneTree *p_tree, const Dictionary &p_canon, Dictionary &r_out, bool &r_is_error) {
	r_is_error = false;
	const String kind = p_canon.get("kind", "");

	if (kind != "focus_in" && kind != "focus_out" && kind != "window_resize" && !Input::get_singleton()) {
		r_is_error = true;
		r_out["error"] = "Input singleton unavailable";
		return;
	}

	if (kind == "key") {
		const String key_name = p_canon.get("key", "");
		const Key k = find_keycode(key_name);
		const Key phys_k = p_canon.has("physical_key") ? find_keycode(String(p_canon["physical_key"])) : k;
		const bool pressed = bool(p_canon.get("pressed", true));
		const Pair<Key, Key> pair{ k, phys_k };
		if (pressed && !live_input.held_keys.has(pair) && live_input.held_keys.size() >= AgentInputBaseline::MAX_HELD_KEYS) {
			r_is_error = true;
			r_out["error"] = "maximum simultaneously held keys reached (64)";
			return;
		}

		if (pressed) {
			Ref<InputEventKey> ev;
			ev.instantiate();
			ev->set_keycode(k);
			ev->set_physical_keycode(phys_k);
			ev->set_pressed(true);
			Input::get_singleton()->parse_input_event(ev);
			if (!live_input.held_keys.has(pair)) {
				live_input.held_keys.push_back(pair);
			}
		} else if (!p_canon.has("physical_key")) {
			// Logical-only release: release every tracked (k, phys) pair matching logical key k without
			// corrupting unrelated held pairs (e.g. (Z, W) when releasing logical W).
			bool released_any = false;
			for (int i = live_input.held_keys.size() - 1; i >= 0; i--) {
				if (live_input.held_keys[i].first == k) {
					Ref<InputEventKey> ev;
					ev.instantiate();
					ev->set_keycode(live_input.held_keys[i].first);
					ev->set_physical_keycode(live_input.held_keys[i].second);
					ev->set_pressed(false);
					Input::get_singleton()->parse_input_event(ev);
					live_input.held_keys.remove_at(i);
					released_any = true;
				}
			}
			if (!released_any) {
				// Avoid clobbering another held key's physical_keycode == k on a fallback logical release.
				bool phys_in_use = false;
				for (const Pair<Key, Key> &hp : live_input.held_keys) {
					if (hp.second == k) {
						phys_in_use = true;
						break;
					}
				}
				Ref<InputEventKey> ev;
				ev.instantiate();
				ev->set_keycode(k);
				ev->set_physical_keycode(phys_in_use ? Key::NONE : k);
				ev->set_pressed(false);
				Input::get_singleton()->parse_input_event(ev);
			}
		} else {
			Ref<InputEventKey> ev;
			ev.instantiate();
			ev->set_keycode(k);
			ev->set_physical_keycode(phys_k);
			ev->set_pressed(false);
			Input::get_singleton()->parse_input_event(ev);
			for (int i = live_input.held_keys.size() - 1; i >= 0; i--) {
				if (live_input.held_keys[i] == pair) {
					live_input.held_keys.remove_at(i);
				}
			}
		}
		r_out["injected"] = "key";
		r_out["key"] = key_name;
		if (p_canon.has("physical_key")) {
			r_out["physical_key"] = p_canon["physical_key"];
		}
		r_out["pressed"] = pressed;
		return;
	}

	if (kind == "focus_in" || kind == "focus_out") {
		DisplayServer *ds = DisplayServer::get_singleton();
		if (!ds) {
			r_is_error = true;
			r_out["error"] = "DisplayServer unavailable";
			return;
		}
		Input *inp = Input::get_singleton();
		if (kind == "focus_out" && inp) {
			// Flush buffered events and explicitly release mouse buttons before focus loss
			// (Godot's release_pressed_events clears keys/actions but leaves mouse button mask intact).
			inp->flush_buffered_events();
			for (int b = 1; b <= 9; b++) {
				const MouseButton mb = MouseButton(b);
				const MouseButtonMask bit = mouse_button_to_mask(mb);
				if (live_input.mouse_button_mask.has_flag(bit)) {
					live_input.mouse_button_mask.clear_flag(bit);
					Ref<InputEventMouseButton> ev;
					ev.instantiate();
					ev->set_position(live_input.last_mouse_pos);
					ev->set_global_position(live_input.last_mouse_pos);
					ev->set_button_index(mb);
					ev->set_button_mask(live_input.mouse_button_mask);
					ev->set_pressed(false);
					inp->parse_input_event(ev);
				}
			}
			inp->flush_buffered_events();
			pending_unflushed_inputs = 0;
		}
		const DisplayServerEnums::WindowEvent wev = (kind == "focus_in")
				? DisplayServerEnums::WINDOW_EVENT_FOCUS_IN
				: DisplayServerEnums::WINDOW_EVENT_FOCUS_OUT;
		if (DisplayServerHeadless *dsh = Object::cast_to<DisplayServerHeadless>(ds)) {
			dsh->inject_window_event(wev, DisplayServerEnums::MAIN_WINDOW_ID);
		} else if (p_tree && p_tree->get_root()) {
			p_tree->notification(kind == "focus_in" ? MainLoop::NOTIFICATION_APPLICATION_FOCUS_IN : MainLoop::NOTIFICATION_APPLICATION_FOCUS_OUT);
		}
		live_input.focused = ds->window_is_focused(DisplayServerEnums::MAIN_WINDOW_ID);
		if (kind == "focus_out") {
			live_input.mouse_button_mask = {};
			live_input.held_keys.clear();
			live_input.held_actions.clear();
			if (inp && inp->is_ignoring_joypad_on_unfocused_application()) {
				for (int d = 0; d < AgentInputBaseline::MAX_GAMEPADS; d++) {
					live_input.gamepads[d].buttons_mask = 0;
					for (int a = 0; a < int(JoyAxis::MAX); a++) {
						live_input.gamepads[d].axes[a] = 0.0f;
					}
				}
			}
		}
		r_out["injected"] = kind;
		r_out["focused"] = live_input.focused;
		return;
	}

	if (kind == "window_resize") {
		DisplayServer *ds = DisplayServer::get_singleton();
		if (!ds) {
			r_is_error = true;
			r_out["error"] = "DisplayServer unavailable";
			return;
		}
		const Array pos = p_canon["position"];
		const int rw = int(int64_t(pos[0]));
		const int rh = int(int64_t(pos[1]));
		ds->window_set_size(Size2i(rw, rh), DisplayServerEnums::MAIN_WINDOW_ID);
		const Size2i actual = ds->window_get_size(DisplayServerEnums::MAIN_WINDOW_ID);
		live_input.window_size = actual;
		r_out["injected"] = "window_resize";
		r_out["width"] = actual.x;
		r_out["height"] = actual.y;
		return;
	}

	if (kind == "gamepad") {
		const int device = int(int64_t(p_canon.get("device", 0)));
		const String op = p_canon.get("action", "");
		AgentInputBaseline::GamepadState &gp = live_input.gamepads[device];
		if (op == "connect" || op == "disconnect") {
			const bool connected = (op == "connect");
			const String name = p_canon.get("name", "Flintwake Virtual Gamepad");
			const String guid = p_canon.get("guid", "");
			if (!connected) {
				Input::get_singleton()->flush_buffered_events();
				pending_unflushed_inputs = 0;
			}
			Input::get_singleton()->joy_connection_changed(device, connected, connected ? name : String(), guid);
			gp.connected = connected;
			gp.name = connected ? name : String();
			gp.guid = connected ? guid : String();
			if (!connected) {
				gp.buttons_mask = 0;
				for (int a = 0; a < int(JoyAxis::MAX); a++) {
					gp.axes[a] = 0.0f;
				}
			}
			r_out["injected"] = "gamepad";
			r_out["action"] = op;
			r_out["device"] = device;
			r_out["connected"] = connected;
			return;
		}
		if (op == "button") {
			const int btn = int(int64_t(p_canon.get("button", 0)));
			const bool pressed = bool(p_canon.get("pressed", true));
			Ref<InputEventJoypadButton> ev;
			ev.instantiate();
			ev->set_device(device);
			ev->set_button_index(JoyButton(btn));
			ev->set_pressed(pressed);
			ev->set_pressure(pressed ? 1.0f : 0.0f);
			Input::get_singleton()->parse_input_event(ev);
			if (pressed) {
				gp.buttons_mask |= (uint32_t(1) << btn);
			} else {
				gp.buttons_mask &= ~(uint32_t(1) << btn);
			}
			r_out["injected"] = "gamepad";
			r_out["action"] = "button";
			r_out["device"] = device;
			r_out["button"] = btn;
			r_out["pressed"] = pressed;
			return;
		}
		if (op == "axis") {
			const int axis_idx = int(int64_t(p_canon.get("axis", 0)));
			const double val = double(p_canon.get("value", 0.0));
			Ref<InputEventJoypadMotion> ev;
			ev.instantiate();
			ev->set_device(device);
			ev->set_axis(JoyAxis(axis_idx));
			ev->set_axis_value(float(val));
			Input::get_singleton()->parse_input_event(ev);
			gp.axes[axis_idx] = float(val);
			r_out["injected"] = "gamepad";
			r_out["action"] = "axis";
			r_out["device"] = device;
			r_out["axis"] = axis_idx;
			r_out["value"] = val;
			return;
		}
	}

	if (kind == "action") {
		const String act = p_canon.get("action", "");
		const bool pressed = bool(p_canon.get("pressed", true));
		if (pressed && !live_input.held_actions.has(act) && live_input.held_actions.size() >= AgentInputBaseline::MAX_HELD_ACTIONS) {
			r_is_error = true;
			r_out["error"] = "maximum simultaneously held actions reached (64)";
			return;
		}
		Ref<InputEventAction> ev;
		ev.instantiate();
		ev->set_action(StringName(act));
		ev->set_pressed(pressed);
		ev->set_strength(pressed ? 1.0f : 0.0f);
		Input::get_singleton()->parse_input_event(ev);
		if (pressed) {
			if (!live_input.held_actions.has(act)) {
				live_input.held_actions.push_back(act);
			}
		} else {
			live_input.held_actions.erase(act);
		}
		r_out["injected"] = "action";
		r_out["action"] = act;
		r_out["pressed"] = pressed;
		return;
	}

	if (kind == "mouse_button" || kind == "mouse_motion") {
		Vector2 pt = live_input.has_mouse_pos ? live_input.last_mouse_pos : Vector2();
		if (p_canon.has("position")) {
			const Array pos = p_canon["position"];
			pt = Vector2(real_t(double(pos[0])), real_t(double(pos[1])));
		}
		if (kind == "mouse_button") {
			const int btn_idx = int(int64_t(p_canon.get("button", 1)));
			const bool pressed = bool(p_canon.get("pressed", true));
			const MouseButton mb = MouseButton(btn_idx);
			const MouseButtonMask bit = mouse_button_to_mask(mb);
			if (pressed) {
				live_input.mouse_button_mask.set_flag(bit);
			} else {
				live_input.mouse_button_mask.clear_flag(bit);
			}
			Ref<InputEventMouseButton> ev;
			ev.instantiate();
			ev->set_position(pt);
			ev->set_global_position(pt);
			ev->set_button_index(mb);
			ev->set_button_mask(live_input.mouse_button_mask);
			ev->set_pressed(pressed);
			Input::get_singleton()->parse_input_event(ev);
			live_input.last_mouse_pos = pt;
			live_input.has_mouse_pos = true;
		} else {
			const Vector2 rel = live_input.has_mouse_pos ? (pt - live_input.last_mouse_pos) : Vector2();
			Ref<InputEventMouseMotion> ev;
			ev.instantiate();
			ev->set_position(pt);
			ev->set_global_position(pt);
			ev->set_relative(rel);
			ev->set_relative_screen_position(rel);
			ev->set_button_mask(live_input.mouse_button_mask);
			Input::get_singleton()->parse_input_event(ev);
			live_input.last_mouse_pos = pt;
			live_input.has_mouse_pos = true;
		}
		r_out["injected"] = kind;
		r_out["position"] = AgentCommands::variant_to_compact_json(pt);
		return;
	}

	r_is_error = true;
	r_out["error"] = vformat("unsupported input kind '%s'", kind);
}

void AgentReplay::note_dispatched_input_kind(const Dictionary &p_canon) {
	const String kind = p_canon.get("kind", "");
	if (kind == "key" || kind == "action" || kind == "mouse_button" || kind == "gamepad" || kind == "focus_out" || kind == "focus_in") {
		has_unobserved_physics_input_edge = true;
	}
}

Dictionary AgentReplay::execute_input_inject(SceneTree *p_tree, const Dictionary &p_args, bool p_external_call, bool &r_is_error) {
	Dictionary out;
	r_is_error = false;
	if (p_external_call && playing) {
		r_is_error = true;
		out["error"] = "cannot call input_inject while replay_tape playback is active (call replay_tape op='play_stop' first)";
		return out;
	}

	Dictionary canon;
	String err;
	if (!validate_and_canonicalize_input(p_args, canon, err)) {
		r_is_error = true;
		out["error"] = err;
		return out;
	}

	uint64_t ev_est_bytes = 0;
	if (p_external_call && recording) {
		if (uint64_t(events.size()) >= MAX_TAPE_EVENTS) {
			r_is_error = true;
			out["error"] = "replay tape event capacity reached (100000 events)";
			return out;
		}
		if (record_cursor >= MAX_DURATION_STEPS) {
			r_is_error = true;
			out["error"] = "replay tape max duration reached (10000000 steps)";
			return out;
		}
		ev_est_bytes = static_cast<uint64_t>(JSON::stringify(canon, "", false).utf8().length()) + 80ULL;
		if (running_est_bytes + ev_est_bytes > MAX_RECORDING_EST_BYTES) {
			r_is_error = true;
			out["error"] = "replay tape serialized byte budget reached (14 MiB)";
			return out;
		}
	}

	dispatch_canonical_input(p_tree, canon, out, r_is_error);
	if (r_is_error) {
		return out;
	}
	note_dispatched_input_kind(canon);

	if (p_external_call) {
		live_input_revision++;
		baseline_applied_by_rewind = false;
		live_input_matches_cursor = false;
		if (!recording) {
			tape_aligned = false;
		}
		const String kind = canon.get("kind", "");
		if (kind != "focus_in" && kind != "focus_out" && kind != "window_resize") {
			pending_unflushed_inputs++;
		}
		if (recording) {
			const uint64_t sim_now = Engine::get_singleton() ? Engine::get_singleton()->get_sim_clock_ticks_usec() : 0;
			AgentTapeEvent ev;
			ev.step = record_cursor;
			ev.seq = event_seq_counter++;
			ev.sim_usec = sim_now >= record_start_sim_usec ? (sim_now - record_start_sim_usec) : 0;
			ev.args = canon;
			events.push_back(ev);
			running_est_bytes += ev_est_bytes;
			out["tape_recorded"] = true;
			out["tape_step"] = int64_t(ev.step);
			out["tape_seq"] = int64_t(ev.seq);
		}
	}
	return out;
}

bool AgentReplay::on_capture_resize(int p_width, int p_height, String &r_err) {
	if (playing) {
		r_err = "cannot resize viewport via capture_frame while replay_tape playback is active";
		return false;
	}
	if (recording) {
		if (uint64_t(events.size()) >= MAX_TAPE_EVENTS) {
			r_err = "replay tape event capacity reached (100000 events)";
			return false;
		}
		if (record_cursor >= MAX_DURATION_STEPS) {
			r_err = "replay tape max duration reached (10000000 steps)";
			return false;
		}
		if (running_est_bytes + 128ULL > MAX_RECORDING_EST_BYTES) {
			r_err = "replay tape serialized byte budget reached (14 MiB)";
			return false;
		}
	}
	live_input.window_size = Size2i(p_width, p_height);
	live_input_revision++;
	baseline_applied_by_rewind = false;
	live_input_matches_cursor = false;
	if (!recording) {
		tape_aligned = false;
	}
	if (recording) {
		Dictionary canon;
		canon["kind"] = "window_resize";
		Array pos;
		pos.push_back(int64_t(p_width));
		pos.push_back(int64_t(p_height));
		canon["position"] = pos;
		const uint64_t sim_now = Engine::get_singleton() ? Engine::get_singleton()->get_sim_clock_ticks_usec() : 0;
		AgentTapeEvent ev;
		ev.step = record_cursor;
		ev.seq = event_seq_counter++;
		ev.sim_usec = sim_now >= record_start_sim_usec ? (sim_now - record_start_sim_usec) : 0;
		ev.args = canon;
		events.push_back(ev);
		running_est_bytes += 128ULL;
	}
	return true;
}

// Silent, diff-based input baseline restoration:
// - Temporarily disables root viewport event dispatch so zero spurious _input() callbacks fire.
// - Transitions ONLY inputs that differ between live_input and p_target (preserving already-held state).
// - Updates gamepad axes via InputEventJoypadMotion so InputMap joystick-bound actions stay accurate.
// - Synchronously bumps Engine physics & process edge counters unconditionally so neither baseline transitions
//   nor unstepped pre-rewind injections leak spurious is_action_just_pressed/released edges.
void AgentReplay::restore_full_input_baseline(SceneTree *p_tree, const AgentInputBaseline &p_target) {
	Window *root = p_tree ? p_tree->get_root() : nullptr;
	const bool prev_input_disabled = root ? root->is_input_disabled() : false;
	if (root) {
		root->set_disable_input(true);
	}

	Input *inp = Input::get_singleton();
	bool transitioned_digital = false;
	if (inp) {
		// 1. Diff held keys: release keys not in target, press keys newly in target.
		Vector<Pair<Key, Key>> to_release_keys;
		for (const Pair<Key, Key> &kv : live_input.held_keys) {
			if (!p_target.held_keys.has(kv)) {
				to_release_keys.push_back(kv);
			}
		}
		for (const Pair<Key, Key> &kv : to_release_keys) {
			Ref<InputEventKey> ev;
			ev.instantiate();
			ev->set_keycode(kv.first);
			ev->set_physical_keycode(kv.second);
			ev->set_pressed(false);
			inp->parse_input_event(ev);
			live_input.held_keys.erase(kv);
			transitioned_digital = true;
		}

		// 2. Diff held actions: release actions not in target.
		Vector<String> to_release_acts;
		for (const String &act : live_input.held_actions) {
			if (!p_target.held_actions.has(act)) {
				to_release_acts.push_back(act);
			}
		}
		for (const String &act : to_release_acts) {
			Ref<InputEventAction> ev;
			ev.instantiate();
			ev->set_action(StringName(act));
			ev->set_pressed(false);
			ev->set_strength(0.0f);
			inp->parse_input_event(ev);
			live_input.held_actions.erase(act);
			transitioned_digital = true;
		}

		// 3. Diff mouse buttons (releases first).
		for (int b = 1; b <= 9; b++) {
			const MouseButton mb = MouseButton(b);
			const MouseButtonMask bit = mouse_button_to_mask(mb);
			if (live_input.mouse_button_mask.has_flag(bit) && !p_target.mouse_button_mask.has_flag(bit)) {
				live_input.mouse_button_mask.clear_flag(bit);
				Ref<InputEventMouseButton> ev;
				ev.instantiate();
				ev->set_position(live_input.last_mouse_pos);
				ev->set_global_position(live_input.last_mouse_pos);
				ev->set_button_index(mb);
				ev->set_button_mask(live_input.mouse_button_mask);
				ev->set_pressed(false);
				inp->parse_input_event(ev);
				transitioned_digital = true;
			}
		}

		// 4. Reconcile gamepad buttons (releases) and connection identity.
		for (int d = 0; d < AgentInputBaseline::MAX_GAMEPADS; d++) {
			AgentInputBaseline::GamepadState &cur_gp = live_input.gamepads[d];
			const AgentInputBaseline::GamepadState &tgt_gp = p_target.gamepads[d];
			const bool identity_differs = cur_gp.connected && tgt_gp.connected && (cur_gp.name != tgt_gp.name || cur_gp.guid != tgt_gp.guid);
			const uint32_t drop_mask = (identity_differs || !tgt_gp.connected) ? cur_gp.buttons_mask : (cur_gp.buttons_mask & ~tgt_gp.buttons_mask);
			for (int b = 0; b < 32; b++) {
				if (drop_mask & (uint32_t(1) << b)) {
					Ref<InputEventJoypadButton> ev;
					ev.instantiate();
					ev->set_device(d);
					ev->set_button_index(JoyButton(b));
					ev->set_pressed(false);
					ev->set_pressure(0.0f);
					inp->parse_input_event(ev);
					cur_gp.buttons_mask &= ~(uint32_t(1) << b);
					transitioned_digital = true;
				}
			}
			if ((cur_gp.connected && !tgt_gp.connected) || identity_differs) {
				for (int a = 0; a < int(JoyAxis::MAX); a++) {
					if (cur_gp.axes[a] != 0.0f) {
						Ref<InputEventJoypadMotion> ev;
						ev.instantiate();
						ev->set_device(d);
						ev->set_axis(JoyAxis(a));
						ev->set_axis_value(0.0f);
						inp->parse_input_event(ev);
						cur_gp.axes[a] = 0.0f;
						transitioned_digital = true;
					}
				}
			}
		}
		inp->flush_buffered_events();

		for (int d = 0; d < AgentInputBaseline::MAX_GAMEPADS; d++) {
			AgentInputBaseline::GamepadState &cur_gp = live_input.gamepads[d];
			const AgentInputBaseline::GamepadState &tgt_gp = p_target.gamepads[d];
			const bool identity_differs = cur_gp.connected && tgt_gp.connected && (cur_gp.name != tgt_gp.name || cur_gp.guid != tgt_gp.guid);
			if ((cur_gp.connected && !tgt_gp.connected) || identity_differs) {
				inp->joy_connection_changed(d, false, String(), String());
				cur_gp.connected = false;
				cur_gp.name = String();
				cur_gp.guid = String();
			}
			if (!cur_gp.connected && tgt_gp.connected) {
				inp->joy_connection_changed(d, true, tgt_gp.name, tgt_gp.guid);
				cur_gp.connected = true;
				cur_gp.name = tgt_gp.name;
				cur_gp.guid = tgt_gp.guid;
			}
		}

		// 5. Restore window size and focus state BEFORE pressing target held inputs (focus_out clears inputs).
		if (DisplayServer *ds = DisplayServer::get_singleton()) {
			if (p_target.window_size.x > 0 && p_target.window_size.y > 0) {
				const Size2i cur_sz = ds->window_get_size(DisplayServerEnums::MAIN_WINDOW_ID);
				if (cur_sz != p_target.window_size) {
					ds->window_set_size(p_target.window_size, DisplayServerEnums::MAIN_WINDOW_ID);
				}
				live_input.window_size = ds->window_get_size(DisplayServerEnums::MAIN_WINDOW_ID);
			}
			const bool cur_focus = ds->window_is_focused(DisplayServerEnums::MAIN_WINDOW_ID);
			if (cur_focus != p_target.focused) {
				const DisplayServerEnums::WindowEvent wev = p_target.focused
						? DisplayServerEnums::WINDOW_EVENT_FOCUS_IN
						: DisplayServerEnums::WINDOW_EVENT_FOCUS_OUT;
				if (DisplayServerHeadless *dsh = Object::cast_to<DisplayServerHeadless>(ds)) {
					dsh->inject_window_event(wev, DisplayServerEnums::MAIN_WINDOW_ID);
				} else if (root) {
					p_tree->notification(p_target.focused ? MainLoop::NOTIFICATION_APPLICATION_FOCUS_IN : MainLoop::NOTIFICATION_APPLICATION_FOCUS_OUT);
				}
				if (!p_target.focused) {
					live_input.held_keys.clear();
					live_input.held_actions.clear();
				}
			}
			live_input.focused = ds->window_is_focused(DisplayServerEnums::MAIN_WINDOW_ID);
		}

		// 6. Restore mouse position & press newly required mouse buttons, keys, actions, and gamepad state.
		live_input.has_mouse_pos = p_target.has_mouse_pos;
		live_input.last_mouse_pos = p_target.has_mouse_pos ? p_target.last_mouse_pos : Vector2();
		inp->set_mouse_position(live_input.last_mouse_pos);

		for (int b = 1; b <= 9; b++) {
			const MouseButton mb = MouseButton(b);
			const MouseButtonMask bit = mouse_button_to_mask(mb);
			if (p_target.mouse_button_mask.has_flag(bit) && !live_input.mouse_button_mask.has_flag(bit)) {
				live_input.mouse_button_mask.set_flag(bit);
				Ref<InputEventMouseButton> ev;
				ev.instantiate();
				ev->set_position(live_input.last_mouse_pos);
				ev->set_global_position(live_input.last_mouse_pos);
				ev->set_button_index(mb);
				ev->set_button_mask(live_input.mouse_button_mask);
				ev->set_pressed(true);
				inp->parse_input_event(ev);
				transitioned_digital = true;
			}
		}

		for (const Pair<Key, Key> &kv : p_target.held_keys) {
			if (!live_input.held_keys.has(kv)) {
				Ref<InputEventKey> ev;
				ev.instantiate();
				ev->set_keycode(kv.first);
				ev->set_physical_keycode(kv.second);
				ev->set_pressed(true);
				inp->parse_input_event(ev);
				live_input.held_keys.push_back(kv);
				transitioned_digital = true;
			}
		}

		for (const String &act : p_target.held_actions) {
			if (!live_input.held_actions.has(act)) {
				Ref<InputEventAction> ev;
				ev.instantiate();
				ev->set_action(StringName(act));
				ev->set_pressed(true);
				ev->set_strength(1.0f);
				inp->parse_input_event(ev);
				live_input.held_actions.push_back(act);
				transitioned_digital = true;
			}
		}

		for (int d = 0; d < AgentInputBaseline::MAX_GAMEPADS; d++) {
			const AgentInputBaseline::GamepadState &tgt_gp = p_target.gamepads[d];
			AgentInputBaseline::GamepadState &cur_gp = live_input.gamepads[d];
			for (int b = 0; b < 32; b++) {
				const uint32_t bit = uint32_t(1) << b;
				if ((tgt_gp.buttons_mask & bit) && !(cur_gp.buttons_mask & bit)) {
					Ref<InputEventJoypadButton> ev;
					ev.instantiate();
					ev->set_device(d);
					ev->set_button_index(JoyButton(b));
					ev->set_pressed(true);
					ev->set_pressure(1.0f);
					inp->parse_input_event(ev);
					cur_gp.buttons_mask |= bit;
					transitioned_digital = true;
				}
			}
			for (int a = 0; a < int(JoyAxis::MAX); a++) {
				if (cur_gp.axes[a] != tgt_gp.axes[a]) {
					// Parse motion event while root input is disabled so InputMap joystick-bound actions
					// (e.g. ui_left / move_left) update accurately alongside Input.get_joy_axis().
					Ref<InputEventJoypadMotion> ev;
					ev.instantiate();
					ev->set_device(d);
					ev->set_axis(JoyAxis(a));
					ev->set_axis_value(tgt_gp.axes[a]);
					inp->parse_input_event(ev);
					cur_gp.axes[a] = tgt_gp.axes[a];
					transitioned_digital = true;
				}
			}
		}

		inp->flush_buffered_events();
	}

	if (root) {
		root->set_disable_input(prev_input_disabled);
	}
	live_input_revision++;
	pending_unflushed_inputs = 0;
	has_unobserved_physics_input_edge = false;
	(void)transitioned_digital;
	// Synchronously advance Engine physics & process edge counters unconditionally so:
	// - Neither baseline-restored transitions nor unstepped pre-rewind inputs report spurious just_pressed/released edges.
	// - Subsequent tape step-0 events still fire genuine just_pressed/released edges.
	// - step_frames never counts this bump as a phantom physics tick!
	AgentBridgeHooks::bump_input_edge_frames_sync(true, true);
}

uint64_t AgentReplay::lower_bound_event_index(const Vector<AgentTapeEvent> &p_events, uint64_t p_step) const {
	uint64_t idx = 0;
	while (idx < uint64_t(p_events.size()) && p_events[int(idx)].step < p_step) {
		idx++;
	}
	return idx;
}

uint64_t AgentReplay::upper_bound_event_index(const Vector<AgentTapeEvent> &p_events, uint64_t p_step) const {
	uint64_t idx = 0;
	while (idx < uint64_t(p_events.size()) && p_events[int(idx)].step <= p_step) {
		idx++;
	}
	return idx;
}

bool AgentReplay::find_bookmark(const String &p_query, AgentTapeBookmark &r_bm, String &r_err) const {
	Vector<AgentTapeBookmark> all;
	for (const AgentTapeBookmark &bm : bookmarks) {
		all.push_back(bm);
	}
	for (const AgentTapeBookmark &bm : pending_pre_bookmarks) {
		all.push_back(bm);
	}
	if (all.is_empty()) {
		r_err = "no replay bookmarks exist (call replay_tape op='bookmark' first)";
		return false;
	}
	const String q = p_query.strip_edges();
	if (q.is_empty()) {
		r_bm = all[all.size() - 1];
		return true;
	}
	for (int i = all.size() - 1; i >= 0; i--) {
		if (all[i].id == q) {
			r_bm = all[i];
			return true;
		}
	}
	int match_idx = -1;
	int match_count = 0;
	for (int i = all.size() - 1; i >= 0; i--) {
		if (all[i].label == q) {
			if (match_idx < 0) {
				match_idx = i;
			}
			match_count++;
		}
	}
	if (match_count == 1) {
		r_bm = all[match_idx];
		return true;
	}
	if (match_count > 1) {
		r_err = vformat("ambiguous bookmark label '%s' (%d matches; pass explicit bookmark id)", q, match_count);
		return false;
	}
	r_err = vformat("bookmark '%s' not found", q);
	return false;
}

Array AgentReplay::build_bookmarks_array() const {
	Array arr;
	for (const AgentTapeBookmark &bm : bookmarks) {
		Dictionary d;
		d["id"] = bm.id;
		d["label"] = bm.label;
		d["snapshot_id"] = bm.snapshot_id;
		d["tape_step"] = int64_t(bm.tape_step);
		d["next_event_index"] = int64_t(bm.next_event_index);
		d["steps_since_load"] = int64_t(bm.steps_since_load);
		d["unowned_skipped"] = bm.unowned_skipped;
		d["pending"] = false;
		arr.push_back(d);
	}
	for (const AgentTapeBookmark &bm : pending_pre_bookmarks) {
		Dictionary d;
		d["id"] = bm.id;
		d["label"] = bm.label;
		d["snapshot_id"] = bm.snapshot_id;
		d["tape_step"] = int64_t(bm.tape_step);
		d["next_event_index"] = int64_t(bm.next_event_index);
		d["steps_since_load"] = int64_t(bm.steps_since_load);
		d["unowned_skipped"] = bm.unowned_skipped;
		d["pending"] = true;
		arr.push_back(d);
	}
	return arr;
}

// Neither a tape nor a bookmark holds these two, so they stay as they are now.
static void name_pause_and_speed(const SceneTree *p_tree, Dictionary &r_out) {
	Dictionary now;
	if (p_tree && p_tree->is_paused()) {
		now["paused"] = true;
	}
	if (const double scale = Engine::get_singleton()->get_time_scale(); !Math::is_equal_approx(scale, 1.0)) {
		now["time_scale"] = scale;
	}
	if (!now.is_empty()) {
		r_out["kept_as_now"] = now;
	}
}

Dictionary AgentReplay::build_status_dict() const {
	Dictionary out;
	out["recording"] = recording;
	out["playing"] = playing;
	out["completed"] = completed;
	out["tape_aligned"] = tape_aligned;
	out["tape_id"] = tape_id;
	out["scene_file_path"] = scene_file_path;
	out["cursor"] = int64_t(recording ? record_cursor : play_cursor);
	out["next_event_index"] = int64_t(recording ? uint64_t(events.size()) : play_next_event_index);
	out["duration_steps"] = int64_t(duration_steps);
	out["event_count"] = events.size();
	out["fixed_fps"] = recorded_fixed_fps;
	out["physics_ticks_per_second"] = recorded_physics_tps;
	out["recorded_physics_steps"] = int64_t(recorded_physics_steps);
	out["observed_physics_steps"] = int64_t(observed_physics_steps);
	out["rollback_scope"] = "storage_properties";
	out["clock_rewound"] = false;
	if (!last_playback_error.is_empty()) {
		out["last_playback_error"] = last_playback_error;
	}
	out["bookmarks"] = build_bookmarks_array();
	return out;
}

Dictionary AgentReplay::execute_replay_tape(AgentBridge *p_bridge, SceneTree *p_tree, const Dictionary &p_args, bool &r_is_error) {
	Dictionary out;
	r_is_error = false;
	String err;

	static const char *ALLOWED_KEYS[] = { "op", "name", "bookmark", "label", "from_step", "overwrite" };
	if (!validate_allowed_keys(p_args, ALLOWED_KEYS, sizeof(ALLOWED_KEYS) / sizeof(ALLOWED_KEYS[0]), err)) {
		r_is_error = true;
		out["error"] = err;
		return out;
	}

	String op_raw;
	if (!read_strict_string_arg(p_args, "op", true, op_raw, err)) {
		r_is_error = true;
		out["error"] = err;
		return out;
	}
	const String op = op_raw.strip_edges().to_lower();

	if (op == "status") {
		out = build_status_dict();
		out["op"] = "status";
		return out;
	}

	if (op == "record_start") {
		if (!p_bridge->is_paused_mode()) {
			r_is_error = true;
			out["error"] = "replay_tape record_start requires --mcp-paused for deterministic step alignment";
			return out;
		}
		if (recording) {
			r_is_error = true;
			out["error"] = "replay_tape is already recording (call record_stop first)";
			return out;
		}
		if (playing) {
			r_is_error = true;
			out["error"] = "replay_tape playback is active (call play_stop first)";
			return out;
		}
		if (pending_unflushed_inputs > 0) {
			r_is_error = true;
			out["error"] = "cannot start recording with unconsumed buffered inputs; call step_frames first";
			return out;
		}
		if (has_unobserved_physics_input_edge) {
			r_is_error = true;
			out["error"] = "cannot start recording while a prior input edge is pending physics observation; step until a physics tick runs or rewind first";
			return out;
		}
		capture_live_window_and_focus();
		const uint64_t bm_est_bytes = static_cast<uint64_t>(JSON::stringify(live_input.to_json(), "", false).utf8().length()) + 512ULL;
		if (recording && running_est_bytes + bm_est_bytes > MAX_RECORDING_EST_BYTES) {
			r_is_error = true;
			out["error"] = "replay tape serialized byte budget reached (14 MiB)";
			return out;
		}

		const uint64_t cur_rev = p_bridge->get_scene_revision();
		const uint64_t cur_steps = p_bridge->get_steps_since_load();
		const String new_tid = vformat("tape_%04d", int64_t(++tape_seq_counter));

		// Adopt only pending pre-recording bookmarks matching exact scene, step, and input revision.
		Vector<AgentTapeBookmark> carried;
		for (AgentTapeBookmark bm : pending_pre_bookmarks) {
			if (bm.scene_revision == cur_rev && bm.steps_since_load == cur_steps && bm.input_revision == live_input_revision) {
				bm.tape_id = new_tid;
				bm.tape_step = 0;
				bm.next_event_index = 0;
				bm.physics_observed_event_index = 0;
				carried.push_back(bm);
			}
		}
		pending_pre_bookmarks.clear();

		events.clear();
		bookmarks = carried;
		tape_id = new_tid;
		Node *cur_scene = p_tree ? p_tree->get_current_scene() : nullptr;
		scene_file_path = cur_scene ? cur_scene->get_scene_file_path() : String();
		recording = true;
		playing = false;
		completed = false;
		baseline_applied_by_rewind = false;
		live_input_matches_cursor = false;
		tape_aligned = true;
		event_seq_counter = 0;
		last_playback_error = String();
		record_cursor = 0;
		play_cursor = 0;
		play_next_event_index = 0;
		record_physics_observed_event_index = 0;
		play_physics_observed_event_index = 0;
		duration_steps = 0;
		record_start_sim_usec = Engine::get_singleton() ? Engine::get_singleton()->get_sim_clock_ticks_usec() : 0;
		record_start_physics_frames = Engine::get_singleton() ? Engine::get_singleton()->get_physics_frames() : 0;
		recorded_physics_steps = 0;
		observed_physics_steps = 0;
		recorded_physics_tps = Engine::get_singleton() ? Engine::get_singleton()->get_physics_ticks_per_second() : 60;
		recorded_fixed_fps = detect_configured_fixed_fps();
		initial_window_size = live_input.window_size;
		initial_baseline = live_input;
		// Account for initial baseline + adopted bookmark baselines in running byte cap (symmetric with 16 MiB save/load).
		running_est_bytes = static_cast<uint64_t>(JSON::stringify(initial_baseline.to_json(), "", false).utf8().length()) + 1024ULL;
		for (const AgentTapeBookmark &cbm : bookmarks) {
			running_est_bytes += static_cast<uint64_t>(JSON::stringify(cbm.baseline.to_json(), "", false).utf8().length()) + 512ULL;
		}

		out = build_status_dict();
		out["op"] = "record_start";
		out["adopted_bookmarks"] = carried.size();
		return out;
	}

	if (op == "record_stop") {
		if (!recording) {
			r_is_error = true;
			out["error"] = "replay_tape is not currently recording";
			return out;
		}
		uint64_t unconsumed = 0;
		for (int i = events.size() - 1; i >= 0; i--) {
			if (events[i].step >= record_cursor) {
				unconsumed++;
			} else {
				break;
			}
		}
		finalize_recording();
		play_cursor = duration_steps;
		play_next_event_index = uint64_t(events.size());
		completed = false;
		baseline_applied_by_rewind = false;
		live_input_matches_cursor = false;
		tape_aligned = false;

		out = build_status_dict();
		out["op"] = "record_stop";
		out["unconsumed_terminal_events"] = int64_t(unconsumed);
		return out;
	}

	if (op == "bookmark") {
		AgentJournal *journal = p_bridge->get_journal();
		if (!journal || !journal->is_initialized()) {
			r_is_error = true;
			out["error"] = "AgentJournal unavailable for replay bookmark";
			return out;
		}
		if (pending_unflushed_inputs > 0) {
			r_is_error = true;
			out["error"] = "cannot create bookmark with unconsumed buffered inputs; call step_frames first so inputs commit to scene state";
			return out;
		}
		if (!recording && !(playing && tape_aligned) && has_unobserved_physics_input_edge) {
			r_is_error = true;
			out["error"] = "cannot create detached/idle bookmark while a prior input edge is pending physics observation; step until a physics tick runs or rewind first";
			return out;
		}
		String label;
		if (!read_strict_string_arg(p_args, "label", false, label, err)) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		if (label.length() > 64) {
			r_is_error = true;
			out["error"] = "bookmark label exceeds 64 characters";
			return out;
		}
		if (bookmarks.size() + pending_pre_bookmarks.size() >= MAX_BOOKMARKS) {
			r_is_error = true;
			out["error"] = "bookmark limit reached (64 bookmarks)";
			return out;
		}

		capture_live_window_and_focus();
		const uint64_t bm_est_bytes = static_cast<uint64_t>(JSON::stringify(live_input.to_json(), "", false).utf8().length()) + 512ULL;
		if (recording && running_est_bytes + bm_est_bytes > MAX_RECORDING_EST_BYTES) {
			r_is_error = true;
			out["error"] = "replay tape serialized byte budget reached (14 MiB)";
			return out;
		}

		Dictionary snap_out;
		const String bm_id = allocate_unique_bookmark_id();
		const String snap_label = label.is_empty() ? ("replay_" + bm_id) : ("replay:" + label);
		if (journal->snapshot_create(p_tree, snap_label, p_bridge->get_steps_since_load(), p_bridge->get_physics_steps_since_load(), p_bridge->is_physics_query_sync_pending(), snap_out, err) != OK) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}

		const int64_t ffps = detect_configured_fixed_fps();
		const int64_t ptps = Engine::get_singleton() ? Engine::get_singleton()->get_physics_ticks_per_second() : 60;

		AgentTapeBookmark bm;
		bm.id = bm_id;
		bm.label = label;
		bm.snapshot_id = snap_out.get("snapshot_id", "");
		bm.snapshot_sha256 = snap_out.get("sha256", "");
		bm.steps_since_load = p_bridge->get_steps_since_load();
		bm.sim_ticks_usec = Engine::get_singleton() ? Engine::get_singleton()->get_sim_clock_ticks_usec() : 0;
		bm.physics_frames = Engine::get_singleton() ? Engine::get_singleton()->get_physics_frames() : 0;
		bm.physics_phase = compute_current_physics_phase(ffps, ptps);
		bm.scene_revision = p_bridge->get_scene_revision();
		bm.input_revision = live_input_revision;
		bm.unowned_skipped = int(snap_out.get("unowned_skipped", 0));
		bm.baseline = live_input;

		if (recording) {
			bm.tape_id = tape_id;
			bm.tape_step = record_cursor;
			bm.next_event_index = uint64_t(events.size());
			bm.physics_observed_event_index = MIN(record_physics_observed_event_index, bm.next_event_index);
			bookmarks.push_back(bm);
			running_est_bytes += bm_est_bytes;
		} else if (playing && tape_aligned) {
			bm.tape_id = tape_id;
			bm.tape_step = play_cursor;
			bm.next_event_index = play_next_event_index;
			bm.physics_observed_event_index = MIN(play_physics_observed_event_index, bm.next_event_index);
			bookmarks.push_back(bm);
		} else {
			// Idle pre-recording baseline bookmark (adoptable by the next record_start).
			bm.tape_id = String();
			bm.tape_step = 0;
			bm.next_event_index = 0;
			bm.physics_observed_event_index = 0;
			pending_pre_bookmarks.push_back(bm);
		}

		out["op"] = "bookmark";
		out["bookmark_id"] = bm.id;
		out["label"] = bm.label;
		out["snapshot_id"] = bm.snapshot_id;
		out["snapshot_sha256"] = bm.snapshot_sha256;
		out["tape_id"] = bm.tape_id;
		out["tape_step"] = int64_t(bm.tape_step);
		out["next_event_index"] = int64_t(bm.next_event_index);
		out["physics_observed_event_index"] = int64_t(bm.physics_observed_event_index);
		out["steps_since_load"] = int64_t(bm.steps_since_load);
		out["physics_phase"] = int64_t(bm.physics_phase);
		out["unowned_skipped"] = bm.unowned_skipped;
		out["rollback_scope"] = "storage_properties";
		return out;
	}

	if (op == "play") {
		if (!p_bridge->is_paused_mode()) {
			r_is_error = true;
			out["error"] = "replay_tape play requires --mcp-paused for deterministic step alignment";
			return out;
		}
		if (recording) {
			r_is_error = true;
			out["error"] = "cannot start playback while recording (call record_stop first)";
			return out;
		}
		if (playing) {
			r_is_error = true;
			out["error"] = "replay_tape playback is already active (call play_stop first)";
			return out;
		}
		if (events.is_empty() && duration_steps == 0) {
			r_is_error = true;
			out["error"] = "no recorded or loaded tape to play";
			return out;
		}
		if (pending_unflushed_inputs > 0) {
			r_is_error = true;
			out["error"] = "cannot start playback with unconsumed buffered inputs; call step_frames first";
			return out;
		}

		// Verify fixed FPS and physics tick rate compatibility before committing playback state.
		const int64_t cur_fps = detect_configured_fixed_fps();
		const int64_t cur_tps = Engine::get_singleton() ? Engine::get_singleton()->get_physics_ticks_per_second() : 60;
		if (recorded_fixed_fps > 0 && cur_fps > 0 && recorded_fixed_fps != cur_fps) {
			r_is_error = true;
			out["error"] = vformat("fixed_fps mismatch: tape recorded at %d fps, engine running at %d fps", recorded_fixed_fps, cur_fps);
			return out;
		}
		if (recorded_physics_tps > 0 && recorded_physics_tps != cur_tps) {
			r_is_error = true;
			out["error"] = vformat("physics_ticks_per_second mismatch: tape recorded at %d Hz, engine running at %d Hz", recorded_physics_tps, cur_tps);
			return out;
		}

		// Validate candidate cursor & event index in locals before mutating session state.
		uint64_t cand_cursor = play_cursor;
		uint64_t cand_next_idx = play_next_event_index;
		const bool explicit_seek = p_args.has("from_step");
		if (!explicit_seek && !tape_aligned) {
			r_is_error = true;
			out["error"] = "scene is not aligned with active tape; rewind to a bookmark of this tape first or pass explicit from_step";
			return out;
		}
		if (explicit_seek) {
			int64_t fs = 0;
			if (!read_strict_int_arg(p_args, "from_step", 0, 0, int64_t(MAX_DURATION_STEPS), fs, err)) {
				r_is_error = true;
				out["error"] = err;
				return out;
			}
			cand_cursor = uint64_t(fs);
			cand_next_idx = lower_bound_event_index(events, cand_cursor);
		}
		if (cand_cursor >= duration_steps && cand_next_idx >= uint64_t(events.size())) {
			r_is_error = true;
			out["error"] = vformat("playback cursor (%d) is already at end of tape (%d); rewind or pass from_step=0", int64_t(cand_cursor), int64_t(duration_steps));
			return out;
		}

		// Preserve live input + pending zero-tick physics edges when resuming at the exact aligned cursor
		// (e.g. rewind(mid_zt) -> play(from_step=1), or play -> step(1) -> play_stop -> play) with zero intervening edits!
		const bool seek_matches_aligned_cursor = (tape_aligned && cand_cursor == play_cursor && cand_next_idx == play_next_event_index);
		const bool reuse_live_cursor_state = (seek_matches_aligned_cursor && live_input_matches_cursor);
		if (!reuse_live_cursor_state) {
			AgentInputBaseline target_base = initial_baseline;
			if (target_base.window_size.x <= 0 || target_base.window_size.y <= 0) {
				target_base.window_size = initial_window_size;
			}
			for (uint64_t i = 0; i < cand_next_idx && i < uint64_t(events.size()); i++) {
				apply_canonical_event_to_baseline(target_base, events[int(i)].args);
			}
			restore_full_input_baseline(p_tree, target_base);
			play_physics_observed_event_index = cand_next_idx;
		}

		play_cursor = cand_cursor;
		play_next_event_index = cand_next_idx;
		playing = true;
		completed = false;
		baseline_applied_by_rewind = false;
		tape_aligned = !explicit_seek || seek_matches_aligned_cursor;
		live_input_matches_cursor = true;
		last_playback_error = String();
		play_start_physics_frames = Engine::get_singleton() ? Engine::get_singleton()->get_physics_frames() : 0;
		observed_physics_steps = 0;

		out = build_status_dict();
		out["op"] = "play";
		name_pause_and_speed(p_tree, out);
		return out;
	}

	if (op == "play_stop") {
		playing = false;
		out = build_status_dict();
		out["op"] = "play_stop";
		return out;
	}

	if (op == "save") {
		AgentJournal *journal = p_bridge->get_journal();
		if (!journal || !journal->is_initialized()) {
			r_is_error = true;
			out["error"] = "AgentJournal unavailable for saving .gdtape";
			return out;
		}
		if (recording) {
			r_is_error = true;
			out["error"] = "stop recording before saving tape (call record_stop first)";
			return out;
		}
		String name;
		bool overwrite = false;
		if (!read_strict_string_arg(p_args, "name", true, name, err) ||
				!read_strict_bool_arg(p_args, "overwrite", false, overwrite, err)) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}

		Dictionary root;
		root["format"] = "flintwake_gdtape";
		root["version"] = 1;
		root["tape_id"] = tape_id;
		root["scene_file_path"] = scene_file_path;
		root["duration_steps"] = int64_t(duration_steps);
		root["fixed_fps"] = recorded_fixed_fps;
		root["physics_ticks_per_second"] = recorded_physics_tps;
		root["recorded_physics_steps"] = int64_t(recorded_physics_steps);
		Array ws;
		ws.push_back(initial_window_size.x);
		ws.push_back(initial_window_size.y);
		root["initial_window_size"] = ws;
		root["initial_baseline"] = initial_baseline.to_json();

		Array ev_arr;
		for (const AgentTapeEvent &ev : events) {
			Dictionary ed;
			ed["step"] = int64_t(ev.step);
			ed["seq"] = int64_t(ev.seq);
			ed["sim_usec"] = int64_t(ev.sim_usec);
			ed["args"] = ev.args;
			ev_arr.push_back(ed);
		}
		root["events"] = ev_arr;

		Array bm_arr;
		for (const AgentTapeBookmark &bm : bookmarks) {
			Dictionary bd;
			bd["id"] = bm.id;
			bd["label"] = bm.label;
			bd["snapshot_id"] = bm.snapshot_id;
			bd["snapshot_sha256"] = bm.snapshot_sha256;
			bd["tape_step"] = int64_t(bm.tape_step);
			bd["next_event_index"] = int64_t(bm.next_event_index);
			bd["physics_observed_event_index"] = int64_t(bm.physics_observed_event_index);
			bd["steps_since_load"] = int64_t(bm.steps_since_load);
			bd["sim_ticks_usec"] = int64_t(bm.sim_ticks_usec);
			bd["physics_phase"] = int64_t(bm.physics_phase);
			bd["unowned_skipped"] = bm.unowned_skipped;
			bd["baseline"] = bm.baseline.to_json();
			bm_arr.push_back(bd);
		}
		root["bookmarks"] = bm_arr;

		// Compact JSON guarantees symmetric recording/save size budget.
		const String json_text = JSON::stringify(root, "", true, true) + "\n";
		String saved_path;
		String digest;
		if (journal->write_tape_json(name, json_text, overwrite, saved_path, digest, err) != OK) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		Dictionary log_d;
		log_d["name"] = name.strip_edges();
		log_d["tape_id"] = tape_id;
		log_d["event_count"] = events.size();
		log_d["duration_steps"] = int64_t(duration_steps);
		log_d["sha256"] = digest;
		if (journal->log_mutation("replay_tape_save", log_d) != OK) {
			r_is_error = true;
			out["error"] = "tape saved on disk but durable journal append failed";
			return out;
		}

		out["op"] = "save";
		out["name"] = name.strip_edges();
		out["path"] = saved_path;
		out["sha256"] = digest;
		out["bytes"] = int64_t(json_text.utf8().length());
		out["event_count"] = events.size();
		out["duration_steps"] = int64_t(duration_steps);
		return out;
	}

	if (op == "load") {
		AgentJournal *journal = p_bridge->get_journal();
		if (!journal || !journal->is_initialized()) {
			r_is_error = true;
			out["error"] = "AgentJournal unavailable for loading .gdtape";
			return out;
		}
		if (recording || playing) {
			r_is_error = true;
			out["error"] = "stop recording/playback before loading a tape";
			return out;
		}
		String name;
		if (!read_strict_string_arg(p_args, "name", true, name, err)) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		String raw_json;
		String digest;
		if (journal->read_tape_json(name, raw_json, digest, err) != OK) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}

		// Parse and validate entire tape into temporary state before mutating active session.
		Ref<JSON> parser;
		parser.instantiate();
		if (parser->parse(raw_json) != OK || parser->get_data().get_type() != Variant::DICTIONARY) {
			r_is_error = true;
			out["error"] = vformat("malformed .gdtape JSON: %s", parser->get_error_message());
			return out;
		}
		const Dictionary root = parser->get_data();
		String fmt;
		int64_t ver = 0;
		int64_t dur = 0;
		int64_t ffps = 0;
		int64_t ptps = 60;
		int64_t rec_phys = 0;
		String loaded_tid;
		String loaded_scene;
		if (!read_strict_string_arg(root, "format", true, fmt, err) || fmt != "flintwake_gdtape") {
			r_is_error = true;
			out["error"] = err.is_empty() ? "invalid .gdtape format field (expected 'flintwake_gdtape')" : err;
			return out;
		}
		if (!read_required_int_arg(root, "version", 1, 1, ver, err) ||
				!read_strict_int_arg(root, "duration_steps", 0, 0, int64_t(MAX_DURATION_STEPS), dur, err) ||
				!read_strict_int_arg(root, "fixed_fps", 0, 0, 10000, ffps, err) ||
				!read_strict_int_arg(root, "physics_ticks_per_second", 60, 1, 10000, ptps, err) ||
				!read_strict_int_arg(root, "recorded_physics_steps", 0, 0, int64_t(MAX_DURATION_STEPS) * 16, rec_phys, err) ||
				!read_strict_string_arg(root, "tape_id", false, loaded_tid, err) ||
				!read_strict_string_arg(root, "scene_file_path", false, loaded_scene, err)) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}

		Size2i loaded_ws;
		if (root.has("initial_window_size")) {
			if (!read_window_size_vec2(root["initial_window_size"], "initial_window_size", loaded_ws, err)) {
				r_is_error = true;
				out["error"] = err;
				return out;
			}
		}

		AgentInputBaseline loaded_init_base;
		loaded_init_base.window_size = loaded_ws;
		if (root.has("initial_baseline")) {
			if (root["initial_baseline"].get_type() != Variant::DICTIONARY ||
					!AgentInputBaseline::from_json(root["initial_baseline"], loaded_init_base, err)) {
				r_is_error = true;
				out["error"] = vformat(".gdtape initial_baseline: %s", err);
				return out;
			}
		}

		if (!root.has("events") || root["events"].get_type() != Variant::ARRAY) {
			r_is_error = true;
			out["error"] = ".gdtape missing 'events' array";
			return out;
		}
		const Array ev_arr = root["events"];
		if (uint64_t(ev_arr.size()) > MAX_TAPE_EVENTS) {
			r_is_error = true;
			out["error"] = ".gdtape exceeds max event count (100000)";
			return out;
		}
		Vector<AgentTapeEvent> loaded_events;
		loaded_events.resize(ev_arr.size());
		bool have_prev = false;
		uint64_t prev_step = 0;
		uint64_t prev_seq = 0;
		for (int i = 0; i < ev_arr.size(); i++) {
			if (ev_arr[i].get_type() != Variant::DICTIONARY) {
				r_is_error = true;
				out["error"] = vformat(".gdtape events[%d] must be an object", i);
				return out;
			}
			const Dictionary ed = ev_arr[i];
			int64_t st = 0;
			int64_t sq = i;
			int64_t su = 0;
			// Strictly < MAX_DURATION_STEPS so st + 1 never overflows MAX_DURATION_STEPS.
			if (!read_required_int_arg(ed, "step", 0, int64_t(MAX_DURATION_STEPS) - 1, st, err) ||
					!read_strict_int_arg(ed, "seq", i, 0, 9007199254740991LL, sq, err) ||
					!read_strict_int_arg(ed, "sim_usec", 0, 0, 9007199254740991LL, su, err)) {
				r_is_error = true;
				out["error"] = vformat(".gdtape events[%d]: %s", i, err);
				return out;
			}
			if (have_prev && (uint64_t(st) < prev_step || (uint64_t(st) == prev_step && uint64_t(sq) <= prev_seq))) {
				r_is_error = true;
				out["error"] = vformat(".gdtape events[%d] out of monotonic (step, seq) order", i);
				return out;
			}
			have_prev = true;
			prev_step = uint64_t(st);
			prev_seq = uint64_t(sq);

			if (!ed.has("args") || ed["args"].get_type() != Variant::DICTIONARY) {
				r_is_error = true;
				out["error"] = vformat(".gdtape events[%d] missing 'args' object", i);
				return out;
			}
			Dictionary canon_args;
			if (!validate_and_canonicalize_input(ed["args"], canon_args, err)) {
				r_is_error = true;
				out["error"] = vformat(".gdtape events[%d].args: %s", i, err);
				return out;
			}
			AgentTapeEvent tev;
			tev.step = uint64_t(st);
			tev.seq = uint64_t(sq);
			tev.sim_usec = uint64_t(su);
			tev.args = canon_args;
			loaded_events.write[i] = tev;
		}
		// Validate cumulative held-key/action limits across the full event stream so playback cannot drop events.
		{
			AgentInputBaseline sim_base = loaded_init_base;
			for (int i = 0; i < loaded_events.size(); i++) {
				const Dictionary &ea = loaded_events[i].args;
				const String k = ea.get("kind", "");
				if (k == "key" && bool(ea.get("pressed", true))) {
					const Key kc = find_keycode(String(ea.get("key", "")));
					const Key pk = ea.has("physical_key") ? find_keycode(String(ea["physical_key"])) : kc;
					const Pair<Key, Key> kp{ kc, pk };
					if (!sim_base.held_keys.has(kp) && sim_base.held_keys.size() >= AgentInputBaseline::MAX_HELD_KEYS) {
						r_is_error = true;
						out["error"] = vformat(".gdtape events[%d] exceeds 64 simultaneously held keys", i);
						return out;
					}
				} else if (k == "action" && bool(ea.get("pressed", true))) {
					const String act = ea.get("action", "");
					if (!sim_base.held_actions.has(act) && sim_base.held_actions.size() >= AgentInputBaseline::MAX_HELD_ACTIONS) {
						r_is_error = true;
						out["error"] = vformat(".gdtape events[%d] exceeds 64 simultaneously held actions", i);
						return out;
					}
				}
				apply_canonical_event_to_baseline(sim_base, ea);
			}
		}
		if (!loaded_events.is_empty() && uint64_t(dur) <= loaded_events[loaded_events.size() - 1].step) {
			dur = int64_t(loaded_events[loaded_events.size() - 1].step + 1);
		}

		const String final_tid = loaded_tid.is_empty() ? vformat("tape_%04d", int64_t(++tape_seq_counter)) : loaded_tid;

		Vector<AgentTapeBookmark> loaded_bookmarks;
		HashSet<String> seen_bm_ids;
		uint64_t max_bm_num = bookmark_seq_counter;
		int missing_snapshots = 0;
		if (root.has("bookmarks")) {
			if (root["bookmarks"].get_type() != Variant::ARRAY) {
				r_is_error = true;
				out["error"] = ".gdtape 'bookmarks' must be an array";
				return out;
			}
			const Array bm_arr = root["bookmarks"];
			if (bm_arr.size() > MAX_BOOKMARKS) {
				r_is_error = true;
				out["error"] = ".gdtape exceeds max bookmark count (64)";
				return out;
			}
			for (int i = 0; i < bm_arr.size(); i++) {
				if (bm_arr[i].get_type() != Variant::DICTIONARY) {
					r_is_error = true;
					out["error"] = vformat(".gdtape bookmarks[%d] must be an object", i);
					return out;
				}
				const Dictionary bd = bm_arr[i];
				AgentTapeBookmark bm;
				int64_t tstep = 0;
				int64_t next_ev = 0;
				int64_t phys_obs_ev = 0;
				int64_t ssl = 0;
				int64_t su = 0;
				int64_t pphase = 0;
				int64_t unowned = 0;
				if (!read_strict_string_arg(bd, "id", true, bm.id, err) ||
						!read_strict_string_arg(bd, "label", false, bm.label, err) ||
						!read_strict_string_arg(bd, "snapshot_id", true, bm.snapshot_id, err) ||
						!read_strict_string_arg(bd, "snapshot_sha256", false, bm.snapshot_sha256, err) ||
						!read_strict_int_arg(bd, "tape_step", 0, 0, dur, tstep, err) ||
						!read_strict_int_arg(bd, "next_event_index", 0, 0, loaded_events.size(), next_ev, err) ||
						!read_strict_int_arg(bd, "physics_observed_event_index", next_ev, 0, next_ev, phys_obs_ev, err) ||
						!read_strict_int_arg(bd, "steps_since_load", 0, 0, 9007199254740991LL, ssl, err) ||
						!read_strict_int_arg(bd, "sim_ticks_usec", 0, 0, 9007199254740991LL, su, err) ||
						!read_strict_int_arg(bd, "physics_phase", 0, 0, 10000, pphase, err) ||
						!read_strict_int_arg(bd, "unowned_skipped", 0, 0, 1000000, unowned, err)) {
					r_is_error = true;
					out["error"] = vformat(".gdtape bookmarks[%d]: %s", i, err);
					return out;
				}
				if (seen_bm_ids.has(bm.id)) {
					r_is_error = true;
					out["error"] = vformat(".gdtape duplicate bookmark id '%s'", bm.id);
					return out;
				}
				seen_bm_ids.insert(bm.id);
				if (bm.id.begins_with("bm_")) {
					const String tail = bm.id.substr(3);
					if (tail.is_valid_int() && tail.to_int() > 0) {
						max_bm_num = MAX(max_bm_num, uint64_t(tail.to_int()));
					}
				}

				const uint64_t lb = lower_bound_event_index(loaded_events, uint64_t(tstep));
				const uint64_t ub = upper_bound_event_index(loaded_events, uint64_t(tstep));
				if (uint64_t(next_ev) < lb || uint64_t(next_ev) > ub) {
					r_is_error = true;
					out["error"] = vformat(".gdtape bookmark '%s' next_event_index (%d) inconsistent with tape_step (%d) bounds [%d..%d]",
							bm.id, next_ev, tstep, int64_t(lb), int64_t(ub));
					return out;
				}

				if (bd.has("baseline")) {
					if (bd["baseline"].get_type() != Variant::DICTIONARY ||
							!AgentInputBaseline::from_json(bd["baseline"], bm.baseline, err)) {
						r_is_error = true;
						out["error"] = vformat(".gdtape bookmarks[%d].baseline: %s", i, err);
						return out;
					}
				}
				bm.tape_id = final_tid;
				bm.tape_step = uint64_t(tstep);
				bm.next_event_index = uint64_t(next_ev);
				bm.physics_observed_event_index = uint64_t(phys_obs_ev);
				bm.steps_since_load = uint64_t(ssl);
				bm.sim_ticks_usec = uint64_t(su);
				bm.physics_phase = uint64_t(pphase);
				bm.unowned_skipped = int(unowned);

				String live_sha;
				uint64_t live_ssl = 0;
				if (journal->has_snapshot(bm.snapshot_id, &live_sha, &live_ssl)) {
					if (!bm.snapshot_sha256.is_empty() && !live_sha.is_empty() && bm.snapshot_sha256 != live_sha) {
						r_is_error = true;
						out["error"] = vformat(".gdtape bookmark '%s' snapshot SHA-256 mismatch with journal", bm.id);
						return out;
					}
					if (bd.has("steps_since_load") && bm.steps_since_load != live_ssl) {
						r_is_error = true;
						out["error"] = vformat(".gdtape bookmark '%s' steps_since_load (%d) mismatches journal snapshot (%d)",
								bm.id, int64_t(bm.steps_since_load), int64_t(live_ssl));
						return out;
					}
					loaded_bookmarks.push_back(bm);
				} else {
					missing_snapshots++;
				}
			}
		}

		// Commit validated tape atomically.
		events = loaded_events;
		bookmarks = loaded_bookmarks;
		pending_pre_bookmarks.clear();
		bookmark_seq_counter = max_bm_num;
		tape_id = final_tid;
		scene_file_path = loaded_scene;
		duration_steps = uint64_t(dur);
		recorded_fixed_fps = ffps;
		recorded_physics_tps = ptps;
		recorded_physics_steps = uint64_t(rec_phys);
		initial_window_size = loaded_ws;
		initial_baseline = loaded_init_base;
		play_cursor = 0;
		play_next_event_index = 0;
		play_physics_observed_event_index = 0;
		record_physics_observed_event_index = 0;
		observed_physics_steps = 0;
		completed = false;
		recording = false;
		playing = false;
		baseline_applied_by_rewind = false;
		live_input_matches_cursor = false;
		tape_aligned = false;
		last_playback_error = String();

		out = build_status_dict();
		out["op"] = "load";
		out["name"] = name.strip_edges();
		out["sha256"] = digest;
		out["missing_bookmark_snapshots"] = missing_snapshots;
		return out;
	}

	r_is_error = true;
	out["error"] = vformat("unsupported replay_tape op '%s'", op);
	return out;
}

bool AgentReplay::prepare_rewind(AgentJournal *p_journal, const Dictionary &p_args, Node *&r_new_scene, AgentSnapshotRecord &r_snap, AgentSnapshotPhysicsState &r_phys_state, AgentTapeBookmark &r_bm, String &r_err) {
	r_new_scene = nullptr;
	r_phys_state = AgentSnapshotPhysicsState();
	static const char *ALLOWED_KEYS[] = { "op", "name", "bookmark", "label", "from_step", "overwrite" };
	if (!validate_allowed_keys(p_args, ALLOWED_KEYS, sizeof(ALLOWED_KEYS) / sizeof(ALLOWED_KEYS[0]), r_err)) {
		return false;
	}
	if (recording) {
		r_err = "stop recording before rewinding (call replay_tape op='record_stop' first)";
		return false;
	}
	if (!p_journal || !p_journal->is_initialized()) {
		r_err = "AgentJournal unavailable for replay rewind";
		return false;
	}
	String query;
	if (!read_strict_string_arg(p_args, "bookmark", false, query, r_err)) {
		return false;
	}
	AgentTapeBookmark bm;
	if (!find_bookmark(query, bm, r_err)) {
		return false;
	}
	if (p_journal->snapshot_prepare_restore(bm.snapshot_id, r_new_scene, r_snap, r_phys_state, r_err) != OK) {
		return false;
	}
	if (!bm.snapshot_sha256.is_empty() && !r_snap.sha256.is_empty() && bm.snapshot_sha256 != r_snap.sha256) {
		memdelete(r_new_scene);
		r_new_scene = nullptr;
		r_phys_state = AgentSnapshotPhysicsState();
		r_err = vformat("bookmark '%s' snapshot SHA-256 mismatch", bm.id);
		return false;
	}
	r_bm = bm;
	return true;
}

void AgentReplay::apply_rewind_pre_swap(SceneTree *p_tree, const AgentTapeBookmark &p_bm) {
	playing = false;
	completed = false;
	baseline_applied_by_rewind = false;
	live_input_matches_cursor = false;
	last_playback_error = String();
	// Restore the full input baseline silently BEFORE scene installation:
	// - Zero _input() callbacks fire on outgoing or restored scenes.
	// - Restored _ready() immediately observes bookmarked held keys/actions/mouse/gamepads.
	// - When bookmarking after a zero-physics-tick frame (e.g. 120/60), events in
	//   [physics_observed_event_index .. next_event_index) were already observed by _process()/_input()
	//   but NOT yet by _physics_process(): restore the pre-edge baseline first, bump both counters,
	//   then silently re-apply those pending events and bump ONLY _process_frames so the upcoming
	//   physics tick still observes genuine is_action_just_pressed/released edges!
	const bool has_pending_phys_edges = (!tape_id.is_empty() && p_bm.tape_id == tape_id &&
			p_bm.physics_observed_event_index < p_bm.next_event_index &&
			p_bm.next_event_index <= uint64_t(events.size()));
	if (has_pending_phys_edges) {
		AgentInputBaseline pre_base = initial_baseline;
		if (pre_base.window_size.x <= 0 || pre_base.window_size.y <= 0) {
			pre_base.window_size = initial_window_size;
		}
		for (uint64_t i = 0; i < p_bm.physics_observed_event_index; i++) {
			apply_canonical_event_to_baseline(pre_base, events[int(i)].args);
		}
		restore_full_input_baseline(p_tree, pre_base);

		Window *root = p_tree ? p_tree->get_root() : nullptr;
		const bool prev_input_disabled = root ? root->is_input_disabled() : false;
		if (root) {
			root->set_disable_input(true);
		}
		for (uint64_t i = p_bm.physics_observed_event_index; i < p_bm.next_event_index; i++) {
			Dictionary dummy_out;
			bool dummy_err = false;
			dispatch_canonical_input(p_tree, events[int(i)].args, dummy_out, dummy_err);
			if (!dummy_err) {
				note_dispatched_input_kind(events[int(i)].args);
			}
		}
		if (Input::get_singleton()) {
			Input::get_singleton()->flush_buffered_events();
		}
		if (root) {
			root->set_disable_input(prev_input_disabled);
		}
		live_input_revision++;
		pending_unflushed_inputs = 0;
		// Bump ONLY _process_frames so _process() does not double-fire edges already observed before the
		// zero-tick bookmark, while preserving _physics_frames edges for the next physics tick.
		AgentBridgeHooks::bump_input_edge_frames_sync(false, true);
	} else {
		restore_full_input_baseline(p_tree, p_bm.baseline);
	}
	pending_phase_sync = true;
	pending_phase_target = p_bm.physics_phase;
}

void AgentReplay::commit_rewind_post_swap(SceneTree *p_tree, const AgentTapeBookmark &p_bm, Dictionary &r_out) {
	name_pause_and_speed(p_tree, r_out);
	playing = false;
	completed = false;
	observed_physics_steps = 0;
	const bool matches_active_tape = (!tape_id.is_empty() && p_bm.tape_id == tape_id);
	if (matches_active_tape) {
		play_cursor = p_bm.tape_step;
		play_next_event_index = MIN(p_bm.next_event_index, uint64_t(events.size()));
		play_physics_observed_event_index = MIN(p_bm.physics_observed_event_index, play_next_event_index);
		baseline_applied_by_rewind = true;
		live_input_matches_cursor = true;
		tape_aligned = true;
	} else {
		play_physics_observed_event_index = 0;
		baseline_applied_by_rewind = false;
		live_input_matches_cursor = false;
		tape_aligned = false;
	}

	const int64_t ffps = detect_configured_fixed_fps();
	const int64_t ptps = Engine::get_singleton() ? Engine::get_singleton()->get_physics_ticks_per_second() : 60;
	const uint64_t rewound_phase = compute_current_physics_phase(ffps, ptps);
	r_out["tape_aligned"] = tape_aligned;
	r_out["baseline_restored_silently"] = true;
	r_out["bookmark_physics_phase"] = int64_t(p_bm.physics_phase);
	r_out["rewound_physics_phase"] = int64_t(rewound_phase);
	r_out["physics_phase_matched"] = (rewound_phase == p_bm.physics_phase);
}

bool AgentReplay::consume_pending_physics_phase_sync(uint64_t &r_target_phase) {
	if (!pending_phase_sync) {
		return false;
	}
	r_target_phase = pending_phase_target;
	pending_phase_sync = false;
	return true;
}

void AgentReplay::on_pre_simulation_step(SceneTree *p_tree) {
	pre_step_physics_frames = Engine::get_singleton() ? Engine::get_singleton()->get_physics_frames() : 0;
	if (playing) {
		while (play_next_event_index < uint64_t(events.size()) && events[int(play_next_event_index)].step <= play_cursor) {
			const AgentTapeEvent &ev = events[int(play_next_event_index)];
			if (ev.step == play_cursor) {
				bool is_err = false;
				Dictionary dummy_out;
				dispatch_canonical_input(p_tree, ev.args, dummy_out, is_err);
				if (is_err) {
					playing = false;
					completed = false;
					live_input_matches_cursor = false;
					last_playback_error = dummy_out.get("error", "replay input dispatch failed");
					break;
				}
				note_dispatched_input_kind(ev.args);
			}
			play_next_event_index++;
		}
	}
	if (Input::get_singleton()) {
		Input::get_singleton()->flush_buffered_events();
	}
	pending_unflushed_inputs = 0;
}

void AgentReplay::on_post_simulation_step() {
	const uint64_t phys_now = Engine::get_singleton() ? Engine::get_singleton()->get_physics_frames() : 0;
	const bool ran_physics = (phys_now > pre_step_physics_frames);
	if (ran_physics) {
		has_unobserved_physics_input_edge = false;
	}
	if (recording) {
		if (ran_physics) {
			record_physics_observed_event_index = uint64_t(events.size());
		}
		if (record_cursor < MAX_DURATION_STEPS) {
			record_cursor++;
		}
		if (record_cursor > duration_steps) {
			duration_steps = MIN(MAX_DURATION_STEPS, record_cursor);
		}
		if (phys_now >= record_start_physics_frames) {
			recorded_physics_steps = phys_now - record_start_physics_frames;
		}
	} else if (playing) {
		if (ran_physics) {
			play_physics_observed_event_index = play_next_event_index;
		}
		play_cursor++;
		if (phys_now >= play_start_physics_frames) {
			observed_physics_steps = phys_now - play_start_physics_frames;
		}
		if (play_cursor >= duration_steps && play_next_event_index >= uint64_t(events.size())) {
			playing = false;
			completed = true;
		}
	} else {
		tape_aligned = false;
		live_input_matches_cursor = false;
	}
}

void AgentReplay::on_external_scene_swap() {
	finalize_recording();
	playing = false;
	baseline_applied_by_rewind = false;
	live_input_matches_cursor = false;
	tape_aligned = false;
	pending_unflushed_inputs = 0;
}

void AgentReplay::on_scene_mutated() {
	tape_aligned = false;
	live_input_matches_cursor = false;
}
