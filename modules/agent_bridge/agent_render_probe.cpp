/**************************************************************************/
/*  agent_render_probe.cpp                                                */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_render_probe.h"

#include "agent_commands.h"

#include "core/error/error_pipe.h"
#include "core/io/image.h"
#include "core/math/projection.h"
#include "core/object/object.h"
#include "core/templates/hash_map.h"
#include "core/templates/hash_set.h"
#include "scene/2d/camera_2d.h"
#include "scene/2d/sprite_2d.h"
#include "scene/gui/subviewport_container.h"
#include "scene/gui/texture_rect.h"
#include "scene/main/canvas_item.h"
#include "scene/main/node.h"
#include "scene/main/scene_tree.h"
#include "scene/main/viewport.h"
#include "scene/main/window.h"
#include "scene/resources/material.h"
#include "scene/resources/shader.h"
#include "servers/display/display_server.h"
#include "servers/rendering/rendering_server.h"

#ifndef _3D_DISABLED
#include "scene/3d/camera_3d.h"
#include "scene/3d/cpu_particles_3d.h"
#include "scene/3d/decal.h"
#include "scene/3d/fog_volume.h"
#include "scene/3d/gpu_particles_3d.h"
#include "scene/3d/mesh_instance_3d.h"
#include "scene/3d/multimesh_instance_3d.h"
#include "scene/3d/skeleton_3d.h"
#include "scene/resources/3d/world_3d.h"
#include "scene/resources/mesh.h"
#include "scene/resources/multimesh.h"
#endif

#include <algorithm>
#include <cmath>
#include <limits>
#include <vector>

