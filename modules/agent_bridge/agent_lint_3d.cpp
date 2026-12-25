/**************************************************************************/
/*  agent_lint_3d.cpp                                                     */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_lint_3d.h"

#include "core/variant/array.h"
#include "core/variant/variant.h"

#ifndef _3D_DISABLED
#include "core/math/face3.h"
#include "core/templates/hash_map.h"
#include "scene/3d/mesh_instance_3d.h"
#include "scene/3d/multimesh_instance_3d.h"
#include "scene/resources/3d/world_3d.h"
#include "scene/resources/mesh.h"

#include <algorithm>
#include <cmath>
#include <vector>

namespace {

constexpr int MAX_MESH_TRIANGLES = 20000;
constexpr int MAX_TOTAL_TRIANGLES = 100000;
constexpr int MAX_PREFLIGHT_TRIANGLES = 200000;
constexpr int MAX_PAIR_TESTS = 32 * 1024;
constexpr int MAX_TOTAL_TESTS = 1024 * 1024;
constexpr int MAX_HITS = 8;
constexpr int MAX_CONTAINMENT_PROBES = 8;

struct Triangle {
	Vector3 v[3];
	Vector3 normal;
	AABB bounds;
};

struct Geometry {
	MeshInstance3D *node = nullptr;
	Ref<World3D> world_3d;
	String path;
	AABB bounds;
	double orient = 1.0; // -1.0 if world transform has negative determinant (mirrored winding).
	std::vector<Triangle> triangles;
};

struct SurfaceCacheKey {
	RID rid;
	int surface = 0;

	bool operator==(const SurfaceCacheKey &p_other) const {
		return rid == p_other.rid && surface == p_other.surface;
	}
};

struct SurfaceCacheHasher {
	static uint32_t hash(const SurfaceCacheKey &p_key) {
		uint32_t h = hash_one_uint64(p_key.rid.get_id());
		return hash_murmur3_one_32(static_cast<uint32_t>(p_key.surface), h);
	}
};

struct UVStats {
	int degenerate = 0;
	int valid = 0;
	int stretched = 0;
	double maximum = 0;
	double sum = 0;

