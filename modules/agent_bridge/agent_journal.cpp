/**************************************************************************/
/*  agent_journal.cpp                                                     */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_journal.h"

#include "agent_render_inspect.h"

#include "core/config/engine.h"
#include "core/config/project_settings.h"
#include "core/crypto/crypto_core.h"
#include "core/io/dir_access.h"
#include "core/io/file_access.h"
#include "core/io/json.h"
#include "core/io/resource_format_binary.h"
#include "core/io/resource_importer.h"
#include "core/io/resource_loader.h"
#include "core/io/resource_saver.h"
#include "core/io/resource_uid.h"
#include "core/object/class_db.h"
#include "core/object/script_language.h"
#include "core/os/os.h"
#include "scene/main/node.h"
#include "scene/main/scene_tree.h"
#include "scene/main/window.h"
#include "scene/resources/packed_scene.h"
#include "scene/resources/resource_format_text.h"

#if !defined(PHYSICS_3D_DISABLED) && !defined(_3D_DISABLED)
#include "scene/3d/physics/rigid_body_3d.h"
#include "servers/physics_3d/physics_server_3d.h"
#endif

#ifndef PHYSICS_2D_DISABLED
#include "scene/2d/physics/rigid_body_2d.h"
#include "servers/physics_2d/physics_server_2d.h"
#endif

#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstring>

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
#include <cerrno>
#include <climits>
#include <cstdlib>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#elif defined(WINDOWS_ENABLED)
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#ifdef ERROR
#undef ERROR
#endif
#ifdef DELETE
#undef DELETE
#endif
#endif