namespace {

HashSet<RID> g_measured_viewports;

#ifndef _3D_DISABLED
bool read_strict_number_opt(const Dictionary &p_args, const char *p_key, double p_min, double p_max, double &r_val, String &r_err) {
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

bool read_strict_vec3_opt(const Dictionary &p_args, const char *p_key, Vector3 &r_out, String &r_err) {
	const Variant v = p_args[p_key];
	if (v.get_type() != Variant::ARRAY) {
		r_err = vformat("argument '%s' must be a [x,y,z] array", p_key);
		return false;
	}
	const Array arr = v;
	if (arr.size() != 3) {
		r_err = vformat("argument '%s' must have exactly 3 numeric elements", p_key);
		return false;
	}
	double comps[3] = {};
	for (int i = 0; i < 3; i++) {
		const Variant elem = arr[i];
		if (elem.get_type() != Variant::INT && elem.get_type() != Variant::FLOAT) {
			r_err = vformat("'%s'[%d] must be a finite number", p_key, i);
			return false;
		}
		const double d = double(elem);
		if (!std::isfinite(d) || std::fabs(d) > 1.0e6) {
			r_err = vformat("'%s'[%d] must be finite and within [-1e6..1e6]", p_key, i);
			return false;
		}
		comps[i] = d;
	}
	r_out = Vector3(static_cast<real_t>(comps[0]), static_cast<real_t>(comps[1]), static_cast<real_t>(comps[2]));
	return true;
}

Transform3D make_probe_look_transform(const Vector3 &p_pos, const Vector3 &p_look_at) {
	const Vector3 dir = p_look_at - p_pos;
	const Vector3 forward = dir.normalized();
	Vector3 up(0, 1, 0);
	if (std::fabs(forward.dot(up)) > 0.999f) {
		up = Vector3(0, 0, -1);
	}
	return Transform3D(Basis::looking_at(forward, up), p_pos);
}

struct ScopedTempCamera {
	ObjectID temp_cam_id;
	ObjectID prev_cam_id;
	bool prev_cam_was_current = false;
	bool drew_any = false;

	void engage(Window *p_root, Camera3D *p_prev, const Vector3 &p_pos, const Vector3 &p_look_at, double p_fov) {
		if (p_prev) {
			prev_cam_id = p_prev->get_instance_id();
			prev_cam_was_current = p_prev->is_current();
		}
		Camera3D *temp_cam = memnew(Camera3D);
		temp_cam_id = temp_cam->get_instance_id();
		temp_cam->set_name("__flintwake_probe_cam");
		// Disable physics interpolation BEFORE entering the tree so SceneTreeFTI never caches
		// an identity transform that _force_draw() would fail to refresh.
		temp_cam->set_physics_interpolation_mode(Node::PHYSICS_INTERPOLATION_MODE_OFF);
		if (p_prev) {
			const double prev_near = double(p_prev->get_near());
			const double prev_far = double(p_prev->get_far());
			if (std::isfinite(prev_near) && std::isfinite(prev_far) && prev_near > 0.0 && prev_far > prev_near) {
				temp_cam->set_near(static_cast<real_t>(prev_near));
				temp_cam->set_far(static_cast<real_t>(prev_far));
			}
			temp_cam->set_cull_mask(p_prev->get_cull_mask());
			temp_cam->set_keep_aspect_mode(p_prev->get_keep_aspect_mode());
			temp_cam->set_environment(p_prev->get_environment());
			temp_cam->set_attributes(p_prev->get_attributes());
			temp_cam->set_compositor(p_prev->get_compositor());
			temp_cam->set_doppler_tracking(p_prev->get_doppler_tracking());
		}
		temp_cam->set_fov(static_cast<real_t>(p_fov));
		p_root->add_child(temp_cam);
		temp_cam->set_global_transform(make_probe_look_transform(p_pos, p_look_at));
		temp_cam->make_current();
	}

	~ScopedTempCamera() {
		if (temp_cam_id.is_valid()) {
			if (Camera3D *temp_cam = Object::cast_to<Camera3D>(ObjectDB::get_instance(temp_cam_id))) {
				temp_cam->clear_current(false);
				if (Node *parent = temp_cam->get_parent()) {
					parent->remove_child(temp_cam);
				}
				memdelete(temp_cam);
			}
			temp_cam_id = ObjectID();
		}
		if (prev_cam_id.is_valid() && prev_cam_was_current) {
			if (Camera3D *prev = Object::cast_to<Camera3D>(ObjectDB::get_instance(prev_cam_id))) {
				if (prev->is_inside_tree()) {
					prev->make_current();
				}
			}
		}
		// Always restore GPU framebuffer on exit (success OR error, with OR without prev_cam)
		// so subsequent capture_frame(step=0) never observes leftover probe pixels.
		if (drew_any) {
			if (RenderingServer *rs = RenderingServer::get_singleton()) {
				rs->_force_draw(true, 0.0);
				rs->sync();
			}
		}
	}
};
#endif // _3D_DISABLED

bool read_strict_int_opt(const Dictionary &p_args, const char *p_key, bool p_required, int64_t p_default, int64_t p_min, int64_t p_max, int64_t &r_val, String &r_err) {
	if (!p_args.has(p_key)) {
		if (p_required) {
			r_err = vformat("missing required integer argument '%s'", p_key);
			return false;
		}
		r_val = p_default;
		return true;
	}
	const Variant v = p_args[p_key];
	int64_t iv = 0;
	if (v.get_type() == Variant::INT) {
		iv = int64_t(v);
	} else if (v.get_type() == Variant::FLOAT) {
		double dv = double(v);
		if (!std::isfinite(dv) || std::floor(dv) != dv || dv < double(p_min) || dv > double(p_max)) {
			r_err = vformat("argument '%s' must be an integer in [%d, %d]", p_key, p_min, p_max);
			return false;
		}
		iv = int64_t(dv);
	} else {
		r_err = vformat("argument '%s' must be an integer", p_key);
		return false;
	}
	if (iv < p_min || iv > p_max) {
		r_err = vformat("argument '%s' out of range [%d, %d]", p_key, p_min, p_max);
		return false;
	}
	r_val = iv;
	return true;
}

const char *msaa_name(Viewport::MSAA p_m) {
	switch (p_m) {
		case Viewport::MSAA_DISABLED:
			return "disabled";
		case Viewport::MSAA_2X:
			return "2x";
		case Viewport::MSAA_4X:
			return "4x";
		case Viewport::MSAA_8X:
			return "8x";
		default:
			return "unknown";
	}
}

const char *scaling_3d_mode_name(Viewport::Scaling3DMode p_m) {
	switch (p_m) {
		case Viewport::SCALING_3D_MODE_BILINEAR:
			return "bilinear";
		case Viewport::SCALING_3D_MODE_FSR:
			return "fsr";
		case Viewport::SCALING_3D_MODE_FSR2:
			return "fsr2";
		case Viewport::SCALING_3D_MODE_METALFX_SPATIAL:
			return "metalfx_spatial";
		case Viewport::SCALING_3D_MODE_METALFX_TEMPORAL:
			return "metalfx_temporal";
		default:
			return "unknown";
	}
}

const char *subviewport_update_mode_name(SubViewport::UpdateMode p_m) {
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

const char *subviewport_clear_mode_name(SubViewport::ClearMode p_m) {
	switch (p_m) {
		case SubViewport::CLEAR_MODE_ALWAYS:
			return "always";
		case SubViewport::CLEAR_MODE_NEVER:
			return "never";
		case SubViewport::CLEAR_MODE_ONCE:
			return "once";
		default:
			return "unknown";
	}
}

Viewport *resolve_viewport_texture_target(Node *p_owner, const Ref<ViewportTexture> &p_vt) {
	if (!p_owner || p_vt.is_null()) {
		return nullptr;
	}
	// Prefer the live Viewport back-pointer (safely nulled in ~Viewport); never touch
	// Resource::get_local_scene() which can dangle across scene swaps, and this also
	// resolves direct SubViewport::get_texture() assignments with an empty viewport_path.
	if (Viewport *bound = p_vt->fw_get_viewport()) {
		return bound;
	}
	const NodePath vp_path = p_vt->get_viewport_path_in_scene();
	if (vp_path.is_empty()) {
		return nullptr;
	}
	Node *base = p_owner->get_owner();
	if (!base && p_owner->get_tree()) {
		base = p_owner->get_tree()->get_current_scene();
	}
	if (!base) {
		base = p_owner;
	}
	Node *target = base->get_node_or_null(vp_path);
	if (!target && p_owner->get_tree() && p_owner->get_tree()->get_root()) {
		target = p_owner->get_tree()->get_root()->get_node_or_null(vp_path);
	}
	return Object::cast_to<Viewport>(target);
}

void record_texture_dependency(Node *p_consumer, const Ref<Texture> &p_tex,
		HashMap<ObjectID, Vector<String>> &r_sampled_by,
		HashMap<ObjectID, HashSet<ObjectID>> &r_depends_on) {
	if (!p_consumer || p_tex.is_null()) {
		return;
	}
	Ref<ViewportTexture> vt = p_tex;
	if (vt.is_null()) {
		return;
	}
	Viewport *src_vp = resolve_viewport_texture_target(p_consumer, vt);
	if (!src_vp) {
		return;
	}
	const ObjectID src_id = src_vp->get_instance_id();
	const String consumer_path = String(p_consumer->get_path());
	Vector<String> &consumers = r_sampled_by[src_id];
	if (!consumers.has(consumer_path)) {
		consumers.push_back(consumer_path);
	}
	if (Viewport *dst_vp = p_consumer->get_viewport()) {
		if (dst_vp != src_vp) {
			r_depends_on[dst_vp->get_instance_id()].insert(src_id);
		}
	}
}

void inspect_material_viewport_textures(Node *p_owner, const Ref<Material> &p_mat,
		HashMap<ObjectID, Vector<String>> &r_sampled_by,
		HashMap<ObjectID, HashSet<ObjectID>> &r_depends_on) {
	if (p_mat.is_null()) {
		return;
	}
	if (Ref<BaseMaterial3D> bm = p_mat; bm.is_valid()) {
		for (int t = 0; t < BaseMaterial3D::TEXTURE_MAX; t++) {
			Ref<Texture2D> tex = bm->get_texture(BaseMaterial3D::TextureParam(t));
			if (tex.is_valid()) {
				record_texture_dependency(p_owner, tex, r_sampled_by, r_depends_on);
			}
		}
	} else if (Ref<ShaderMaterial> sm = p_mat; sm.is_valid()) {
		List<PropertyInfo> props;
		sm->get_property_list(&props);
		for (const PropertyInfo &pi : props) {
			if (pi.name.begins_with("shader_parameter/")) {
				Variant val = sm->get(pi.name);
				if (val.get_type() == Variant::OBJECT) {
					Ref<Texture> tex = val;
					if (tex.is_valid()) {
						record_texture_dependency(p_owner, tex, r_sampled_by, r_depends_on);
					}
				}
			}
		}
	}
	if (p_mat->get_next_pass().is_valid()) {
		inspect_material_viewport_textures(p_owner, p_mat->get_next_pass(), r_sampled_by, r_depends_on);
	}
}

void collect_viewports_and_deps(Node *p_node,
		Vector<Viewport *> &r_viewports,
		HashMap<ObjectID, Vector<String>> &r_sampled_by,
		HashMap<ObjectID, HashSet<ObjectID>> &r_depends_on) {
	if (!p_node) {
		return;
	}
	if (Viewport *vp = Object::cast_to<Viewport>(p_node)) {
		r_viewports.push_back(vp);
	}
	if (Sprite2D *sp = Object::cast_to<Sprite2D>(p_node)) {
		record_texture_dependency(sp, sp->get_texture(), r_sampled_by, r_depends_on);
	} else if (TextureRect *tr = Object::cast_to<TextureRect>(p_node)) {
		record_texture_dependency(tr, tr->get_texture(), r_sampled_by, r_depends_on);
	} else if (SubViewportContainer *svc = Object::cast_to<SubViewportContainer>(p_node)) {
		if (svc->is_visible_in_tree()) {
			const String svc_path = String(svc->get_path());
			Viewport *dst_vp = svc->get_viewport();
			const int scc = svc->get_child_count();
			for (int i = 0; i < scc; i++) {
				if (SubViewport *child_svp = Object::cast_to<SubViewport>(svc->get_child(i))) {
					const ObjectID src_id = child_svp->get_instance_id();
					Vector<String> &consumers = r_sampled_by[src_id];
					if (!consumers.has(svc_path)) {
						consumers.push_back(svc_path);
					}
					if (dst_vp && dst_vp != child_svp) {
						r_depends_on[dst_vp->get_instance_id()].insert(src_id);
					}
				}
			}
		}
	}
	if (CanvasItem *ci = Object::cast_to<CanvasItem>(p_node)) {
		if (ci->get_material().is_valid()) {
			inspect_material_viewport_textures(ci, ci->get_material(), r_sampled_by, r_depends_on);
		}
	}
#ifndef _3D_DISABLED
	if (GeometryInstance3D *gi = Object::cast_to<GeometryInstance3D>(p_node)) {
		if (gi->get_material_override().is_valid()) {
			inspect_material_viewport_textures(gi, gi->get_material_override(), r_sampled_by, r_depends_on);
		}
		if (gi->get_material_overlay().is_valid()) {
			inspect_material_viewport_textures(gi, gi->get_material_overlay(), r_sampled_by, r_depends_on);
		}
	}
	if (MeshInstance3D *mi = Object::cast_to<MeshInstance3D>(p_node)) {
		Ref<Mesh> mesh = mi->get_mesh();
		if (mesh.is_valid()) {
			const int sc = mesh->get_surface_count();
			for (int s = 0; s < sc; s++) {
				Ref<Material> m = mi->get_active_material(s);
				if (m.is_valid()) {
					inspect_material_viewport_textures(mi, m, r_sampled_by, r_depends_on);
				}
			}
		}
	}
	if (MultiMeshInstance3D *mmi = Object::cast_to<MultiMeshInstance3D>(p_node)) {
		Ref<MultiMesh> mm = mmi->get_multimesh();
		if (mm.is_valid() && mm->get_mesh().is_valid()) {
			Ref<Mesh> mesh = mm->get_mesh();
			const int sc = mesh->get_surface_count();
			for (int s = 0; s < sc; s++) {
				Ref<Material> m = mesh->surface_get_material(s);
				if (m.is_valid()) {
					inspect_material_viewport_textures(mmi, m, r_sampled_by, r_depends_on);
				}
			}
		}
	}
#endif
	const int cc = p_node->get_child_count();
	for (int i = 0; i < cc; i++) {
		collect_viewports_and_deps(p_node->get_child(i), r_viewports, r_sampled_by, r_depends_on);
	}
}

#ifndef _3D_DISABLED
struct ProbeRay {
	Vector3 origin;
	Vector3 dir;
	double max_t = std::numeric_limits<double>::infinity();
	bool is_center = false;
};

struct RawTriHit {
	double distance = std::numeric_limits<double>::infinity();
	Vector3 world_pos;
	Vector3 world_normal;
	Vector2 uv;
	int triangle_index = -1;
	bool winding_flipped = false;
	bool backfacing = false;
	double screen_area_px = 0.0;
	double ndc_depth = 0.0;
};

struct SurfaceHitAgg {
	String node_path;
	String node_class;
	int instance_index = -1;
	int surface_index = 0;
	double transform_det = 1.0;
	String flintwake_source;
	Ref<Material> material;
	RawTriHit best;
	int sample_hits = 0;
	bool center_hit = false;
};

struct CachedSurfaceData {
	bool valid = false;
	bool is_strip = false;
	PackedVector3Array verts;
	PackedInt32Array indices;
	PackedVector2Array uvs;
	bool has_uv = false;
	int tri_count = 0;
};

using MeshSurfaceCache = HashMap<RID, Vector<CachedSurfaceData>>;

const Vector<CachedSurfaceData> &get_cached_mesh_surfaces(const Ref<Mesh> &p_mesh, MeshSurfaceCache &r_cache) {
	const RID rid = p_mesh->get_rid();
	if (const Vector<CachedSurfaceData> *existing = r_cache.getptr(rid)) {
		return *existing;
	}
	Vector<CachedSurfaceData> surfaces;
	const int surface_count = p_mesh->get_surface_count();
	surfaces.resize(surface_count);
	for (int s = 0; s < surface_count; s++) {
		CachedSurfaceData &sd = surfaces.write[s];
		const Mesh::PrimitiveType prim = p_mesh->surface_get_primitive_type(s);
		if (prim != Mesh::PRIMITIVE_TRIANGLES && prim != Mesh::PRIMITIVE_TRIANGLE_STRIP) {
			continue;
		}
		const Array arrays = p_mesh->surface_get_arrays(s);
		if (arrays.size() < Mesh::ARRAY_MAX || arrays[Mesh::ARRAY_VERTEX].get_type() != Variant::PACKED_VECTOR3_ARRAY) {
			continue;
		}
		sd.verts = arrays[Mesh::ARRAY_VERTEX];
		sd.indices = arrays[Mesh::ARRAY_INDEX];
		if (arrays[Mesh::ARRAY_TEX_UV].get_type() == Variant::PACKED_VECTOR2_ARRAY) {
			sd.uvs = arrays[Mesh::ARRAY_TEX_UV];
		}
		sd.has_uv = !sd.uvs.is_empty() && sd.uvs.size() == sd.verts.size();
		sd.is_strip = (prim == Mesh::PRIMITIVE_TRIANGLE_STRIP);
		const int len = sd.indices.is_empty() ? sd.verts.size() : sd.indices.size();
		sd.tri_count = sd.is_strip ? MAX(0, len - 2) : (len / 3);
		sd.valid = (sd.tri_count > 0);
	}
	r_cache.insert(rid, surfaces);
	return r_cache[rid];
}

bool build_physical_probe_ray(double p_sx, double p_sy, int p_w, int p_h,
		const Projection &p_inv_proj, const Transform3D &p_cam_xf, bool p_is_center, ProbeRay &r_ray) {
	const double ndc_x = (p_sx / double(p_w)) * 2.0 - 1.0;
	const double ndc_y = 1.0 - (p_sy / double(p_h)) * 2.0;
	auto unproject = [&](real_t p_ndc_z, Vector3 &r_local) -> bool {
		const Vector4 h = p_inv_proj.xform(Vector4(real_t(ndc_x), real_t(ndc_y), p_ndc_z, 1.0f));
		if (!h.is_finite() || Math::is_zero_approx(h.w)) {
			return false;
		}
		r_local = Vector3(h.x, h.y, h.z) / h.w;
		return r_local.is_finite();
	};
	Vector3 local_near, local_far;
	if (!unproject(-1.0f, local_near) || !unproject(1.0f, local_far)) {
		return false;
	}
	const Vector3 world_near = p_cam_xf.xform(local_near);
	const Vector3 world_far = p_cam_xf.xform(local_far);
	const Vector3 seg = world_far - world_near;
	const double seg_len = double(seg.length());
	if (!std::isfinite(seg_len) || seg_len < 1e-7) {
		return false;
	}
	r_ray.origin = world_near;
	r_ray.dir = seg / real_t(seg_len);
	r_ray.max_t = seg_len;
	r_ray.is_center = p_is_center;
	return true;
}

bool ray_intersects_aabb_quick(const Vector3 &p_orig, const Vector3 &p_dir, double p_max_t, const AABB &p_aabb, double *r_entry = nullptr) {
	const Vector3 bmin = p_aabb.position;
	const Vector3 bmax = p_aabb.position + p_aabb.size;
	double tmin = 0.0;
	double tmax = p_max_t;
	for (int a = 0; a < 3; a++) {
		const double d = double(p_dir[a]);
		const double o = double(p_orig[a]);
		if (std::abs(d) < 1e-12) {
			if (o < double(bmin[a]) || o > double(bmax[a])) {
				return false;
			}
		} else {
			double t1 = (double(bmin[a]) - o) / d;
			double t2 = (double(bmax[a]) - o) / d;
			if (t1 > t2) {
				std::swap(t1, t2);
			}
			tmin = std::max(tmin, t1);
			tmax = std::min(tmax, t2);
			if (tmax < tmin) {
				return false;
			}
		}
	}
	if (r_entry) {
		*r_entry = tmin;
	}
	return tmax >= 0.0 && tmin <= p_max_t;
}

bool ray_intersects_triangle_mt(const Vector3 &p_orig, const Vector3 &p_dir, double p_max_t,
		const Vector3 &p_v0, const Vector3 &p_v1, const Vector3 &p_v2,
		bool p_owner_mirrored, double &r_t, double &r_u, double &r_v, Vector3 &r_normal,
		bool &r_winding_flipped, bool &r_backfacing) {
	const Vector3 e1 = p_v1 - p_v0;
	const Vector3 e2 = p_v2 - p_v0;
	const Vector3 pvec = p_dir.cross(e2);
	const double det = double(e1.dot(pvec));
	if (std::abs(det) < 1e-12) {
		return false;
	}
	const double inv_det = 1.0 / det;
	const Vector3 tvec = p_orig - p_v0;
	const double u = double(tvec.dot(pvec)) * inv_det;
	if (u < -1e-6 || u > 1.0 + 1e-6) {
		return false;
	}
	const Vector3 qvec = tvec.cross(e1);
	const double v = double(p_dir.dot(qvec)) * inv_det;
	if (v < -1e-6 || (u + v) > 1.0 + 1e-6) {
		return false;
	}
	const double t = double(e2.dot(qvec)) * inv_det;
	if (!(t >= -1e-5 && t <= p_max_t + 1e-5)) {
		return false;
	}
	// Godot front faces use clockwise winding when viewed from the front, so (v2 - v0) x (v1 - v0)
	// points outward. Forward+ flips front-face culling via CULL_VARIANT_REVERSED when the owning
	// GeometryInstance3D has negative scale determinant (owner->mirror), whereas individual negative
	// MultiMesh instance transforms are NOT compensated by owner->mirror.
	Vector3 geom_n = e2.cross(e1);
	const real_t nlen = geom_n.length();
	if (nlen > 1e-9f) {
		geom_n /= nlen;
	} else {
		geom_n = Vector3(0, 1, 0);
	}
	r_winding_flipped = geom_n.dot(p_dir) > 0.0f;
	r_backfacing = (r_winding_flipped != p_owner_mirrored);
	r_normal = geom_n;
	r_t = MAX(0.0, t);
	r_u = CLAMP(u, 0.0, 1.0);
	r_v = CLAMP(v, 0.0, 1.0);
	return true;
}

double project_triangle_screen_area(const Vector3 &p_v0, const Vector3 &p_v1, const Vector3 &p_v2,
		const Transform3D &p_view, const Projection &p_proj, const Size2 &p_vp_size) {
	Vector2 s[3];
	const Vector3 vs[3] = { p_v0, p_v1, p_v2 };
	for (int i = 0; i < 3; i++) {
		Vector3 cam_p = p_view.xform(vs[i]);
		Plane clip = p_proj.xform4(Plane(cam_p.x, cam_p.y, cam_p.z, 1.0f));
		if (std::abs(double(clip.d)) < 1e-7) {
			return 0.0;
		}
		const double inv_w = 1.0 / double(clip.d);
		s[i] = Vector2(
				real_t((double(clip.normal.x) * inv_w * 0.5 + 0.5) * double(p_vp_size.x)),
				real_t((0.5 - double(clip.normal.y) * inv_w * 0.5) * double(p_vp_size.y)));
	}
	const double cross2d = double(s[1].x - s[0].x) * double(s[2].y - s[0].y) - double(s[1].y - s[0].y) * double(s[2].x - s[0].x);
	return 0.5 * std::abs(cross2d);
}

double compute_ndc_depth(const Vector3 &p_world_pos, const Transform3D &p_view, const Projection &p_proj) {
	Vector3 cam_p = p_view.xform(p_world_pos);
	Plane clip = p_proj.xform4(Plane(cam_p.x, cam_p.y, cam_p.z, 1.0f));
	if (std::abs(double(clip.d)) < 1e-7) {
		return 0.0;
	}
	// Godot Forward+ uses Vulkan Reverse-Z NDC in [0, 1] (near=1, far=0); clip.z/clip.w is OpenGL [-1,1] from Projection,
	// so convert linearly to Reverse-Z [0, 1] when standard projection, returning exact clip.z/clip.w clamped info.
	const double gl_ndc_z = double(clip.normal.z) / double(clip.d);
	return 0.5 - 0.5 * gl_ndc_z;
}

String resolve_flintwake_source(Node *p_node, const Ref<Mesh> &p_mesh, const Ref<Material> &p_mat, const Ref<Resource> &p_extra = Ref<Resource>()) {
	static const StringName META_SRC("flintwake_source");
	if (p_node && p_node->has_meta(META_SRC)) {
		String s = String(p_node->get_meta(META_SRC));
		if (!s.is_empty()) {
			return s;
		}
	}
	if (p_extra.is_valid() && p_extra->has_meta(META_SRC)) {
		String s = String(p_extra->get_meta(META_SRC));
		if (!s.is_empty()) {
			return s;
		}
	}
	if (p_mesh.is_valid() && p_mesh->has_meta(META_SRC)) {
		String s = String(p_mesh->get_meta(META_SRC));
		if (!s.is_empty()) {
			return s;
		}
	}
	if (p_mat.is_valid() && p_mat->has_meta(META_SRC)) {
		String s = String(p_mat->get_meta(META_SRC));
		if (!s.is_empty()) {
			return s;
		}
	}
	if (p_node) {
		if (!p_node->get_scene_file_path().is_empty()) {
			return p_node->get_scene_file_path();
		}
		if (p_node->get_owner() && !p_node->get_owner()->get_scene_file_path().is_empty()) {
			return p_node->get_owner()->get_scene_file_path();
		}
	}
	if (p_mesh.is_valid() && !p_mesh->get_path().is_empty()) {
		return p_mesh->get_path();
	}
	return String();
}

void describe_material_into(const Ref<Material> &p_mat, Dictionary &r_out) {
	if (p_mat.is_null()) {
		r_out["material_class"] = "none";
		r_out["material_path"] = "";
		r_out["shader_path"] = "";
		r_out["render_priority"] = 0;
		r_out["cull_mode"] = "back";
		r_out["transparency"] = "disabled";
		return;
	}
	r_out["material_class"] = p_mat->get_class();
	r_out["material_path"] = p_mat->get_path();
	r_out["render_priority"] = p_mat->get_render_priority();
	if (Ref<BaseMaterial3D> bm = p_mat; bm.is_valid()) {
		r_out["shader_path"] = "";
		const char *cm = "back";
		switch (bm->get_cull_mode()) {
			case BaseMaterial3D::CULL_BACK:
				cm = "back";
				break;
			case BaseMaterial3D::CULL_FRONT:
				cm = "front";
				break;
			case BaseMaterial3D::CULL_DISABLED:
				cm = "disabled";
				break;
			default:
				break;
		}
		r_out["cull_mode"] = cm;
		const char *tr = "disabled";
		switch (bm->get_transparency()) {
			case BaseMaterial3D::TRANSPARENCY_DISABLED:
				tr = "disabled";
				break;
			case BaseMaterial3D::TRANSPARENCY_ALPHA:
				tr = "alpha";
				break;
			case BaseMaterial3D::TRANSPARENCY_ALPHA_SCISSOR:
				tr = "alpha_scissor";
				break;
			case BaseMaterial3D::TRANSPARENCY_ALPHA_HASH:
				tr = "alpha_hash";
				break;
			case BaseMaterial3D::TRANSPARENCY_ALPHA_DEPTH_PRE_PASS:
				tr = "alpha_depth_pre_pass";
				break;
			default:
				break;
		}
		r_out["transparency"] = tr;
	} else if (Ref<ShaderMaterial> sm = p_mat; sm.is_valid()) {
		Ref<Shader> sh = sm->get_shader();
		r_out["shader_path"] = sh.is_valid() ? sh->get_path() : String();
		r_out["cull_mode"] = "shader";
		r_out["transparency"] = "shader";
		Dictionary set_parameters; // Only those that differ from the shader's own defaults.
		if (sh.is_valid()) {
			List<PropertyInfo> uniforms;
			sh->get_shader_uniform_list(&uniforms);
			for (const PropertyInfo &uniform : uniforms) {
				const Variant value = sm->get_shader_parameter(uniform.name);
				if (value.get_type() != Variant::NIL && set_parameters.size() < 32) {
					set_parameters[uniform.name] = AgentCommands::variant_to_compact_json(value);
				}
			}
		}
		r_out["shader_parameters"] = set_parameters;
	} else {
		r_out["shader_path"] = "";
		r_out["cull_mode"] = "unknown";
		r_out["transparency"] = "unknown";
	}
}

struct ProbeView {
	Vector<ProbeRay> rays;
	Transform3D camera;
	Transform3D view;
	Projection projection;
	Size2 size;
	Ref<World3D> world_3d;
	uint32_t cull_mask = 0;
	std::vector<Node *> *not_seen = nullptr; // What is drawn here but can't be tested.
};

// One mesh, or one instance of a multimesh, whose bounds a ray crosses.
struct ProbeCandidate {
	GeometryInstance3D *node = nullptr;
	int instance_index = -1;
	Ref<Mesh> mesh;
	Ref<Resource> multimesh;
	Transform3D xform;
	bool owner_mirrored = false;
	AABB world_aabb;
	double nearest = 0.0; // Nothing in it can be hit closer than this.
	bool is_posed = false;
	Vector<CachedSurfaceData> posed_surfaces;
};

bool find_nearest_entry(const Vector<ProbeRay> &p_rays, const AABB &p_world_aabb, double &r_nearest) {
	r_nearest = std::numeric_limits<double>::infinity();
	for (const ProbeRay &ray : p_rays) {
		double entry = 0.0;
		if (ray_intersects_aabb_quick(ray.origin, ray.dir, ray.max_t, p_world_aabb, &entry)) {
			r_nearest = MIN(r_nearest, entry);
		}
	}
	return std::isfinite(r_nearest);
}

// The renderer skips an object that is too close or too far away for its visibility range.
bool is_in_visibility_range(const GeometryInstance3D *p_node, const AABB &p_world_aabb, const Vector3 &p_camera) {
	const double distance = p_camera.distance_to(p_world_aabb.get_center());
	const bool fades = p_node->get_visibility_range_fade_mode() != GeometryInstance3D::VISIBILITY_RANGE_FADE_DISABLED;
	const double begin = p_node->get_visibility_range_begin();
	const double end = p_node->get_visibility_range_end();
	return !(begin > 0.0 && distance < begin - (fades ? p_node->get_visibility_range_begin_margin() : 0.0)) &&
			!(end > 0.0 && distance > end + (fades ? p_node->get_visibility_range_end_margin() : 0.0));
}

AABB get_surfaces_aabb(const Vector<CachedSurfaceData> &p_surfaces) {
	AABB aabb;
	bool is_first = true;
	for (const CachedSurfaceData &surface : p_surfaces) {
		for (const Vector3 &vertex : surface.verts) {
			if (is_first) {
				aabb.position = vertex;
				is_first = false;
			} else {
				aabb.expand_to(vertex);
			}
		}
	}
	return aabb;
}

// Moves the vertices to where blend shapes and bones put them now, as the renderer does on the graphics card.
void apply_current_pose(const MeshInstance3D *p_node, const Ref<Mesh> &p_mesh, const Vector<Transform3D> &p_bones, Vector<CachedSurfaceData> &r_surfaces) {
	const Ref<ArrayMesh> array_mesh = p_mesh;
	const int shape_count = array_mesh.is_valid() ? array_mesh->get_blend_shape_count() : 0;
	for (int s = 0; s < r_surfaces.size(); s++) {
		CachedSurfaceData &surface = r_surfaces.write[s];
		if (!surface.valid) {
			continue;
		}
		const int vertex_count = surface.verts.size();
		if (shape_count > 0) {
			const PackedVector3Array rest = surface.verts;
			const bool is_relative = array_mesh->get_blend_shape_mode() == Mesh::BLEND_SHAPE_MODE_RELATIVE;
			const TypedArray<Array> shapes = array_mesh->surface_get_blend_shape_arrays(s);
			Vector3 *vertices = surface.verts.ptrw();
			for (int b = 0; b < MIN(shape_count, int(shapes.size())); b++) {
				const real_t weight = p_node->get_blend_shape_value(b);
				const Array shape = shapes[b];
				const PackedVector3Array shape_vertices = shape.is_empty() ? PackedVector3Array() : PackedVector3Array(shape[Mesh::ARRAY_VERTEX]);
				if (Math::is_zero_approx(weight) || shape_vertices.size() != vertex_count) {
					continue;
				}
				for (int v = 0; v < vertex_count; v++) {
					vertices[v] += (is_relative ? shape_vertices[v] : shape_vertices[v] - rest[v]) * weight;
				}
			}
		}
		if (p_bones.is_empty() || (p_mesh->surface_get_format(s) & Mesh::ARRAY_FORMAT_BONES) == 0) {
			continue;
		}
		const Array arrays = p_mesh->surface_get_arrays(s);
		const PackedInt32Array bones = arrays[Mesh::ARRAY_BONES];
		const PackedFloat32Array weights = arrays[Mesh::ARRAY_WEIGHTS];
		const int per_vertex = bones.size() / MAX(1, vertex_count);
		if (per_vertex == 0 || bones.size() != weights.size()) {
			continue;
		}
		Vector3 *vertices = surface.verts.ptrw();
		for (int v = 0; v < vertex_count; v++) {
			Vector3 posed;
			for (int i = v * per_vertex; i < (v + 1) * per_vertex; i++) {
				if (weights[i] > 0.0f && bones[i] >= 0 && bones[i] < p_bones.size()) {
					posed += p_bones[bones[i]].xform(vertices[v]) * weights[i];
				}
			}
			vertices[v] = posed;
		}
	}
}

void collect_mesh_candidate(MeshInstance3D *p_node, const ProbeView &p_view, MeshSurfaceCache &r_mesh_cache, std::vector<ProbeCandidate> &r_candidates) {
	ProbeCandidate candidate;
	candidate.node = p_node;
	candidate.mesh = p_node->get_mesh();
	if (candidate.mesh.is_null()) {
		return;
	}
	candidate.xform = p_node->get_global_transform();
	candidate.owner_mirrored = candidate.xform.basis.determinant() < 0.0;
	AABB aabb = candidate.mesh->get_aabb();
	if (!is_in_visibility_range(p_node, candidate.xform.xform(aabb), p_view.camera.origin)) {
		return;
	}

	bool has_shapes = false;
	for (int i = 0; i < candidate.mesh->get_blend_shape_count(); i++) {
		has_shapes = has_shapes || !Math::is_zero_approx(p_node->get_blend_shape_value(i));
	}
	Vector<Transform3D> bones;
	if (const Ref<SkinReference> skin = p_node->get_skin_reference(); skin.is_valid() && skin->get_skeleton().is_valid()) {
		RenderingServer *rs = RenderingServer::get_singleton();
		bones.resize(rs->skeleton_get_bone_count(skin->get_skeleton()));
		for (int i = 0; i < bones.size(); i++) {
			bones.write[i] = rs->skeleton_bone_get_transform(skin->get_skeleton(), i);
		}
	}
	if (!bones.is_empty() && !has_shapes) {
		// Every vertex lies between the places where single bones would put it.
		const AABB rest = aabb;
		for (const Transform3D &bone : bones) {
			aabb.merge_with(bone.xform(rest));
		}
		candidate.world_aabb = candidate.xform.xform(aabb);
		if (!find_nearest_entry(p_view.rays, candidate.world_aabb, candidate.nearest)) {
			return;
		}
	}
	if (!bones.is_empty() || has_shapes) {
		candidate.posed_surfaces = get_cached_mesh_surfaces(candidate.mesh, r_mesh_cache);
		apply_current_pose(p_node, candidate.mesh, bones, candidate.posed_surfaces);
		candidate.is_posed = true;
		aabb = get_surfaces_aabb(candidate.posed_surfaces);
	}
	candidate.world_aabb = candidate.xform.xform(aabb);
	if (find_nearest_entry(p_view.rays, candidate.world_aabb, candidate.nearest)) {
		r_candidates.push_back(candidate);
	}
}

void collect_multimesh_candidates(MultiMeshInstance3D *p_node, const ProbeView &p_view, bool &r_truncated, std::vector<ProbeCandidate> &r_candidates) {
	const Ref<MultiMesh> multimesh = p_node->get_multimesh();
	if (multimesh.is_null() || multimesh->get_mesh().is_null() || multimesh->get_transform_format() != MultiMesh::TRANSFORM_3D) {
		return;
	}
	const Transform3D base = p_node->get_global_transform();
	const AABB node_aabb = p_node->get_aabb();
	if (node_aabb.size != Vector3()) {
		double nearest = 0.0;
		if (!find_nearest_entry(p_view.rays, base.xform(node_aabb), nearest) || !is_in_visibility_range(p_node, base.xform(node_aabb), p_view.camera.origin)) {
			return;
		}
	}
	constexpr int MAX_INSTANCES = 262144;
	int count = multimesh->get_visible_instance_count() >= 0 ? MIN(multimesh->get_visible_instance_count(), multimesh->get_instance_count()) : multimesh->get_instance_count();
	if (count > MAX_INSTANCES) {
		count = MAX_INSTANCES;
		r_truncated = true;
	}
	// Reading the whole buffer once avoids a copy in main memory that stays for good.
	const int stride = 12 + (multimesh->is_using_colors() ? 4 : 0) + (multimesh->is_using_custom_data() ? 4 : 0);
	const PackedFloat32Array buffer = multimesh->get_buffer();
	const bool has_buffer = buffer.size() >= int64_t(count) * stride;
	const AABB mesh_aabb = multimesh->get_mesh()->get_aabb();
	for (int i = 0; i < count; i++) {
		Transform3D xform;
		if (has_buffer) {
			const float *row = buffer.ptr() + int64_t(i) * stride;
			for (int axis = 0; axis < 3; axis++, row += 4) {
				xform.basis.rows[axis] = Vector3(row[0], row[1], row[2]);
				xform.origin[axis] = row[3];
			}
		} else {
			xform = multimesh->get_instance_transform(i);
		}
		ProbeCandidate candidate;
		candidate.xform = base * xform;
		candidate.world_aabb = candidate.xform.xform(mesh_aabb);
		if (find_nearest_entry(p_view.rays, candidate.world_aabb, candidate.nearest)) {
			candidate.node = p_node;
			candidate.instance_index = i;
			candidate.mesh = multimesh->get_mesh();
			candidate.multimesh = multimesh;
			candidate.owner_mirrored = base.basis.determinant() < 0.0;
			r_candidates.push_back(candidate);
		}
	}
}

void collect_probe_candidates(Node *p_node, const ProbeView &p_view, MeshSurfaceCache &r_mesh_cache, bool &r_truncated, std::vector<ProbeCandidate> &r_candidates) {
	GeometryInstance3D *geometry = Object::cast_to<GeometryInstance3D>(p_node);
	if (geometry && geometry->is_visible_in_tree() && geometry->get_cast_shadows_setting() != GeometryInstance3D::SHADOW_CASTING_SETTING_SHADOWS_ONLY &&
			geometry->get_world_3d() == p_view.world_3d && (geometry->get_layer_mask() & p_view.cull_mask) != 0) {
		if (MeshInstance3D *mesh_instance = Object::cast_to<MeshInstance3D>(p_node)) {
			collect_mesh_candidate(mesh_instance, p_view, r_mesh_cache, r_candidates);
		} else if (MultiMeshInstance3D *multimesh_instance = Object::cast_to<MultiMeshInstance3D>(p_node)) {
			collect_multimesh_candidates(multimesh_instance, p_view, r_truncated, r_candidates);
		}
	}
	// A GridMap draws its cells without a node each.
	if (Node3D *grid = geometry ? nullptr : Object::cast_to<Node3D>(p_node); grid && grid->is_class("GridMap") && grid->is_visible_in_tree() &&
			grid->get_world_3d() == p_view.world_3d && (p_view.cull_mask & 1) && Ref<Resource>(grid->get("mesh_library")).is_valid()) {
		p_view.not_seen->push_back(grid);
	}
	for (int i = 0; i < p_node->get_child_count(); i++) {
		collect_probe_candidates(p_node->get_child(i), p_view, r_mesh_cache, r_truncated, r_candidates);
	}
}

Ref<Material> get_drawn_material(const ProbeCandidate &p_candidate, int p_surface) {
	if (const MeshInstance3D *mesh_instance = Object::cast_to<MeshInstance3D>(p_candidate.node)) {
		return mesh_instance->get_active_material(p_surface);
	}
	const Ref<Material> override_material = p_candidate.node->get_material_override();
	return override_material.is_valid() ? override_material : p_candidate.mesh->surface_get_material(p_surface);
}

// Returns the number of triangles that were tested.
int64_t probe_candidate(const ProbeCandidate &p_candidate, const ProbeView &p_view, MeshSurfaceCache &r_mesh_cache, std::vector<SurfaceHitAgg> &r_hits) {
	int64_t tested = 0;
	const Vector<CachedSurfaceData> surfaces = p_candidate.is_posed ? p_candidate.posed_surfaces : get_cached_mesh_surfaces(p_candidate.mesh, r_mesh_cache);
	const bool owner_mirrored = p_candidate.owner_mirrored;
	for (int s = 0; s < surfaces.size(); s++) {
		const CachedSurfaceData &sd = surfaces[s];
		if (!sd.valid) {
			continue;
		}
		tested += sd.tri_count;

		SurfaceHitAgg agg;
		agg.node_path = String(p_candidate.node->get_path());
		agg.node_class = p_candidate.node->get_class();
		agg.instance_index = p_candidate.instance_index;
		agg.surface_index = s;
		agg.transform_det = double(p_candidate.xform.basis.determinant());
		agg.material = get_drawn_material(p_candidate, s);
		agg.flintwake_source = resolve_flintwake_source(p_candidate.node, p_candidate.mesh, agg.material, p_candidate.multimesh);

		const Vector3 *verts_ptr = sd.verts.ptr();
		const int verts_sz = sd.verts.size();
		const int32_t *idx_ptr = sd.indices.is_empty() ? nullptr : sd.indices.ptr();
		const Vector2 *uvs_ptr = sd.has_uv ? sd.uvs.ptr() : nullptr;

		for (int r = 0; r < p_view.rays.size(); r++) {
			const ProbeRay &ray = p_view.rays[r];
			if (!ray_intersects_aabb_quick(ray.origin, ray.dir, ray.max_t, p_candidate.world_aabb)) {
				continue;
			}
			bool ray_hit_surface = false;
			double best_ray_t = std::numeric_limits<double>::infinity();
			RawTriHit ray_best;

			for (int t = 0; t < sd.tri_count; t++) {
				int i0, i1, i2;
				if (sd.is_strip) {
					i0 = idx_ptr ? idx_ptr[t] : t;
					i1 = idx_ptr ? idx_ptr[t + 1] : (t + 1);
					i2 = idx_ptr ? idx_ptr[t + 2] : (t + 2);
					if (t & 1) {
						std::swap(i1, i2);
					}
				} else {
					const int b = t * 3;
					i0 = idx_ptr ? idx_ptr[b] : b;
					i1 = idx_ptr ? idx_ptr[b + 1] : (b + 1);
					i2 = idx_ptr ? idx_ptr[b + 2] : (b + 2);
				}
				if (i0 < 0 || i1 < 0 || i2 < 0 || i0 >= verts_sz || i1 >= verts_sz || i2 >= verts_sz) {
					continue;
				}
				const Vector3 v0 = p_candidate.xform.xform(verts_ptr[i0]);
				const Vector3 v1 = p_candidate.xform.xform(verts_ptr[i1]);
				const Vector3 v2 = p_candidate.xform.xform(verts_ptr[i2]);

				double hit_t = 0.0, hit_u = 0.0, hit_v = 0.0;
				Vector3 hit_n;
				bool winding_flipped = false;
				bool backfacing = false;
				if (!ray_intersects_triangle_mt(ray.origin, ray.dir, ray.max_t, v0, v1, v2, owner_mirrored,
							hit_t, hit_u, hit_v, hit_n, winding_flipped, backfacing)) {
					continue;
				}
				if (hit_t < best_ray_t) {
					best_ray_t = hit_t;
					ray_hit_surface = true;
					ray_best.distance = hit_t;
					ray_best.world_pos = ray.origin + ray.dir * real_t(hit_t);
					ray_best.world_normal = hit_n;
					ray_best.triangle_index = t;
					ray_best.winding_flipped = winding_flipped;
					ray_best.backfacing = backfacing;
					if (uvs_ptr) {
						const double w = 1.0 - hit_u - hit_v;
						ray_best.uv = uvs_ptr[i0] * real_t(w) + uvs_ptr[i1] * real_t(hit_u) + uvs_ptr[i2] * real_t(hit_v);
					} else {
						ray_best.uv = Vector2();
					}
					ray_best.screen_area_px = project_triangle_screen_area(v0, v1, v2, p_view.view, p_view.projection, p_view.size);
					ray_best.ndc_depth = compute_ndc_depth(ray_best.world_pos, p_view.view, p_view.projection);
				}
			}

			if (ray_hit_surface) {
				agg.sample_hits++;
				if (ray.is_center) {
					agg.center_hit = true;
					agg.best = ray_best;
				} else if (!agg.center_hit && ray_best.distance < agg.best.distance) {
					agg.best = ray_best;
				}
			}
		}

		if (agg.sample_hits > 0) {
			r_hits.push_back(std::move(agg));
		}
	}
	return tested;
}

// Tests front to back and stops when nothing that is left can be among the `p_max_hits` first hits. `r_truncated` means that a
// nearer hit may be missing, `r_more` that there may be more hits behind the ones found.
void find_probe_hits(const ProbeView &p_view, Node *p_root, int p_max_hits, std::vector<SurfaceHitAgg> &r_hits, bool &r_truncated, bool &r_more) {
	MeshSurfaceCache mesh_cache;
	std::vector<ProbeCandidate> candidates;
	collect_probe_candidates(p_root, p_view, mesh_cache, r_truncated, candidates);
	std::sort(candidates.begin(), candidates.end(), [](const ProbeCandidate &a, const ProbeCandidate &b) { return a.nearest < b.nearest; });

	int64_t budget = 2000000;
	for (const ProbeCandidate &candidate : candidates) {
		int closer_hits = 0;
		for (const SurfaceHitAgg &hit : r_hits) {
			closer_hits += hit.center_hit && hit.best.distance < candidate.nearest;
		}
		if (closer_hits >= p_max_hits || budget <= 0) {
			r_truncated = r_truncated || closer_hits == 0;
			r_more = true;
			break;
		}
		budget -= probe_candidate(candidate, p_view, mesh_cache, r_hits);
	}

	std::sort(r_hits.begin(), r_hits.end(), [](const SurfaceHitAgg &a, const SurfaceHitAgg &b) {
		return a.center_hit != b.center_hit ? a.center_hit : a.best.distance < b.best.distance;
	});
	r_more = r_more || int(r_hits.size()) > p_max_hits;
}

// What has no triangles to test: particles, decals, fog, sprites and labels. Only their bounds are known.
struct BoundsHit {
	VisualInstance3D *node = nullptr;
	double distance = 0.0;
};

void collect_bounds_hits(Node *p_node, const ProbeView &p_view, const ProbeRay &p_ray, double p_nearest_mesh, std::vector<BoundsHit> &r_hits) {
	VisualInstance3D *visual = Object::cast_to<VisualInstance3D>(p_node);
	const bool has_only_bounds = visual && !Object::cast_to<MeshInstance3D>(p_node) && !Object::cast_to<MultiMeshInstance3D>(p_node) &&
			(Object::cast_to<GeometryInstance3D>(p_node) || Object::cast_to<Decal>(p_node) || Object::cast_to<FogVolume>(p_node));
	if (has_only_bounds && visual->is_visible_in_tree() && visual->get_world_3d() == p_view.world_3d && (visual->get_layer_mask() & p_view.cull_mask) != 0) {
		const Transform3D to_world = visual->get_global_transform();
		if (!Math::is_zero_approx(to_world.basis.determinant())) {
			const Transform3D to_local = to_world.affine_inverse();
			bool inside = false;
			Vector3 at;
			AABB bounds = visual->get_aabb();
			if (const GPUParticles3D *particles = Object::cast_to<GPUParticles3D>(p_node)) {
				bounds = particles->get_visibility_aabb();
			} else if (const CPUParticles3D *cpu_particles = Object::cast_to<CPUParticles3D>(p_node)) {
				if (cpu_particles->get_visibility_aabb().has_volume()) {
					bounds = cpu_particles->get_visibility_aabb();
				} else {
					bounds = RenderingServer::get_singleton()->multimesh_get_aabb(visual->get_base());
				}
			}
			if (bounds.find_intersects_ray(to_local.xform(p_ray.origin), to_local.basis.xform(p_ray.dir), inside, &at)) {
				const double distance = inside ? 0.0 : double(to_world.xform(at).distance_to(p_ray.origin));
				if (distance <= p_nearest_mesh) {
					r_hits.push_back({ visual, distance });
				}
			}
		}
	}
	for (int i = 0; i < p_node->get_child_count(); i++) {
		collect_bounds_hits(p_node->get_child(i), p_view, p_ray, p_nearest_mesh, r_hits);
	}
}
#endif // _3D_DISABLED

// Something that is drawn over the 3D picture and whose drawn rectangle covers the pixel. It may still be transparent there.
struct CanvasHit {
	CanvasItem *item = nullptr;
	int layer = 0;
	int z = 0;
	int order = 0;
	Rect2 rect; // In pixels of the viewport.
	float opacity = 1.0;
};

void collect_canvas_hits(Node *p_node, Viewport *p_viewport, const Vector2 &p_pixel, int &r_order, std::vector<CanvasHit> &r_hits, std::vector<Node *> &r_not_seen) {
	r_order++;
	CanvasItem *item = Object::cast_to<CanvasItem>(p_node);
	if (item && item->is_visible_in_tree() && item->get_viewport() == p_viewport && !RenderingServer::get_singleton()->_debug_canvas_item_is_empty(item->get_canvas_item())) {
		const Rect2 drawn = RenderingServer::get_singleton()->_debug_canvas_item_get_rect(item->get_canvas_item());
		const Transform2D to_pixels = p_viewport->get_final_transform() * item->get_global_transform_with_canvas();
		if (drawn.has_area() && !Math::is_zero_approx(to_pixels.determinant()) && drawn.has_point(to_pixels.affine_inverse().xform(p_pixel))) {
			CanvasHit hit;
			hit.item = item;
			hit.layer = item->get_canvas_layer();
			hit.order = r_order;
			hit.rect = to_pixels.xform(drawn);
			hit.opacity = item->get_self_modulate().a;
			bool z_relative = true;
			for (CanvasItem *above = item; above; above = Object::cast_to<CanvasItem>(above->get_parent())) {
				hit.opacity *= above->get_modulate().a;
				if (z_relative) {
					hit.z += above->get_z_index();
					z_relative = above->is_z_relative();
				}
			}
			if (hit.opacity > 0.0) {
				r_hits.push_back(hit);
			}
		}
	}
	// A TileMapLayer draws on canvas items that no node owns.
	if (item && item->is_class("TileMapLayer") && item->is_visible_in_tree() && item->get_viewport() == p_viewport && bool(item->get("enabled")) &&
			Ref<Resource>(item->get("tile_set")).is_valid() && Rect2i(item->call("get_used_rect")).has_area()) {
		r_not_seen.push_back(item);
	}
	for (int i = 0; i < p_node->get_child_count(); i++) {
		collect_canvas_hits(p_node->get_child(i), p_viewport, p_pixel, r_order, r_hits, r_not_seen);
	}
}

Array describe_canvas_hits(Viewport *p_viewport, const Vector2 &p_pixel, std::vector<Node *> &r_not_seen) {
	std::vector<CanvasHit> hits;
	int order = 0;
	collect_canvas_hits(p_viewport, p_viewport, p_pixel, order, hits, r_not_seen);
	std::sort(hits.begin(), hits.end(), [](const CanvasHit &a, const CanvasHit &b) {
		return a.layer != b.layer ? a.layer > b.layer : (a.z != b.z ? a.z > b.z : a.order > b.order);
	});
	Array out;
	for (int i = 0; i < MIN(int(hits.size()), 8); i++) {
		const CanvasHit &hit = hits[i];
		Dictionary d;
		d["node_path"] = String(hit.item->get_path());
		d["class"] = hit.item->get_class();
		d["layer"] = hit.layer;
		d["opacity"] = hit.opacity;
		d["rect"] = Array{ double(hit.rect.position.x), double(hit.rect.position.y), double(hit.rect.size.x), double(hit.rect.size.y) };
		if (Ref<ShaderMaterial> material = hit.item->get_material(); material.is_valid() && material->get_shader().is_valid()) {
			d["shader_path"] = material->get_shader()->get_path();
		}
		out.push_back(d);
	}
	return out;
}

} // namespace

bool AgentRenderProbe::ensure_viewport_measured(const RID &p_vp_rid) {
	if (!p_vp_rid.is_valid()) {
		return false;
	}
	if (g_measured_viewports.has(p_vp_rid)) {
		return true;
	}
	RenderingServer *rs = RenderingServer::get_singleton();
	if (rs) {
		rs->viewport_set_measure_render_time(p_vp_rid, true);
		g_measured_viewports.insert(p_vp_rid);
	}
	return false;
}

void AgentRenderProbe::reset_measurement_cache() {
	g_measured_viewports.clear();
}

bool AgentRenderProbe::validate_probe_args(SceneTree *p_tree, const Dictionary &p_args, String &r_err) {
	if (!p_tree || !p_tree->get_root()) {
		r_err = "SceneTree root unavailable";
		return false;
	}
	int64_t px = 0, py = 0, radius = 0, max_hits = 8, step = 0;
	if (!read_strict_int_opt(p_args, "x", true, 0, 0, 8191, px, r_err) ||
			!read_strict_int_opt(p_args, "y", true, 0, 0, 8191, py, r_err) ||
			!read_strict_int_opt(p_args, "radius", false, 0, 0, 16, radius, r_err) ||
			!read_strict_int_opt(p_args, "max_hits", false, 8, 1, 32, max_hits, r_err) ||
			!read_strict_int_opt(p_args, "step", false, 0, 0, 60, step, r_err)) {
		return false;
	}
	Viewport *vp = p_tree->get_root();
	if (p_args.has("viewport")) {
		const Variant vv = p_args["viewport"];
		if (vv.get_type() != Variant::STRING) {
			r_err = "argument 'viewport' must be a node path string";
			return false;
		}
		String vp_str = String(vv);
		if (!vp_str.is_empty()) {
			Node *found = p_tree->get_root()->get_node_or_null(NodePath(vp_str));
			if (!found && p_tree->get_current_scene()) {
				found = p_tree->get_current_scene()->get_node_or_null(NodePath(vp_str));
			}
			vp = Object::cast_to<Viewport>(found);
			if (!vp) {
				r_err = vformat("viewport not found at '%s'", vp_str);
				return false;
			}
		}
	}
	if (vp == p_tree->get_root() && (!DisplayServer::get_singleton() || !DisplayServer::get_singleton()->can_any_window_draw())) {
		r_err = "render_pixel_probe on root viewport requires a rendering display driver (use --display-driver offscreen, not --headless)";
		return false;
	}
	const bool has_cam_pos = p_args.has("camera_pos");
	const bool has_cam_look = p_args.has("camera_look_at");
	const bool has_cam_fov = p_args.has("camera_fov");
	if (has_cam_pos != has_cam_look) {
		r_err = "camera_pos and camera_look_at must both be provided";
		return false;
	}
	if (has_cam_fov && !has_cam_pos) {
		r_err = "camera_fov requires camera_pos and camera_look_at";
		return false;
	}
	if (has_cam_pos) {
#ifdef _3D_DISABLED
		r_err = "camera_pos/camera_look_at override unavailable in 3D-disabled build";
		return false;
#else
		if (vp != p_tree->get_root()) {
			r_err = "camera_pos/camera_look_at override is only supported on the root viewport";
			return false;
		}
#ifdef DEBUG_ENABLED
		if (vp->is_camera_3d_override_enabled()) {
			r_err = "cannot override probe camera while Viewport debug camera_3d_override is active";
			return false;
		}
#endif
		Vector3 cam_pos, cam_look;
		if (!read_strict_vec3_opt(p_args, "camera_pos", cam_pos, r_err) ||
				!read_strict_vec3_opt(p_args, "camera_look_at", cam_look, r_err)) {
			return false;
		}
		const Vector3 cam_delta = cam_look - cam_pos;
		if (cam_delta.is_zero_approx() || cam_delta.length_squared() < 1e-8f) {
			r_err = "camera_pos and camera_look_at must not be identical or nearly coincident";
			return false;
		}
		if (has_cam_fov) {
			double fov_val = 75.0;
			if (!read_strict_number_opt(p_args, "camera_fov", 1.0, 179.0, fov_val, r_err)) {
				return false;
			}
		}
#endif
	}
	return true;
}

Dictionary AgentRenderProbe::diag_viewports(SceneTree *p_tree, const Dictionary &p_args, bool &r_is_error) {
	Dictionary out;
	r_is_error = false;
	if (!p_tree || !p_tree->get_root()) {
		r_is_error = true;
		out["error"] = "SceneTree root unavailable";
		return out;
	}

	Window *root = p_tree->get_root();
	Vector<Viewport *> viewports;
	HashMap<ObjectID, Vector<String>> sampled_by;
	HashMap<ObjectID, HashSet<ObjectID>> depends_on;
	collect_viewports_and_deps(root, viewports, sampled_by, depends_on);

	HashMap<ObjectID, String> vp_paths;
	for (Viewport *vp : viewports) {
		vp_paths[vp->get_instance_id()] = String(vp->get_path());
	}

	Array list;
	double total_cpu_ms = 0.0;
	double total_gpu_ms = 0.0;
	int wasted_count = 0;

	RenderingServer *rs = RenderingServer::get_singleton();
	for (Viewport *vp : viewports) {
		const RID rid = vp->get_viewport_rid();
		const bool measurement_ready = (rs && rid.is_valid()) ? ensure_viewport_measured(rid) : false;
		const double cpu_ms = (rs && rid.is_valid()) ? rs->viewport_get_measured_render_time_cpu(rid) : 0.0;
		const double gpu_ms = (rs && rid.is_valid()) ? rs->viewport_get_measured_render_time_gpu(rid) : 0.0;
		total_cpu_ms += cpu_ms;
		total_gpu_ms += gpu_ms;

		Dictionary entry;
		entry["path"] = String(vp->get_path());
		entry["class"] = vp->get_class();
		entry["is_root"] = (vp == root);

		const Size2i sz = Size2i(vp->get_visible_rect().size);
		Array sz_arr;
		sz_arr.push_back(sz.x);
		sz_arr.push_back(sz.y);
		entry["size"] = sz_arr;

		Size2i rt_sz = sz;
		if (SubViewport *svp_sz = Object::cast_to<SubViewport>(vp)) {
			rt_sz = svp_sz->get_size();
		} else if (Window *win_sz = Object::cast_to<Window>(vp)) {
			rt_sz = win_sz->get_size();
		}
		Array rt_arr;
		rt_arr.push_back(rt_sz.x);
		rt_arr.push_back(rt_sz.y);
		entry["render_target_size"] = rt_arr;

		SubViewport *svp = Object::cast_to<SubViewport>(vp);
		if (svp) {
			entry["update_mode"] = String(subviewport_update_mode_name(svp->get_update_mode()));
			entry["clear_mode"] = String(subviewport_clear_mode_name(svp->get_clear_mode()));
		} else {
			entry["update_mode"] = "window";
			entry["clear_mode"] = "always";
		}

		entry["hdr_2d"] = vp->is_using_hdr_2d();
		entry["msaa_3d"] = String(msaa_name(vp->get_msaa_3d()));
		entry["msaa_2d"] = String(msaa_name(vp->get_msaa_2d()));
		entry["scaling_3d_mode"] = String(scaling_3d_mode_name(vp->get_scaling_3d_mode()));
		entry["scaling_3d_scale"] = double(vp->get_scaling_3d_scale());
		Size2i render_sz = (rs && rid.is_valid()) ? rs->viewport_get_internal_render_size(rid) : rt_sz;
		if (render_sz.x <= 0 || render_sz.y <= 0) {
			render_sz = rt_sz;
		}
		Array render_sz_arr;
		render_sz_arr.push_back(render_sz.x);
		render_sz_arr.push_back(render_sz.y);
		entry["render_size"] = render_sz_arr;
		entry["transparent_bg"] = vp->has_transparent_background();
		entry["use_taa"] = vp->is_using_taa();
		const bool dir_shadow_enabled = !rs || !rid.is_valid() || rs->viewport_is_directional_shadows_enabled(rid);
		entry["directional_shadow_mode"] = dir_shadow_enabled ? String("default") : String("off");
		entry["directional_shadow_passes"] = (rs && rid.is_valid()) ? rs->viewport_get_directional_shadow_passes(rid) : 0;
		entry["positional_shadow_atlas_size"] = (rs && rid.is_valid()) ? rs->viewport_get_positional_shadow_atlas_size(rid) : 0;
		entry["raw_display_bypass"] = rs && rid.is_valid() && rs->viewport_is_raw_display_bypass(rid);
		entry["measurement_ready"] = measurement_ready;
		entry["render_cpu_ms"] = cpu_ms;
		entry["render_gpu_ms"] = gpu_ms;

#ifndef _3D_DISABLED
		Camera3D *cam3 = vp->get_camera_3d();
		entry["active_camera_3d"] = cam3 ? String(cam3->get_path()) : String();
#else
		entry["active_camera_3d"] = String();
#endif
		Camera2D *cam2 = vp->get_camera_2d();
		entry["active_camera_2d"] = cam2 ? String(cam2->get_path()) : String();

		const ObjectID vid = vp->get_instance_id();
		Array sb_arr;
		if (const Vector<String> *sb = sampled_by.getptr(vid)) {
			for (const String &p : *sb) {
				sb_arr.push_back(p);
			}
		}
		entry["sampled_by"] = sb_arr;

		Array dep_arr;
		if (const HashSet<ObjectID> *deps = depends_on.getptr(vid)) {
			for (const ObjectID &dep_id : *deps) {
				if (const String *dp = vp_paths.getptr(dep_id)) {
					dep_arr.push_back(*dp);
				}
			}
		}
		entry["depends_on"] = dep_arr;

		bool potentially_wasted = false;
		if (svp && svp->get_update_mode() == SubViewport::UPDATE_ALWAYS) {
			if (sb_arr.is_empty()) {
				potentially_wasted = true;
			} else if (CanvasItem *parent_ci = Object::cast_to<CanvasItem>(svp->get_parent())) {
				if (!parent_ci->is_visible_in_tree()) {
					potentially_wasted = true;
				}
			}
		}
		if (potentially_wasted) {
			wasted_count++;
		}
		entry["potentially_wasted"] = potentially_wasted;

		list.push_back(entry);
	}

	out["viewport_count"] = list.size();
	out["total_cpu_ms"] = total_cpu_ms;
	out["total_gpu_ms"] = total_gpu_ms;
	out["potentially_wasted_count"] = wasted_count;
	out["viewports"] = list;
	return out;
}

Dictionary AgentRenderProbe::render_pixel_probe(SceneTree *p_tree, const Dictionary &p_args, bool &r_is_error, uint64_t p_scene_revision, uint64_t p_last_drawn_scene_revision) {
	Dictionary out;
	r_is_error = false;
	String err;
	if (!validate_probe_args(p_tree, p_args, err)) {
		r_is_error = true;
		out["error"] = err;
		return out;
	}

	int64_t px = 0;
	int64_t py = 0;
	int64_t radius = 0;
	int64_t max_hits = 8;
	read_strict_int_opt(p_args, "x", true, 0, 0, 8191, px, err);
	read_strict_int_opt(p_args, "y", true, 0, 0, 8191, py, err);
	read_strict_int_opt(p_args, "radius", false, 0, 0, 16, radius, err);
	read_strict_int_opt(p_args, "max_hits", false, 8, 1, 32, max_hits, err);

	Viewport *vp = p_tree->get_root();
	if (p_args.has("viewport")) {
		String vp_str = String(p_args["viewport"]);
		if (!vp_str.is_empty()) {
			Node *found = p_tree->get_root()->get_node_or_null(NodePath(vp_str));
			if (!found && p_tree->get_current_scene()) {
				found = p_tree->get_current_scene()->get_node_or_null(NodePath(vp_str));
			}
			vp = Object::cast_to<Viewport>(found);
		}
	}

	RenderingServer *rs = RenderingServer::get_singleton();
	if (!rs) {
		r_is_error = true;
		out["error"] = "RenderingServer unavailable";
		return out;
	}

	const RID vp_rid = vp->get_viewport_rid();
	const RID tex_rid = rs->viewport_get_texture(vp_rid);
	const bool has_cam_override = p_args.has("camera_pos") && p_args.has("camera_look_at");

#ifndef _3D_DISABLED
	ScopedTempCamera cam_guard;
	if (has_cam_override) {
		if (!tex_rid.is_valid()) {
			r_is_error = true;
			out["error"] = "root viewport texture RID is invalid";
			return out;
		}
		Vector3 cam_pos, cam_look;
		read_strict_vec3_opt(p_args, "camera_pos", cam_pos, err);
		read_strict_vec3_opt(p_args, "camera_look_at", cam_look, err);
		Camera3D *prev_cam = vp->get_camera_3d();
		double use_fov = (prev_cam && prev_cam->get_projection() == Camera3D::PROJECTION_PERSPECTIVE) ? double(prev_cam->get_fov()) : 75.0;
		if (p_args.has("camera_fov")) {
			read_strict_number_opt(p_args, "camera_fov", 1.0, 179.0, use_fov, err);
		}
		cam_guard.engage(p_tree->get_root(), prev_cam, cam_pos, cam_look, use_fov);
		cam_guard.drew_any = true;
		rs->_force_draw(true, 0.0);
	}
#endif
	rs->sync();

	Ref<Image> img = tex_rid.is_valid() ? rs->texture_2d_get(tex_rid) : Ref<Image>();
	if (img.is_null() || img->is_empty()) {
		r_is_error = true;
		out["error"] = "viewport image unavailable (offscreen Vulkan or rendered SubViewport required)";
		return out;
	}
	if (img->is_compressed()) {
		img->decompress();
	}

	const int w = img->get_width();
	const int h = img->get_height();
	if (px >= w || py >= h) {
		r_is_error = true;
		out["error"] = vformat("pixel (%d,%d) out of viewport bounds (%dx%d)", px, py, w, h);
		return out;
	}

	const bool raw_bypass = rs->viewport_is_raw_display_bypass(vp_rid);
	const bool hdr_2d = rs->viewport_is_using_hdr_2d(vp_rid);
	const bool convert_hdr_to_srgb = hdr_2d && !raw_bypass && rs->get_current_rendering_method() != "gl_compatibility";

	out["viewport"] = String(vp->get_path());
	Array sz_arr;
	sz_arr.push_back(w);
	sz_arr.push_back(h);
	out["viewport_size"] = sz_arr;
	out["pixel_format"] = Image::get_format_name(img->get_format());
	out["pixel_encoding"] = raw_bypass ? "raw_display" : (convert_hdr_to_srgb ? "linear_hdr" : "srgb");
	out["raw_display_bypass"] = raw_bypass;
	out["x"] = px;
	out["y"] = py;
	out["radius"] = radius;
	if (p_scene_revision != 0 || p_last_drawn_scene_revision != 0) {
		out["scene_revision"] = int64_t(p_scene_revision);
		out["last_drawn_scene_revision"] = int64_t(p_last_drawn_scene_revision);
		out["stale_revision"] = (p_scene_revision != p_last_drawn_scene_revision);
	}

	const Color raw_c = img->get_pixel(int(px), int(py));
	Array rgba;
	rgba.push_back(double(raw_c.r));
	rgba.push_back(double(raw_c.g));
	rgba.push_back(double(raw_c.b));
	rgba.push_back(double(raw_c.a));
	out["pixel_rgba"] = rgba;

	// Quantize a 1x1 copy through the exact same Image::linear_to_srgb + FORMAT_RGBA8 path as capture_frame.
	Ref<Image> px_img = img->get_region(Rect2i(int(px), int(py), 1, 1));
	if (px_img.is_valid() && !px_img->is_empty()) {
		if (convert_hdr_to_srgb) {
			px_img->linear_to_srgb();
		}
		if (px_img->get_format() != Image::FORMAT_RGBA8) {
			px_img->convert(Image::FORMAT_RGBA8);
		}
		const PackedByteArray pb = px_img->get_data();
		Array rgba8;
		if (pb.size() >= 4) {
			rgba8.push_back(int(pb[0]));
			rgba8.push_back(int(pb[1]));
			rgba8.push_back(int(pb[2]));
			rgba8.push_back(int(pb[3]));
		} else {
			const Color disp_c = convert_hdr_to_srgb ? raw_c.linear_to_srgb() : raw_c;
			rgba8.push_back(disp_c.get_r8());
			rgba8.push_back(disp_c.get_g8());
			rgba8.push_back(disp_c.get_b8());
			rgba8.push_back(disp_c.get_a8());
		}
		out["pixel_rgba8"] = rgba8;
	} else {
		const Color disp_c = convert_hdr_to_srgb ? raw_c.linear_to_srgb() : raw_c;
		Array rgba8;
		rgba8.push_back(disp_c.get_r8());
		rgba8.push_back(disp_c.get_g8());
		rgba8.push_back(disp_c.get_b8());
		rgba8.push_back(disp_c.get_a8());
		out["pixel_rgba8"] = rgba8;
	}

	if (radius > 0) {
		const int x0 = MAX(0, int(px - radius));
		const int x1 = MIN(w - 1, int(px + radius));
		const int y0 = MAX(0, int(py - radius));
		const int y1 = MIN(h - 1, int(py + radius));
		const int r2 = int(radius * radius);
		double sum_r = 0.0, sum_g = 0.0, sum_b = 0.0, sum_luma = 0.0;
		double min_luma = std::numeric_limits<double>::infinity();
		double max_luma = -std::numeric_limits<double>::infinity();
		int count = 0;
		for (int yy = y0; yy <= y1; yy++) {
			for (int xx = x0; xx <= x1; xx++) {
				const int dx = xx - int(px);
				const int dy = yy - int(py);
				if (dx * dx + dy * dy > r2) {
					continue;
				}
				const Color sc = img->get_pixel(xx, yy);
				const double luma = 0.2126 * double(sc.r) + 0.7152 * double(sc.g) + 0.0722 * double(sc.b);
				sum_r += double(sc.r);
				sum_g += double(sc.g);
				sum_b += double(sc.b);
				sum_luma += luma;
				min_luma = std::min(min_luma, luma);
				max_luma = std::max(max_luma, luma);
				count++;
			}
		}
		Dictionary rstats;
		rstats["pixels_sampled"] = count;
		if (count > 0) {
			Array mean_rgb;
			mean_rgb.push_back(sum_r / double(count));
			mean_rgb.push_back(sum_g / double(count));
			mean_rgb.push_back(sum_b / double(count));
			rstats["mean_rgb"] = mean_rgb;
			rstats["mean_luma"] = sum_luma / double(count);
			rstats["min_luma"] = min_luma;
			rstats["max_luma"] = max_luma;
		}
		out["region_stats"] = rstats;
	}

	Array hits_arr;
	bool truncated = false;
	int64_t total_hits_found = 0;
	std::vector<Node *> not_seen;
#ifndef _3D_DISABLED
	Camera3D *cam = vp->get_camera_3d();
	if (cam) {
		// Build the exact projection matrix matching RendererSceneCull on the physical w x h render target,
		// avoiding double-applying Viewport stretch_transform on stretched root windows.
		Projection proj;
		if (cam->has_custom_projection()) {
			proj = cam->get_camera_projection();
		} else {
			const real_t phys_aspect = real_t(w) / real_t(h);
			const bool vaspect = (cam->get_keep_aspect_mode() == Camera3D::KEEP_WIDTH);
			switch (cam->get_projection()) {
				case Camera3D::PROJECTION_ORTHOGONAL:
					proj.set_orthogonal(cam->get_size(), phys_aspect, cam->get_near(), cam->get_far(), vaspect);
					break;
				case Camera3D::PROJECTION_FRUSTUM:
					proj.set_frustum(cam->get_size(), phys_aspect, cam->get_frustum_offset(), cam->get_near(), cam->get_far(), vaspect);
					break;
				case Camera3D::PROJECTION_PERSPECTIVE:
				default:
					proj.set_perspective(cam->get_fov(), phys_aspect, cam->get_near(), cam->get_far(), vaspect);
					break;
			}
		}
		const Projection inv_proj = proj.inverse();

		Dictionary cam_dict;
		cam_dict["path"] = String(cam->get_path());
		const Transform3D cam_xf = cam->get_camera_transform();
		Array orig_arr;
		orig_arr.push_back(double(cam_xf.origin.x));
		orig_arr.push_back(double(cam_xf.origin.y));
		orig_arr.push_back(double(cam_xf.origin.z));
		cam_dict["origin"] = orig_arr;
		const Vector3 fwd = -cam_xf.basis.get_column(2).normalized();
		Array fwd_arr;
		fwd_arr.push_back(double(fwd.x));
		fwd_arr.push_back(double(fwd.y));
		fwd_arr.push_back(double(fwd.z));
		cam_dict["forward"] = fwd_arr;
		cam_dict["fov"] = double(cam->get_fov());
		cam_dict["near"] = double(cam->get_near());
		cam_dict["far"] = double(cam->get_far());
		cam_dict["effective_near"] = double(proj.get_z_near());
		cam_dict["effective_far"] = double(proj.get_z_far());
		cam_dict["is_orthogonal"] = proj.is_orthogonal();
		cam_dict["has_custom_projection"] = cam->has_custom_projection();
		if (has_cam_override && cam_guard.temp_cam_id.is_valid() && cam->get_instance_id() == cam_guard.temp_cam_id) {
			cam_dict["override"] = true;
		}
		out["camera"] = cam_dict;

		Vector<ProbeRay> rays;
		Vector<Vector2> sample_pts;
		{
			const double cx = double(px) + 0.5;
			const double cy = double(py) + 0.5;
			ProbeRay cr;
			if (build_physical_probe_ray(cx, cy, w, h, inv_proj, cam_xf, true, cr)) {
				rays.push_back(cr);
				sample_pts.push_back(Vector2(real_t(cx), real_t(cy)));

				Dictionary ray_d;
				Array ro, rd;
				ro.push_back(double(cr.origin.x));
				ro.push_back(double(cr.origin.y));
				ro.push_back(double(cr.origin.z));
				rd.push_back(double(cr.dir.x));
				rd.push_back(double(cr.dir.y));
				rd.push_back(double(cr.dir.z));
				ray_d["origin"] = ro;
				ray_d["direction"] = rd;
				ray_d["max_distance"] = cr.max_t;
				out["ray"] = ray_d;
			}
		}
		if (radius > 0) {
			const double rings[2] = { 0.5 * double(radius), double(radius) };
			for (int ring = 0; ring < 2; ring++) {
				for (int k = 0; k < 8; k++) {
					const double ang = (Math::TAU * double(k)) / 8.0;
					const double sx = CLAMP(double(px) + 0.5 + std::cos(ang) * rings[ring], 0.5, double(w) - 0.5);
					const double sy = CLAMP(double(py) + 0.5 + std::sin(ang) * rings[ring], 0.5, double(h) - 0.5);
					const Vector2 pt{ real_t(sx), real_t(sy) };
					bool dup = false;
					for (int p = 0; p < sample_pts.size(); p++) {
						if (sample_pts[p].distance_squared_to(pt) < 1e-4f) {
							dup = true;
							break;
						}
					}
					if (dup) {
						continue;
					}
					ProbeRay sr;
					if (build_physical_probe_ray(sx, sy, w, h, inv_proj, cam_xf, false, sr)) {
						sample_pts.push_back(pt);
						rays.push_back(sr);
					}
				}
			}
		}

		if (rays.is_empty() && cam->get_far() > 99999.0) {
			out["far_note"] = "no ray can be built for a camera with a far limit above 100000, so no 3D hit is tested: hit_count 0 says nothing. Lower the far limit";
		}

		ProbeView view;
		view.rays = rays;
		view.camera = cam_xf;
		view.view = cam_xf.affine_inverse();
		view.projection = proj;
		view.size = Size2(real_t(w), real_t(h));
		view.world_3d = vp->find_world_3d();
		view.cull_mask = cam->get_cull_mask();
		view.not_seen = &not_seen;
		std::vector<SurfaceHitAgg> raw_hits;
		bool more_hits = false;
		if (!rays.is_empty()) {
			find_probe_hits(view, p_tree->get_root(), int(max_hits), raw_hits, truncated, more_hits);
		}
		total_hits_found = int64_t(raw_hits.size());
		if (more_hits) {
			out["more_hits"] = true;
		}
		if (!rays.is_empty() && rays[0].is_center) {
			const double nearest_mesh = !raw_hits.empty() && raw_hits[0].center_hit ? raw_hits[0].best.distance : rays[0].max_t;
			std::vector<BoundsHit> bounds_hits;
			collect_bounds_hits(p_tree->get_root(), view, rays[0], nearest_mesh, bounds_hits);
			std::sort(bounds_hits.begin(), bounds_hits.end(), [](const BoundsHit &a, const BoundsHit &b) { return a.distance < b.distance; });
			Array maybe;
			for (int i = 0; i < MIN(int(bounds_hits.size()), 8); i++) {
				Dictionary d;
				d["node_path"] = String(bounds_hits[i].node->get_path());
				d["class"] = bounds_hits[i].node->get_class();
				d["distance"] = bounds_hits[i].distance;
				maybe.push_back(d);
			}
			out["maybe_in_front"] = maybe;
		}
		const int emit_count = MIN(int(raw_hits.size()), int(max_hits));
		for (int i = 0; i < emit_count; i++) {
			const SurfaceHitAgg &h = raw_hits[i];
			Dictionary hd;
			hd["node_path"] = h.node_path;
			hd["class"] = h.node_class;
			if (h.instance_index >= 0) {
				hd["instance_index"] = h.instance_index;
			}
			hd["surface_index"] = h.surface_index;
			hd["triangle_index"] = h.best.triangle_index;
			hd["center_hit"] = h.center_hit;
			hd["sample_hits"] = h.sample_hits;
			hd["distance"] = h.best.distance;
			hd["ndc_depth"] = h.best.ndc_depth;
			hd["screen_area_px"] = h.best.screen_area_px;
			hd["winding_flipped"] = h.best.winding_flipped;
			hd["backfacing"] = h.best.backfacing;
			hd["transform_det"] = h.transform_det;
			hd["flintwake_source"] = h.flintwake_source;

			Array wp, wn, uv;
			wp.push_back(double(h.best.world_pos.x));
			wp.push_back(double(h.best.world_pos.y));
			wp.push_back(double(h.best.world_pos.z));
			wn.push_back(double(h.best.world_normal.x));
			wn.push_back(double(h.best.world_normal.y));
			wn.push_back(double(h.best.world_normal.z));
			uv.push_back(double(h.best.uv.x));
			uv.push_back(double(h.best.uv.y));
			hd["world_pos"] = wp;
			hd["world_normal"] = wn;
			hd["uv"] = uv;

			describe_material_into(h.material, hd);
			hits_arr.push_back(hd);
		}
		out["rays_cast"] = rays.size();
	}
#endif

	out["hits_2d"] = describe_canvas_hits(vp, Vector2(real_t(px) + 0.5, real_t(py) + 0.5), not_seen);
	out["hit_count"] = hits_arr.size();
	out["total_hits_found"] = total_hits_found;
	out["hits"] = hits_arr;
	out["truncated"] = truncated;
	if (!not_seen.empty()) {
		Array named;
		for (int i = 0; i < MIN(int(not_seen.size()), 8); i++) {
			Dictionary d;
			d["node_path"] = String(not_seen[i]->get_path());
			d["class"] = not_seen[i]->get_class();
			named.push_back(d);
		}
		out["not_seen"] = named;
		out["not_seen_count"] = int64_t(not_seen.size());
		out["not_seen_note"] = "visible in this viewport, but the probe can't test them, so one of them may be what is at the pixel";
	}

	const ErrorPipe::Counts ec = ErrorPipe::get_counts();
	out["shader_error_count"] = int64_t(ec.active_shader_errors);
	out["render_valid"] = (ec.active_shader_errors == 0);
	return out;
}