	void check(const Vector3 &p_edge1, const Vector3 &p_edge2, double p_cross_sq, const Vector2 &p_uv1, const Vector2 &p_uv2, double p_threshold) {
		if (!p_uv1.is_finite() || !p_uv2.is_finite()) {
			return;
		}
		// Scale-invariant world-triangle degeneracy test (works down to sub-millimeter props).
		const double e1_sq = double(p_edge1.x) * p_edge1.x + double(p_edge1.y) * p_edge1.y + double(p_edge1.z) * p_edge1.z;
		const double e2_sq = double(p_edge2.x) * p_edge2.x + double(p_edge2.y) * p_edge2.y + double(p_edge2.z) * p_edge2.z;
		const double max_e_sq = std::max(e1_sq, e2_sq);
		if (!(max_e_sq > 0.0) || !(p_cross_sq > max_e_sq * max_e_sq * 1e-18)) {
			return;
		}

		// Scale-invariant UV degeneracy test (handles tiny UV islands without false degeneracy).
		const double u1_sq = double(p_uv1.x) * p_uv1.x + double(p_uv1.y) * p_uv1.y;
		const double u2_sq = double(p_uv2.x) * p_uv2.x + double(p_uv2.y) * p_uv2.y;
		const double max_u_sq = std::max(u1_sq, u2_sq);
		const double det = double(p_uv1.x) * p_uv2.y - double(p_uv1.y) * p_uv2.x;
		if (!(max_u_sq > 1e-24) || std::abs(det) <= max_u_sq * 1e-9) {
			degenerate++;
			return;
		}

		// J = [edge1 edge2] * inverse([uv1 uv2]). Accumulate J^T J in double.
		double g11 = 0, g12 = 0, g22 = 0;
		for (int i = 0; i < 3; i++) {
			const double du = (double(p_edge1[i]) * p_uv2.y - double(p_edge2[i]) * p_uv1.y) / det;
			const double dv = (double(p_edge2[i]) * p_uv1.x - double(p_edge1[i]) * p_uv2.x) / det;
			g11 += du * du;
			g12 += du * dv;
			g22 += dv * dv;
		}
		const double lambda_max = 0.5 * (g11 + g22 + std::hypot(g11 - g22, 2.0 * g12));
		if (!(lambda_max > 0.0) || !std::isfinite(lambda_max)) {
			return;
		}
		// Product of eigenvalues is |edge1 x edge2|^2 / det^2 (avoids catastrophic cancellation).
		const double lambda_min = p_cross_sq / (det * det * lambda_max);
		const double ratio = std::sqrt(lambda_max / std::max(lambda_min, lambda_max * 1e-12));
		if (std::isfinite(ratio)) {
			valid++;
			sum += ratio;
			maximum = std::max(maximum, ratio);
			stretched += ratio > p_threshold;
		}
	}
};

Dictionary finding(const char *p_code, const String &p_path, int p_surface = -1) {
	Dictionary f;
	f["code"] = p_code;
	f["severity"] = "warning";
	f["path"] = p_path;
	if (p_surface >= 0) {
		f["surface"] = p_surface;
	}
	return f;
}

// Intersect a triangle with the other triangle's plane and project that segment
// onto the common line. A strict straddle rejects coplanar and edge contacts.
bool plane_interval(const Triangle &p_tri, const Triangle &p_plane, const Vector3 &p_origin, const Vector3 &p_line, real_t p_margin, real_t &r_lo, real_t &r_hi) {
	real_t d[3];
	for (int i = 0; i < 3; i++) {
		d[i] = p_plane.normal.dot(p_tri.v[i] - p_plane.v[0]);
	}
	if (MIN(d[0], MIN(d[1], d[2])) >= -p_margin || MAX(d[0], MAX(d[1], d[2])) <= p_margin) {
		return false;
	}
	real_t ends[2];
	int count = 0;
	for (int i = 0; i < 3; i++) {
		const int j = (i + 1) % 3;
		if ((d[i] < 0) != (d[j] < 0)) {
			const real_t t = d[i] / (d[i] - d[j]);
			ends[count++] = (p_tri.v[i] - p_origin + (p_tri.v[j] - p_tri.v[i]) * t).dot(p_line);
		}
	}
	if (count != 2) {
		return false;
	}
	r_lo = MIN(ends[0], ends[1]);
	r_hi = MAX(ends[0], ends[1]);
	return true;
}

bool crosses(const Triangle &p_a, const Triangle &p_b, real_t p_epsilon) {
	const Vector3 raw_line = p_a.normal.cross(p_b.normal);
	if (raw_line.length_squared() <= 1e-12) {
		return false;
	}
	const Vector3 line = raw_line.normalized();
	real_t a0, a1, b0, b1;
	return plane_interval(p_a, p_b, p_a.v[0], line, p_epsilon, a0, a1) &&
			plane_interval(p_b, p_a, p_a.v[0], line, p_epsilon, b0, b1) &&
			MIN(a1, b1) - MAX(a0, b0) > p_epsilon;
}

Array coordinates(const Vector3 &p_v) {
	return { p_v.x, p_v.y, p_v.z };
}

Node *owning_instanced_scene(Node *p_node, Node *p_root_scene) {
	Node *owner = p_node ? p_node->get_owner() : nullptr;
	while (owner && owner != p_root_scene) {
		if (!owner->get_scene_file_path().is_empty()) {
			return owner;
		}
		owner = owner->get_owner();
	}
	return nullptr;
}

struct Scan {
	const AgentLint3D::Options &options;
	Array findings;
	std::vector<Geometry> meshes;
	HashMap<SurfaceCacheKey, Array, SurfaceCacheHasher> surface_cache;
	int triangles_checked = 0;
	int invalid_triangles = 0;
	int meshes_checked = 0;
	int skipped_multimesh_nodes = 0;
	int skipped_csg_nodes = 0;
	int tests_left = MAX_TOTAL_TESTS;
	bool truncated = false;
	HashMap<String, int> finding_totals; // By code, with the ones that were left out.
	int skipped_hierarchy_pairs = 0;
	int skipped_same_instance_pairs = 0;

	explicit Scan(const AgentLint3D::Options &p_options) :
			options(p_options) {}

	void add(const Dictionary &p_finding) {
		// Each kind has its own limit, so that many findings of one kind don't hide another.
		if (++finding_totals[String(p_finding["code"])] <= options.max_findings) {
			findings.push_back(p_finding);
		} else {
			truncated = true;
		}
	}

