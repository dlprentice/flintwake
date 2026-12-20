/**************************************************************************/
/*  agent_orbit_sweep.cpp                                                 */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_orbit_sweep.h"

#include "agent_bridge.h"
#include "agent_journal.h"
#include "agent_render_probe.h"
#include "agent_replay.h"

#include "core/error/error_pipe.h"
#include "core/io/image.h"
#include "core/io/json.h"
#include "core/os/os.h"
#include "scene/main/scene_tree.h"
#include "scene/main/viewport.h"
#include "scene/main/window.h"
#include "servers/display/display_server.h"
#include "servers/rendering/rendering_server.h"

#ifndef _3D_DISABLED
#include "scene/3d/camera_3d.h"
#endif

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <vector>

namespace {

constexpr int MAX_SWEEP_VIEWS = 64;
constexpr int MAX_SWEEP_ELEVATIONS = 8;
constexpr int MAX_SHEET_DIM = 4096;
constexpr int SHEET_PAD = 4;
constexpr int TILE_BORDER = 2;

struct SweepPose {
	String name;
	String filename;
	Vector3 pos;
	Vector3 look_at;
	double fov = 60.0;
};

// Minimal crisp 5x7 ASCII glyph rows for digits 0-9 (MIT clean-room hand-encoded).
const uint8_t GLYPH_DIGITS[10][7] = {
	{ 0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E }, // 0
	{ 0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E }, // 1
	{ 0x0E, 0x11, 0x01, 0x06, 0x08, 0x10, 0x1F }, // 2
	{ 0x1E, 0x01, 0x01, 0x0E, 0x01, 0x01, 0x1E }, // 3
	{ 0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02 }, // 4
	{ 0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E }, // 5
	{ 0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E }, // 6
	{ 0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08 }, // 7
	{ 0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E }, // 8
	{ 0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C }, // 9
};

bool read_opt_string(const Dictionary &p_args, const char *p_key, String &r_val, String &r_err) {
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

bool read_opt_int(const Dictionary &p_args, const char *p_key, int64_t p_default, int64_t p_min, int64_t p_max, int64_t &r_val, String &r_err) {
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

bool read_opt_number(const Dictionary &p_args, const char *p_key, double p_default, double p_min, double p_max, double &r_val, String &r_err) {
	if (!p_args.has(p_key)) {
		r_val = p_default;
		return true;
	}
	const Variant v = p_args[p_key];
	if (v.get_type() != Variant::INT && v.get_type() != Variant::FLOAT) {
		r_err = vformat("argument '%s' must be a number", p_key);
		return false;
	}
	const double d = double(v);
	if (!std::isfinite(d) || d < p_min || d > p_max) {
		r_err = vformat("argument '%s' must be finite and in [%s..%s]", p_key, p_min, p_max);
		return false;
	}
	r_val = d;
	return true;
}

bool read_vec3_val(const Variant &p_v, const char *p_label, Vector3 &r_out, String &r_err) {
	if (p_v.get_type() != Variant::ARRAY) {
		r_err = vformat("'%s' must be a [x,y,z] array", p_label);
		return false;
	}
	const Array arr = p_v;
	if (arr.size() != 3) {
		r_err = vformat("'%s' must have exactly 3 numeric elements", p_label);
		return false;
	}
	double comps[3] = {};
	for (int i = 0; i < 3; i++) {
		const Variant elem = arr[i];
		if (elem.get_type() != Variant::INT && elem.get_type() != Variant::FLOAT) {
			r_err = vformat("'%s'[%d] must be a finite number", p_label, i);
			return false;
		}
		const double d = double(elem);
		if (!std::isfinite(d) || std::fabs(d) > 1.0e6) {
			r_err = vformat("'%s'[%d] must be finite and within [-1e6..1e6]", p_label, i);
			return false;
		}
		comps[i] = d;
	}
	r_out = Vector3(static_cast<real_t>(comps[0]), static_cast<real_t>(comps[1]), static_cast<real_t>(comps[2]));
	return true;
}

String sanitize_slug(const String &p_in, const String &p_fallback) {
	String out;
	for (int i = 0; i < p_in.length() && out.length() < 40; i++) {
		const char32_t c = p_in[i];
		const bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
				(c >= '0' && c <= '9') || c == '_' || c == '-';
		if (ok) {
			out += String::chr(c);
		}
	}
	return out.is_empty() ? p_fallback : out;
}

Array vec3_to_array(const Vector3 &p_v) {
	Array a;
	a.push_back(double(p_v.x));
	a.push_back(double(p_v.y));
	a.push_back(double(p_v.z));
	return a;
}

void draw_digit_badge(Ref<Image> &p_sheet, int p_tx, int p_ty, int p_tw, int p_th, int p_index) {
	String label = vformat("%02d", p_index);
	const int scale = (p_tw >= 200 && p_th >= 120) ? 2 : 1;
	const int glyph_w = 5 * scale;
	const int glyph_h = 7 * scale;
	const int gap = scale;
	const int pad_x = 3 * scale;
	const int pad_y = 2 * scale;
	const int box_w = label.length() * glyph_w + (label.length() - 1) * gap + pad_x * 2;
	const int box_h = glyph_h + pad_y * 2;
	if (box_w > p_tw || box_h > p_th) {
		return;
	}
	const Color bg(0.043f, 0.055f, 0.078f, 0.90f);
	const Color fg(0.96f, 0.97f, 0.99f, 1.0f);
	const int bx0 = p_tx + 2;
	const int by0 = p_ty + 2;
	const int sw = p_sheet->get_width();
	const int sh = p_sheet->get_height();
	for (int y = by0; y < by0 + box_h && y < sh; y++) {
		for (int x = bx0; x < bx0 + box_w && x < sw; x++) {
			const Color prev = p_sheet->get_pixel(x, y);
			const float a = bg.a;
			p_sheet->set_pixel(x, y, Color(prev.r * (1.0f - a) + bg.r * a, prev.g * (1.0f - a) + bg.g * a, prev.b * (1.0f - a) + bg.b * a, 1.0f));
		}
	}
	int cursor_x = bx0 + pad_x;
	const int cursor_y = by0 + pad_y;
	for (int ci = 0; ci < label.length(); ci++) {
		const char32_t ch = label[ci];
		if (ch < '0' || ch > '9') {
			cursor_x += glyph_w + gap;
			continue;
		}
		const uint8_t *rows = GLYPH_DIGITS[ch - '0'];
		for (int ry = 0; ry < 7; ry++) {
			for (int rx = 0; rx < 5; rx++) {
				if ((rows[ry] & (1u << (4 - rx))) == 0) {
					continue;
				}
				for (int sy = 0; sy < scale; sy++) {
					for (int sx = 0; sx < scale; sx++) {
						const int px = cursor_x + rx * scale + sx;
						const int py = cursor_y + ry * scale + sy;
						if (px >= 0 && py >= 0 && px < sw && py < sh) {
							p_sheet->set_pixel(px, py, fg);
						}
					}
				}
			}
		}
		cursor_x += glyph_w + gap;
	}
}

void draw_rect_border(Ref<Image> &p_img, int p_x, int p_y, int p_w, int p_h, int p_thickness, const Color &p_color) {
	const int iw = p_img->get_width();
	const int ih = p_img->get_height();
	const int x0 = MAX(0, p_x - p_thickness);
	const int y0 = MAX(0, p_y - p_thickness);
	const int x1 = MIN(iw, p_x + p_w + p_thickness);
	const int y1 = MIN(ih, p_y + p_h + p_thickness);
	for (int y = y0; y < y1; y++) {
		const bool in_y = (y >= p_y && y < p_y + p_h);
		for (int x = x0; x < x1; x++) {
			if (in_y && x >= p_x && x < p_x + p_w) {
				continue;
			}
			p_img->set_pixel(x, y, p_color);
		}
	}
}

#ifndef _3D_DISABLED
struct ScopedTempCamera {
	ObjectID orig_vp_id;
	ObjectID temp_cam_id;
	ObjectID prev_cam_id;
	bool is_subviewport = false;
	bool has_saved_rs_update_mode = false;
	RSE::ViewportUpdateMode prev_rs_update_mode = RSE::VIEWPORT_UPDATE_ALWAYS;
	bool has_saved_rs_clear_mode = false;
	RSE::ViewportClearMode prev_rs_clear_mode = RSE::VIEWPORT_CLEAR_ALWAYS;
	bool prev_cam_was_current = false;
	bool drew_any = false;

	ScopedTempCamera(Viewport *p_vp, Camera3D *p_prev) {
		orig_vp_id = p_vp ? p_vp->get_instance_id() : ObjectID();
		if (p_prev) {
			prev_cam_id = p_prev->get_instance_id();
			prev_cam_was_current = p_prev->is_current();
		}
		if (SubViewport *svp = Object::cast_to<SubViewport>(p_vp)) {
			is_subviewport = true;
			RenderingServer *rs = RenderingServer::get_singleton();
			RID vp_rid = svp->get_viewport_rid();
			if (rs && vp_rid.is_valid()) {
				prev_rs_update_mode = rs->viewport_get_update_mode(vp_rid);
				has_saved_rs_update_mode = true;
				if (prev_rs_update_mode != RSE::VIEWPORT_UPDATE_ALWAYS) {
					rs->viewport_set_update_mode(vp_rid, RSE::VIEWPORT_UPDATE_ALWAYS);
				}
				prev_rs_clear_mode = rs->viewport_get_clear_mode(vp_rid);
				has_saved_rs_clear_mode = true;
				if (prev_rs_clear_mode != RSE::VIEWPORT_CLEAR_ALWAYS) {
					rs->viewport_set_clear_mode(vp_rid, RSE::VIEWPORT_CLEAR_ALWAYS);
				}
			}
		}
		Camera3D *temp_cam = memnew(Camera3D);
		temp_cam_id = temp_cam->get_instance_id();
		temp_cam->set_name("__flintwake_orbit_sweep_cam");
		// Disable physics interpolation BEFORE entering the tree so SceneTreeFTI never caches
		// an identity transform that _force_draw() would fail to refresh.
		temp_cam->set_physics_interpolation_mode(Node::PHYSICS_INTERPOLATION_MODE_OFF);
		if (p_prev) {
			temp_cam->set_cull_mask(p_prev->get_cull_mask());
			temp_cam->set_keep_aspect_mode(p_prev->get_keep_aspect_mode());
			temp_cam->set_environment(p_prev->get_environment());
			temp_cam->set_attributes(p_prev->get_attributes());
			temp_cam->set_compositor(p_prev->get_compositor());
			temp_cam->set_doppler_tracking(p_prev->get_doppler_tracking());
			// Validate and apply near/far/fov AFTER set_attributes() so attributes cannot override sanitization.
			const double prev_near = double(p_prev->get_near());
			const double prev_far = double(p_prev->get_far());
			if (std::isfinite(prev_near) && std::isfinite(prev_far) && prev_near > 0.0 && prev_far > prev_near) {
				temp_cam->set_near(static_cast<real_t>(prev_near));
				temp_cam->set_far(static_cast<real_t>(prev_far));
			}
			if (p_prev->get_projection() == Camera3D::PROJECTION_PERSPECTIVE) {
				const double prev_fov = double(p_prev->get_fov());
				if (std::isfinite(prev_fov) && prev_fov >= 1.0 && prev_fov <= 179.0) {
					temp_cam->set_fov(static_cast<real_t>(prev_fov));
				}
			}
		}
		p_vp->add_child(temp_cam);
		// Do not touch raw temp_cam after add_child(); synchronous tree/order callbacks may free it.
		// The capture loop resolves get_cam() and calls make_current() per view.
	}

	Camera3D *get_cam() const {
		if (!temp_cam_id.is_valid()) {
			return nullptr;
		}
		Camera3D *temp_cam = Object::cast_to<Camera3D>(ObjectDB::get_instance(temp_cam_id));
		return (temp_cam && temp_cam->is_inside_tree()) ? temp_cam : nullptr;
	}

	~ScopedTempCamera() {
		if (temp_cam_id.is_valid()) {
			if (Camera3D *temp_cam = Object::cast_to<Camera3D>(ObjectDB::get_instance(temp_cam_id))) {
				temp_cam->clear_current(false);
				if (Node *parent = temp_cam->get_parent()) {
					parent->remove_child(temp_cam);
				}
			}
			// Re-resolve after remove_child(): child_order_changed callbacks can free or reparent temp_cam.
			if (Camera3D *temp_cam = Object::cast_to<Camera3D>(ObjectDB::get_instance(temp_cam_id))) {
				if (!temp_cam->is_queued_for_deletion() && temp_cam->get_parent() == nullptr) {
					memdelete(temp_cam);
				}
			}
			temp_cam_id = ObjectID();
		}
		Viewport *orig_vp = orig_vp_id.is_valid() ? Object::cast_to<Viewport>(ObjectDB::get_instance(orig_vp_id)) : nullptr;
		if (orig_vp && prev_cam_id.is_valid() && prev_cam_was_current) {
			if (Camera3D *prev = Object::cast_to<Camera3D>(ObjectDB::get_instance(prev_cam_id))) {
				if (prev->is_inside_tree() && prev->get_viewport() == orig_vp) {
					prev->make_current();
				}
			}
		}
		// Always restore GPU framebuffer on exit (success OR error, with OR without prev_cam)
		// before restoring RS update_mode/clear_mode so subsequent reads never observe leftover sweep pixels.
		RenderingServer *rs = RenderingServer::get_singleton();
		if (drew_any && rs && orig_vp && orig_vp->is_inside_tree()) {
			rs->_force_draw(!is_subviewport, 0.0);
		}
		// Re-resolve orig_vp after _force_draw() callbacks before restoring RS modes.
		orig_vp = orig_vp_id.is_valid() ? Object::cast_to<Viewport>(ObjectDB::get_instance(orig_vp_id)) : nullptr;
		if (orig_vp && rs && (has_saved_rs_update_mode || has_saved_rs_clear_mode)) {
			RID vp_rid = orig_vp->get_viewport_rid();
			if (vp_rid.is_valid()) {
				if (has_saved_rs_update_mode) {
					rs->viewport_set_update_mode(vp_rid, prev_rs_update_mode);
				}
				if (has_saved_rs_clear_mode) {
					rs->viewport_set_clear_mode(vp_rid, prev_rs_clear_mode);
				}
			}
		}
		if (drew_any && rs && orig_vp && orig_vp->is_inside_tree()) {
			rs->sync();
		}
	}
};

Transform3D make_camera_look_transform(const Vector3 &p_pos, const Vector3 &p_look_at) {
	const Vector3 dir = p_look_at - p_pos;
	const Vector3 forward = dir.normalized();
	Vector3 up(0, 1, 0);
	if (std::fabs(forward.dot(up)) > 0.999f) {
		up = Vector3(0, 0, -1);
	}
	return Transform3D(Basis::looking_at(dir, up), p_pos);
}
#endif

} // namespace

Dictionary AgentOrbitSweep::execute(AgentBridge *p_bridge, SceneTree *p_tree, const Dictionary &p_args, bool &r_is_error) {
	const uint64_t start_usec = OS::get_singleton()->get_ticks_usec();
	r_is_error = false;
	Dictionary out;

#ifdef _3D_DISABLED
	(void)p_bridge;
	(void)p_tree;
	(void)p_args;
	(void)start_usec;
	r_is_error = true;
	out["error"] = "orbit_sweep unavailable in 3D-disabled build";
	return out;
#else
	if (AgentReplay *replay = p_bridge ? p_bridge->get_replay() : nullptr; replay && replay->is_active_session()) {
		r_is_error = true;
		out["error"] = "cannot call orbit_sweep while replay_tape recording or playback is active";
		return out;
	}
	AgentJournal *journal = p_bridge ? p_bridge->get_journal() : nullptr;
	if (!p_tree || !p_tree->get_root() || !journal || !journal->is_initialized()) {
		r_is_error = true;
		out["error"] = "orbit_sweep requires an active SceneTree and initialized agent journal";
		return out;
	}
	if (!DisplayServer::get_singleton() || !DisplayServer::get_singleton()->can_any_window_draw()) {
		r_is_error = true;
		out["error"] = "orbit_sweep requires a rendering display driver (use --display-driver offscreen)";
		return out;
	}

	Window *root = p_tree->get_root();
	String err;
	String vp_str;
	if (!read_opt_string(p_args, "viewport", vp_str, err)) {
		r_is_error = true;
		out["error"] = err;
		return out;
	}
	Viewport *target_vp = root;
	if (!vp_str.is_empty()) {
		Node *found = root->get_node_or_null(NodePath(vp_str));
		if (!found && p_tree->get_current_scene()) {
			found = p_tree->get_current_scene()->get_node_or_null(NodePath(vp_str));
		}
		if (!found) {
			r_is_error = true;
			out["error"] = vformat("viewport not found at '%s'", vp_str);
			return out;
		}
		if (found != root && !Object::cast_to<SubViewport>(found)) {
			r_is_error = true;
			out["error"] = vformat("viewport '%s' must be the root Window or a SubViewport (got %s)", vp_str, found->get_class());
			return out;
		}
		target_vp = Object::cast_to<Viewport>(found);
	}
	if (target_vp->is_3d_disabled()) {
		r_is_error = true;
		out["error"] = vformat("viewport '%s' has disable_3d=true", String(target_vp->get_path()));
		return out;
	}
	if (SubViewport *svp = Object::cast_to<SubViewport>(target_vp)) {
		if (svp->get_update_mode() == SubViewport::UPDATE_DISABLED) {
			r_is_error = true;
			out["error"] = vformat("SubViewport '%s' has update_mode=UPDATE_DISABLED", String(target_vp->get_path()));
			return out;
		}
	}
#ifdef DEBUG_ENABLED
	if (target_vp->is_camera_3d_override_enabled()) {
		r_is_error = true;
		out["error"] = "cannot call orbit_sweep while Viewport debug camera_3d_override is active";
		return out;
	}
#endif
	Camera3D *prev_cam = target_vp->get_camera_3d();
	double default_fov = 60.0;
	if (prev_cam && prev_cam->get_projection() == Camera3D::PROJECTION_PERSPECTIVE) {
		const double raw_fov = double(prev_cam->get_fov());
		if (std::isfinite(raw_fov) && raw_fov >= 1.0 && raw_fov <= 179.0) {
			default_fov = raw_fov;
		}
	}

	String raw_dir;
	int64_t tile_width_req = 320;
	int64_t settle = 1;
	double global_fov = default_fov;
	if (!read_opt_string(p_args, "dir", raw_dir, err) ||
			!read_opt_int(p_args, "tile_width", 320, 64, 1024, tile_width_req, err) ||
			!read_opt_int(p_args, "settle", 1, 1, 8, settle, err) ||
			!read_opt_number(p_args, "fov", default_fov, 1.0, 179.0, global_fov, err)) {
		r_is_error = true;
		out["error"] = err;
		return out;
	}

	const bool has_poses = p_args.has("poses");
	const bool has_ring_param = p_args.has("center") || p_args.has("radius") || p_args.has("height") || p_args.has("elevations") || p_args.has("count");
	if (has_poses && has_ring_param) {
		r_is_error = true;
		out["error"] = "specify either 'poses' OR ring parameters (center/radius/height/elevations/count), not both";
		return out;
	}

	std::vector<SweepPose> poses;
	if (has_poses) {
		const Variant pv = p_args["poses"];
		if (pv.get_type() != Variant::ARRAY) {
			r_is_error = true;
			out["error"] = "argument 'poses' must be an array";
			return out;
		}
		const Array arr = pv;
		if (arr.is_empty() || arr.size() > MAX_SWEEP_VIEWS) {
			r_is_error = true;
			out["error"] = vformat("argument 'poses' must contain 1..%d entries", MAX_SWEEP_VIEWS);
			return out;
		}
		poses.reserve(static_cast<size_t>(arr.size()));
		for (int i = 0; i < arr.size(); i++) {
			if (arr[i].get_type() != Variant::DICTIONARY) {
				r_is_error = true;
				out["error"] = vformat("poses[%d] must be an object", i);
				return out;
			}
			const Dictionary pd = arr[i];
			if (!pd.has("pos") || !pd.has("look_at")) {
				r_is_error = true;
				out["error"] = vformat("poses[%d] requires 'pos' and 'look_at'", i);
				return out;
			}
			SweepPose sp;
			if (!read_vec3_val(pd["pos"], "pos", sp.pos, err) ||
					!read_vec3_val(pd["look_at"], "look_at", sp.look_at, err) ||
					!read_opt_number(pd, "fov", global_fov, 1.0, 179.0, sp.fov, err)) {
				r_is_error = true;
				out["error"] = vformat("poses[%d]: %s", i, err);
				return out;
			}
			if (sp.pos.is_equal_approx(sp.look_at) || sp.pos.distance_squared_to(sp.look_at) < 1e-8f) {
				r_is_error = true;
				out["error"] = vformat("poses[%d]: pos and look_at must differ", i);
				return out;
			}
			String raw_name;
			if (!read_opt_string(pd, "name", raw_name, err)) {
				r_is_error = true;
				out["error"] = vformat("poses[%d]: %s", i, err);
				return out;
			}
			if (raw_name.is_empty()) {
				sp.name = vformat("view_%02d", i);
				sp.filename = sp.name + ".png";
			} else {
				const String slug = sanitize_slug(raw_name, vformat("view_%02d", i));
				sp.name = slug;
				sp.filename = vformat("%02d_%s.png", i, slug);
			}
			poses.push_back(sp);
		}
	} else {
		Vector3 center(0, 0, 0);
		if (p_args.has("center") && !read_vec3_val(p_args["center"], "center", center, err)) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		if (p_args.has("height") && p_args.has("elevations")) {
			r_is_error = true;
			out["error"] = "specify either 'height' OR 'elevations', not both";
			return out;
		}
		double radius = 5.0;
		int64_t count = 8;
		if (!read_opt_number(p_args, "radius", 5.0, 0.01, 10000.0, radius, err) ||
				!read_opt_int(p_args, "count", 8, 1, MAX_SWEEP_VIEWS, count, err)) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		if (p_args.has("elevations")) {
			const Variant ev = p_args["elevations"];
			if (ev.get_type() != Variant::ARRAY) {
				r_is_error = true;
				out["error"] = "argument 'elevations' must be an array of degrees";
				return out;
			}
			const Array earr = ev;
			if (earr.is_empty() || earr.size() > MAX_SWEEP_ELEVATIONS) {
				r_is_error = true;
				out["error"] = vformat("argument 'elevations' must have 1..%d entries", MAX_SWEEP_ELEVATIONS);
				return out;
			}
			if (int64_t(earr.size()) * count > MAX_SWEEP_VIEWS) {
				r_is_error = true;
				out["error"] = vformat("elevations.size() * count exceeds max %d views", MAX_SWEEP_VIEWS);
				return out;
			}
			int idx = 0;
			for (int ei = 0; ei < earr.size(); ei++) {
				const Variant elv = earr[ei];
				if (elv.get_type() != Variant::INT && elv.get_type() != Variant::FLOAT) {
					r_is_error = true;
					out["error"] = vformat("elevations[%d] must be a number", ei);
					return out;
				}
				const double deg = double(elv);
				if (!std::isfinite(deg) || deg < -85.0 || deg > 85.0) {
					r_is_error = true;
					out["error"] = vformat("elevations[%d] must be in [-85..85] degrees", ei);
					return out;
				}
				const double el_rad = deg * (Math::PI / 180.0);
				const double ce = std::cos(el_rad);
				const double se = std::sin(el_rad);
				for (int64_t ci = 0; ci < count; ci++) {
					const double az = (double(ci) / double(count)) * (Math::PI * 2.0);
					SweepPose sp;
					sp.name = vformat("view_%02d", idx);
					sp.filename = sp.name + ".png";
					sp.look_at = center;
					sp.fov = global_fov;
					sp.pos = center + Vector3(static_cast<real_t>(radius * ce * std::cos(az)), static_cast<real_t>(radius * se), static_cast<real_t>(radius * ce * std::sin(az)));
					if (!sp.pos.is_finite() || sp.pos.is_equal_approx(sp.look_at) || sp.pos.distance_squared_to(sp.look_at) < 1e-8f) {
						r_is_error = true;
						out["error"] = vformat("ring view %d: pos and look_at must differ and be finite (float32 collapse?)", idx);
						return out;
					}
					poses.push_back(sp);
					idx++;
				}
			}
		} else {
			double height = 1.5;
			if (!read_opt_number(p_args, "height", 1.5, -10000.0, 10000.0, height, err)) {
				r_is_error = true;
				out["error"] = err;
				return out;
			}
			for (int64_t ci = 0; ci < count; ci++) {
				const double az = (double(ci) / double(count)) * (Math::PI * 2.0);
				SweepPose sp;
				sp.name = vformat("view_%02d", int(ci));
				sp.filename = sp.name + ".png";
				sp.look_at = center;
				sp.fov = global_fov;
				sp.pos = center + Vector3(static_cast<real_t>(radius * std::cos(az)), static_cast<real_t>(height), static_cast<real_t>(radius * std::sin(az)));
				if (!sp.pos.is_finite() || sp.pos.is_equal_approx(sp.look_at) || sp.pos.distance_squared_to(sp.look_at) < 1e-8f) {
					r_is_error = true;
					out["error"] = vformat("ring view %d: pos and look_at must differ and be finite (float32 collapse?)", int(ci));
					return out;
				}
				poses.push_back(sp);
			}
		}
	}

	// Confine and create output directory BEFORE touching camera or GPU state.
	String global_dir;
	String display_dir;
	uint64_t dir_dev = 0;
	uint64_t dir_ino = 0;
	if (journal->resolve_and_create_sweep_dir(raw_dir, global_dir, display_dir, dir_dev, dir_ino, err) != OK) {
		r_is_error = true;
		out["error"] = err;
		return out;
	}

	const String target_vp_path = String(target_vp->get_path());
	RID vp_rid = target_vp->get_viewport_rid();
	RenderingServer *rs = RenderingServer::get_singleton();
	RID tex_rid = rs->viewport_get_texture(vp_rid);
	if (!tex_rid.is_valid()) {
		r_is_error = true;
		out["error"] = vformat("viewport '%s' texture RID is invalid", target_vp_path);
		return out;
	}

	const int view_count = static_cast<int>(poses.size());
	std::vector<Ref<Image>> tile_imgs;
	tile_imgs.reserve(static_cast<size_t>(view_count));
	Array views_json;

	int src_w = 0;
	int src_h = 0;
	int tile_w = static_cast<int>(tile_width_req);
	int tile_h = 180;
	int cols = 1;
	int rows = 1;
	int sheet_w = 0;
	int sheet_h = 0;

	{
		ScopedTempCamera cam_guard(target_vp, prev_cam);
		for (int i = 0; i < view_count; i++) {
			const SweepPose &sp = poses[static_cast<size_t>(i)];
			Camera3D *tc = cam_guard.get_cam();
			if (!tc) {
				r_is_error = true;
				out["error"] = vformat("temporary orbit_sweep camera was freed or removed before sweep view %d", i);
				return out;
			}
			tc->set_fov(static_cast<real_t>(sp.fov));
			tc->set_global_transform(make_camera_look_transform(sp.pos, sp.look_at));
			tc->reset_physics_interpolation();
			tc->make_current();

			for (int64_t s = 0; s < settle; s++) {
				cam_guard.drew_any = true;
				rs->_force_draw(!cam_guard.is_subviewport, 0.0);
			}
			rs->sync();
			// Verify temporary camera remained active on the original viewport across _force_draw callbacks.
			Camera3D *tc_after = cam_guard.get_cam();
			Viewport *orig_vp = cam_guard.orig_vp_id.is_valid() ? Object::cast_to<Viewport>(ObjectDB::get_instance(cam_guard.orig_vp_id)) : nullptr;
			if (!tc_after || !orig_vp || !tc_after->is_current() || tc_after->get_viewport() != orig_vp) {
				r_is_error = true;
				out["error"] = vformat("temporary orbit_sweep camera was displaced or freed during sweep view %d", i);
				return out;
			}

			Ref<Image> img = rs->texture_2d_get(tex_rid);
			if (img.is_null() || img->is_empty()) {
				r_is_error = true;
				out["error"] = vformat("texture_2d_get returned empty image on sweep view %d", i);
				return out;
			}
			if (rs->viewport_is_using_hdr_2d(vp_rid)) {
				if (rs->get_current_rendering_method() != "gl_compatibility" && !rs->viewport_is_raw_display_bypass(vp_rid)) {
					img->linear_to_srgb();
				}
				img->convert(Image::FORMAT_RGBA8);
			} else if (img->get_format() != Image::FORMAT_RGBA8) {
				img->convert(Image::FORMAT_RGBA8);
			}

			if (i == 0) {
				src_w = img->get_width();
				src_h = img->get_height();
				tile_w = MIN(tile_w, MAX(64, src_w));
				tile_h = MAX(36, int(std::llround(double(tile_w) * double(src_h) / double(MAX(1, src_w)))));
				const double aspect = double(tile_h) / double(MAX(1, tile_w));
				cols = CLAMP(int(std::llround(std::sqrt(double(view_count) * aspect))), 1, view_count);
				rows = (view_count + cols - 1) / cols;
				sheet_w = cols * (tile_w + SHEET_PAD) + SHEET_PAD;
				sheet_h = rows * (tile_h + SHEET_PAD) + SHEET_PAD;
				if (sheet_w > MAX_SHEET_DIM || sheet_h > MAX_SHEET_DIM) {
					const int avail_w = MAX(1, MAX_SHEET_DIM - SHEET_PAD * (cols + 1));
					const int avail_h = MAX(1, MAX_SHEET_DIM - SHEET_PAD * (rows + 1));
					const double scale = MIN(double(avail_w) / double(MAX(1, cols * tile_w)), double(avail_h) / double(MAX(1, rows * tile_h)));
					tile_w = MAX(16, int(std::floor(double(tile_w) * scale)));
					tile_h = MAX(16, int(std::floor(double(tile_h) * scale)));
					sheet_w = cols * (tile_w + SHEET_PAD) + SHEET_PAD;
					sheet_h = rows * (tile_h + SHEET_PAD) + SHEET_PAD;
				}
			}

			const PackedByteArray raw_px = img->get_data();
			const String pixel_hash = AgentJournal::sha256_hex(raw_px.ptr(), static_cast<size_t>(raw_px.size()));
			const Vector<uint8_t> png_buf = img->save_png_to_buffer();
			if (png_buf.is_empty()) {
				r_is_error = true;
				out["error"] = vformat("failed encoding PNG for sweep view %d", i);
				return out;
			}
			// Direct confined write bypasses MAX_CAPTURE_ARTIFACTS LRU cap.
			if (AgentJournal::write_bytes_in_pinned_dir(global_dir, dir_dev, dir_ino, sp.filename, png_buf.ptr(), static_cast<size_t>(png_buf.size()), err, 0600) != OK) {
				r_is_error = true;
				out["error"] = err;
				return out;
			}

			Ref<Image> tile = img->duplicate();
			if (tile->get_width() != tile_w || tile->get_height() != tile_h) {
				tile->resize(tile_w, tile_h, Image::INTERPOLATE_BILINEAR);
			}
			tile_imgs.push_back(tile);

			Dictionary vrec;
			vrec["index"] = i;
			vrec["name"] = sp.name;
			vrec["file"] = sp.filename;
			vrec["pos"] = vec3_to_array(sp.pos);
			vrec["look_at"] = vec3_to_array(sp.look_at);
			vrec["fov"] = sp.fov;
			vrec["width"] = img->get_width();
			vrec["height"] = img->get_height();
			vrec["pixel_sha256"] = pixel_hash;
			views_json.push_back(vrec);
		}
	}

	// Build labeled contact sheet PNG.
	Ref<Image> sheet = Image::create_empty(sheet_w, sheet_h, false, Image::FORMAT_RGBA8);
	sheet->fill(Color(0.071f, 0.086f, 0.110f, 1.0f));
	const Color border_col(0.310f, 0.357f, 0.431f, 1.0f);
	for (int i = 0; i < view_count; i++) {
		const int c = i % cols;
		const int r = i / cols;
		const int tx = SHEET_PAD + c * (tile_w + SHEET_PAD);
		const int ty = SHEET_PAD + r * (tile_h + SHEET_PAD);
		draw_rect_border(sheet, tx, ty, tile_w, tile_h, TILE_BORDER, border_col);
		sheet->blit_rect(tile_imgs[static_cast<size_t>(i)], Rect2i(0, 0, tile_w, tile_h), Point2i(tx, ty));
		draw_digit_badge(sheet, tx, ty, tile_w, tile_h, i);

		Dictionary vrec = views_json[i];
		Dictionary trect;
		trect["x"] = tx;
		trect["y"] = ty;
		trect["w"] = tile_w;
		trect["h"] = tile_h;
		vrec["tile_rect"] = trect;
		views_json[i] = vrec;
	}

	const Vector<uint8_t> sheet_png = sheet->save_png_to_buffer();
	if (sheet_png.is_empty()) {
		r_is_error = true;
		out["error"] = "failed encoding contact_sheet.png";
		return out;
	}
	if (AgentJournal::write_bytes_in_pinned_dir(global_dir, dir_dev, dir_ino, "contact_sheet.png", sheet_png.ptr(), static_cast<size_t>(sheet_png.size()), err, 0600) != OK) {
		r_is_error = true;
		out["error"] = err;
		return out;
	}

	// Capture live diag_viewports snapshot with restored original camera.
	bool diag_err = false;
	const Dictionary diag_vp = AgentRenderProbe::diag_viewports(p_tree, Dictionary(), diag_err);
	const ErrorPipe::Counts ec = ErrorPipe::get_counts();
	const double elapsed_ms = double(OS::get_singleton()->get_ticks_usec() - start_usec) / 1000.0;

	out["dir"] = global_dir;
	out["dir_spec"] = display_dir;
	out["viewport"] = target_vp_path;
	out["contact_sheet"] = global_dir.path_join("contact_sheet.png");
	out["contact_sheet_width"] = sheet_w;
	out["contact_sheet_height"] = sheet_h;
	out["cols"] = cols;
	out["rows"] = rows;
	out["tile_width"] = tile_w;
	out["tile_height"] = tile_h;
	out["view_count"] = view_count;
	out["render_valid"] = (ec.active_shader_errors == 0);
	out["shader_error_count"] = int64_t(ec.active_shader_errors);
	out["elapsed_ms"] = elapsed_ms;
	out["views"] = views_json;
	out["diag_viewports"] = diag_vp;

	const String manifest_str = JSON::stringify(out, "  ", true, true) + "\n";
	const CharString manifest_u8 = manifest_str.utf8();
	if (AgentJournal::write_bytes_in_pinned_dir(global_dir, dir_dev, dir_ino, "manifest.json", reinterpret_cast<const uint8_t *>(manifest_u8.get_data()), static_cast<size_t>(manifest_u8.length()), err, 0600) != OK) {
		r_is_error = true;
		Dictionary ferr;
		ferr["error"] = err;
		return ferr;
	}

	out["manifest"] = global_dir.path_join("manifest.json");
	return out;
#endif
}