namespace {

std::atomic<uint64_t> g_tmp_seq{ 1 };

bool has_dotdot_segment(const String &p_path) {
	String norm = p_path.replace("\\", "/");
	Vector<String> parts = norm.split("/");
	for (const String &part : parts) {
		if (part == "..") {
			return true;
		}
	}
	return false;
}

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
bool realpath_str(const String &p_in, String &r_out) {
	char resolved[PATH_MAX];
	CharString utf8 = p_in.utf8();
	if (!::realpath(utf8.get_data(), resolved)) {
		return false;
	}
	r_out = String::utf8(resolved);
	return true;
}

bool is_within_root(const String &p_real_candidate, const String &p_real_root) {
	if (p_real_root.is_empty()) {
		return false;
	}
	if (p_real_candidate == p_real_root) {
		return true;
	}
	String prefix = p_real_root.ends_with("/") ? p_real_root : (p_real_root + "/");
	return p_real_candidate.begins_with(prefix);
}

Error ensure_private_dir_unix(const String &p_dir, String &r_err) {
	Ref<DirAccess> da = DirAccess::create(DirAccess::ACCESS_FILESYSTEM);
	if (da.is_null()) {
		r_err = "failed to create filesystem DirAccess";
		return ERR_CANT_OPEN;
	}
	bool created = false;
	if (!da->dir_exists(p_dir)) {
		Error mk_err = da->make_dir_recursive(p_dir);
		if (mk_err != OK) {
			r_err = vformat("failed to create journal directory '%s'", p_dir);
			return mk_err;
		}
		created = true;
	}
	struct stat st = {};
	if (::lstat(p_dir.utf8().get_data(), &st) != 0) {
		r_err = vformat("lstat failed for directory '%s'", p_dir);
		return ERR_CANT_OPEN;
	}
	if (!S_ISDIR(st.st_mode) || S_ISLNK(st.st_mode)) {
		r_err = vformat("journal path '%s' must be a real directory (not a symlink)", p_dir);
		return ERR_UNAUTHORIZED;
	}
	if (st.st_uid != ::getuid()) {
		r_err = vformat("journal directory '%s' is not owned by current user", p_dir);
		return ERR_UNAUTHORIZED;
	}
	if (created) {
		::chmod(p_dir.utf8().get_data(), 0700);
	} else if ((st.st_mode & 0777) != 0700) {
		::chmod(p_dir.utf8().get_data(), 0700);
	}
	return OK;
}

bool fsync_parent_dir(const String &p_file_path) {
	String dir = p_file_path.get_base_dir();
	if (dir.is_empty()) {
		return true;
	}
	int dfd = ::open(dir.utf8().get_data(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
	if (dfd < 0) {
		return false;
	}
	const bool ok = (::fsync(dfd) == 0);
	::close(dfd);
	return ok;
}
#endif

// Bit-exact IEEE-754 hex codec for real_t arrays so saved PhysicsServer states never lose a single ULP.
String encode_reals_hex(const real_t *p_vals, size_t p_count) {
	if (!p_vals || p_count == 0) {
		return String();
	}
	return String::hex_encode_buffer(reinterpret_cast<const uint8_t *>(p_vals), static_cast<int>(p_count * sizeof(real_t)));
}

int hex_nibble(char32_t p_c) {
	if (p_c >= '0' && p_c <= '9') {
		return int(p_c - '0');
	}
	if (p_c >= 'a' && p_c <= 'f') {
		return int(10 + (p_c - 'a'));
	}
	if (p_c >= 'A' && p_c <= 'F') {
		return int(10 + (p_c - 'A'));
	}
	return -1;
}

bool decode_reals_hex(const String &p_hex, real_t *r_vals, size_t p_count) {
	const size_t expected_bytes = p_count * sizeof(real_t);
	if (static_cast<size_t>(p_hex.length()) != expected_bytes * 2) {
		return false;
	}
	Vector<uint8_t> bytes;
	bytes.resize(static_cast<int>(expected_bytes));
	for (size_t i = 0; i < expected_bytes; i++) {
		const int hi = hex_nibble(p_hex[int(i * 2)]);
		const int lo = hex_nibble(p_hex[int(i * 2 + 1)]);
		if (hi < 0 || lo < 0) {
			return false;
		}
		bytes.write[int(i)] = static_cast<uint8_t>((hi << 4) | lo);
	}
	memcpy(r_vals, bytes.ptr(), expected_bytes);
	return true;
}

#if !defined(PHYSICS_3D_DISABLED) && !defined(_3D_DISABLED)
struct PendingPhysicsBody3D {
	ObjectID node_id;
	Transform3D expected_node_xform;
	bool expected_node_sleep = false;
};

Vector<PendingPhysicsBody3D> &get_pending_phys_3d() {
	static Vector<PendingPhysicsBody3D> v;
	return v;
}
#endif

#ifndef PHYSICS_2D_DISABLED
struct PendingPhysicsBody2D {
	ObjectID node_id;
	Transform2D expected_node_xform;
	bool expected_node_sleep = false;
};

Vector<PendingPhysicsBody2D> &get_pending_phys_2d() {
	static Vector<PendingPhysicsBody2D> v;
	return v;
}
#endif

bool read_json_exact_int(const Dictionary &p_d, const char *p_key, int64_t &r_val) {
	if (!p_d.has(p_key)) {
		return false;
	}
	const Variant v = p_d[p_key];
	if (v.get_type() == Variant::INT) {
		r_val = int64_t(v);
		return true;
	}
	if (v.get_type() == Variant::FLOAT) {
		const double dv = double(v);
		if (Math::is_finite(dv) && dv == std::trunc(dv) && dv >= -9007199254740991.0 && dv <= 9007199254740991.0) {
			r_val = int64_t(dv);
			return true;
		}
	}
	return false;
}

// Read-only capture of post-step PhysicsServer state for owned non-frozen RigidBody3D/RigidBody2D nodes.
// Never mutates live scene nodes or PhysicsServer state during snapshot_create, capturing every awake
// non-frozen body once physics has stepped (plus any body whose server state differs from its node) so
// tick 1 after restore syncs live server state cleanly without zero-tick transform drift. (Stock PackedScene
// reload first-tick physics caveats—non-unit mass/inertia recalc, _integrate_forces, contact monitor,
// newly-asleep residual velocity, and bodies added before their first physics tick—may diverge from the
// recording starting on tick 1 and are documented in agent skills.)
class ReadOnlyPhysicsStateCapture {
#if !defined(PHYSICS_3D_DISABLED) && !defined(_3D_DISABLED)
	bool synced_3d = false;
#endif
#ifndef PHYSICS_2D_DISABLED
	bool synced_2d = false;
#endif
	Node *scene_root = nullptr;
	bool has_physics_stepped = false;
	Array bodies;

	void walk(Node *p_node) {
		if (!p_node) {
			return;
		}
		if (p_node != scene_root && p_node->get_owner() != scene_root && !scene_root->is_editable_instance(p_node->get_owner())) {
			return;
		}
#if !defined(PHYSICS_3D_DISABLED) && !defined(_3D_DISABLED)
		if (RigidBody3D *rb = Object::cast_to<RigidBody3D>(p_node)) {
			PhysicsServer3D *ps = PhysicsServer3D::get_singleton();
			if (ps && rb->is_inside_tree() && rb->get_rid().is_valid() && !rb->is_freeze_enabled()) {
				if (!synced_3d) {
					ps->sync();
					synced_3d = true;
				}
				const RID rid = rb->get_rid();
				const Transform3D ps_xform = ps->body_get_state(rid, PS3DE::BODY_STATE_TRANSFORM);
				const Vector3 ps_lin = ps->body_get_state(rid, PS3DE::BODY_STATE_LINEAR_VELOCITY);
				const Vector3 ps_ang = ps->body_get_state(rid, PS3DE::BODY_STATE_ANGULAR_VELOCITY);
				const bool ps_sleep = bool(ps->body_get_state(rid, PS3DE::BODY_STATE_SLEEPING));
				// Capture every awake non-frozen body once physics has actually stepped (so fresh unstepped bodies
				// bookmarked at tick 0 don't receive an extra synthetic sync on replay) plus any body whose server
				// state differs from its cached node state.
				if ((has_physics_stepped && !ps_sleep) || ps_xform != rb->get_global_transform() || ps_lin != rb->get_linear_velocity() ||
						ps_ang != rb->get_angular_velocity() || ps_sleep != rb->is_sleeping()) {
					real_t vals[18];
					int idx = 0;
					for (int r = 0; r < 3; r++) {
						for (int c = 0; c < 3; c++) {
							vals[idx++] = ps_xform.basis.rows[r][c];
						}
					}
					vals[idx++] = ps_xform.origin.x;
					vals[idx++] = ps_xform.origin.y;
					vals[idx++] = ps_xform.origin.z;
					vals[idx++] = ps_lin.x;
					vals[idx++] = ps_lin.y;
					vals[idx++] = ps_lin.z;
					vals[idx++] = ps_ang.x;
					vals[idx++] = ps_ang.y;
					vals[idx++] = ps_ang.z;
					Dictionary b;
					b["path"] = String(scene_root->get_path_to(rb));
					b["dim"] = "3d";
					b["real_bytes"] = int64_t(sizeof(real_t));
					b["state_hex"] = encode_reals_hex(vals, 18);
					b["sleeping"] = ps_sleep;
					bodies.push_back(b);
				}
			}
		}
#endif
#ifndef PHYSICS_2D_DISABLED
		if (RigidBody2D *rb = Object::cast_to<RigidBody2D>(p_node)) {
			PhysicsServer2D *ps = PhysicsServer2D::get_singleton();
			if (ps && rb->is_inside_tree() && rb->get_rid().is_valid() && !rb->is_freeze_enabled()) {
				if (!synced_2d) {
					ps->sync();
					synced_2d = true;
				}
				const RID rid = rb->get_rid();
				const Transform2D ps_xform = ps->body_get_state(rid, PS2DE::BODY_STATE_TRANSFORM);
				const Vector2 ps_lin = ps->body_get_state(rid, PS2DE::BODY_STATE_LINEAR_VELOCITY);
				const real_t ps_ang = real_t(ps->body_get_state(rid, PS2DE::BODY_STATE_ANGULAR_VELOCITY));
				const bool ps_sleep = bool(ps->body_get_state(rid, PS2DE::BODY_STATE_SLEEPING));
				// Capture every awake non-frozen body once physics has actually stepped (so fresh unstepped bodies
				// bookmarked at tick 0 don't receive an extra synthetic sync on replay) plus any body whose server
				// state differs from its cached node state.
				if ((has_physics_stepped && !ps_sleep) || ps_xform != rb->get_global_transform() || ps_lin != rb->get_linear_velocity() ||
						ps_ang != rb->get_angular_velocity() || ps_sleep != rb->is_sleeping()) {
					real_t vals[9];
					vals[0] = ps_xform.columns[0].x;
					vals[1] = ps_xform.columns[0].y;
					vals[2] = ps_xform.columns[1].x;
					vals[3] = ps_xform.columns[1].y;
					vals[4] = ps_xform.columns[2].x;
					vals[5] = ps_xform.columns[2].y;
					vals[6] = ps_lin.x;
					vals[7] = ps_lin.y;
					vals[8] = ps_ang;
					Dictionary b;
					b["path"] = String(scene_root->get_path_to(rb));
					b["dim"] = "2d";
					b["real_bytes"] = int64_t(sizeof(real_t));
					b["state_hex"] = encode_reals_hex(vals, 9);
					b["sleeping"] = ps_sleep;
					bodies.push_back(b);
				}
			}
		}
#endif
		const int cc = p_node->get_child_count();
		for (int i = 0; i < cc; i++) {
			walk(p_node->get_child(i));
		}
	}

public:
	ReadOnlyPhysicsStateCapture(Node *p_root, bool p_has_physics_stepped) :
			scene_root(p_root),
			has_physics_stepped(p_has_physics_stepped) {
		walk(p_root);
	}

	String to_json_if_nonempty() const {
		if (bodies.is_empty()) {
			return String();
		}
		Dictionary root_d;
		root_d["version"] = 1;
		root_d["bodies"] = bodies;
		return JSON::stringify(root_d, "", false);
	}

	~ReadOnlyPhysicsStateCapture() {
#if !defined(PHYSICS_3D_DISABLED) && !defined(_3D_DISABLED)
		if (synced_3d) {
			if (PhysicsServer3D *ps = PhysicsServer3D::get_singleton()) {
				ps->end_sync();
			}
		}
#endif
#ifndef PHYSICS_2D_DISABLED
		if (synced_2d) {
			if (PhysicsServer2D *ps = PhysicsServer2D::get_singleton()) {
				ps->end_sync();
			}
		}
#endif
	}
};

void count_subtree_ownership(Node *p_node, Node *p_scene_root, int &r_total, int &r_unowned_skipped) {
	if (!p_node) {
		return;
	}
	r_total++;
	if (p_node != p_scene_root && p_node->get_owner() != p_scene_root && !p_scene_root->is_editable_instance(p_node->get_owner())) {
		r_unowned_skipped++;
		return;
	}
	const int cc = p_node->get_child_count();
	for (int i = 0; i < cc; i++) {
		count_subtree_ownership(p_node->get_child(i), p_scene_root, r_total, r_unowned_skipped);
	}
}

// Script variables that no scene stores, as "node:variable".
void find_unstored_variables(Node *p_node, Node *p_scene_root, Array &r_names, int &r_count) {
	const Ref<Script> script = p_node->get_script();
	List<PropertyInfo> properties;
	if (script.is_valid()) {
		script->get_script_property_list(&properties);
	}
	for (const PropertyInfo &property : properties) {
		if ((property.usage & PROPERTY_USAGE_SCRIPT_VARIABLE) && !(property.usage & PROPERTY_USAGE_STORAGE) && r_count++ < 5) {
			r_names.push_back(String(p_scene_root->get_path_to(p_node)) + ":" + property.name);
		}
	}
	for (int i = 0; i < p_node->get_child_count(); i++) {
		find_unstored_variables(p_node->get_child(i), p_scene_root, r_names, r_count);
	}
}

bool is_valid_opaque_id(const String &p_id) {
	if (p_id.is_empty() || p_id.length() > 64) {
		return false;
	}
	for (int i = 0; i < p_id.length(); i++) {
		char32_t c = p_id[i];
		bool ok = (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-';
		if (!ok) {
			return false;
		}
	}
	return true;
}

String unique_stage_path(const String &p_dir, const String &p_prefix, const String &p_ext) {
	uint64_t seq = g_tmp_seq.fetch_add(1, std::memory_order_relaxed);
	int64_t pid = OS::get_singleton() ? OS::get_singleton()->get_process_id() : 0;
	return p_dir.path_join(vformat("%s_%d_%d.%s", p_prefix, pid, int64_t(seq), p_ext));
}

} // namespace

String AgentJournal::sha256_hex(const uint8_t *p_data, size_t p_size) {
	unsigned char hash[32] = {};
	CryptoCore::SHA256Context ctx;
	ctx.start();
	if (p_data && p_size > 0) {
		ctx.update(p_data, p_size);
	}
	ctx.finish(hash);
	return String::hex_encode_buffer(hash, 32);
}

Error AgentJournal::write_bytes_atomic(const String &p_global_path, const uint8_t *p_data, size_t p_size, String &r_err, uint32_t p_mode, const String *p_expected_digest) {
	// Check after staging, as close as possible to publishing. A null pointer
	// allows replacement. An empty digest means the destination must be new.
	auto destination_changed = [&]() {
		if (!p_expected_digest) {
			return false;
		}
		const bool exists = FileAccess::exists(p_global_path);
		const bool unchanged = p_expected_digest->is_empty() ? !exists : exists && FileAccess::get_sha256(p_global_path) == *p_expected_digest;
		if (unchanged) {
			return false;
		}
		r_err = vformat("scene destination '%s' changed or already exists. Save to a new path, reload, or pass force:true to replace it.", p_global_path);
		return true;
	};
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	String dir = p_global_path.get_base_dir();
	if (!dir.is_empty()) {
		Ref<DirAccess> da = DirAccess::create(DirAccess::ACCESS_FILESYSTEM);
		if (da.is_valid() && !da->dir_exists(dir)) {
			Error mk_err = da->make_dir_recursive(dir);
			if (mk_err != OK) {
				r_err = vformat("cannot create parent directory '%s'", dir);
				return mk_err;
			}
		}
	}

	uint64_t seq = g_tmp_seq.fetch_add(1, std::memory_order_relaxed);
	String tmp_path = p_global_path + vformat(".tmp.%d.%d", int64_t(::getpid()), int64_t(seq));
	CharString tmp_utf8 = tmp_path.utf8();
	CharString dst_utf8 = p_global_path.utf8();

	int fd = ::open(tmp_utf8.get_data(), O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, static_cast<mode_t>(p_mode));
	if (fd < 0) {
		r_err = vformat("failed to create atomic temp file '%s' (errno=%d)", tmp_path, errno);
		return ERR_CANT_CREATE;
	}

	size_t written_total = 0;
	while (written_total < p_size) {
		ssize_t n = ::write(fd, p_data + written_total, p_size - written_total);
		if (n < 0) {
			if (errno == EINTR) {
				continue;
			}
			int e = errno;
			::close(fd);
			::unlink(tmp_utf8.get_data());
			r_err = vformat("write failed for '%s' (errno=%d)", tmp_path, e);
			return ERR_FILE_CANT_WRITE;
		}
		written_total += static_cast<size_t>(n);
	}

	if (::fsync(fd) != 0) {
		int e = errno;
		::close(fd);
		::unlink(tmp_utf8.get_data());
		r_err = vformat("fsync failed for '%s' (errno=%d)", tmp_path, e);
		return ERR_FILE_CANT_WRITE;
	}
	::close(fd);

	// Refuse overwriting a symlink at destination.
	struct stat dst_st = {};
	if (::lstat(dst_utf8.get_data(), &dst_st) == 0 && S_ISLNK(dst_st.st_mode)) {
		::unlink(tmp_utf8.get_data());
		r_err = vformat("refusing to overwrite symlink '%s'", p_global_path);
		return ERR_UNAUTHORIZED;
	}

	if (destination_changed()) {
		::unlink(tmp_utf8.get_data());
		return ERR_ALREADY_IN_USE;
	}
	if (::rename(tmp_utf8.get_data(), dst_utf8.get_data()) != 0) {
		int e = errno;
		::unlink(tmp_utf8.get_data());
		r_err = vformat("atomic rename failed for '%s' (errno=%d)", p_global_path, e);
		return ERR_FILE_CANT_WRITE;
	}
	if (!fsync_parent_dir(p_global_path)) {
		r_err = vformat("parent directory fsync failed for '%s'", p_global_path);
		return ERR_FILE_CANT_WRITE;
	}
	return OK;
#else
	(void)p_mode;
	if (destination_changed()) {
		return ERR_ALREADY_IN_USE;
	}
	Ref<FileAccess> f = FileAccess::open(p_global_path, FileAccess::WRITE);
	if (f.is_null()) {
		r_err = vformat("failed to open '%s' for writing", p_global_path);
		return ERR_CANT_CREATE;
	}
	if (p_data && p_size > 0) {
		f->store_buffer(p_data, p_size);
	}
	f->flush();
	return OK;
#endif
}

bool AgentJournal::is_protected_write_path(const String &p_path) const {
	String lower = p_path.to_lower().replace("\\", "/");
	String file = lower.get_file();
	if (file == "project.godot" || file == "override.cfg" || file == "export_presets.cfg") {
		return true;
	}
	if (lower.contains("/.godot/") || lower.begins_with(".godot/") || lower.begins_with("res://.godot/")) {
		return true;
	}
	if (file.ends_with(".gd") || file.ends_with(".cs") || file.ends_with(".import") || file.ends_with(".uid")) {
		return true;
	}
	return false;
}

Error AgentJournal::initialize(const String &p_override_dir) {
	if (initialized) {
		return OK;
	}
	String chosen = p_override_dir;
	if (chosen.is_empty()) {
		chosen = ProjectSettings::get_singleton()->globalize_path("user://flintwake_journal");
	} else if (chosen.begins_with("user://") || chosen.begins_with("res://")) {
		chosen = ProjectSettings::get_singleton()->globalize_path(chosen);
	}

	String err_msg;
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	if (ensure_private_dir_unix(chosen, err_msg) != OK) {
		ERR_PRINT(vformat("AgentJournal: %s", err_msg));
		return ERR_CANT_CREATE;
	}
	String real_root;
	if (!realpath_str(chosen, real_root)) {
		ERR_PRINT(vformat("AgentJournal: realpath failed for '%s'", chosen));
		return ERR_CANT_CREATE;
	}
	root_dir = real_root;
	snapshots_dir = root_dir.path_join("snapshots");
	captures_dir = root_dir.path_join("captures");
	tapes_dir = root_dir.path_join("tapes");
	if (ensure_private_dir_unix(snapshots_dir, err_msg) != OK ||
			ensure_private_dir_unix(captures_dir, err_msg) != OK ||
			ensure_private_dir_unix(tapes_dir, err_msg) != OK) {
		ERR_PRINT(vformat("AgentJournal: %s", err_msg));
		return ERR_CANT_CREATE;
	}
	struct stat captures = {};
	if (::lstat(captures_dir.utf8().get_data(), &captures) != 0 || !S_ISDIR(captures.st_mode)) {
		return ERR_CANT_OPEN;
	}
	captures_device = captures.st_dev;
	captures_inode = captures.st_ino;
	struct stat tapes = {};
	if (::lstat(tapes_dir.utf8().get_data(), &tapes) != 0 || !S_ISDIR(tapes.st_mode)) {
		return ERR_CANT_OPEN;
	}
	tapes_device = tapes.st_dev;
	tapes_inode = tapes.st_ino;
#else
	Ref<DirAccess> da = DirAccess::create(DirAccess::ACCESS_FILESYSTEM);
	ERR_FAIL_COND_V(da.is_null(), ERR_CANT_CREATE);
	da->make_dir_recursive(chosen.path_join("snapshots"));
	da->make_dir_recursive(chosen.path_join("captures"));
	da->make_dir_recursive(chosen.path_join("tapes"));
	root_dir = chosen;
	snapshots_dir = root_dir.path_join("snapshots");
	captures_dir = root_dir.path_join("captures");
	tapes_dir = root_dir.path_join("tapes");
#endif
	journal_jsonl_path = root_dir.path_join("journal.jsonl");
	initialized = true;
	load_existing_journal();
	return OK;
}

void AgentJournal::load_existing_journal() {
	snapshots.clear();
	seq_counter = 0;
	if (!FileAccess::exists(journal_jsonl_path)) {
		return;
	}

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	// Repair any torn trailing line (missing trailing '\n') so future appends cannot merge onto it.
	{
		Vector<uint8_t> raw = FileAccess::get_file_as_bytes(journal_jsonl_path);
		if (!raw.is_empty() && raw[raw.size() - 1] != '\n') {
			int64_t last_nl = -1;
			for (int64_t i = raw.size() - 1; i >= 0; i--) {
				if (raw[i] == '\n') {
					last_nl = i;
					break;
				}
			}
			int fd = ::open(journal_jsonl_path.utf8().get_data(), O_WRONLY | O_NOFOLLOW | O_CLOEXEC);
			if (fd >= 0) {
				if (::ftruncate(fd, static_cast<off_t>(last_nl + 1)) == 0) {
					::fsync(fd);
				}
				::close(fd);
			}
		}
	}
#endif

	Ref<FileAccess> f = FileAccess::open(journal_jsonl_path, FileAccess::READ);
	if (f.is_null()) {
		return;
	}
	while (!f->eof_reached()) {
		String line = f->get_line().strip_edges();
		if (line.is_empty()) {
			continue;
		}
		Variant parsed = JSON::parse_string(line);
		if (parsed.get_type() != Variant::DICTIONARY) {
			continue;
		}
		Dictionary d = parsed;
		uint64_t seq = static_cast<uint64_t>(MAX(int64_t(0), int64_t(d.get("seq", 0))));
		if (seq > seq_counter) {
			seq_counter = seq;
		}
		if (String(d.get("op", "")) == "snapshot_create") {
			String sid = d.get("snapshot_id", "");
			// Always derive snapshot path inside active snapshots_dir (never trust raw absolute paths in journal).
			if (is_valid_opaque_id(sid)) {
				String sfile = snapshots_dir.path_join(sid + ".tscn");
				if (FileAccess::exists(sfile)) {
					AgentSnapshotRecord rec;
					rec.snapshot_id = sid;
					rec.label = d.get("label", "");
					rec.scene_file_path = d.get("scene_file_path", "");
					rec.snapshot_file = sfile;
					rec.sha256 = d.get("sha256", "");
					rec.physics_sha256 = d.get("physics_sha256", "");
					rec.frame = static_cast<uint64_t>(MAX(int64_t(0), int64_t(d.get("frame", 0))));
					rec.sim_ticks_usec = static_cast<uint64_t>(MAX(int64_t(0), int64_t(d.get("sim_ticks_usec", 0))));
					rec.steps_since_load = static_cast<uint64_t>(MAX(int64_t(0), int64_t(d.get("steps_since_load", 0))));
					rec.physics_steps_since_load = static_cast<uint64_t>(MAX(int64_t(0), int64_t(d.get("physics_steps_since_load", int64_t(rec.steps_since_load)))));
					rec.physics_query_sync_pending = d.has("physics_query_sync_pending") ? bool(d["physics_query_sync_pending"]) : (rec.physics_steps_since_load > 0);
					rec.node_count = int(d.get("node_count", 0));
					rec.unowned_skipped = int(d.get("unowned_skipped", 0));
					snapshots.push_back(rec);
				}
			}
		}
	}
}

Error AgentJournal::append_journal_entry(const Dictionary &p_entry) {
	if (!initialized) {
		return ERR_UNCONFIGURED;
	}
	Dictionary rec = p_entry;
	uint64_t next_seq = seq_counter + 1;
	rec["seq"] = int64_t(next_seq);
	String line = JSON::stringify(rec, "", true) + "\n";
	CharString utf8 = line.utf8();
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	bool existed = FileAccess::exists(journal_jsonl_path);
	int fd = ::open(journal_jsonl_path.utf8().get_data(), O_RDWR | O_CREAT | O_APPEND | O_NOFOLLOW | O_CLOEXEC, 0600);
	if (fd < 0) {
		return ERR_CANT_OPEN;
	}
	// On a full disk, the last write may have stopped halfway. Reading skips such a line, but not if this entry were part of it.
	char last = '\n';
	const off_t size = ::lseek(fd, 0, SEEK_END);
	if (size > 0 && ::pread(fd, &last, 1, size - 1) == 1 && last != '\n') {
		utf8 = ("\n" + line).utf8();
	}
	const char *ptr = utf8.get_data();
	size_t left = static_cast<size_t>(utf8.length());
	while (left > 0) {
		ssize_t n = ::write(fd, ptr, left);
		if (n < 0) {
			if (errno == EINTR) {
				continue;
			}
			::close(fd);
			return ERR_FILE_CANT_WRITE;
		}
		if (n == 0) {
			::close(fd);
			return ERR_FILE_CANT_WRITE;
		}
		ptr += n;
		left -= static_cast<size_t>(n);
	}
	if (::fsync(fd) != 0) {
		::close(fd);
		return ERR_FILE_CANT_WRITE;
	}
	if (::close(fd) != 0) {
		return ERR_FILE_CANT_WRITE;
	}
	if (!existed && !fsync_parent_dir(journal_jsonl_path)) {
		return ERR_FILE_CANT_WRITE;
	}
	seq_counter = next_seq;
	return OK;
#else
	Ref<FileAccess> f = FileAccess::open(journal_jsonl_path, FileAccess::READ_WRITE);
	if (f.is_null()) {
		f = FileAccess::open(journal_jsonl_path, FileAccess::WRITE);
	}
	if (f.is_null()) {
		return ERR_CANT_OPEN;
	}
	f->seek_end();
	f->store_buffer(reinterpret_cast<const uint8_t *>(utf8.get_data()), utf8.length());
	f->flush();
	seq_counter = next_seq;
	return OK;
#endif
}

Error AgentJournal::resolve_path(const String &p_raw, AgentPathMode p_mode, String &r_global_path, String &r_err) const {
	String raw = p_raw.strip_edges();
	if (raw.is_empty()) {
		r_err = "empty path";
		return ERR_INVALID_PARAMETER;
	}

	// Capture writes are strictly confined to bare filenames inside <journal>/captures/
	// so capture_frame can never overwrite project assets in res:// or user://.
	if (p_mode == AGENT_PATH_WRITE_CAPTURE) {
		if (!initialized) {
			r_err = "journal not initialized for capture output";
			return ERR_UNCONFIGURED;
		}
		if (raw.contains("/") || raw.contains("\\") || raw.contains(":") || raw == "." || raw == ".." || has_dotdot_segment(raw)) {
			r_err = vformat("capture name '%s' must be a bare filename.png inside journal captures/", p_raw);
			return ERR_UNAUTHORIZED;
		}
		if (!raw.to_lower().ends_with(".png")) {
			r_err = vformat("capture name must end with .png (got '%s')", raw);
			return ERR_INVALID_PARAMETER;
		}
		String target = captures_dir.path_join(raw);
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
		struct stat target_st = {};
		if (::lstat(target.utf8().get_data(), &target_st) == 0 && S_ISLNK(target_st.st_mode)) {
			r_err = vformat("symlink target rejected at '%s'", target);
			return ERR_UNAUTHORIZED;
		}
#endif
		r_global_path = target;
		return OK;
	}

	if (raw.begins_with("uid://")) {
		ResourceUID::ID uid = ResourceUID::get_singleton()->text_to_id(raw);
		if (uid == ResourceUID::INVALID_ID || !ResourceUID::get_singleton()->has_id(uid)) {
			r_err = vformat("unresolvable uid '%s'", raw);
			return ERR_FILE_NOT_FOUND;
		}
		raw = ResourceUID::get_singleton()->get_id_path(uid);
	}

	if (has_dotdot_segment(raw)) {
		r_err = vformat("path traversal '..' rejected in '%s'", p_raw);
		return ERR_UNAUTHORIZED;
	}

	String lower = raw.to_lower();
	if (p_mode == AGENT_PATH_READ_SCENE || p_mode == AGENT_PATH_WRITE_SCENE) {
		if (!lower.ends_with(".tscn") && !lower.ends_with(".scn")) {
			r_err = vformat("scene path must end with .tscn or .scn (got '%s')", raw);
			return ERR_INVALID_PARAMETER;
		}
	}

	if (p_mode == AGENT_PATH_WRITE_SCENE) {
		if (is_protected_write_path(raw)) {
			r_err = vformat("refusing to write protected path '%s'", raw);
			return ERR_UNAUTHORIZED;
		}
	}

	String candidate_global;
	String expected_root_global;
	if (raw.begins_with("res://")) {
		candidate_global = ProjectSettings::get_singleton()->globalize_path(raw);
		expected_root_global = ProjectSettings::get_singleton()->globalize_path("res://");
	} else if (raw.begins_with("user://")) {
		candidate_global = ProjectSettings::get_singleton()->globalize_path(raw);
		expected_root_global = ProjectSettings::get_singleton()->globalize_path("user://");
	} else {
		r_err = vformat("path '%s' must use res:// or user://", p_raw);
		return ERR_UNAUTHORIZED;
	}

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	String real_root;
	if (!realpath_str(expected_root_global, real_root)) {
		r_err = vformat("cannot resolve root directory '%s'", expected_root_global);
		return ERR_CANT_OPEN;
	}

	String probe = candidate_global.get_base_dir();
	while (!probe.is_empty()) {
		struct stat st = {};
		if (::lstat(probe.utf8().get_data(), &st) == 0) {
			if (S_ISLNK(st.st_mode)) {
				r_err = vformat("symlink directory rejected in '%s'", p_raw);
				return ERR_UNAUTHORIZED;
			}
			String real_probe;
			if (!realpath_str(probe, real_probe) || !is_within_root(real_probe, real_root)) {
				r_err = vformat("path '%s' escapes allowed root", p_raw);
				return ERR_UNAUTHORIZED;
			}
			break;
		}
		String parent = probe.get_base_dir();
		if (parent == probe) {
			r_err = vformat("cannot validate ancestor directory for '%s'", p_raw);
			return ERR_UNAUTHORIZED;
		}
		probe = parent;
	}

	struct stat target_st = {};
	if (::lstat(candidate_global.utf8().get_data(), &target_st) == 0 && S_ISLNK(target_st.st_mode)) {
		r_err = vformat("symlink target rejected at '%s'", p_raw);
		return ERR_UNAUTHORIZED;
	}
#endif

	r_global_path = candidate_global;
	return OK;
}

Error AgentJournal::lookup_capture_path(const String &p_name, String &r_path, String &r_err) const {
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	const CharString name = p_name.utf8();
	if (p_name.contains("..") || std::memchr(name.get_data(), 0, name.length())) {
		r_err = "invalid capture filename";
		return ERR_INVALID_PARAMETER;
	}
	struct stat dir = {};
	if (::lstat(captures_dir.utf8().get_data(), &dir) != 0 || !S_ISDIR(dir.st_mode) ||
			uint64_t(dir.st_dev) != captures_device || uint64_t(dir.st_ino) != captures_inode) {
		r_err = "journal captures directory is missing or has been replaced";
		return ERR_UNAUTHORIZED;
	}
#endif
	// Reuse capture_frame's bare PNG filename and symlink checks.
	return resolve_path(p_name, AGENT_PATH_WRITE_CAPTURE, r_path, r_err);
}

Error AgentJournal::read_capture_png(const String &p_name, PackedByteArray &r_data, String &r_err) const {
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	String path;
	const Error err = lookup_capture_path(p_name, path, r_err);
	if (err != OK) {
		return err;
	}
	// Pin the original directory and the file so a rename or symlink swap
	// between validation and decoding cannot redirect this read.
	const int dir = ::open(captures_dir.utf8().get_data(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
	if (dir < 0) {
		r_err = "cannot open journal captures directory";
		return ERR_CANT_OPEN;
	}
	struct stat parent = {};
	const bool confined = ::fstat(dir, &parent) == 0 && uint64_t(parent.st_dev) == captures_device && uint64_t(parent.st_ino) == captures_inode;
	const int fd = confined ? ::openat(dir, path.get_file().utf8().get_data(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK) : -1;
	::close(dir);
	if (fd < 0) {
		r_err = "unknown capture artifact or unreadable PNG in journal captures/";
		return ERR_FILE_CANT_OPEN;
	}
	struct stat st = {};
	// Bound encoded bytes as well as the decoded pixel count (including PNG metadata).
	if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size < 33 || st.st_size > 128 * 1024 * 1024) {
		::close(fd);
		r_err = "capture must be a regular PNG file up to 128 MiB";
		return ERR_FILE_CORRUPT;
	}
	if (r_data.resize(st.st_size) != OK) {
		::close(fd);
		r_err = "cannot allocate capture buffer";
		return ERR_OUT_OF_MEMORY;
	}
	uint8_t *dst = r_data.ptrw();
	size_t remaining = st.st_size;
	while (remaining > 0) {
		const ssize_t n = ::read(fd, dst, remaining);
		if (n < 0 && errno == EINTR) {
			continue;
		}
		if (n <= 0) {
			::close(fd);
			r_err = "failed to read capture PNG";
			return ERR_FILE_CANT_READ;
		}
		dst += n;
		remaining -= n;
	}
	::close(fd);
	return OK;
#else
	r_err = "confined capture reads require Unix";
	return ERR_UNAVAILABLE;
#endif
}

namespace {

bool validate_bare_tape_filename(const String &p_raw, String &r_clean, String &r_err) {
	String raw = p_raw.strip_edges();
	if (raw.is_empty() || raw.length() > 128) {
		r_err = "tape name must be 1..128 characters ending in .gdtape";
		return false;
	}
	if (raw.begins_with(".") || raw.contains("/") || raw.contains("\\") || raw.contains(":") || raw.contains("..")) {
		r_err = vformat("tape name '%s' must be a bare filename.gdtape inside journal tapes/", p_raw);
		return false;
	}
	const CharString utf8 = raw.utf8();
	if (std::memchr(utf8.get_data(), 0, static_cast<size_t>(utf8.length())) != nullptr) {
		r_err = "tape name contains NUL byte";
		return false;
	}
	for (int i = 0; i < raw.length(); i++) {
		const char32_t c = raw[i];
		const bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
				(c >= '0' && c <= '9') || c == '_' || c == '-' || c == '.';
		if (!ok) {
			r_err = vformat("tape name '%s' contains disallowed character", p_raw);
			return false;
		}
	}
	if (!raw.to_lower().ends_with(".gdtape") || raw.length() <= 7) {
		r_err = vformat("tape name must end with .gdtape (got '%s')", raw);
		return false;
	}
	r_clean = raw;
	return true;
}

} // namespace

Error AgentJournal::write_tape_json(const String &p_name, const String &p_json, bool p_overwrite, String &r_path, String &r_sha256, String &r_err) const {
	if (!initialized) {
		r_err = "journal not initialized for tape storage";
		return ERR_UNCONFIGURED;
	}
	String clean_name;
	if (!validate_bare_tape_filename(p_name, clean_name, r_err)) {
		return ERR_UNAUTHORIZED;
	}
	const CharString payload = p_json.utf8();
	constexpr size_t MAX_TAPE_BYTES = 16 * 1024 * 1024;
	const size_t data_size = static_cast<size_t>(payload.length());
	if (data_size == 0 || data_size > MAX_TAPE_BYTES) {
		r_err = "serialized tape exceeds 16 MiB bound";
		return ERR_INVALID_PARAMETER;
	}
	const String digest = sha256_hex(reinterpret_cast<const uint8_t *>(payload.get_data()), data_size);
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	const int dir_fd = ::open(tapes_dir.utf8().get_data(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
	if (dir_fd < 0) {
		r_err = "cannot open journal tapes directory";
		return ERR_CANT_OPEN;
	}
	struct stat dir_st = {};
	if (::fstat(dir_fd, &dir_st) != 0 || !S_ISDIR(dir_st.st_mode) ||
			uint64_t(dir_st.st_dev) != tapes_device || uint64_t(dir_st.st_ino) != tapes_inode) {
		::close(dir_fd);
		r_err = "journal tapes directory is missing or has been replaced";
		return ERR_UNAUTHORIZED;
	}

	const uint64_t seq = g_tmp_seq.fetch_add(1, std::memory_order_relaxed);
	const String tmp_name = vformat(".tmp_%d_%d.gdtape", int64_t(::getpid()), int64_t(seq));
	const CharString tmp_utf8 = tmp_name.utf8();
	const CharString dst_utf8 = clean_name.utf8();

	const int fd = ::openat(dir_fd, tmp_utf8.get_data(), O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
	if (fd < 0) {
		const int e = errno;
		::close(dir_fd);
		r_err = vformat("failed to create atomic tape temp file (errno=%d)", e);
		return ERR_CANT_CREATE;
	}

	size_t written = 0;
	while (written < data_size) {
		const ssize_t n = ::write(fd, payload.get_data() + written, data_size - written);
		if (n < 0) {
			if (errno == EINTR) {
				continue;
			}
			const int e = errno;
			::close(fd);
			::unlinkat(dir_fd, tmp_utf8.get_data(), 0);
			::close(dir_fd);
			r_err = vformat("failed writing tape temp file (errno=%d)", e);
			return ERR_FILE_CANT_WRITE;
		}
		if (n == 0) {
			::close(fd);
			::unlinkat(dir_fd, tmp_utf8.get_data(), 0);
			::close(dir_fd);
			r_err = "zero-progress write on tape temp file";
			return ERR_FILE_CANT_WRITE;
		}
		written += static_cast<size_t>(n);
	}
	if (::fsync(fd) != 0) {
		const int e = errno;
		::close(fd);
		::unlinkat(dir_fd, tmp_utf8.get_data(), 0);
		::close(dir_fd);
		r_err = vformat("failed fsync on tape temp file (errno=%d)", e);
		return ERR_FILE_CANT_WRITE;
	}
	if (::close(fd) != 0) {
		const int e = errno;
		::unlinkat(dir_fd, tmp_utf8.get_data(), 0);
		::close(dir_fd);
		r_err = vformat("failed closing tape temp file (errno=%d)", e);
		return ERR_FILE_CANT_WRITE;
	}

	if (!p_overwrite) {
		bool published = false;
#if defined(__linux__) && defined(RENAME_NOREPLACE)
		if (::renameat2(dir_fd, tmp_utf8.get_data(), dir_fd, dst_utf8.get_data(), RENAME_NOREPLACE) == 0) {
			published = true;
		} else if (errno == EEXIST) {
			::unlinkat(dir_fd, tmp_utf8.get_data(), 0);
			::close(dir_fd);
			r_err = vformat("tape '%s' already exists (pass overwrite:true to replace)", clean_name);
			return ERR_ALREADY_EXISTS;
		} else if (errno != ENOSYS && errno != EINVAL && errno != EOPNOTSUPP) {
			const int e = errno;
			::unlinkat(dir_fd, tmp_utf8.get_data(), 0);
			::close(dir_fd);
			r_err = vformat("atomic tape publish failed (errno=%d)", e);
			return ERR_FILE_CANT_WRITE;
		}
#endif
		if (!published) {
			// Atomic no-overwrite fallback using linkat + unlinkat inside pinned dir_fd.
			if (::linkat(dir_fd, tmp_utf8.get_data(), dir_fd, dst_utf8.get_data(), 0) != 0) {
				const int e = errno;
				::unlinkat(dir_fd, tmp_utf8.get_data(), 0);
				::close(dir_fd);
				if (e == EEXIST) {
					r_err = vformat("tape '%s' already exists (pass overwrite:true to replace)", clean_name);
					return ERR_ALREADY_EXISTS;
				}
				r_err = vformat("atomic tape publish failed (errno=%d)", e);
				return ERR_FILE_CANT_WRITE;
			}
			if (::unlinkat(dir_fd, tmp_utf8.get_data(), 0) != 0) {
				const int e = errno;
				::close(dir_fd);
				r_err = vformat("tape published but temp cleanup failed (errno=%d)", e);
				return ERR_FILE_CANT_WRITE;
			}
		}
	} else {
		struct stat dst_st = {};
		if (::fstatat(dir_fd, dst_utf8.get_data(), &dst_st, AT_SYMLINK_NOFOLLOW) == 0 && S_ISLNK(dst_st.st_mode)) {
			::unlinkat(dir_fd, tmp_utf8.get_data(), 0);
			::close(dir_fd);
			r_err = vformat("refusing to overwrite symlink '%s'", clean_name);
			return ERR_UNAUTHORIZED;
		}
		if (::renameat(dir_fd, tmp_utf8.get_data(), dir_fd, dst_utf8.get_data()) != 0) {
			const int e = errno;
			::unlinkat(dir_fd, tmp_utf8.get_data(), 0);
			::close(dir_fd);
			r_err = vformat("atomic tape overwrite failed (errno=%d)", e);
			return ERR_FILE_CANT_WRITE;
		}
	}
	if (::fsync(dir_fd) != 0) {
		const int e = errno;
		::close(dir_fd);
		r_err = vformat("tape published but directory fsync failed (errno=%d)", e);
		return ERR_FILE_CANT_WRITE;
	}
	::close(dir_fd);
	r_path = tapes_dir.path_join(clean_name);
	r_sha256 = digest;
	return OK;
#else
	r_err = "confined tape storage requires Unix";
	return ERR_UNAVAILABLE;
#endif
}

Error AgentJournal::read_tape_json(const String &p_name, String &r_json, String &r_sha256, String &r_err) const {
	if (!initialized) {
		r_err = "journal not initialized for tape storage";
		return ERR_UNCONFIGURED;
	}
	String clean_name;
	if (!validate_bare_tape_filename(p_name, clean_name, r_err)) {
		return ERR_UNAUTHORIZED;
	}
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	const int dir_fd = ::open(tapes_dir.utf8().get_data(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
	if (dir_fd < 0) {
		r_err = "cannot open journal tapes directory";
		return ERR_CANT_OPEN;
	}
	struct stat dir_st = {};
	const bool confined = ::fstat(dir_fd, &dir_st) == 0 && S_ISDIR(dir_st.st_mode) &&
			uint64_t(dir_st.st_dev) == tapes_device && uint64_t(dir_st.st_ino) == tapes_inode;
	const int fd = confined ? ::openat(dir_fd, clean_name.utf8().get_data(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK) : -1;
	::close(dir_fd);
	if (!confined) {
		r_err = "journal tapes directory is missing or has been replaced";
		return ERR_UNAUTHORIZED;
	}
	if (fd < 0) {
		r_err = vformat("tape '%s' not found or unreadable in journal tapes/", clean_name);
		return ERR_FILE_NOT_FOUND;
	}
	struct stat st = {};
	constexpr off_t MAX_TAPE_BYTES = 16 * 1024 * 1024;
	if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size < 2 || st.st_size > MAX_TAPE_BYTES) {
		::close(fd);
		r_err = "tape must be a regular JSON file up to 16 MiB";
		return ERR_FILE_CORRUPT;
	}
	Vector<uint8_t> raw;
	if (raw.resize(static_cast<int>(st.st_size)) != OK) {
		::close(fd);
		r_err = "cannot allocate tape read buffer";
		return ERR_OUT_OF_MEMORY;
	}
	uint8_t *dst = raw.ptrw();
	size_t remaining = static_cast<size_t>(st.st_size);
	while (remaining > 0) {
		const ssize_t n = ::read(fd, dst, remaining);
		if (n < 0 && errno == EINTR) {
			continue;
		}
		if (n <= 0) {
			::close(fd);
			r_err = "failed reading tape file";
			return ERR_FILE_CANT_READ;
		}
		dst += n;
		remaining -= static_cast<size_t>(n);
	}
	::close(fd);
	if (std::memchr(raw.ptr(), 0, static_cast<size_t>(raw.size())) != nullptr) {
		r_err = "tape file contains NUL byte";
		return ERR_FILE_CORRUPT;
	}
	String text;
	if (text.append_utf8(reinterpret_cast<const char *>(raw.ptr()), raw.size()) != OK) {
		r_err = "tape file is not valid UTF-8";
		return ERR_FILE_CORRUPT;
	}
	r_json = text;
	r_sha256 = sha256_hex(raw.ptr(), static_cast<size_t>(raw.size()));
	return OK;
#else
	r_err = "confined tape storage requires Unix";
	return ERR_UNAVAILABLE;
#endif
}

namespace {

bool has_nul_byte(const String &p_s) {
	const CharString utf8 = p_s.utf8();
	return std::memchr(utf8.get_data(), 0, static_cast<size_t>(utf8.length())) != nullptr;
}

bool is_safe_bare_slug(const String &p_s, int p_max_len = 64) {
	if (p_s.is_empty() || p_s.length() > p_max_len) {
		return false;
	}
	for (int i = 0; i < p_s.length(); i++) {
		const char32_t c = p_s[i];
		const bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
				(c >= '0' && c <= '9') || c == '_' || c == '-';
		if (!ok) {
			return false;
		}
	}
	return true;
}

bool is_safe_bare_filename_simple(const String &p_s, int p_max_len = 128) {
	if (p_s.is_empty() || p_s.length() > p_max_len || p_s.begins_with(".") || has_nul_byte(p_s)) {
		return false;
	}
	if (p_s.contains("/") || p_s.contains("\\") || p_s.contains(":") || p_s.contains("..")) {
		return false;
	}
	for (int i = 0; i < p_s.length(); i++) {
		const char32_t c = p_s[i];
		const bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
				(c >= '0' && c <= '9') || c == '_' || c == '-' || c == '.';
		if (!ok) {
			return false;
		}
	}
	return true;
}

#if defined(WINDOWS_ENABLED)
String j_win32_strip_extended(const String &p_in) {
	String s = p_in.replace("/", "\\");
	if (s.begins_with("\\\\?\\UNC\\") || s.begins_with("\\\\?\\unc\\")) {
		return "\\\\" + s.substr(8);
	}
	if (s.begins_with("\\\\?\\")) {
		return s.substr(4);
	}
	return s;
}

String j_win32_normalize_abs(const String &p_in) {
	String s = j_win32_strip_extended(p_in).replace("/", "\\");
	String prefix;
	String rest;
	if (s.length() >= 3 && is_ascii_alphabet_char(s[0]) && s[1] == ':' && s[2] == '\\') {
		prefix = s.substr(0, 3);
		rest = s.substr(3);
	} else if (s.begins_with("\\\\")) {
		int s1 = s.find("\\", 2);
		if (s1 < 0) {
			return String();
		}
		int s2 = s.find("\\", s1 + 1);
		if (s2 < 0) {
			return s;
		}
		prefix = s.substr(0, s2 + 1);
		rest = s.substr(s2 + 1);
	} else {
		return String();
	}
	Vector<String> parts = rest.split("\\", false);
	Vector<String> clean;
	for (const String &part : parts) {
		if (part.is_empty() || part == ".") {
			continue;
		}
		if (part == "..") {
			if (clean.is_empty()) {
				return String();
			}
			clean.remove_at(clean.size() - 1);
			continue;
		}
		clean.push_back(part);
	}
	String out = prefix;
	for (int i = 0; i < clean.size(); i++) {
		if (i > 0) {
			out += "\\";
		}
		out += clean[i];
	}
	return out;
}

String j_win32_prepare_path(const String &p_in) {
	String norm = j_win32_normalize_abs(p_in);
	if (norm.is_empty()) {
		return String();
	}
	if (norm.begins_with("\\\\")) {
		return "\\\\?\\UNC\\" + norm.substr(2);
	}
	return "\\\\?\\" + norm;
}

bool j_win32_is_name_surrogate(const String &p_in, bool &r_is_link);

bool j_win32_write_bytes_atomic(const String &p_global_path, const uint8_t *p_data, size_t p_size, String &r_err) {
	const String dst_w = j_win32_prepare_path(p_global_path);
	if (dst_w.is_empty()) {
		r_err = vformat("invalid Win32 path '%s'", p_global_path);
		return false;
	}
	const uint64_t seq = g_tmp_seq.fetch_add(1, std::memory_order_relaxed);
	const String tmp_path = p_global_path + vformat(".tmp.%d.%d", int64_t(::GetCurrentProcessId()), int64_t(seq));
	const String tmp_w = j_win32_prepare_path(tmp_path);
	const Char16String tmp16 = tmp_w.utf16();
	const Char16String dst16 = dst_w.utf16();
	const DWORD dst_attrs = ::GetFileAttributesW(reinterpret_cast<LPCWSTR>(dst16.get_data()));
	if (dst_attrs != INVALID_FILE_ATTRIBUTES) {
		bool is_link = false;
		if (!j_win32_is_name_surrogate(p_global_path, is_link) || is_link) {
			r_err = vformat("refusing to overwrite reparse point '%s'", p_global_path);
			return false;
		}
	} else {
		const DWORD ge = ::GetLastError();
		if (ge != ERROR_FILE_NOT_FOUND) {
			bool is_link = false;
			if (!j_win32_is_name_surrogate(p_global_path, is_link) || is_link) {
				r_err = vformat("cannot verify destination '%s' is not a reparse point (winerr=%d)", p_global_path, int64_t(ge));
				return false;
			}
		}
	}
	HANDLE h = ::CreateFileW(reinterpret_cast<LPCWSTR>(tmp16.get_data()), GENERIC_WRITE, 0, nullptr,
			CREATE_NEW, FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
	if (h == INVALID_HANDLE_VALUE) {
		r_err = vformat("failed creating atomic temp file '%s' (winerr=%d)", tmp_path, int64_t(::GetLastError()));
		return false;
	}
	size_t written_total = 0;
	while (written_total < p_size) {
		const DWORD chunk = static_cast<DWORD>(MIN<size_t>(p_size - written_total, 16 * 1024 * 1024));
		DWORD did = 0;
		if (!::WriteFile(h, p_data + written_total, chunk, &did, nullptr) || did == 0) {
			const DWORD e = ::GetLastError();
			::CloseHandle(h);
			::DeleteFileW(reinterpret_cast<LPCWSTR>(tmp16.get_data()));
			r_err = vformat("WriteFile failed for '%s' (winerr=%d)", tmp_path, int64_t(e));
			return false;
		}
		written_total += size_t(did);
	}
	if (!::FlushFileBuffers(h)) {
		const DWORD e = ::GetLastError();
		::CloseHandle(h);
		::DeleteFileW(reinterpret_cast<LPCWSTR>(tmp16.get_data()));
		r_err = vformat("FlushFileBuffers failed for '%s' (winerr=%d)", tmp_path, int64_t(e));
		return false;
	}
	::CloseHandle(h);
	if (!::MoveFileExW(reinterpret_cast<LPCWSTR>(tmp16.get_data()), reinterpret_cast<LPCWSTR>(dst16.get_data()), MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)) {
		const DWORD e = ::GetLastError();
		::DeleteFileW(reinterpret_cast<LPCWSTR>(tmp16.get_data()));
		r_err = vformat("MoveFileExW failed for '%s' (winerr=%d)", p_global_path, int64_t(e));
		return false;
	}
	return true;
}

bool j_win32_realpath(const String &p_in, String &r_out) {
	const String wp = j_win32_prepare_path(p_in);
	const Char16String w16 = wp.utf16();
	HANDLE h = ::CreateFileW(reinterpret_cast<LPCWSTR>(w16.get_data()), 0,
			FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
			OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, nullptr);
	if (h == INVALID_HANDLE_VALUE) {
		return false;
	}
	DWORD len = ::GetFinalPathNameByHandleW(h, nullptr, 0, FILE_NAME_NORMALIZED);
	if (len == 0) {
		::CloseHandle(h);
		return false;
	}
	Vector<wchar_t> buf;
	buf.resize(static_cast<int>(len) + 1);
	DWORD got = ::GetFinalPathNameByHandleW(h, buf.ptrw(), static_cast<DWORD>(buf.size()), FILE_NAME_NORMALIZED);
	::CloseHandle(h);
	if (got == 0 || got >= static_cast<DWORD>(buf.size())) {
		return false;
	}
	r_out = j_win32_strip_extended(String::utf16(reinterpret_cast<const char16_t *>(buf.ptr()))).replace("\\", "/");
	while (r_out.length() > 3 && r_out.ends_with("/")) {
		r_out = r_out.substr(0, r_out.length() - 1);
	}
	return true;
}

bool j_win32_is_name_surrogate(const String &p_in, bool &r_is_link) {
	r_is_link = false;
	const String wp = j_win32_prepare_path(p_in);
	const Char16String w16 = wp.utf16();
	HANDLE h = ::CreateFileW(reinterpret_cast<LPCWSTR>(w16.get_data()), 0,
			FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
			OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
	if (h == INVALID_HANDLE_VALUE) {
		return false;
	}
	FILE_ATTRIBUTE_TAG_INFO info = {};
	const BOOL ok = ::GetFileInformationByHandleEx(h, FileAttributeTagInfo, &info, sizeof(info));
	::CloseHandle(h);
	if (!ok) {
		return false;
	}
	if ((info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
		r_is_link = (IsReparseTagNameSurrogate(info.ReparseTag) != 0);
	}
	return true;
}

bool j_win32_is_within_root(const String &p_cand, const String &p_root) {
	if (p_root.is_empty()) {
		return false;
	}
	String c = p_cand.replace("\\", "/").to_lower();
	String r = p_root.replace("\\", "/").to_lower();
	while (c.length() > 3 && c.ends_with("/")) {
		c = c.substr(0, c.length() - 1);
	}
	while (r.length() > 3 && r.ends_with("/")) {
		r = r.substr(0, r.length() - 1);
	}
	if (c == r) {
		return true;
	}
	const String prefix = r.ends_with("/") ? r : (r + "/");
	return c.begins_with(prefix);
}

bool j_win32_has_trailing_dot_or_space(const String &p_tail) {
	const Vector<String> segs = p_tail.replace("\\", "/").split("/", false);
	for (const String &seg : segs) {
		if (seg != "." && seg != ".." && (seg.ends_with(".") || seg.ends_with(" "))) {
			return true;
		}
	}
	return false;
}
#endif

} // namespace

Error AgentJournal::resolve_confined_res_file(const String &p_raw, String &r_res_path, String &r_global_path, String &r_err) const {
	r_res_path = String();
	r_global_path = String();
	if (has_nul_byte(p_raw)) {
		r_err = "path contains NUL byte";
		return ERR_UNAUTHORIZED;
	}
	String raw = p_raw.strip_edges();
	if (raw.is_empty()) {
		r_err = "empty res:// path";
		return ERR_INVALID_PARAMETER;
	}
	if (raw.begins_with("uid://")) {
		ResourceUID::ID uid = ResourceUID::get_singleton()->text_to_id(raw);
		if (uid == ResourceUID::INVALID_ID || !ResourceUID::get_singleton()->has_id(uid)) {
			r_err = vformat("unresolvable uid '%s'", raw);
			return ERR_FILE_NOT_FOUND;
		}
		raw = ResourceUID::get_singleton()->get_id_path(uid);
		if (has_nul_byte(raw)) {
			r_err = "resolved uid path contains NUL byte";
			return ERR_UNAUTHORIZED;
		}
	}
	raw = raw.replace("\\", "/");
	if (!raw.begins_with("res://")) {
		r_err = vformat("asset_reload path must be under res:// (got '%s')", p_raw);
		return ERR_UNAUTHORIZED;
	}
	if (has_dotdot_segment(raw)) {
		r_err = vformat("path traversal '..' rejected in '%s'", p_raw);
		return ERR_UNAUTHORIZED;
	}
	const String tail = raw.trim_prefix("res://");
	if (tail.is_empty() || tail.ends_with("/")) {
		r_err = vformat("asset_reload path must refer to a file under res:// (got '%s')", p_raw);
		return ERR_INVALID_PARAMETER;
	}
#if defined(WINDOWS_ENABLED)
	if (tail.contains(":") || j_win32_has_trailing_dot_or_space(tail)) {
		r_err = vformat("disallowed Windows path syntax in '%s'", p_raw);
		return ERR_UNAUTHORIZED;
	}
#endif
	const String root_global = ProjectSettings::get_singleton()->globalize_path("res://");
	const String cand_global = ProjectSettings::get_singleton()->globalize_path(raw);

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	String real_root;
	if (!realpath_str(root_global, real_root)) {
		r_err = "cannot resolve res:// project root";
		return ERR_CANT_OPEN;
	}
	struct stat st = {};
	if (::lstat(cand_global.utf8().get_data(), &st) != 0) {
		r_err = vformat("file not found under res://: '%s'", raw);
		return ERR_FILE_NOT_FOUND;
	}
	if (S_ISLNK(st.st_mode)) {
		r_err = vformat("symlink file rejected: '%s'", raw);
		return ERR_UNAUTHORIZED;
	}
	if (!S_ISREG(st.st_mode)) {
		r_err = vformat("target is not a regular file: '%s'", raw);
		return ERR_INVALID_PARAMETER;
	}
	String real_cand;
	if (!realpath_str(cand_global, real_cand) || !is_within_root(real_cand, real_root)) {
		r_err = vformat("path escapes res:// root: '%s'", raw);
		return ERR_UNAUTHORIZED;
	}
	// Walk every ancestor strictly between target and root to reject symlink dirs.
	String norm_root_global = root_global.replace("\\", "/");
	while (norm_root_global.length() > 1 && norm_root_global.ends_with("/")) {
		norm_root_global = norm_root_global.substr(0, norm_root_global.length() - 1);
	}
	String probe = cand_global.get_base_dir();
	while (!probe.is_empty()) {
		if (probe == norm_root_global) {
			break;
		}
		struct stat ast = {};
		if (::lstat(probe.utf8().get_data(), &ast) != 0) {
			r_err = vformat("cannot inspect ancestor directory for '%s'", raw);
			return ERR_UNAUTHORIZED;
		}
		if (S_ISLNK(ast.st_mode)) {
			r_err = vformat("symlink ancestor directory rejected in '%s'", raw);
			return ERR_UNAUTHORIZED;
		}
		String rprobe;
		if (!realpath_str(probe, rprobe) || !is_within_root(rprobe, real_root)) {
			r_err = vformat("ancestor escapes res:// root in '%s'", raw);
			return ERR_UNAUTHORIZED;
		}
		if (rprobe == real_root) {
			break;
		}
		String parent = probe.get_base_dir();
		if (parent == probe) {
			r_err = vformat("ancestor walk did not reach res:// root for '%s'", raw);
			return ERR_UNAUTHORIZED;
		}
		probe = parent;
	}
	r_res_path = raw;
	r_global_path = real_cand;
	return OK;
#elif defined(WINDOWS_ENABLED)
	String real_root;
	if (!j_win32_realpath(root_global, real_root)) {
		r_err = "cannot resolve res:// project root";
		return ERR_CANT_OPEN;
	}
	const String wcand = j_win32_prepare_path(cand_global);
	const Char16String w16 = wcand.utf16();
	const DWORD attrs = ::GetFileAttributesW(reinterpret_cast<LPCWSTR>(w16.get_data()));
	if (attrs == INVALID_FILE_ATTRIBUTES) {
		r_err = vformat("file not found under res://: '%s'", raw);
		return ERR_FILE_NOT_FOUND;
	}
	if ((attrs & FILE_ATTRIBUTE_DIRECTORY) != 0) {
		r_err = vformat("target is not a regular file: '%s'", raw);
		return ERR_INVALID_PARAMETER;
	}
	bool is_link = false;
	if (!j_win32_is_name_surrogate(cand_global, is_link) || is_link) {
		r_err = vformat("reparse point / symlink rejected: '%s'", raw);
		return ERR_UNAUTHORIZED;
	}
	String real_cand;
	if (!j_win32_realpath(cand_global, real_cand) || !j_win32_is_within_root(real_cand, real_root)) {
		r_err = vformat("path escapes res:// root: '%s'", raw);
		return ERR_UNAUTHORIZED;
	}
	String norm_root_global = root_global.replace("\\", "/");
	while (norm_root_global.length() > 3 && norm_root_global.ends_with("/")) {
		norm_root_global = norm_root_global.substr(0, norm_root_global.length() - 1);
	}
	String probe = cand_global.replace("\\", "/").get_base_dir();
	while (!probe.is_empty()) {
		if (probe.to_lower() == norm_root_global.to_lower()) {
			break;
		}
		if (!j_win32_is_name_surrogate(probe, is_link) || is_link) {
			r_err = vformat("reparse point / symlink ancestor rejected in '%s'", raw);
			return ERR_UNAUTHORIZED;
		}
		String rprobe;
		if (!j_win32_realpath(probe, rprobe) || !j_win32_is_within_root(rprobe, real_root)) {
			r_err = vformat("ancestor escapes res:// root in '%s'", raw);
			return ERR_UNAUTHORIZED;
		}
		if (rprobe.to_lower() == real_root.to_lower()) {
			break;
		}
		String parent = probe.get_base_dir();
		if (parent == probe) {
			r_err = vformat("ancestor walk did not reach res:// root for '%s'", raw);
			return ERR_UNAUTHORIZED;
		}
		probe = parent;
	}
	r_res_path = raw;
	r_global_path = real_cand;
	return OK;
#else
	r_err = "confined res:// validation unsupported on this platform";
	return ERR_UNAVAILABLE;
#endif
}

static Error ensure_dir_empty_strict(const String &p_dir_path, const String &p_label, String &r_err) {
	Ref<DirAccess> chk = DirAccess::open(p_dir_path);
	if (chk.is_null()) {
		r_err = vformat("cannot inspect sweep output directory '%s' for emptiness", p_label);
		return ERR_CANT_OPEN;
	}
	if (const Error lerr = chk->list_dir_begin(); lerr != OK) {
		r_err = vformat("cannot enumerate sweep output directory '%s' (err=%d)", p_label, int(lerr));
		return lerr;
	}
	String ent = chk->get_next();
	while (!ent.is_empty() && (ent == "." || ent == "..")) {
		ent = chk->get_next();
	}
	chk->list_dir_end();
	if (!ent.is_empty()) {
		r_err = vformat("sweep output directory '%s' already exists and is non-empty (choose a new dir or omit 'dir')", p_label);
		return ERR_ALREADY_EXISTS;
	}
	return OK;
}

Error AgentJournal::resolve_and_create_sweep_dir(const String &p_raw_dir, String &r_global_dir, String &r_display_dir, uint64_t &r_dev, uint64_t &r_ino, String &r_err) const {
	r_global_dir = String();
	r_display_dir = String();
	r_dev = 0;
	r_ino = 0;

	if (!initialized) {
		r_err = "journal not initialized for orbit_sweep output";
		return ERR_UNCONFIGURED;
	}
	if (has_nul_byte(p_raw_dir)) {
		r_err = "sweep dir contains NUL byte";
		return ERR_UNAUTHORIZED;
	}
	String raw = p_raw_dir.strip_edges();
	if (raw.is_empty()) {
		const uint64_t seq = g_tmp_seq.fetch_add(1, std::memory_order_relaxed);
		const uint64_t frame = Engine::get_singleton() ? Engine::get_singleton()->get_process_frames() : 0;
		raw = vformat("sweep_%06d_%d", int64_t(frame), int64_t(seq));
	}

	const bool is_user = raw.begins_with("user://");
	if (is_user) {
		raw = raw.replace("\\", "/");
		while (raw.length() > 7 && raw.ends_with("/")) {
			raw = raw.substr(0, raw.length() - 1);
		}
		const String tail = raw.trim_prefix("user://");
		if (tail.is_empty() || has_dotdot_segment(tail) || tail.contains(":")) {
			r_err = vformat("sweep dir '%s' must be a safe subdirectory under user://", p_raw_dir);
			return ERR_UNAUTHORIZED;
		}
		const Vector<String> segs = tail.split("/", false);
		if (segs.is_empty()) {
			r_err = vformat("sweep dir '%s' must specify a subdirectory under user://", p_raw_dir);
			return ERR_UNAUTHORIZED;
		}
		for (const String &seg : segs) {
			if (seg == "." || seg == ".." || seg.contains("\\") || seg.contains(":")) {
				r_err = vformat("invalid path segment in sweep dir '%s'", p_raw_dir);
				return ERR_UNAUTHORIZED;
			}
#if defined(WINDOWS_ENABLED)
			if (seg.ends_with(".") || seg.ends_with(" ")) {
				r_err = vformat("invalid trailing dot/space segment in sweep dir '%s'", p_raw_dir);
				return ERR_UNAUTHORIZED;
			}
#endif
		}
		String user_root_global = ProjectSettings::get_singleton()->globalize_path("user://");
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
		while (user_root_global.length() > 1 && user_root_global.ends_with("/")) {
			user_root_global = user_root_global.substr(0, user_root_global.length() - 1);
		}
		// Never chmod an existing user:// app-data root; only verify it is a real user-owned dir.
		struct stat ur_st = {};
		if (::lstat(user_root_global.utf8().get_data(), &ur_st) != 0) {
			if (errno != ENOENT) {
				r_err = vformat("lstat failed for user:// root '%s' (errno=%d)", user_root_global, errno);
				return ERR_UNAUTHORIZED;
			}
			Ref<DirAccess> da = DirAccess::create(DirAccess::ACCESS_FILESYSTEM);
			if (da.is_null() || da->make_dir_recursive(user_root_global) != OK) {
				r_err = vformat("failed creating user:// root '%s'", user_root_global);
				return ERR_CANT_CREATE;
			}
			::chmod(user_root_global.utf8().get_data(), 0700);
			if (::lstat(user_root_global.utf8().get_data(), &ur_st) != 0) {
				r_err = vformat("lstat failed after creating user:// root '%s'", user_root_global);
				return ERR_CANT_OPEN;
			}
		}
		if (!S_ISDIR(ur_st.st_mode) || S_ISLNK(ur_st.st_mode) || ur_st.st_uid != ::getuid()) {
			r_err = vformat("user:// root '%s' must be a real user-owned directory (not a symlink)", user_root_global);
			return ERR_UNAUTHORIZED;
		}
		String real_user_root;
		if (!realpath_str(user_root_global, real_user_root)) {
			r_err = "cannot resolve user:// root directory";
			return ERR_CANT_OPEN;
		}
		String cur = real_user_root;
		for (const String &seg : segs) {
			cur = cur.path_join(seg);
			struct stat st = {};
			if (::lstat(cur.utf8().get_data(), &st) == 0) {
				if (S_ISLNK(st.st_mode) || !S_ISDIR(st.st_mode)) {
					r_err = vformat("sweep dir segment '%s' is a symlink or non-directory", cur);
					return ERR_UNAUTHORIZED;
				}
			} else if (errno == ENOENT) {
				if (::mkdir(cur.utf8().get_data(), 0700) != 0) {
					r_err = vformat("failed creating sweep subdir '%s' (errno=%d)", cur, errno);
					return ERR_CANT_CREATE;
				}
			} else {
				r_err = vformat("lstat failed on sweep subdir '%s' (errno=%d)", cur, errno);
				return ERR_UNAUTHORIZED;
			}
			String real_cur;
			if (!realpath_str(cur, real_cur) || !is_within_root(real_cur, real_user_root)) {
				r_err = vformat("sweep dir escapes user:// root: '%s'", p_raw_dir);
				return ERR_UNAUTHORIZED;
			}
			cur = real_cur;
		}
		struct stat final_st = {};
		if (::lstat(cur.utf8().get_data(), &final_st) != 0 || !S_ISDIR(final_st.st_mode) || S_ISLNK(final_st.st_mode)) {
			r_err = vformat("final sweep dir validation failed for '%s'", cur);
			return ERR_UNAUTHORIZED;
		}
		if (const Error emp_err = ensure_dir_empty_strict(cur, p_raw_dir, r_err); emp_err != OK) {
			return emp_err;
		}
		r_global_dir = cur;
		r_display_dir = raw;
		r_dev = uint64_t(final_st.st_dev);
		r_ino = uint64_t(final_st.st_ino);
		return OK;
#elif defined(WINDOWS_ENABLED)
		Ref<DirAccess> da = DirAccess::create(DirAccess::ACCESS_FILESYSTEM);
		if (da.is_null()) {
			r_err = "cannot create filesystem DirAccess";
			return ERR_CANT_CREATE;
		}
		if (!da->dir_exists(user_root_global) && da->make_dir_recursive(user_root_global) != OK) {
			r_err = "cannot create user:// root directory";
			return ERR_CANT_CREATE;
		}
		String real_user_root;
		if (!j_win32_realpath(user_root_global, real_user_root)) {
			r_err = "cannot resolve user:// root directory";
			return ERR_CANT_OPEN;
		}
		String cur = real_user_root;
		for (const String &seg : segs) {
			cur = cur.path_join(seg);
			const String wp = j_win32_prepare_path(cur);
			const Char16String w16 = wp.utf16();
			DWORD attrs = ::GetFileAttributesW(reinterpret_cast<LPCWSTR>(w16.get_data()));
			if (attrs == INVALID_FILE_ATTRIBUTES) {
				if (da->make_dir(cur) != OK) {
					r_err = vformat("failed creating sweep subdir '%s'", cur);
					return ERR_CANT_CREATE;
				}
			} else {
				if ((attrs & FILE_ATTRIBUTE_DIRECTORY) == 0) {
					r_err = vformat("sweep dir segment '%s' is not a directory", cur);
					return ERR_UNAUTHORIZED;
				}
				bool is_link = false;
				if (!j_win32_is_name_surrogate(cur, is_link) || is_link) {
					r_err = vformat("reparse point / symlink rejected in sweep dir '%s'", cur);
					return ERR_UNAUTHORIZED;
				}
			}
			String real_cur;
			if (!j_win32_realpath(cur, real_cur) || !j_win32_is_within_root(real_cur, real_user_root)) {
				r_err = vformat("sweep dir escapes user:// root: '%s'", p_raw_dir);
				return ERR_UNAUTHORIZED;
			}
			cur = real_cur;
		}
		if (const Error emp_err = ensure_dir_empty_strict(cur, p_raw_dir, r_err); emp_err != OK) {
			return emp_err;
		}
		r_global_dir = cur;
		r_display_dir = raw;
		return OK;
#else
		r_err = "confined sweep dir requires Unix or Windows";
		return ERR_UNAVAILABLE;
#endif
	}

	// Bare slug inside <journal>/captures/<slug>/
	if (!is_safe_bare_slug(raw, 64)) {
		r_err = vformat("sweep dir '%s' must be a bare [A-Za-z0-9_-] slug (<=64 chars) or confined user:// subdir", p_raw_dir);
		return ERR_UNAUTHORIZED;
	}
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	struct stat cap_st = {};
	if (::lstat(captures_dir.utf8().get_data(), &cap_st) != 0 || !S_ISDIR(cap_st.st_mode) ||
			uint64_t(cap_st.st_dev) != captures_device || uint64_t(cap_st.st_ino) != captures_inode) {
		r_err = "journal captures directory is missing or has been replaced";
		return ERR_UNAUTHORIZED;
	}
	const int cap_fd = ::open(captures_dir.utf8().get_data(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
	if (cap_fd < 0) {
		r_err = "cannot open journal captures directory";
		return ERR_CANT_OPEN;
	}
	struct stat cap_fst = {};
	if (::fstat(cap_fd, &cap_fst) != 0 || uint64_t(cap_fst.st_dev) != captures_device || uint64_t(cap_fst.st_ino) != captures_inode) {
		::close(cap_fd);
		r_err = "journal captures directory identity mismatch";
		return ERR_UNAUTHORIZED;
	}
	const CharString slug_u8 = raw.utf8();
	if (::mkdirat(cap_fd, slug_u8.get_data(), 0700) != 0 && errno != EEXIST) {
		const int e = errno;
		::close(cap_fd);
		r_err = vformat("failed creating sweep directory '%s' (errno=%d)", raw, e);
		return ERR_CANT_CREATE;
	}
	struct stat sub_st = {};
	if (::fstatat(cap_fd, slug_u8.get_data(), &sub_st, AT_SYMLINK_NOFOLLOW) != 0 || !S_ISDIR(sub_st.st_mode) || S_ISLNK(sub_st.st_mode)) {
		::close(cap_fd);
		r_err = vformat("sweep target '%s' is a symlink or non-directory", raw);
		return ERR_UNAUTHORIZED;
	}
	::close(cap_fd);
	const String target_dir = captures_dir.path_join(raw);
	if (const Error emp_err = ensure_dir_empty_strict(target_dir, raw, r_err); emp_err != OK) {
		return emp_err;
	}
	r_global_dir = target_dir;
	r_display_dir = r_global_dir;
	r_dev = uint64_t(sub_st.st_dev);
	r_ino = uint64_t(sub_st.st_ino);
	return OK;
#elif defined(WINDOWS_ENABLED)
	const String target = captures_dir.path_join(raw);
	Ref<DirAccess> da = DirAccess::create(DirAccess::ACCESS_FILESYSTEM);
	if (da.is_null()) {
		r_err = "cannot create filesystem DirAccess";
		return ERR_CANT_CREATE;
	}
	const String wp = j_win32_prepare_path(target);
	const Char16String w16 = wp.utf16();
	DWORD attrs = ::GetFileAttributesW(reinterpret_cast<LPCWSTR>(w16.get_data()));
	if (attrs == INVALID_FILE_ATTRIBUTES) {
		if (da->make_dir(target) != OK) {
			r_err = vformat("failed creating sweep directory '%s'", raw);
			return ERR_CANT_CREATE;
		}
	} else {
		if ((attrs & FILE_ATTRIBUTE_DIRECTORY) == 0) {
			r_err = vformat("sweep target '%s' is not a directory", raw);
			return ERR_UNAUTHORIZED;
		}
		bool is_link = false;
		if (!j_win32_is_name_surrogate(target, is_link) || is_link) {
			r_err = vformat("reparse point / symlink rejected at sweep dir '%s'", raw);
			return ERR_UNAUTHORIZED;
		}
	}
	if (const Error emp_err = ensure_dir_empty_strict(target, raw, r_err); emp_err != OK) {
		return emp_err;
	}
	r_global_dir = target;
	r_display_dir = target;
	return OK;
#else
	r_err = "confined sweep dir requires Unix or Windows";
	return ERR_UNAVAILABLE;
#endif
}

Error AgentJournal::write_bytes_in_pinned_dir(const String &p_dir_path, uint64_t p_expected_dev, uint64_t p_expected_ino, const String &p_bare_filename, const uint8_t *p_data, size_t p_size, String &r_err, uint32_t p_mode) {
	if (!is_safe_bare_filename_simple(p_bare_filename, 128)) {
		r_err = vformat("invalid bare output filename '%s'", p_bare_filename);
		return ERR_UNAUTHORIZED;
	}
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	const int dir_fd = ::open(p_dir_path.utf8().get_data(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
	if (dir_fd < 0) {
		r_err = vformat("cannot open pinned sweep dir '%s'", p_dir_path);
		return ERR_CANT_OPEN;
	}
	struct stat dir_st = {};
	if (::fstat(dir_fd, &dir_st) != 0 || !S_ISDIR(dir_st.st_mode) ||
			uint64_t(dir_st.st_dev) != p_expected_dev || uint64_t(dir_st.st_ino) != p_expected_ino) {
		::close(dir_fd);
		r_err = "sweep output directory was replaced during capture";
		return ERR_UNAUTHORIZED;
	}
	const uint64_t seq = g_tmp_seq.fetch_add(1, std::memory_order_relaxed);
	const String tmp_name = vformat(".tmp_%d_%d", int64_t(::getpid()), int64_t(seq));
	const CharString tmp_u8 = tmp_name.utf8();
	const CharString dst_u8 = p_bare_filename.utf8();
	const int fd = ::openat(dir_fd, tmp_u8.get_data(), O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, static_cast<mode_t>(p_mode));
	if (fd < 0) {
		const int e = errno;
		::close(dir_fd);
		r_err = vformat("failed creating temp output file (errno=%d)", e);
		return ERR_CANT_CREATE;
	}
	size_t written = 0;
	while (written < p_size) {
		const ssize_t n = ::write(fd, p_data + written, p_size - written);
		if (n < 0) {
			if (errno == EINTR) {
				continue;
			}
			const int e = errno;
			::close(fd);
			::unlinkat(dir_fd, tmp_u8.get_data(), 0);
			::close(dir_fd);
			r_err = vformat("failed writing '%s' (errno=%d)", p_bare_filename, e);
			return ERR_FILE_CANT_WRITE;
		}
		if (n == 0) {
			::close(fd);
			::unlinkat(dir_fd, tmp_u8.get_data(), 0);
			::close(dir_fd);
			r_err = vformat("zero-progress write on '%s'", p_bare_filename);
			return ERR_FILE_CANT_WRITE;
		}
		written += static_cast<size_t>(n);
	}
	if (::fsync(fd) != 0) {
		const int e = errno;
		::close(fd);
		::unlinkat(dir_fd, tmp_u8.get_data(), 0);
		::close(dir_fd);
		r_err = vformat("fsync failed on '%s' (errno=%d)", p_bare_filename, e);
		return ERR_FILE_CANT_WRITE;
	}
	::close(fd);
	struct stat dst_st = {};
	if (::fstatat(dir_fd, dst_u8.get_data(), &dst_st, AT_SYMLINK_NOFOLLOW) == 0 && S_ISLNK(dst_st.st_mode)) {
		::unlinkat(dir_fd, tmp_u8.get_data(), 0);
		::close(dir_fd);
		r_err = vformat("refusing to overwrite symlink '%s'", p_bare_filename);
		return ERR_UNAUTHORIZED;
	}
	if (::renameat(dir_fd, tmp_u8.get_data(), dir_fd, dst_u8.get_data()) != 0) {
		const int e = errno;
		::unlinkat(dir_fd, tmp_u8.get_data(), 0);
		::close(dir_fd);
		r_err = vformat("atomic rename failed for '%s' (errno=%d)", p_bare_filename, e);
		return ERR_FILE_CANT_WRITE;
	}
	if (::fsync(dir_fd) != 0) {
		const int e = errno;
		::close(dir_fd);
		r_err = vformat("directory fsync failed for '%s' (errno=%d)", p_dir_path, e);
		return ERR_FILE_CANT_WRITE;
	}
	::close(dir_fd);
	return OK;
#elif defined(WINDOWS_ENABLED)
	(void)p_expected_dev;
	(void)p_expected_ino;
	bool is_link = false;
	if (!j_win32_is_name_surrogate(p_dir_path, is_link) || is_link) {
		r_err = vformat("sweep output directory is a reparse point or inaccessible: '%s'", p_dir_path);
		return ERR_UNAUTHORIZED;
	}
	const String dst_path = p_dir_path.path_join(p_bare_filename);
	const String dst_w = j_win32_prepare_path(dst_path);
	const Char16String dst16 = dst_w.utf16();
	if (dst_w.is_empty()) {
		r_err = vformat("invalid sweep output filename '%s'", p_bare_filename);
		return ERR_UNAUTHORIZED;
	}
	// Check reparse status unconditionally so dangling symlinks cannot bypass FileAccess::exists().
	const DWORD dst_attrs = ::GetFileAttributesW(reinterpret_cast<LPCWSTR>(dst16.get_data()));
	if (dst_attrs != INVALID_FILE_ATTRIBUTES) {
		bool file_link = false;
		if (!j_win32_is_name_surrogate(dst_path, file_link) || file_link) {
			r_err = vformat("refusing to overwrite reparse point '%s'", p_bare_filename);
			return ERR_UNAUTHORIZED;
		}
	} else {
		const DWORD ge = ::GetLastError();
		if (ge != ERROR_FILE_NOT_FOUND) {
			bool file_link = false;
			if (!j_win32_is_name_surrogate(dst_path, file_link) || file_link) {
				r_err = vformat("cannot verify sweep output '%s' is not a reparse point (winerr=%d)", p_bare_filename, int64_t(ge));
				return ERR_UNAUTHORIZED;
			}
		}
	}
	return j_win32_write_bytes_atomic(dst_path, p_data, p_size, r_err) ? OK : ERR_FILE_CANT_WRITE;
#else
	(void)p_expected_dev;
	(void)p_expected_ino;
	return write_bytes_atomic(p_dir_path.path_join(p_bare_filename), p_data, p_size, r_err, p_mode);
#endif
}

bool AgentJournal::has_snapshot(const String &p_snapshot_id, String *r_sha256, uint64_t *r_steps_since_load) const {
	if (!initialized || !is_valid_opaque_id(p_snapshot_id)) {
		return false;
	}
	for (int i = snapshots.size() - 1; i >= 0; i--) {
		if (snapshots[i].snapshot_id == p_snapshot_id) {
			if (r_sha256) {
				*r_sha256 = snapshots[i].sha256;
			}
			if (r_steps_since_load) {
				*r_steps_since_load = snapshots[i].steps_since_load;
			}
			return true;
		}
	}
	return false;
}

Error AgentJournal::log_mutation(const String &p_op, const Dictionary &p_details) {
	Dictionary entry = p_details.duplicate(false);
	entry["op"] = p_op;
	entry["frame"] = int64_t(Engine::get_singleton() ? Engine::get_singleton()->get_process_frames() : 0);
	entry["sim_ticks_usec"] = int64_t(Engine::get_singleton() ? Engine::get_singleton()->get_sim_clock_ticks_usec() : 0);
	return append_journal_entry(entry);
}

Error AgentJournal::snapshot_create(SceneTree *p_tree, const String &p_label, uint64_t p_steps_since_load, uint64_t p_physics_steps_since_load, bool p_physics_query_sync_pending, Dictionary &r_out, String &r_err) {
	if (!initialized) {
		r_err = "journal not initialized";
		return ERR_UNCONFIGURED;
	}
	if (!p_tree) {
		r_err = "no active SceneTree";
		return ERR_UNCONFIGURED;
	}
	if (p_tree->is_scene_change_pending() || !p_tree->get_current_scene()) {
		r_err = "scene_change_pending: no active current_scene";
		return ERR_BUSY;
	}
	Node *cur = p_tree->get_current_scene();

	int total_nodes = 0;
	int unowned_skipped = 0;
	count_subtree_ownership(cur, cur, total_nodes, unowned_skipped);

	Ref<PackedScene> packed;
	packed.instantiate();
	Error pack_err = OK;
	String phys_json;
	{
		AgentRenderInspect::ScopedRestoreDebugDraw dd_guard;
		ReadOnlyPhysicsStateCapture phys_cap(cur, p_physics_query_sync_pending);
		phys_json = phys_cap.to_json_if_nonempty();
		pack_err = packed->pack(cur);
	}
	if (pack_err != OK) {
		r_err = vformat("PackedScene::pack failed (err=%d)", pack_err);
		return pack_err;
	}

	uint64_t next_id = seq_counter + 1;
	uint64_t now_us = OS::get_singleton() ? OS::get_singleton()->get_ticks_usec() : 0;
	String seed = vformat("snap:%d:%d:%d:%s", int64_t(next_id), int64_t(now_us), OS::get_singleton() ? OS::get_singleton()->get_process_id() : 0, cur->get_name());
	CharString seed_utf8 = seed.utf8();
	String hex = sha256_hex(reinterpret_cast<const uint8_t *>(seed_utf8.get_data()), static_cast<size_t>(seed_utf8.length())).substr(0, 12);
	String snap_id = vformat("snap_%04d_%s", int64_t(next_id), hex);
	String final_path = snapshots_dir.path_join(snap_id + ".tscn");
	String phys_path = snapshots_dir.path_join(snap_id + ".physics.json");
	String stage_path = unique_stage_path(snapshots_dir, ".stage_" + snap_id, "tscn");

	Error save_err = ResourceSaver::save(packed, stage_path);
	if (save_err != OK) {
		DirAccess::remove_absolute(stage_path);
		r_err = vformat("ResourceSaver::save failed for snapshot (err=%d)", save_err);
		return save_err;
	}

	Vector<uint8_t> bytes = FileAccess::get_file_as_bytes(stage_path);
	DirAccess::remove_absolute(stage_path);
	if (bytes.is_empty()) {
		r_err = "failed reading serialized snapshot bytes";
		return ERR_FILE_CANT_READ;
	}
	Error w_err = write_bytes_atomic(final_path, bytes.ptr(), static_cast<size_t>(bytes.size()), r_err, 0600);
	if (w_err != OK) {
		return w_err;
	}

	String phys_digest;
	if (!phys_json.is_empty()) {
		CharString phys_utf8 = phys_json.utf8();
		Error pw_err = write_bytes_atomic(phys_path, reinterpret_cast<const uint8_t *>(phys_utf8.get_data()), static_cast<size_t>(phys_utf8.length()), r_err, 0600);
		if (pw_err != OK) {
			DirAccess::remove_absolute(final_path);
			return pw_err;
		}
		phys_digest = sha256_hex(reinterpret_cast<const uint8_t *>(phys_utf8.get_data()), static_cast<size_t>(phys_utf8.length()));
	}

	String digest = sha256_hex(bytes.ptr(), static_cast<size_t>(bytes.size()));

	AgentSnapshotRecord rec;
	rec.snapshot_id = snap_id;
	rec.label = p_label;
	rec.scene_file_path = cur->get_scene_file_path();
	rec.snapshot_file = final_path;
	rec.sha256 = digest;
	rec.physics_sha256 = phys_digest;
	rec.frame = Engine::get_singleton() ? Engine::get_singleton()->get_process_frames() : 0;
	rec.sim_ticks_usec = Engine::get_singleton() ? Engine::get_singleton()->get_sim_clock_ticks_usec() : 0;
	rec.history = scene_edits.get_snapshot(cur);
	rec.steps_since_load = p_steps_since_load;
	rec.physics_steps_since_load = p_physics_steps_since_load;
	rec.physics_query_sync_pending = p_physics_query_sync_pending;
	rec.node_count = total_nodes;
	rec.unowned_skipped = unowned_skipped;

	Dictionary entry;
	entry["op"] = "snapshot_create";
	entry["snapshot_id"] = rec.snapshot_id;
	entry["label"] = rec.label;
	entry["scene_file_path"] = rec.scene_file_path;
	entry["sha256"] = rec.sha256;
	if (!rec.physics_sha256.is_empty()) {
		entry["physics_sha256"] = rec.physics_sha256;
	}
	entry["frame"] = int64_t(rec.frame);
	entry["sim_ticks_usec"] = int64_t(rec.sim_ticks_usec);
	entry["steps_since_load"] = int64_t(rec.steps_since_load);
	entry["physics_steps_since_load"] = int64_t(rec.physics_steps_since_load);
	entry["physics_query_sync_pending"] = rec.physics_query_sync_pending;
	entry["node_count"] = rec.node_count;
	entry["unowned_skipped"] = rec.unowned_skipped;

	Error j_err = append_journal_entry(entry);
	if (j_err != OK) {
		DirAccess::remove_absolute(final_path);
		if (!phys_digest.is_empty()) {
			DirAccess::remove_absolute(phys_path);
		}
		r_err = vformat("failed committing snapshot to durable journal (err=%d)", j_err);
		return j_err;
	}

	// Publish to in-memory catalog only after durable journal commit succeeded.
	snapshots.push_back(rec);

	r_out["snapshot_id"] = rec.snapshot_id;
	r_out["label"] = rec.label;
	r_out["scene_file_path"] = rec.scene_file_path;
	r_out["sha256"] = rec.sha256;
	r_out["frame"] = int64_t(rec.frame);
	r_out["sim_ticks_usec"] = int64_t(rec.sim_ticks_usec);
	r_out["node_count"] = rec.node_count;
	r_out["unowned_skipped"] = rec.unowned_skipped;
	r_out["rollback_scope"] = "storage_properties";
	return OK;
}

Error AgentJournal::snapshot_prepare_restore(const String &p_snapshot_id, Node *&r_restored_node, AgentSnapshotRecord &r_rec, AgentSnapshotPhysicsState &r_phys_state, String &r_err) {
	r_restored_node = nullptr;
	r_phys_state = AgentSnapshotPhysicsState();
	if (!initialized) {
		r_err = "journal not initialized";
		return ERR_UNCONFIGURED;
	}
	if (!is_valid_opaque_id(p_snapshot_id)) {
		r_err = vformat("invalid snapshot_id '%s'", p_snapshot_id);
		return ERR_INVALID_PARAMETER;
	}
	bool found = false;
	for (int i = snapshots.size() - 1; i >= 0; i--) {
		if (snapshots[i].snapshot_id == p_snapshot_id) {
			r_rec = snapshots[i];
			found = true;
			break;
		}
	}
	if (!found) {
		r_err = vformat("snapshot_id '%s' not found", p_snapshot_id);
		return ERR_DOES_NOT_EXIST;
	}
	String snap_file = snapshots_dir.path_join(r_rec.snapshot_id + ".tscn");
	if (!FileAccess::exists(snap_file)) {
		r_err = vformat("snapshot file missing on disk for '%s'", p_snapshot_id);
		return ERR_FILE_NOT_FOUND;
	}
	if (!r_rec.sha256.is_empty()) {
		Vector<uint8_t> bytes = FileAccess::get_file_as_bytes(snap_file);
		String actual = sha256_hex(bytes.ptr(), static_cast<size_t>(bytes.size()));
		if (actual != r_rec.sha256) {
			r_err = vformat("snapshot integrity check failed for '%s' (expected %s, got %s)", p_snapshot_id, r_rec.sha256, actual);
			return ERR_FILE_CORRUPT;
		}
	}

	// Strictly decode & validate the entire physics sidecar BEFORE loading/swapping the scene.
	AgentSnapshotPhysicsState decoded_phys;
	if (!r_rec.physics_sha256.is_empty()) {
		decoded_phys.has_sidecar = true;
		String phys_file = snapshots_dir.path_join(r_rec.snapshot_id + ".physics.json");
		if (!FileAccess::exists(phys_file)) {
			r_err = vformat("snapshot physics sidecar missing on disk for '%s'", p_snapshot_id);
			return ERR_FILE_NOT_FOUND;
		}
		Vector<uint8_t> pbytes = FileAccess::get_file_as_bytes(phys_file);
		String pactual = sha256_hex(pbytes.ptr(), static_cast<size_t>(pbytes.size()));
		if (pactual != r_rec.physics_sha256) {
			r_err = vformat("snapshot physics sidecar integrity check failed for '%s'", p_snapshot_id);
			return ERR_FILE_CORRUPT;
		}
		String ptext;
		ptext.append_utf8(reinterpret_cast<const char *>(pbytes.ptr()), pbytes.size());
		Variant pparsed = JSON::parse_string(ptext);
		if (pparsed.get_type() != Variant::DICTIONARY) {
			r_err = vformat("snapshot physics sidecar malformed for '%s'", p_snapshot_id);
			return ERR_PARSE_ERROR;
		}
		Dictionary root_d = pparsed;
		int64_t ver = 0;
		if (!read_json_exact_int(root_d, "version", ver) || ver != 1 || root_d.get("bodies", Variant()).get_type() != Variant::ARRAY) {
			r_err = vformat("snapshot physics sidecar has invalid version or bodies array for '%s'", p_snapshot_id);
			return ERR_PARSE_ERROR;
		}
		Array bodies = root_d["bodies"];
		for (int i = 0; i < bodies.size(); i++) {
			if (bodies[i].get_type() != Variant::DICTIONARY) {
				r_err = vformat("snapshot physics sidecar bodies[%d] is not an object", i);
				return ERR_PARSE_ERROR;
			}
			Dictionary b = bodies[i];
			if (b.get("path", Variant()).get_type() != Variant::STRING ||
					b.get("dim", Variant()).get_type() != Variant::STRING ||
					b.get("state_hex", Variant()).get_type() != Variant::STRING ||
					b.get("sleeping", Variant()).get_type() != Variant::BOOL) {
				r_err = vformat("snapshot physics sidecar bodies[%d] missing required typed fields", i);
				return ERR_PARSE_ERROR;
			}
			const String rel_path = b["path"];
			const String dim = b["dim"];
			const String hex = b["state_hex"];
			int64_t rbytes = 0;
			if (rel_path.is_empty() || !read_json_exact_int(b, "real_bytes", rbytes)) {
				r_err = vformat("snapshot physics sidecar bodies[%d] invalid path or real_bytes", i);
				return ERR_PARSE_ERROR;
			}
			if (rbytes != int64_t(sizeof(real_t))) {
				r_err = vformat("snapshot physics sidecar bodies[%d] precision mismatch (got real_bytes=%d, engine=%d)", i, rbytes, int64_t(sizeof(real_t)));
				return ERR_INVALID_DATA;
			}
			AgentSnapshotPhysicsBody body;
			body.rel_path = rel_path;
			body.sleeping = bool(b["sleeping"]);
			if (dim == "3d") {
#if !defined(PHYSICS_3D_DISABLED) && !defined(_3D_DISABLED)
				body.is_3d = true;
				if (!decode_reals_hex(hex, body.vals, 18)) {
					r_err = vformat("snapshot physics sidecar bodies[%d] invalid 3D hex state payload", i);
					return ERR_PARSE_ERROR;
				}
#else
				r_err = vformat("snapshot physics sidecar bodies[%d] requires 3D physics which is disabled in this build", i);
				return ERR_UNAVAILABLE;
#endif
			} else if (dim == "2d") {
#ifndef PHYSICS_2D_DISABLED
				body.is_3d = false;
				if (!decode_reals_hex(hex, body.vals, 9)) {
					r_err = vformat("snapshot physics sidecar bodies[%d] invalid 2D hex state payload", i);
					return ERR_PARSE_ERROR;
				}
#else
				r_err = vformat("snapshot physics sidecar bodies[%d] requires 2D physics which is disabled in this build", i);
				return ERR_UNAVAILABLE;
#endif
			} else {
				r_err = vformat("snapshot physics sidecar bodies[%d] unsupported dim '%s'", i, dim);
				return ERR_PARSE_ERROR;
			}
			decoded_phys.bodies.push_back(body);
		}
	}

	Error load_err = OK;
	Ref<Resource> res = ResourceLoader::load(snap_file, "PackedScene", ResourceFormatLoader::CACHE_MODE_IGNORE_DEEP, &load_err);
	Ref<PackedScene> packed = res;
	if (load_err != OK || packed.is_null()) {
		r_err = vformat("failed to load snapshot '%s' (err=%d)", p_snapshot_id, load_err);
		return load_err != OK ? load_err : ERR_CANT_OPEN;
	}

	// Restore original scene_file_path (including empty string for unsaved scenes) BEFORE instantiate().
	packed->set_path_cache(r_rec.scene_file_path);

	Node *inst = packed->instantiate();
	if (!inst) {
		r_err = vformat("failed to instantiate snapshot '%s'", p_snapshot_id);
		return ERR_CANT_CREATE;
	}
	inst->set_scene_file_path(r_rec.scene_file_path);
	scene_edits.prepare(inst, r_rec.history);

	// Verify every decoded physics sidecar NodePath & RigidBody class exists on the instantiated scene BEFORE swap!
	for (int i = 0; i < decoded_phys.bodies.size(); i++) {
		const AgentSnapshotPhysicsBody &body = decoded_phys.bodies[i];
		Node *n = inst->get_node_or_null(NodePath(body.rel_path));
		if (!n) {
			memdelete(inst);
			r_err = vformat("snapshot physics sidecar bodies[%d] path '%s' not found in instantiated scene", i, body.rel_path);
			return ERR_CANT_RESOLVE;
		}
		if (body.is_3d) {
#if !defined(PHYSICS_3D_DISABLED) && !defined(_3D_DISABLED)
			if (!Object::cast_to<RigidBody3D>(n)) {
				memdelete(inst);
				r_err = vformat("snapshot physics sidecar bodies[%d] path '%s' is not a RigidBody3D", i, body.rel_path);
				return ERR_INVALID_DATA;
			}
#endif
		} else {
#ifndef PHYSICS_2D_DISABLED
			if (!Object::cast_to<RigidBody2D>(n)) {
				memdelete(inst);
				r_err = vformat("snapshot physics sidecar bodies[%d] path '%s' is not a RigidBody2D", i, body.rel_path);
				return ERR_INVALID_DATA;
			}
#endif
		}
	}

	r_restored_node = inst;
	r_phys_state = decoded_phys;
	return OK;
}

void AgentJournal::clear_pending_physics_publishes() {
#if !defined(PHYSICS_3D_DISABLED) && !defined(_3D_DISABLED)
	get_pending_phys_3d().clear();
#endif
#ifndef PHYSICS_2D_DISABLED
	get_pending_phys_2d().clear();
#endif
}

void AgentJournal::flush_pending_physics_publishes() {
#if !defined(PHYSICS_3D_DISABLED) && !defined(_3D_DISABLED)
	Vector<PendingPhysicsBody3D> todo_3d;
	if (!get_pending_phys_3d().is_empty()) {
		todo_3d = get_pending_phys_3d();
		get_pending_phys_3d().clear();
	}
	PhysicsServer3D *ps3 = PhysicsServer3D::get_singleton();
	for (const PendingPhysicsBody3D &e : todo_3d) {
		RigidBody3D *rb = Object::cast_to<RigidBody3D>(ObjectDB::get_instance(e.node_id));
		if (!rb || !ps3 || !rb->is_inside_tree() || !rb->get_rid().is_valid() || rb->is_freeze_enabled()) {
			continue;
		}
		// Inside Main::iteration()'s PhysicsServer3D::sync() window: copy LIVE PhysicsServer velocity
		// unconditionally for awake bodies (matching upstream _sync_body_state; every RigidBody velocity setter
		// writes through to the server, so live server velocity includes both node edits and server impulses).
		const RID rid = rb->get_rid();
		const Transform3D live_ps_xform = ps3->body_get_state(rid, PS3DE::BODY_STATE_TRANSFORM);
		const Vector3 live_ps_lin = ps3->body_get_state(rid, PS3DE::BODY_STATE_LINEAR_VELOCITY);
		const Vector3 live_ps_ang = ps3->body_get_state(rid, PS3DE::BODY_STATE_ANGULAR_VELOCITY);
		const bool live_ps_sleep = bool(ps3->body_get_state(rid, PS3DE::BODY_STATE_SLEEPING));

		if (rb->get_global_transform() == e.expected_node_xform && live_ps_xform != rb->get_global_transform()) {
			const bool prev_nt = rb->is_transform_notification_enabled();
			rb->set_notify_transform(false);
			rb->set_global_transform(live_ps_xform);
			rb->set_notify_transform(prev_nt);
		}
		bool emit_sleep_sig = false;
		if (rb->is_sleeping() == e.expected_node_sleep && live_ps_sleep != rb->is_sleeping()) {
			rb->set_sleeping(live_ps_sleep);
			emit_sleep_sig = true;
		}
		if (!live_ps_sleep && !rb->is_sleeping()) {
			if (live_ps_lin != rb->get_linear_velocity()) {
				rb->set_linear_velocity(live_ps_lin);
			}
			if (live_ps_ang != rb->get_angular_velocity()) {
				rb->set_angular_velocity(live_ps_ang);
			}
		}
		// Emit signal LAST so a handler freeing rb cannot cause UAF on subsequent member accesses.
		if (emit_sleep_sig) {
			rb->emit_signal(SNAME("sleeping_state_changed"));
		}
	}
#endif
#ifndef PHYSICS_2D_DISABLED
	Vector<PendingPhysicsBody2D> todo_2d;
	if (!get_pending_phys_2d().is_empty()) {
		todo_2d = get_pending_phys_2d();
		get_pending_phys_2d().clear();
	}
	PhysicsServer2D *ps2 = PhysicsServer2D::get_singleton();
	for (const PendingPhysicsBody2D &e : todo_2d) {
		RigidBody2D *rb = Object::cast_to<RigidBody2D>(ObjectDB::get_instance(e.node_id));
		if (!rb || !ps2 || !rb->is_inside_tree() || !rb->get_rid().is_valid() || rb->is_freeze_enabled()) {
			continue;
		}
		const RID rid = rb->get_rid();
		const Transform2D live_ps_xform = ps2->body_get_state(rid, PS2DE::BODY_STATE_TRANSFORM);
		const Vector2 live_ps_lin = ps2->body_get_state(rid, PS2DE::BODY_STATE_LINEAR_VELOCITY);
		const real_t live_ps_ang = real_t(ps2->body_get_state(rid, PS2DE::BODY_STATE_ANGULAR_VELOCITY));
		const bool live_ps_sleep = bool(ps2->body_get_state(rid, PS2DE::BODY_STATE_SLEEPING));

		if (rb->get_global_transform() == e.expected_node_xform && live_ps_xform != rb->get_global_transform()) {
			const bool prev_block = rb->is_block_transform_notify_enabled();
			rb->set_block_transform_notify(true);
			rb->set_global_transform(live_ps_xform);
			rb->set_block_transform_notify(prev_block);
		}
		bool emit_sleep_sig = false;
		if (rb->is_sleeping() == e.expected_node_sleep && live_ps_sleep != rb->is_sleeping()) {
			rb->set_sleeping(live_ps_sleep);
			emit_sleep_sig = true;
		}
		if (!live_ps_sleep && !rb->is_sleeping()) {
			if (live_ps_lin != rb->get_linear_velocity()) {
				rb->set_linear_velocity(live_ps_lin);
			}
			if (live_ps_ang != rb->get_angular_velocity()) {
				rb->set_angular_velocity(live_ps_ang);
			}
		}
		// Emit signal LAST so a handler freeing rb cannot cause UAF on subsequent member accesses.
		if (emit_sleep_sig) {
			rb->emit_signal(SNAME("sleeping_state_changed"));
		}
	}
#endif
}

Error AgentJournal::snapshot_apply_post_swap(SceneTree *p_tree, Node *p_scene_root, const AgentSnapshotPhysicsState &p_phys_state, bool p_queue_publish, String &r_err) {
	clear_pending_physics_publishes();
	if (!p_phys_state.has_sidecar || p_phys_state.bodies.is_empty()) {
		return OK;
	}
	if (!p_tree || !p_scene_root) {
		r_err = "SceneTree or restored scene root unavailable during post-swap physics restore";
		return ERR_UNCONFIGURED;
	}

	// Flush pending ENTER_WORLD / initial transform notifications before writing post-step server state.
	p_tree->flush_transform_notifications();

	for (int i = 0; i < p_phys_state.bodies.size(); i++) {
		const AgentSnapshotPhysicsBody &b = p_phys_state.bodies[i];
		Node *n = p_scene_root->get_node_or_null(NodePath(b.rel_path));
		if (!n) {
			r_err = vformat("restored physics body '%s' vanished during scene installation", b.rel_path);
			return ERR_CANT_RESOLVE;
		}
		if (b.is_3d) {
#if !defined(PHYSICS_3D_DISABLED) && !defined(_3D_DISABLED)
			RigidBody3D *rb = Object::cast_to<RigidBody3D>(n);
			PhysicsServer3D *ps = PhysicsServer3D::get_singleton();
			if (!rb || !ps || !rb->is_inside_tree() || !rb->get_rid().is_valid()) {
				r_err = vformat("restored 3D physics body '%s' is invalid or unavailable after scene swap", b.rel_path);
				return ERR_INVALID_DATA;
			}
			if (rb->is_freeze_enabled()) {
				r_err = vformat("restored 3D physics body '%s' became frozen during scene installation", b.rel_path);
				return ERR_INVALID_DATA;
			}
			Transform3D ps_xform;
			int idx = 0;
			for (int r = 0; r < 3; r++) {
				for (int c = 0; c < 3; c++) {
					ps_xform.basis.rows[r][c] = b.vals[idx++];
				}
			}
			ps_xform.origin = Vector3(b.vals[idx], b.vals[idx + 1], b.vals[idx + 2]);
			idx += 3;
			const Vector3 ps_lin(b.vals[idx], b.vals[idx + 1], b.vals[idx + 2]);
			idx += 3;
			const Vector3 ps_ang(b.vals[idx], b.vals[idx + 1], b.vals[idx + 2]);

			const RID rid = rb->get_rid();
			ps->body_set_state(rid, PS3DE::BODY_STATE_TRANSFORM, ps_xform);
			if (b.sleeping) {
				ps->body_set_state(rid, PS3DE::BODY_STATE_SLEEPING, true);
			} else {
				ps->body_set_state(rid, PS3DE::BODY_STATE_SLEEPING, false);
				ps->body_set_state(rid, PS3DE::BODY_STATE_LINEAR_VELOCITY, ps_lin);
				ps->body_set_state(rid, PS3DE::BODY_STATE_ANGULAR_VELOCITY, ps_ang);
			}

			if (p_queue_publish) {
				PendingPhysicsBody3D pend;
				pend.node_id = rb->get_instance_id();
				pend.expected_node_xform = rb->get_global_transform();
				pend.expected_node_sleep = rb->is_sleeping();
				get_pending_phys_3d().push_back(pend);
			}
#else
			r_err = vformat("restored 3D physics body '%s' unsupported in 3D-disabled build", b.rel_path);
			return ERR_UNAVAILABLE;
#endif
		} else {
#ifndef PHYSICS_2D_DISABLED
			RigidBody2D *rb = Object::cast_to<RigidBody2D>(n);
			PhysicsServer2D *ps = PhysicsServer2D::get_singleton();
			if (!rb || !ps || !rb->is_inside_tree() || !rb->get_rid().is_valid()) {
				r_err = vformat("restored 2D physics body '%s' is invalid or unavailable after scene swap", b.rel_path);
				return ERR_INVALID_DATA;
			}
			if (rb->is_freeze_enabled()) {
				r_err = vformat("restored 2D physics body '%s' became frozen during scene installation", b.rel_path);
				return ERR_INVALID_DATA;
			}
			Transform2D ps_xform;
			ps_xform.columns[0] = Vector2(b.vals[0], b.vals[1]);
			ps_xform.columns[1] = Vector2(b.vals[2], b.vals[3]);
			ps_xform.columns[2] = Vector2(b.vals[4], b.vals[5]);
			const Vector2 ps_lin(b.vals[6], b.vals[7]);
			const real_t ps_ang = b.vals[8];

			const RID rid = rb->get_rid();
			ps->body_set_state(rid, PS2DE::BODY_STATE_TRANSFORM, ps_xform);
			if (b.sleeping) {
				ps->body_set_state(rid, PS2DE::BODY_STATE_SLEEPING, true);
			} else {
				ps->body_set_state(rid, PS2DE::BODY_STATE_SLEEPING, false);
				ps->body_set_state(rid, PS2DE::BODY_STATE_LINEAR_VELOCITY, ps_lin);
				ps->body_set_state(rid, PS2DE::BODY_STATE_ANGULAR_VELOCITY, ps_ang);
			}

			if (p_queue_publish) {
				PendingPhysicsBody2D pend;
				pend.node_id = rb->get_instance_id();
				pend.expected_node_xform = rb->get_global_transform();
				pend.expected_node_sleep = rb->is_sleeping();
				get_pending_phys_2d().push_back(pend);
			}
#else
			r_err = vformat("restored 2D physics body '%s' unsupported in 2D-disabled build", b.rel_path);
			return ERR_UNAVAILABLE;
#endif
		}
	}
	return OK;
}

Array AgentJournal::list_snapshots() const {
	Array out;
	for (const AgentSnapshotRecord &rec : snapshots) {
		Dictionary d;
		d["snapshot_id"] = rec.snapshot_id;
		d["label"] = rec.label;
		d["scene_file_path"] = rec.scene_file_path;
		d["frame"] = int64_t(rec.frame);
		d["sim_ticks_usec"] = int64_t(rec.sim_ticks_usec);
		d["node_count"] = rec.node_count;
		d["unowned_skipped"] = rec.unowned_skipped;
		out.push_back(d);
	}
	return out;
}

Dictionary AgentJournal::describe_not_restored(SceneTree *p_tree, Node *p_scene_root) {
	Array autoloads;
	for (const KeyValue<StringName, ProjectSettings::AutoloadInfo> &autoload : ProjectSettings::get_singleton()->get_autoload_list()) {
		if (p_tree->get_root()->get_node_or_null(NodePath(String(autoload.key)))) {
			autoloads.push_back(String(autoload.key));
		}
	}
	Array variables;
	int variable_count = 0;
	find_unstored_variables(p_scene_root, p_scene_root, variables, variable_count);
	Dictionary out;
	if (!autoloads.is_empty()) {
		out["autoload_count"] = autoloads.size();
		out["autoloads"] = autoloads.slice(0, 5);
	}
	if (variable_count > 0) {
		out["script_variable_count"] = variable_count;
		out["script_variables"] = variables;
	}
	return out;
}

// The UID that the file itself has. Outside the editor, ResourceLoader answers from a list that the editor wrote last, which may be old.
static ResourceUID::ID get_file_uid(const String &p_path) {
	const String ext = p_path.get_extension().to_lower();
	if (!FileAccess::exists(p_path)) {
		return ResourceLoader::get_resource_uid(p_path);
	}
	if (ext == "tscn" || ext == "tres") {
		return ResourceFormatLoaderText::singleton->get_resource_uid(p_path);
	}
	if (FileAccess::exists(p_path + ".import")) {
		return ResourceFormatImporter::get_singleton()->get_resource_uid(p_path);
	}
	if (FileAccess::exists(p_path + ".uid")) {
		return ResourceUID::get_singleton()->text_to_id(FileAccess::get_file_as_string(p_path + ".uid").strip_edges());
	}
	if (ClassDB::is_resource_extension(ext)) {
		Ref<ResourceFormatLoaderBinary> binary;
		binary.instantiate();
		return binary->get_resource_uid(p_path);
	}
	return ResourceLoader::get_resource_uid(p_path);
}

// Outside the editor nothing tells the saver the UIDs of the files that a scene refers to, so they would be dropped.
class ScopedFileUIDs {
	static inline String saved_path; // The saver also asks for the file that it is writing, which is still empty then.
	static inline ResourceUID::ID saved_uid = ResourceUID::INVALID_ID;
	static ResourceUID::ID get_uid(const String &p_path, bool p_generate) {
		return ProjectSettings::get_singleton()->localize_path(p_path) == saved_path ? saved_uid : get_file_uid(p_path);
	}

public:
	ScopedFileUIDs(const String &p_saved_path, ResourceUID::ID p_saved_uid) {
		saved_path = ProjectSettings::get_singleton()->localize_path(p_saved_path);
		saved_uid = p_saved_uid;
		if (!Engine::get_singleton()->is_editor_hint()) {
			ResourceSaver::set_get_resource_id_for_path(get_uid);
		}
	}
	~ScopedFileUIDs() {
		if (!Engine::get_singleton()->is_editor_hint()) {
			ResourceSaver::set_get_resource_id_for_path(nullptr);
		}
	}
};

Error AgentJournal::scene_save(SceneTree *p_tree, const String &p_target_path, bool p_force, bool p_live, uint64_t p_steps_since_load, Dictionary &r_out, String &r_err) {
	if (!p_tree || !p_tree->get_current_scene()) {
		r_err = "no active current_scene to save";
		return ERR_UNCONFIGURED;
	}
	Node *cur = p_tree->get_current_scene();
	const Vector<String> dropped = scene_edits.get_dropped(cur);
	if (!dropped.is_empty() && !p_live && !p_force && scene_edits.get_history(cur).edits.is_empty()) {
		scene_edits.forget_dropped();
		r_err = vformat("the edits of these nodes are gone, because the game reloaded or changed its scene after them: %s. There is nothing else to save. Repeat them if you still need them", String(", ").join(dropped));
		return ERR_UNAUTHORIZED;
	}
	Vector<String> lost;
	String conflict;
	String script;
	Node *edited = p_live ? nullptr : scene_edits.build(cur, lost, conflict, script);
	const bool live = edited == nullptr;
	struct FreeEdited {
		Node *node;
		~FreeEdited() {
			if (node) {
				memdelete(node);
			}
		}
	} free_edited{ edited };

	if (live) {
		script = scene_edits.find_lost_script(cur, !p_force);
	}
	if (!script.is_empty()) {
		r_err = vformat("script '%s' had an error when it was needed, so the scene came without it. Saving would delete it and its values from the file. Nothing was written. Repair the script, then call scene_load and repeat your edits", script);
		return ERR_INVALID_DATA;
	}
	if (!conflict.is_empty()) {
		r_err = vformat("scene edit conflict: the file still has another node called '%s', which the game removed or renamed after loading. Give your node a different name with node_set, then save again", conflict);
		return ERR_ALREADY_IN_USE;
	}
	if (!lost.is_empty() && !p_force) {
		r_err = vformat("some edits can't be saved: %s. Either the game made, replaced or moved these nodes after loading; or the setter of a script needs the running game; or a reloaded model brought them (import it and load the scene again first); or an instanced or inherited scene brings them, which only that scene can rename or delete. Pass force:true to save only the other edits", String(", ").join(lost));
		return ERR_UNAUTHORIZED;
	}
	if (!live && !p_force && !scene_edits.get_history(cur).certain && !scene_edits.get_history(cur).edits.is_empty()) {
		r_err = "the game put this scene in place itself and may have replaced nodes before the first edit, so the edits could reach the wrong nodes of the file. Repeat them after scene_load, or pass force:true with a new path and compare the files";
		return ERR_UNAUTHORIZED;
	}
	if (live && !p_live && p_steps_since_load > 0 && !p_force) {
		r_err = vformat("refusing to overwrite scene after %d stepped simulation frames (pass force:true to override)", int64_t(p_steps_since_load));
		return ERR_UNAUTHORIZED;
	}
	String target = p_target_path.is_empty() ? cur->get_scene_file_path() : p_target_path;
	if (target.is_empty()) {
		r_err = "scene has no scene_file_path; specify explicit res:// or user:// target path";
		return ERR_INVALID_PARAMETER;
	}

	String global_path;
	Error path_err = resolve_path(target, AGENT_PATH_WRITE_SCENE, global_path, r_err);
	if (path_err != OK) {
		return path_err;
	}

	const Vector<String> not_stored = scene_edits.get_history(cur).not_stored;
	const Ref<AgentSceneFile> source = scene_edits.get_history(cur).file;
	const String expected = source.is_valid() && source->path == target.simplify_path() ? source->digest : String();
	// Preserve existing scene UID outside the editor (where EditorFileSystem UID callback is absent).
	ResourceUID::ID existing_uid = ResourceUID::INVALID_ID;
	if (FileAccess::exists(target)) {
		existing_uid = get_file_uid(target);
		if (live && !p_force) {
			Ref<PackedScene> existing = ResourceLoader::load(target, "PackedScene", ResourceFormatLoader::CACHE_MODE_IGNORE);
			if (existing.is_valid() && existing->get_state().is_valid() && existing->get_state()->get_base_scene_state().is_valid()) {
				r_err = "refusing to overwrite inherited scene (pass force:true to override)";
				return ERR_UNAUTHORIZED;
			}
		}
	}

	Ref<PackedScene> packed;
	packed.instantiate();
	Error pack_err = OK;
	if (live) {
		AgentRenderInspect::ScopedRestoreDebugDraw dd_guard;
		pack_err = packed->pack(cur);
	} else {
		pack_err = packed->pack(edited);
	}
	if (pack_err != OK) {
		r_err = vformat("PackedScene::pack failed (err=%d)", pack_err);
		return pack_err;
	}

	// Preserve exact destination extension (.tscn or .scn) in private staging dir (never pollutes res://).
	String ext = target.get_extension().to_lower();
	if (ext != "tscn" && ext != "scn") {
		r_err = vformat("unsupported scene extension '.%s'", ext);
		return ERR_INVALID_PARAMETER;
	}
	String stage_dir = initialized ? snapshots_dir : global_path.get_base_dir();
	String stage_path = unique_stage_path(stage_dir, ".scene_save", ext);

	Error save_err = OK;
	{
		ScopedFileUIDs file_uids(stage_path, existing_uid);
		save_err = ResourceSaver::save(packed, stage_path);
	}
	if (save_err != OK) {
		DirAccess::remove_absolute(stage_path);
		r_err = vformat("ResourceSaver::save failed (err=%d)", save_err);
		return save_err;
	}

	if (existing_uid != ResourceUID::INVALID_ID) {
		ResourceSaver::set_uid(stage_path, existing_uid);
	}

	// Verify staged scene reloads cleanly before publishing over destination.
	Error verify_err = OK;
	Ref<Resource> verify_res = ResourceLoader::load(stage_path, "PackedScene", ResourceFormatLoader::CACHE_MODE_IGNORE, &verify_err);
	if (verify_err != OK || verify_res.is_null()) {
		DirAccess::remove_absolute(stage_path);
		r_err = vformat("staged scene failed reload verification (err=%d)", verify_err);
		return ERR_FILE_CORRUPT;
	}

	Vector<uint8_t> bytes = FileAccess::get_file_as_bytes(stage_path);
	DirAccess::remove_absolute(stage_path);
	if (bytes.is_empty()) {
		r_err = "failed reading serialized scene bytes";
		return ERR_FILE_CANT_READ;
	}
	// Use standard 0644 mode for project scene files.
	Error w_err = write_bytes_atomic(global_path, bytes.ptr(), static_cast<size_t>(bytes.size()), r_err, 0644, p_force ? nullptr : &expected);
	if (w_err != OK) {
		return w_err;
	}

	// The game may hold this scene in memory and open it again from there.
	if (const Ref<Resource> in_memory = ResourceCache::get_ref(target); in_memory.is_valid()) {
		in_memory->reload_from_file();
	}
	cur->set_scene_file_path(target);
	const String digest = sha256_hex(bytes.ptr(), static_cast<size_t>(bytes.size()));
	scene_edits.saved(cur, target, digest, live ? Ref<PackedScene>(verify_res) : Ref<PackedScene>());
	Dictionary log_d;
	log_d["path"] = target;
	log_d["bytes"] = int64_t(bytes.size());
	if (log_mutation("scene_save", log_d) != OK) {
		r_out["journal_error"] = "saved, but not written to the journal";
	}

	r_out["path"] = target;
	r_out["format"] = ext;
	r_out["saved"] = live ? "running scene" : "edits";
	for (const String &path : dropped) {
		lost.push_back(path + " (edited before the game reloaded or changed its scene)");
	}
	for (const String &place : not_stored) {
		lost.push_back(place + " (a scene file doesn't store this value)");
	}
	if (!lost.is_empty()) {
		r_out["not_saved"] = lost;
	}
	r_out["bytes"] = int64_t(bytes.size());
	r_out["sha256"] = digest;
	return OK;
}

Error AgentJournal::scene_prepare_load(const String &p_scene_path, Node *&r_loaded_node, String &r_resolved_res_path, String &r_err) {
	r_loaded_node = nullptr;
	String global_path;
	Error path_err = resolve_path(p_scene_path, AGENT_PATH_READ_SCENE, global_path, r_err);
	if (path_err != OK) {
		return path_err;
	}
	if (!ResourceLoader::exists(p_scene_path) && !FileAccess::exists(global_path)) {
		r_err = vformat("scene file not found: '%s'", p_scene_path);
		return ERR_FILE_NOT_FOUND;
	}
	Error load_err = OK;
	const Ref<AgentSceneFile> source = AgentSceneFile::observe(p_scene_path);
	Ref<Resource> res = ResourceLoader::load(p_scene_path, "PackedScene", ResourceFormatLoader::CACHE_MODE_IGNORE_DEEP, &load_err);
	Ref<PackedScene> packed = res;
	if (load_err != OK || packed.is_null()) {
		r_err = vformat("failed to load scene '%s' (err=%d)", p_scene_path, load_err);
		return load_err != OK ? load_err : ERR_CANT_OPEN;
	}
	Node *inst = packed->instantiate();
	if (!inst) {
		r_err = vformat("failed to instantiate scene '%s'", p_scene_path);
		return ERR_CANT_CREATE;
	}
	inst->set_scene_file_path(p_scene_path);
	scene_edits.prepare(inst, { packed, {}, source });
	r_loaded_node = inst;
	r_resolved_res_path = p_scene_path;
	return OK;
}