	const Array &get_surface_arrays_cached(const Ref<Mesh> &p_mesh, int p_surface) {
		const RID rid = p_mesh->get_rid();
		if (rid.is_valid()) {
			SurfaceCacheKey key{ rid, p_surface };
			const Array *found = surface_cache.getptr(key);
			if (found) {
				return *found;
			}
			Array arrays = p_mesh->surface_get_arrays(p_surface);
			surface_cache.insert(key, arrays);
			return *surface_cache.getptr(key);
		}
		static thread_local Array uncached;
		uncached = p_mesh->surface_get_arrays(p_surface);
		return uncached;
	}

	void surface(Geometry &r_mesh, const Transform3D &p_world, const Array &p_arrays, int p_surface, bool p_strip, int &r_budget) {
		if (p_arrays.size() < Mesh::ARRAY_MAX || p_arrays[Mesh::ARRAY_VERTEX].get_type() != Variant::PACKED_VECTOR3_ARRAY) {
			return;
		}
		const PackedVector3Array vertices = p_arrays[Mesh::ARRAY_VERTEX];
		const PackedInt32Array indices = p_arrays[Mesh::ARRAY_INDEX];
		const int length = indices.is_empty() ? vertices.size() : indices.size();
		const int available = p_strip ? length - 2 : length / 3;
		if (available <= 0) {
			return;
		}
		const int count = MIN(available, r_budget);
		truncated |= count < available;
		r_budget -= count;

		PackedVector2Array uvs;
		if (options.check_uv && p_arrays[Mesh::ARRAY_TEX_UV].get_type() == Variant::PACKED_VECTOR2_ARRAY) {
			uvs = p_arrays[Mesh::ARRAY_TEX_UV];
		}
		const bool has_uv = !uvs.is_empty() && uvs.size() == vertices.size();
		if (options.check_uv && !has_uv) {
			Dictionary f = finding("uv_missing", r_mesh.path, p_surface);
			f["triangles"] = count;
			add(f);
		}
		if (has_uv) {
			int bad = 0;
			const int uv_limit = MIN(uvs.size(), MAX_MESH_TRIANGLES * 3);
			for (int u = 0; u < uv_limit; u++) {
				bad += !uvs[u].is_finite();
			}
			if (bad) {
				Dictionary f = finding("uv_non_finite", r_mesh.path, p_surface);
				f["severity"] = "error";
				f["bad_vertices"] = bad;
				add(f);
			}
		}

		UVStats stats;
		int surface_valid_tris = 0;
		for (int t = 0; t < count; t++) {
			const int first = p_strip ? t : 3 * t;
			int idx[3];
			bool valid = true;
			for (int i = 0; i < 3; i++) {
				idx[i] = indices.is_empty() ? first + i : indices[first + i];
				valid &= idx[i] >= 0 && idx[i] < vertices.size();
			}
			if (!valid) {
				invalid_triangles++;
				continue;
			}
			if (p_strip && (t & 1)) {
				SWAP(idx[0], idx[1]);
			}
			const Vector3 a = p_world.xform(vertices[idx[0]]);
			const Vector3 b = p_world.xform(vertices[idx[1]]);
			const Vector3 c = p_world.xform(vertices[idx[2]]);
			if (!a.is_finite() || !b.is_finite() || !c.is_finite()) {
				invalid_triangles++;
				continue;
			}
			const Vector3 e1 = b - a;
			const Vector3 e2 = c - a;
			// Accumulate cross product in double so small 1 mm triangles never underflow.
			const double cx = double(e1.y) * e2.z - double(e1.z) * e2.y;
			const double cy = double(e1.z) * e2.x - double(e1.x) * e2.z;
			const double cz = double(e1.x) * e2.y - double(e1.y) * e2.x;
			const double cross_sq = cx * cx + cy * cy + cz * cz;
			if (!(cross_sq > 0.0) || !std::isfinite(cross_sq)) {
				continue;
			}
			surface_valid_tris++;
			triangles_checked++;
			if (has_uv) {
				stats.check(e1, e2, cross_sq, uvs[idx[1]] - uvs[idx[0]], uvs[idx[2]] - uvs[idx[0]], options.uv_stretch_threshold);
			}
			if (options.check_clipping) {
				AABB box(a, Vector3());
				box.expand_to(b);
				box.expand_to(c);
				if (r_mesh.triangles.empty()) {
					r_mesh.bounds = box;
				} else {
					r_mesh.bounds.merge_with(box);
				}
				const double inv_len = 1.0 / std::sqrt(cross_sq);
				const Vector3 n(real_t(cx * inv_len), real_t(cy * inv_len), real_t(cz * inv_len));
				r_mesh.triangles.push_back({ { a, b, c }, n, box });
			}
		}
		if (stats.degenerate > 0) {
			Dictionary f = finding("uv_degenerate", r_mesh.path, p_surface);
			f["degenerate_triangles"] = stats.degenerate;
			f["total_triangles"] = surface_valid_tris;
			add(f);
		}
		if (stats.stretched > 0) {
			Dictionary f = finding("uv_stretch", r_mesh.path, p_surface);
			f["max_anisotropy"] = stats.maximum;
			f["mean_anisotropy"] = stats.sum / stats.valid;
			f["stretched_triangles"] = stats.stretched;
			f["total_triangles"] = surface_valid_tris;
			f["threshold"] = options.uv_stretch_threshold;
			add(f);
		}
	}

	void inspect(MeshInstance3D *p_node) {
		if (!options.include_hidden && !p_node->is_visible_in_tree()) {
			return;
		}
		const Ref<Mesh> mesh = p_node->get_mesh();
		if (mesh.is_null()) {
			return;
		}
		Geometry geometry;
		geometry.node = p_node;
		geometry.world_3d = p_node->get_world_3d();
		geometry.path = String(options.scene->get_path_to(p_node));
		const Transform3D world = p_node->get_global_transform();
		geometry.orient = world.basis.determinant() < 0 ? -1.0 : 1.0;
		int remaining = MIN(MAX_MESH_TRIANGLES, MAX_TOTAL_TRIANGLES - triangles_checked);
		meshes_checked++;
		const int surfaces = mesh->get_surface_count();
		for (int s = 0; s < surfaces; s++) {
			const Mesh::PrimitiveType type = mesh->surface_get_primitive_type(s);
			if (type != Mesh::PRIMITIVE_TRIANGLES && type != Mesh::PRIMITIVE_TRIANGLE_STRIP) {
				continue;
			}
			if (remaining <= 0) {
				truncated = true;
				break;
			}
			// Preflight oversized surfaces before triggering GPU buffer readbacks.
			const int idx_len = mesh->surface_get_array_index_len(s);
			const int vtx_len = mesh->surface_get_array_len(s);
			const int pre_len = idx_len > 0 ? idx_len : vtx_len;
			if (pre_len > 0) {
				const int est_tris = type == Mesh::PRIMITIVE_TRIANGLE_STRIP ? MAX(0, pre_len - 2) : (pre_len / 3);
				if (est_tris > MAX_PREFLIGHT_TRIANGLES) {
					truncated = true;
					continue;
				}
			}
			surface(geometry, world, get_surface_arrays_cached(mesh, s), s, type == Mesh::PRIMITIVE_TRIANGLE_STRIP, remaining);
		}
		if (!geometry.triangles.empty()) {
			meshes.push_back(std::move(geometry));
		}
	}

	void visit(Node *p_node) {
		if (MeshInstance3D *mi = Object::cast_to<MeshInstance3D>(p_node)) {
			inspect(mi);
		} else if (Object::cast_to<MultiMeshInstance3D>(p_node)) {
			skipped_multimesh_nodes++;
		} else if (p_node->is_class("CSGShape3D")) {
			skipped_csg_nodes++;
		}
		for (int i = 0; i < p_node->get_child_count(); i++) {
			if (triangles_checked >= MAX_TOTAL_TRIANGLES) {
				truncated = true;
				break;
			}
			visit(p_node->get_child(i));
		}
	}

	// Winding-aware generalized solid-angle containment test:
	// In Godot's outward triangle winding, an interior point inside a solid mesh yields
	// orient * angle == -4*PI, whereas an inward-facing enclosure (sky dome / flip_faces room)
	// yields +4*PI and is cleanly excluded. Uses exact point-to-triangle clearance.
	bool surrounds(const Geometry &p_mesh, const Vector3 &p_point) {
		const real_t eps_half_sq = real_t((0.5 * options.clip_epsilon) * (0.5 * options.clip_epsilon));
		double angle = 0.0;
		for (const Triangle &tri : p_mesh.triangles) {
			if (--tests_left < 0) {
				truncated = true;
				return false;
			}
			const Vector3 closest = Face3(tri.v[0], tri.v[1], tri.v[2]).get_closest_point_to(p_point);
			if (closest.distance_squared_to(p_point) <= eps_half_sq) {
				return false;
			}
			const Vector3 a = (tri.v[0] - p_point).normalized();
			const Vector3 b = (tri.v[1] - p_point).normalized();
			const Vector3 c = (tri.v[2] - p_point).normalized();
			angle += 2.0 * std::atan2(double(a.dot(b.cross(c))), 1.0 + a.dot(b) + b.dot(c) + c.dot(a));
		}
		return std::abs(p_mesh.orient * angle + 4.0 * Math::PI) < 1e-3;
	}

	bool has_contained_point(const Geometry &p_outer, const Geometry &p_inner, const AABB &p_overlap) {
		const Vector3 center = p_overlap.get_center();
		if (surrounds(p_outer, center) && surrounds(p_inner, center)) {
			return true;
		}
		// Probe evenly spaced vertices of p_inner strictly inside p_overlap so hollow
		// shapes (e.g., TorusMesh whose overlap center falls in the hole) are still caught.
		const AABB probe_box = p_overlap.grow(-0.25 * options.clip_epsilon);
		const size_t n = p_inner.triangles.size();
		if (n == 0) {
			return false;
		}
		const size_t stride = MAX<size_t>(1, n / MAX_CONTAINMENT_PROBES);
		int probed = 0;
		for (size_t i = 0; i < n && probed < MAX_CONTAINMENT_PROBES; i += stride) {
			const Vector3 &pt = p_inner.triangles[i].v[0];
			if (!probe_box.has_point(pt)) {
				continue;
			}
			probed++;
			if (surrounds(p_outer, pt)) {
				return true;
			}
		}
		return false;
	}

	int intersections(const Geometry &p_a, const Geometry &p_b, const AABB &p_overlap) {
		// Shrink only axes whose overlap exceeds clip_epsilon so flat/planar meshes
		// (PlaneMesh/QuadMesh, 0-thickness axis) are never rejected by an inverted AABB.
		AABB inner = p_overlap;
		for (int k = 0; k < 3; k++) {
			if (p_overlap.size[k] > options.clip_epsilon) {
				inner.position[k] += real_t(0.5 * options.clip_epsilon);
				inner.size[k] -= real_t(options.clip_epsilon);
			}
		}
		const int axis = p_overlap.get_longest_axis_index();
		auto candidates = [&](const Geometry &p_geometry) {
			std::vector<const Triangle *> selected;
			for (const Triangle &tri : p_geometry.triangles) {
				if (--tests_left < 0) {
					truncated = true;
					break;
				}
				AABB region = inner;
				for (int i = 0; i < 3; i++) {
					if (tri.bounds.size[i] <= 1e-6) {
						region.position[i] = p_overlap.position[i];
						region.size[i] = p_overlap.size[i];
					}
				}
				if (tri.bounds.intersects_inclusive(region)) {
					selected.push_back(&tri);
				}
			}
			std::sort(selected.begin(), selected.end(), [axis](const Triangle *p_l, const Triangle *p_r) {
				return p_l->bounds.position[axis] < p_r->bounds.position[axis];
			});
			return selected;
		};
		const auto a = candidates(p_a);
		const auto b = candidates(p_b);
		int hits = 0;
		int pair_left = MAX_PAIR_TESTS;
		size_t first = 0;
		for (const Triangle *ta : a) {
			while (first < b.size() && b[first]->bounds.get_end()[axis] < ta->bounds.position[axis]) {
				first++;
			}
			const real_t end = ta->bounds.get_end()[axis];
			for (size_t j = first; j < b.size() && b[j]->bounds.position[axis] <= end; j++) {
				if (--tests_left < 0) {
					truncated = true;
					return hits;
				}
				const Triangle *tb = b[j];
				if (!ta->bounds.intersects_inclusive(tb->bounds)) {
					continue;
				}
				if (--pair_left < 0) {
					truncated = true;
					return hits;
				}
				if (crosses(*ta, *tb, options.clip_epsilon) && ++hits == MAX_HITS) {
					return hits;
				}
			}
		}
		return hits;
	}

	void clip() {
		for (size_t i = 0; i < meshes.size(); i++) {
			const Geometry &a = meshes[i];
			for (size_t j = i + 1; j < meshes.size(); j++) {
				if (--tests_left < 0) {
					truncated = true;
					return;
				}
				const Geometry &b = meshes[j];
				if (a.world_3d != b.world_3d) {
					continue;
				}
				// Strict intersects() excludes touching faces (0-gap resting contact)
				// while admitting crossing planar/thin meshes (PlaneMesh/QuadMesh).
				if (!a.bounds.intersects(b.bounds)) {
					continue;
				}
				const AABB overlap = a.bounds.intersection(b.bounds);
				if (overlap.size.x <= options.clip_epsilon && overlap.size.y <= options.clip_epsilon && overlap.size.z <= options.clip_epsilon) {
					continue;
				}
				if (options.skip_hierarchy && (a.node->is_ancestor_of(b.node) || b.node->is_ancestor_of(a.node))) {
					skipped_hierarchy_pairs++;
					continue;
				}
				if (options.skip_same_instance) {
					Node *inst_a = owning_instanced_scene(a.node, options.scene);
					if (inst_a && inst_a == owning_instanced_scene(b.node, options.scene)) {
						skipped_same_instance_pairs++;
						continue;
					}
				}
				int hits = intersections(a, b, overlap);
				const char *kind = "intersection";
				if (hits == 0) {
					const bool has_volume = overlap.size.x > options.clip_epsilon &&
							overlap.size.y > options.clip_epsilon &&
							overlap.size.z > options.clip_epsilon;
					if (!has_volume || (!has_contained_point(a, b, overlap) && !has_contained_point(b, a, overlap))) {
						continue;
					}
					hits = 1;
					kind = "containment";
				}
				Dictionary f = finding("mesh_clipping", a.path);
				f["other_path"] = b.path;
				f["kind"] = kind;
				f["intersecting_pairs"] = hits;
				f["overlap_extents"] = coordinates(overlap.size);
				f["overlap_center"] = coordinates(overlap.get_center());
				add(f);
			}
		}
	}
};

} // namespace
#endif // !_3D_DISABLED

Dictionary AgentLint3D::lint(SceneTree *p_tree, const Dictionary &p_args) {
	Dictionary out;
	out["provider"] = "geometry_1c";
#ifndef _3D_DISABLED
	Options options;
	String err;
	if (!options.parse(p_tree, p_args, err)) {
		out["error"] = err;
		return out;
	}
	Scan scan(options);
	if (options.check_uv || options.check_clipping) {
		scan.visit(options.root);
		if (options.check_clipping) {
			scan.clip();
		}
	}
	out["meshes_checked"] = scan.meshes_checked;
	out["triangles_checked"] = scan.triangles_checked;
	if (scan.invalid_triangles > 0) {
		out["invalid_triangles"] = scan.invalid_triangles;
	}
	if (scan.skipped_multimesh_nodes > 0) {
		out["skipped_multimesh_nodes"] = scan.skipped_multimesh_nodes;
	}
	if (scan.skipped_csg_nodes > 0) {
		out["skipped_csg_nodes"] = scan.skipped_csg_nodes;
	}
	// Overlapping pairs that weren't checked because of skip_hierarchy and skip_same_instance.
	if (scan.skipped_hierarchy_pairs > 0) {
		out["skipped_hierarchy_pairs"] = scan.skipped_hierarchy_pairs;
	}
	if (scan.skipped_same_instance_pairs > 0) {
		out["skipped_same_instance_pairs"] = scan.skipped_same_instance_pairs;
	}
	Dictionary finding_totals;
	for (const KeyValue<String, int> &total : scan.finding_totals) {
		finding_totals[total.key] = total.value;
	}
	out["finding_totals"] = finding_totals;
	out["budget_truncated"] = scan.truncated;
	out["findings"] = scan.findings;
#else
	out["skipped_3d_disabled"] = true;
	out["findings"] = Array();
#endif
	return out;
}
