/**************************************************************************/
/*  agent_shader_validate.cpp                                             */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_shader_validate.h"

#include "core/config/engine.h"
#include "core/config/project_settings.h"
#include "core/error/error_pipe.h"
#include "core/io/dir_access.h"
#include "core/io/file_access.h"
#include "core/io/file_access_pack.h"
#include "core/io/json.h"
#include "core/io/resource_loader.h"
#include "core/io/resource_uid.h"
#include "core/os/os.h"
#include "core/templates/hash_map.h"
#include "core/templates/hash_set.h"
#include "core/variant/array.h"
#include "core/variant/dictionary.h"
#include "scene/resources/shader_include.h"
#include "servers/rendering/rendering_server.h"
#include "servers/rendering/rendering_server_enums.h"
#include "servers/rendering/shader_language.h"
#include "servers/rendering/shader_preprocessor.h"
#include "servers/rendering/shader_types.h"
#ifdef DEBUG_ENABLED
#include "servers/rendering/shader_warnings.h"
#endif

#include <cstdio>

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
#define FLINTWAKE_SHADER_VALIDATE_POSIX 1
#define FLINTWAKE_SHADER_VALIDATE_WIN32 0
#include <sys/stat.h>

#include <cerrno>
#include <climits>
#include <cstdlib>
#elif defined(WINDOWS_ENABLED)
#define FLINTWAKE_SHADER_VALIDATE_POSIX 0
#define FLINTWAKE_SHADER_VALIDATE_WIN32 1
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
#else
#define FLINTWAKE_SHADER_VALIDATE_POSIX 0
#define FLINTWAKE_SHADER_VALIDATE_WIN32 0
#endif

#define FLINTWAKE_SHADER_VALIDATE_FS_CONFINED (FLINTWAKE_SHADER_VALIDATE_POSIX || FLINTWAKE_SHADER_VALIDATE_WIN32)

namespace {

constexpr uint64_t MAX_SHADER_FILE_BYTES = 4 * 1024 * 1024;
constexpr int MAX_INCLUDE_DEPTH = 25; // Matches ShaderPreprocessor::process_include limit (25).

// Populated once per run from RenderingServer::global_shader_parameter_get_list()
// so unknown globals never trigger dummy MaterialStorage stdout messages.
HashMap<StringName, ShaderLanguage::DataType> *g_active_globals = nullptr;

ShaderLanguage::DataType safe_get_global_shader_uniform_type(const StringName &p_name) {
	if (g_active_globals && g_active_globals->has(p_name)) {
		return (*g_active_globals)[p_name];
	}
	return ShaderLanguage::TYPE_MAX;
}

bool has_dotdot_segment(const String &p_path) {
	const String norm = p_path.replace("\\", "/");
	const Vector<String> parts = norm.split("/");
	for (const String &part : parts) {
		if (part == "..") {
			return true;
		}
	}
	return false;
}

#if FLINTWAKE_SHADER_VALIDATE_FS_CONFINED
String normalize_fs_slash_path(const String &p_path) {
	String s = p_path.replace("\\", "/");
	while (s.length() > 1 && s.ends_with("/")) {
#if FLINTWAKE_SHADER_VALIDATE_WIN32
		if (s.length() == 3 && is_ascii_alphabet_char(s[0]) && s[1] == ':') {
			break;
		}
#endif
		s = s.substr(0, s.length() - 1);
	}
	return s;
}

bool fs_paths_equal(const String &p_a, const String &p_b) {
#if FLINTWAKE_SHADER_VALIDATE_WIN32
	const Char16String a16 = p_a.utf16();
	const Char16String b16 = p_b.utf16();
	return ::CompareStringOrdinal(
				   reinterpret_cast<LPCWCH>(a16.get_data()), a16.length(),
				   reinterpret_cast<LPCWCH>(b16.get_data()), b16.length(),
				   TRUE) == CSTR_EQUAL;
#else
	return p_a == p_b;
#endif
}

#if FLINTWAKE_SHADER_VALIDATE_WIN32
String win32_prepare_path(const String &p_in) {
	if (p_in.is_empty()) {
		return String();
	}
	String s = p_in.replace("/", "\\");
	bool is_extended = s.begins_with("\\\\?\\");
	if (is_extended) {
		s = s.substr(4);
	}
	bool is_unc = false;
	bool is_volume_guid = false;
	String body;
	if (is_extended && s.length() >= 4 && s.substr(0, 4).to_lower() == "unc\\") {
		is_unc = true;
		body = s.substr(4);
	} else if (is_extended && s.begins_with("Volume{")) {
		is_volume_guid = true;
		body = s;
	} else if (!is_extended && s.begins_with("\\\\")) {
		is_unc = true;
		body = s.substr(2);
	} else if (s.length() >= 3 && is_ascii_alphabet_char(s[0]) && s[1] == ':' && s[2] == '\\') {
		body = s;
	} else {
		// Reject relative, bare drive ("X:"), or device paths.
		return String();
	}

	// Collapse consecutive backslashes and reject "." / ".." segments (not normalized under \\?\).
	const Vector<String> raw_parts = body.split("\\", false);
	if (raw_parts.is_empty()) {
		return String();
	}
	Vector<String> parts;
	for (const String &part : raw_parts) {
		if (part == "." || part == "..") {
			return String();
		}
		parts.push_back(part);
	}
	if (is_unc) {
		if (parts.size() < 2) {
			return String();
		}
		if (parts.size() == 2) {
			// Preserve UNC share root "\\?\UNC\server\share\" (matching drive root "X:\").
			return "\\\\?\\UNC\\" + parts[0] + "\\" + parts[1] + "\\";
		}
		return "\\\\?\\UNC\\" + String("\\").join(parts);
	}
	if (parts.size() == 1) {
		// Preserve drive/volume root ("X:\" or "\\?\Volume{...}\") so we never open a raw volume device.
		return "\\\\?\\" + parts[0] + "\\";
	}
	(void)is_volume_guid;
	return "\\\\?\\" + String("\\").join(parts);
}

String win32_normalize_canonical_path(const String &p_final) {
	String s = p_final.replace("\\", "/");
	if (s.length() >= 8 && s.substr(0, 8).to_lower() == "//?/unc/") {
		s = "//" + s.substr(8);
	} else if (s.length() >= 7 && s.begins_with("//?/") && is_ascii_alphabet_char(s[4]) && s[5] == ':' && s[6] == '/') {
		s = s.substr(4);
	}
	return normalize_fs_slash_path(s);
}

enum class LinkCheckStatus {
	NOT_LINK,
	IS_LINK,
	QUERY_ERROR,
};

LinkCheckStatus win32_check_name_surrogate_reparse_point(const String &p_wpath) {
	const Char16String wpath = p_wpath.utf16();
	HANDLE h = ::CreateFileW(
			reinterpret_cast<LPCWSTR>(wpath.get_data()),
			0,
			FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
			nullptr,
			OPEN_EXISTING,
			FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
			nullptr);
	if (h == INVALID_HANDLE_VALUE) {
		return LinkCheckStatus::QUERY_ERROR; // Fail closed: cannot inspect reparse tag.
	}
	FILE_ATTRIBUTE_TAG_INFO info = {};
	const BOOL ok = ::GetFileInformationByHandleEx(h, FileAttributeTagInfo, &info, sizeof(info));
	::CloseHandle(h);
	if (!ok) {
		return LinkCheckStatus::QUERY_ERROR; // Fail closed: cannot query reparse tag.
	}
	if ((info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) == 0) {
		return LinkCheckStatus::NOT_LINK;
	}
	return IsReparseTagNameSurrogate(info.ReparseTag) != 0 ? LinkCheckStatus::IS_LINK : LinkCheckStatus::NOT_LINK;
}

bool has_win32_trailing_dot_or_space_segment(const String &p_res_tail) {
	const Vector<String> segs = p_res_tail.split("/", false);
	for (const String &seg : segs) {
		if (seg != "." && seg != ".." && (seg.ends_with(".") || seg.ends_with(" "))) {
			return true;
		}
	}
	return false;
}
#endif

bool packed_data_has_dir(const String &p_res_path) {
	ProjectSettings *ps = ProjectSettings::get_singleton();
	PackedData *pd = PackedData::get_singleton();
	return ps && ps->is_using_datapack() && pd && !pd->is_disabled() && pd->has_directory(p_res_path);
}

bool packed_data_has_file(const String &p_res_path) {
	ProjectSettings *ps = ProjectSettings::get_singleton();
	PackedData *pd = PackedData::get_singleton();
	return ps && ps->is_using_datapack() && pd && !pd->is_disabled() && pd->has_path(p_res_path);
}

bool realpath_str(const String &p_in, String &r_out) {
#if FLINTWAKE_SHADER_VALIDATE_POSIX
	char resolved[PATH_MAX];
	CharString utf8 = p_in.utf8();
	if (!::realpath(utf8.get_data(), resolved)) {
		return false;
	}
	r_out = String::utf8(resolved);
	return true;
#elif FLINTWAKE_SHADER_VALIDATE_WIN32
	const String wpath_str = win32_prepare_path(p_in);
	if (wpath_str.is_empty()) {
		return false;
	}
	const Char16String wpath = wpath_str.utf16();
	HANDLE h = ::CreateFileW(
			reinterpret_cast<LPCWSTR>(wpath.get_data()),
			0,
			FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
			nullptr,
			OPEN_EXISTING,
			FILE_FLAG_BACKUP_SEMANTICS,
			nullptr);
	if (h == INVALID_HANDLE_VALUE) {
		return false;
	}
	const DWORD needed = ::GetFinalPathNameByHandleW(h, nullptr, 0, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
	if (needed == 0 || needed > 65536) {
		::CloseHandle(h);
		return false;
	}
	Vector<wchar_t> buf;
	buf.resize(static_cast<int>(needed) + 1);
	const DWORD len = ::GetFinalPathNameByHandleW(h, buf.ptrw(), needed + 1, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
	::CloseHandle(h);
	if (len == 0 || len >= static_cast<DWORD>(buf.size())) {
		return false;
	}
	buf.write[len] = L'\0';
	const String resolved = String::utf16(reinterpret_cast<const char16_t *>(buf.ptr()), static_cast<int>(len));
	r_out = win32_normalize_canonical_path(resolved);
	return !r_out.is_empty();
#endif
}

bool is_within_root(const String &p_candidate, const String &p_root) {
	if (p_root.is_empty() || p_candidate.is_empty()) {
		return false;
	}
	if (fs_paths_equal(p_candidate, p_root)) {
		return true;
	}
	const String prefix = p_root.ends_with("/") ? p_root : (p_root + "/");
	if (p_candidate.length() < prefix.length()) {
		return false;
	}
	return fs_paths_equal(p_candidate.substr(0, prefix.length()), prefix);
}

#if !FLINTWAKE_SHADER_VALIDATE_WIN32
enum class LinkCheckStatus {
	NOT_LINK,
	IS_LINK,
	QUERY_ERROR,
};
#endif

LinkCheckStatus check_symlink_path(const String &p_global_path) {
#if FLINTWAKE_SHADER_VALIDATE_POSIX
	struct stat st = {};
	if (::lstat(p_global_path.utf8().get_data(), &st) != 0) {
		return LinkCheckStatus::QUERY_ERROR;
	}
	return S_ISLNK(st.st_mode) ? LinkCheckStatus::IS_LINK : LinkCheckStatus::NOT_LINK;
#elif FLINTWAKE_SHADER_VALIDATE_WIN32
	const String wpath_str = win32_prepare_path(p_global_path);
	if (wpath_str.is_empty()) {
		return LinkCheckStatus::QUERY_ERROR;
	}
	const Char16String wpath = wpath_str.utf16();
	const DWORD attrs = ::GetFileAttributesW(reinterpret_cast<LPCWSTR>(wpath.get_data()));
	if (attrs == INVALID_FILE_ATTRIBUTES) {
		return LinkCheckStatus::QUERY_ERROR;
	}
	if ((attrs & FILE_ATTRIBUTE_REPARSE_POINT) == 0) {
		return LinkCheckStatus::NOT_LINK;
	}
	return win32_check_name_surrogate_reparse_point(wpath_str);
#endif
}

enum class PathCheckStatus {
	OK,
	NOT_FOUND,
	CONFINEMENT_ERROR,
};

PathCheckStatus validate_confined_global_path(const String &p_global_path, const String &p_root_global, const String &p_real_root, bool &r_is_dir, String &r_err) {
	r_is_dir = false;
	const String norm_global = normalize_fs_slash_path(p_global_path);
	const String norm_root_global = normalize_fs_slash_path(p_root_global);
	const bool is_root_self = fs_paths_equal(norm_global, norm_root_global);

#if FLINTWAKE_SHADER_VALIDATE_POSIX
	struct stat st = {};
	const int stat_rc = is_root_self ? ::stat(norm_global.utf8().get_data(), &st) : ::lstat(norm_global.utf8().get_data(), &st);
	if (stat_rc != 0) {
		const int e = errno;
		if (e == ENOENT || e == ENOTDIR) {
			r_err = vformat("path not found: '%s'", p_global_path);
			return PathCheckStatus::NOT_FOUND;
		}
		r_err = vformat("cannot stat path '%s' (errno=%d)", p_global_path, e);
		return PathCheckStatus::CONFINEMENT_ERROR;
	}
	if (!is_root_self && S_ISLNK(st.st_mode)) {
		r_err = vformat("symlink path rejected: '%s'", p_global_path);
		return PathCheckStatus::CONFINEMENT_ERROR;
	}
	const bool entry_is_dir = S_ISDIR(st.st_mode);
#elif FLINTWAKE_SHADER_VALIDATE_WIN32
	const String wpath_str = win32_prepare_path(norm_global);
	if (wpath_str.is_empty()) {
		r_err = vformat("invalid path rejected: '%s'", p_global_path);
		return PathCheckStatus::CONFINEMENT_ERROR;
	}
	const Char16String wpath = wpath_str.utf16();
	const DWORD attrs = ::GetFileAttributesW(reinterpret_cast<LPCWSTR>(wpath.get_data()));
	if (attrs == INVALID_FILE_ATTRIBUTES) {
		const DWORD e = ::GetLastError();
		if (e == ERROR_FILE_NOT_FOUND || e == ERROR_PATH_NOT_FOUND) {
			r_err = vformat("path not found: '%s'", p_global_path);
			return PathCheckStatus::NOT_FOUND;
		}
		r_err = vformat("cannot query path attributes '%s' (winerr=%ud)", p_global_path, uint32_t(e));
		return PathCheckStatus::CONFINEMENT_ERROR;
	}
	if (!is_root_self && (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
		const LinkCheckStatus rcs = win32_check_name_surrogate_reparse_point(wpath_str);
		if (rcs == LinkCheckStatus::IS_LINK) {
			r_err = vformat("reparse point / symlink path rejected: '%s'", p_global_path);
			return PathCheckStatus::CONFINEMENT_ERROR;
		}
		if (rcs == LinkCheckStatus::QUERY_ERROR) {
			r_err = vformat("cannot inspect reparse point '%s'", p_global_path);
			return PathCheckStatus::CONFINEMENT_ERROR;
		}
	}
	bool entry_is_dir = (attrs & FILE_ATTRIBUTE_DIRECTORY) != 0;
#endif

	String real_cand;
	if (!realpath_str(norm_global, real_cand) || !is_within_root(real_cand, p_real_root)) {
		r_err = vformat("path escapes project root: '%s'", p_global_path);
		return PathCheckStatus::CONFINEMENT_ERROR;
	}
#if FLINTWAKE_SHADER_VALIDATE_WIN32
	if (is_root_self && (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
		const String wreal_str = win32_prepare_path(real_cand);
		const Char16String wreal = wreal_str.utf16();
		const DWORD real_attrs = wreal_str.is_empty() ? INVALID_FILE_ATTRIBUTES : ::GetFileAttributesW(reinterpret_cast<LPCWSTR>(wreal.get_data()));
		if (real_attrs == INVALID_FILE_ATTRIBUTES) {
			r_err = vformat("cannot query resolved project root '%s'", p_global_path);
			return PathCheckStatus::CONFINEMENT_ERROR;
		}
		entry_is_dir = (real_attrs & FILE_ATTRIBUTE_DIRECTORY) != 0;
	}
#endif

	if (!is_root_self) {
		// Check every ancestor strictly between target and project root for symlinks / reparse points.
		bool reached_root = false;
		String probe = normalize_fs_slash_path(norm_global.get_base_dir());
		while (!probe.is_empty()) {
			if (fs_paths_equal(probe, norm_root_global)) {
				reached_root = true;
				break;
			}
			const LinkCheckStatus lcs = check_symlink_path(probe);
			if (lcs == LinkCheckStatus::IS_LINK) {
				r_err = vformat("symlink ancestor rejected in '%s'", p_global_path);
				return PathCheckStatus::CONFINEMENT_ERROR;
			}
			if (lcs == LinkCheckStatus::QUERY_ERROR) {
				r_err = vformat("cannot inspect ancestor path in '%s'", p_global_path);
				return PathCheckStatus::CONFINEMENT_ERROR;
			}
			String rp;
			if (realpath_str(probe, rp) && fs_paths_equal(rp, p_real_root)) {
				reached_root = true;
				break;
			}
			const String parent = normalize_fs_slash_path(probe.get_base_dir());
			if (fs_paths_equal(parent, probe)) {
				break;
			}
			probe = parent;
		}
		if (!reached_root) {
			r_err = vformat("ancestor walk did not reach project root for '%s'", p_global_path);
			return PathCheckStatus::CONFINEMENT_ERROR;
		}
	}
	r_is_dir = entry_is_dir;
	return PathCheckStatus::OK;
}
#endif

bool normalize_target_res_path(const String &p_raw, String &r_res_path, String &r_err) {
	String s = p_raw.strip_edges().replace("\\", "/");
	if (s.is_empty() || s == "." || s == "res://") {
		r_res_path = "res://";
		return true;
	}
	if (s.begins_with("user://") || s.begins_with("uid://")) {
		r_err = vformat("--validate-shaders target must be under res:// (got '%s')", p_raw);
		return false;
	}
#if FLINTWAKE_SHADER_VALIDATE_WIN32
	const bool has_drive_prefix = s.length() >= 2 && is_ascii_alphabet_char(s[0]) && s[1] == ':';
#else
	const bool has_drive_prefix = false;
#endif
	if (s.begins_with("/") || has_drive_prefix || (!s.begins_with("res://") && (s.contains(":/") || s.is_absolute_path()))) {
		r_err = vformat("--validate-shaders target must be res:// or a relative project subpath (got '%s')", p_raw);
		return false;
	}
	if (!s.begins_with("res://")) {
		while (s.begins_with("./")) {
			s = s.substr(2);
		}
		s = "res://" + s;
	}
	const String tail = s.trim_prefix("res://");
#if FLINTWAKE_SHADER_VALIDATE_WIN32
	if (tail.contains(":")) {
		r_err = vformat("invalid ':' character rejected in '%s'", p_raw);
		return false;
	}
	if (has_win32_trailing_dot_or_space_segment(tail)) {
		r_err = vformat("Windows trailing dot/space path segment rejected in '%s'", p_raw);
		return false;
	}
#else
	if (tail.contains(":/")) {
		r_err = vformat("--validate-shaders target must be res:// or a relative project subpath (got '%s')", p_raw);
		return false;
	}
#endif
	if (has_dotdot_segment(s)) {
		r_err = vformat("path traversal '..' rejected in '%s'", p_raw);
		return false;
	}
	const Vector<String> segs = tail.split("/", false);
	Vector<String> clean_segs;
	for (const String &seg : segs) {
		if (seg == ".") {
			continue;
		}
		clean_segs.push_back(seg);
	}
	r_res_path = clean_segs.is_empty() ? String("res://") : ("res://" + String("/").join(clean_segs));
	return true;
}

struct DiscoveryError {
	String path;
	String message;
};

struct DiscoveryStats {
	int skipped_dirs = 0;
	int skipped_symlinks = 0;
	Vector<DiscoveryError> errors;
};

bool is_text_scene_or_resource(const String &p_path) {
	const String extension = p_path.get_extension().to_lower();
	return extension == "tscn" || extension == "tres";
}

bool may_hold_shaders(const String &p_path) {
	return p_path.get_extension().to_lower() == "gdshader" || is_text_scene_or_resource(p_path);
}

struct ShaderSource {
	String name; // Like the path of the resource: res://enemy.tscn::Shader_a1b2c for one inside a scene.
	bool embedded = false;
	String code; // Only of an embedded one. The others are read when it's their turn.
};

// Adds the shaders whose code stands in a scene or resource file. Reads the text, because loading a scene could run scripts.
void collect_embedded_shaders(const String &p_res_path, Vector<ShaderSource> &r_sources) {
	const String text = FileAccess::get_file_as_string(p_res_path);
	int at = 0;
	while ((at = text.find("type=\"Shader\"", at)) >= 0) {
		const int line_start = text.rfind_char('\n', at) + 1;
		const int line_end = text.find_char('\n', at);
		const String header = text.substr(line_start, line_end - line_start);
		at += 1;
		if (line_end < 0 || !(header.begins_with("[sub_resource ") || header.begins_with("[gd_resource "))) {
			continue;
		}
		const int code_start = text.find("\ncode = \"", line_end);
		int next_section = text.find("\n[", line_end);
		if (next_section >= 0 && text.substr(next_section, 11) == "\n[resource]") {
			next_section = text.find("\n[", next_section + 11);
		}
		if (code_start < 0 || (next_section >= 0 && next_section < code_start)) {
			continue; // A shader without code.
		}
		ShaderSource source;
		source.embedded = true;
		source.name = p_res_path;
		if (const int id = header.find(" id=\""); header.begins_with("[sub_resource ") && id >= 0) {
			source.name += "::" + header.substr(id + 5).get_slicec('"', 0);
		}
		int end = code_start + 9;
		while (end < text.length() && text[end] != '"') {
			end += text[end] == '\\' ? 2 : 1;
		}
		Vector<char32_t> code;
		for (int i = code_start + 9; i < MIN(end, text.length()); i++) {
			char32_t c = text[i];
			if (c == '\\' && i + 1 < end) {
				c = text[++i];
				c = c == 'n' ? '\n' : (c == 't' ? '\t' : c);
			}
			code.push_back(c);
		}
		source.code = String::utf32(Span<char32_t>(code.ptr(), code.size()));
		r_sources.push_back(source);
		at = end;
	}
}

void collect_gdshaders_recursive(
		const String &p_res_dir,
		const String &p_real_root,
		bool p_fs_confined,
		Vector<String> &r_files,
		DiscoveryStats &r_stats) {
	Ref<DirAccess> da = DirAccess::open(p_res_dir);
	if (da.is_null()) {
		r_stats.errors.push_back({ p_res_dir, vformat("cannot open directory '%s'", p_res_dir) });
		return;
	}
	Vector<String> subdirs;
	Vector<String> files;
	da->set_include_hidden(true);
	const Error lerr = da->list_dir_begin();
	if (lerr != OK) {
		r_stats.errors.push_back({ p_res_dir, vformat("list_dir_begin failed for '%s' (err=%d)", p_res_dir, int(lerr)) });
		return;
	}
	while (true) {
		const String item = da->get_next();
		if (item.is_empty()) {
			break;
		}
		if (item == "." || item == "..") {
			continue;
		}
		const bool is_dir = da->current_is_dir();
		// Match EditorFileSystem skip rules: skip hidden dirs/files (.godot, .git, .worktrees, .claude, etc.).
		if (item.begins_with(".")) {
			if (is_dir) {
				r_stats.skipped_dirs++;
			}
			continue;
		}
		const String child_res = (p_res_dir == "res://") ? ("res://" + item) : (p_res_dir + "/" + item);
		if (p_fs_confined) {
#if FLINTWAKE_SHADER_VALIDATE_FS_CONFINED
			const String child_global = ProjectSettings::get_singleton()->globalize_path(child_res);
			const LinkCheckStatus lcs = check_symlink_path(child_global);
			if (lcs == LinkCheckStatus::IS_LINK) {
				r_stats.skipped_symlinks++;
				continue;
			}
			if (lcs == LinkCheckStatus::QUERY_ERROR) {
				r_stats.errors.push_back({ child_res, vformat("cannot inspect path '%s'", child_res) });
				continue;
			}
			String real_child;
			if (!realpath_str(child_global, real_child)) {
				r_stats.errors.push_back({ child_res, vformat("cannot resolve path '%s'", child_res) });
				continue;
			}
			if (!is_within_root(real_child, p_real_root)) {
				r_stats.errors.push_back({ child_res, vformat("path escapes project root: '%s'", child_res) });
				continue;
			}
#else
			(void)p_real_root;
#endif
		}
		if (is_dir) {
			// Match EditorFileSystem::_should_skip_directory(): skip project data dir, .gdignore, or nested project.godot.
			const String proj_data_path = ProjectSettings::get_singleton()->get_project_data_path();
			if (child_res == proj_data_path || child_res.begins_with(proj_data_path + "/") ||
					FileAccess::exists(child_res.path_join(".gdignore")) || FileAccess::exists(child_res.path_join("project.godot"))) {
				r_stats.skipped_dirs++;
				continue;
			}
			subdirs.push_back(child_res);
		} else if (may_hold_shaders(item)) {
			files.push_back(child_res);
		}
	}
	da->list_dir_end();

	files.sort();
	subdirs.sort();
	for (const String &f : files) {
		r_files.push_back(f);
	}
	for (const String &d : subdirs) {
		collect_gdshaders_recursive(d, p_real_root, p_fs_confined, r_files, r_stats);
	}
}

// Mirror ShaderPreprocessor::CommentRemover::strip() exactly (shader_preprocessor.cpp:257-311)
// so string/comment parity cannot be bypassed via multiline string quotes or comment tricks.
String strip_comments_matching_preprocessor(const String &p_code) {
	String out;
	const int n = p_code.length();
	int i = 0;
	int strings_open = 0;
	while (i < n) {
		const char32_t c = p_code[i++];
		if (c == '"') {
			if (strings_open <= 0) {
				strings_open++;
			} else {
				strings_open--;
			}
			out += c;
		} else if (c == '/' && strings_open == 0) {
			const char32_t p = (i < n) ? p_code[i] : 0;
			if (p == '/') {
				while (i < n) {
					const char32_t cc = p_code[i++];
					if (cc == '\n') {
						out += '\n';
						break;
					}
				}
			} else if (p == '*') {
				i++;
				while (i < n) {
					const char32_t cc = p_code[i++];
					if (cc == '\n') {
						out += '\n';
					} else if (cc == '*' && i < n && p_code[i] == '/') {
						i++;
						break;
					}
				}
			} else {
				out += c;
			}
		} else if (c == '*' && strings_open == 0 && i < n && p_code[i] == '/') {
			// Unmatched block-comment close — matches CommentRemover.
		} else {
			out += c;
		}
	}
	return out;
}

bool is_ident_char(char32_t p_c) {
	return (p_c >= 'a' && p_c <= 'z') || (p_c >= 'A' && p_c <= 'Z') || (p_c >= '0' && p_c <= '9') || p_c == '_';
}

// Consumes strict upstream backslash-LF line continuation ('\\' immediately followed by '\n',
// matching ShaderPreprocessor::Tokenizer::consume_line_continuations at shader_preprocessor.cpp:92).
// ONLY invoked inside preprocessor directives — NEVER in ordinary code!
bool consume_directive_continuation(const String &p_code, int &r_idx, int &r_line) {
	const int n = p_code.length();
	if (r_idx + 1 < n && p_code[r_idx] == '\\' && p_code[r_idx + 1] == '\n') {
		r_idx += 2;
		r_line++;
		return true;
	}
	return false;
}

bool preflight_includes_recursive(
		const String &p_res_path,
		const String &p_code,
		const String &p_root_global,
		const String &p_real_root,
		bool p_fs_confined,
		int p_depth,
		HashSet<String> &r_visiting,
		HashSet<String> &r_validated,
		String &r_err_file,
		int &r_err_line,
		String &r_err_msg,
		bool p_reject_cycles = false,
		const HashMap<String, String> *p_include_overrides = nullptr) {
	if (p_depth > MAX_INCLUDE_DEPTH) {
		r_err_file = p_res_path;
		r_err_line = 1;
		r_err_msg = vformat("shader #include nesting exceeds maximum depth (%d)", MAX_INCLUDE_DEPTH);
		return false;
	}
	// Reject U+FFFF (Godot ShaderPreprocessor's completion CURSOR marker, silently stripped by
	// Tokenizer::get_identifier) anywhere in shader/include source so directive names can never be obscured.
	int raw_line = 1;
	for (int k = 0; k < p_code.length(); k++) {
		if (p_code[k] == char32_t(0xFFFF)) {
			r_err_file = p_res_path;
			r_err_line = raw_line;
			r_err_msg = "shader source contains disallowed U+FFFF completion cursor character";
			return false;
		}
		if (p_code[k] == '\n') {
			raw_line++;
		}
	}

	const String stripped = strip_comments_matching_preprocessor(p_code);
	const int n = stripped.length();

	// Single O(n) pre-pass indexing every '#' and '"' position + line so bare '#include' lines
	// never degrade into O(n^2) re-scanning on large/hostile files.
	Vector<int> hash_pos;
	Vector<int> hash_line;
	Vector<int> quote_pos;
	Vector<int> quote_line;
	{
		int ln = 1;
		for (int k = 0; k < n; k++) {
			const char32_t ch = stripped[k];
			if (ch == '#') {
				hash_pos.push_back(k);
				hash_line.push_back(ln);
			} else if (ch == '"') {
				quote_pos.push_back(k);
				quote_line.push_back(ln);
			} else if (ch == '\n') {
				ln++;
			}
		}
	}

	HashSet<int> validated_quote_opens;
	int h_cursor = 0;
	int q_cursor = 0;
	int i = 0;
	int line = 1;

	// Scan EVERY '#' directive anywhere in the comment-stripped stream (matching upstream
	// ShaderPreprocessor::next_directive which has no line-start restriction and never skipping
	// #if 0 / #if false branches, closing macro-redefined false, mid-line #endif, and bare #include bypasses).
	while (i < n) {
		while (h_cursor < hash_pos.size() && hash_pos[h_cursor] < i) {
			h_cursor++;
		}
		if (h_cursor >= hash_pos.size()) {
			break;
		}
		i = hash_pos[h_cursor];
		line = hash_line[h_cursor];
		h_cursor++; // consume this '#'

		// Read directive identifier matching ShaderPreprocessor::Tokenizer.
		const int directive_line = line;
		i++; // advance past '#'
		while (i < n) {
			if (consume_directive_continuation(stripped, i, line)) {
				continue;
			}
			if (stripped[i] == ' ' || stripped[i] == '\t' || stripped[i] == '\r') {
				i++;
				continue;
			}
			break;
		}
		String directive;
		while (i < n) {
			if (consume_directive_continuation(stripped, i, line)) {
				continue;
			}
			if (!is_ident_char(stripped[i])) {
				break;
			}
			directive += stripped[i++];
		}

		if (directive != "include") {
			continue;
		}

		// Mirror ShaderPreprocessor::process_include: advance to opening '"' (can cross newlines and '#').
		while (q_cursor < quote_pos.size() && quote_pos[q_cursor] < i) {
			q_cursor++;
		}
		while (h_cursor < hash_pos.size() && hash_pos[h_cursor] < i) {
			h_cursor++;
		}
		if (q_cursor >= quote_pos.size()) {
			// No opening quote anywhere after this bare #include; resume at next '#' if any.
			if (h_cursor < hash_pos.size()) {
				i = hash_pos[h_cursor];
				line = hash_line[h_cursor];
				continue;
			}
			break;
		}

		const int q_open = quote_pos[q_cursor];
		const bool crossed_hash = (h_cursor < hash_pos.size() && hash_pos[h_cursor] < q_open);
		const int first_hash_i = crossed_hash ? hash_pos[h_cursor] : -1;
		const int first_hash_line = crossed_hash ? hash_line[h_cursor] : -1;

		if (q_cursor + 1 >= quote_pos.size()) {
			// Fail closed unconditionally on an unterminated quote: upstream Tokenizer::advance('"')
			// stops at EOF NUL, trims NUL instead of '"', and passes the remaining text to ResourceLoader::load().
			r_err_file = p_res_path;
			r_err_line = directive_line;
			r_err_msg = "unterminated #include quoted path";
			return false;
		}

		const int q_close = quote_pos[q_cursor + 1];
		const int q_close_line = quote_line[q_cursor + 1];
		// If this was a cross-directive scan (bare #include crossed a '#'), rewind to the first crossed '#'
		// after validating the quoted target so every intervening directive is checked too.
		const int resume_i = crossed_hash ? first_hash_i : (q_close + 1);
		const int resume_line = crossed_hash ? first_hash_line : q_close_line;

		if (validated_quote_opens.has(q_open)) {
			// Already validated this exact quoted target on an earlier bare #include — O(1) skip.
			i = resume_i;
			line = resume_line;
			continue;
		}

		// Mirror upstream Tokenizer::advance('"'): DO NOT stop at '\n' — read until closing '"',
		// because upstream keeps embedded '\n' and simplify_path() can fold 'a\n/..' into an escape!
		String inc_raw;
		bool had_newline = false;
		int k = q_open + 1;
		int scan_line = quote_line[q_cursor];
		while (k < q_close) {
			if (consume_directive_continuation(stripped, k, scan_line)) {
				continue;
			}
			const char32_t ch = stripped[k++];
			if (ch == '\n') {
				scan_line++;
				had_newline = true;
			} else if (ch == '\r') {
				had_newline = true;
			}
			inc_raw += ch;
		}

		// Fail closed UNCONDITIONALLY on embedded newline/CR inside quoted #include path
		// (even if a '#' was crossed before '"', e.g. '#include #"/tmp/a\n/../evil.tres"').
		if (had_newline) {
			r_err_file = p_res_path;
			r_err_line = directive_line;
			r_err_msg = "confined #include path must not contain newline characters";
			return false;
		}

		// Do NOT strip edges: upstream ShaderPreprocessor preserves leading/trailing whitespace
		// (so '" inc.gdshaderinc"' loads a different file than '"inc.gdshaderinc"'). Fail closed instead!
		if (inc_raw != inc_raw.strip_edges()) {
			r_err_file = p_res_path;
			r_err_line = directive_line;
			r_err_msg = vformat("confined #include path must not contain leading or trailing whitespace: '%s'", inc_raw);
			return false;
		}
		inc_raw = inc_raw.replace("\\", "/");
		if (inc_raw.is_empty()) {
			validated_quote_opens.insert(q_open);
			i = resume_i;
			line = resume_line;
			continue;
		}

		// Resolve uid:// includes via ResourceUID before confinement (matching ResourceLoader).
		if (inc_raw.begins_with("uid://")) {
			ResourceUID *ruid = ResourceUID::get_singleton();
			if (!ruid) {
				r_err_file = p_res_path;
				r_err_line = directive_line;
				r_err_msg = vformat("ResourceUID unavailable while resolving #include '%s'", inc_raw);
				return false;
			}
			const ResourceUID::ID uid = ruid->text_to_id(inc_raw);
			if (uid == ResourceUID::INVALID_ID || !ruid->has_id(uid)) {
				validated_quote_opens.insert(q_open);
				i = resume_i;
				line = resume_line;
				continue;
			}
			const String resolved_uid_path = ruid->get_id_path(uid);
			if (resolved_uid_path != resolved_uid_path.strip_edges()) {
				r_err_file = p_res_path;
				r_err_line = directive_line;
				r_err_msg = vformat("resolved uid:// #include path must not contain leading or trailing whitespace: '%s'", resolved_uid_path);
				return false;
			}
			inc_raw = resolved_uid_path.replace("\\", "/");
		}

		// Reject absolute, drive-style ('a:/...' or Win32 'a:...'), and non-res:// scheme paths (matching String::is_absolute_path).
#if FLINTWAKE_SHADER_VALIDATE_WIN32
		const bool inc_drive_prefix = inc_raw.length() >= 2 && is_ascii_alphabet_char(inc_raw[0]) && inc_raw[1] == ':';
#else
		const bool inc_drive_prefix = false;
#endif
		if (!inc_raw.begins_with("res://") &&
				(inc_raw.begins_with("/") || inc_drive_prefix || inc_raw.contains(":/") || inc_raw.is_absolute_path() || inc_raw.simplify_path().is_absolute_path())) {
			r_err_file = p_res_path;
			r_err_line = directive_line;
			r_err_msg = vformat("confined #include rejected outside res://: '%s'", inc_raw);
			return false;
		}

		String inc_res;
		if (inc_raw.begins_with("res://")) {
			inc_res = inc_raw;
		} else {
			String base = p_res_path.get_base_dir();
			if (base == "res:") {
				base = "res://";
			}
			inc_res = base.path_join(inc_raw);
		}
		// Normalize relative segments while proving it never escapes res://.
		String rel_tail = inc_res.trim_prefix("res://");
#if FLINTWAKE_SHADER_VALIDATE_WIN32
		if (rel_tail.contains(":")) {
			r_err_file = p_res_path;
			r_err_line = directive_line;
			r_err_msg = vformat("confined #include rejected invalid ':' in '%s'", inc_raw);
			return false;
		}
		if (has_win32_trailing_dot_or_space_segment(rel_tail)) {
			r_err_file = p_res_path;
			r_err_line = directive_line;
			r_err_msg = vformat("confined #include rejected Windows trailing dot/space segment in '%s'", inc_raw);
			return false;
		}
#endif
		const Vector<String> segs = rel_tail.split("/", false);
		Vector<String> norm_segs;
		for (const String &seg : segs) {
			if (seg == ".") {
				continue;
			}
			if (seg == "..") {
				if (norm_segs.is_empty()) {
					r_err_file = p_res_path;
					r_err_line = directive_line;
					r_err_msg = vformat("#include escapes res:// project root: '%s'", inc_raw);
					return false;
				}
				norm_segs.resize(norm_segs.size() - 1);
			} else {
				norm_segs.push_back(seg);
			}
		}
		inc_res = "res://" + String("/").join(norm_segs);

		// Security: ShaderInclude only supports .gdshaderinc — reject other resource types (e.g. .tres)
		// and reject .remap / .import / translation-remapped redirects so ResourceLoader::load can only
		// open the exact confined file verified here.
		if (inc_res.get_extension().to_lower() != "gdshaderinc") {
			r_err_file = p_res_path;
			r_err_line = directive_line;
			r_err_msg = vformat("#include target must use .gdshaderinc extension (got '%s')", inc_res);
			return false;
		}
		if (FileAccess::exists(inc_res + ".remap") || FileAccess::exists(inc_res + ".import") || ResourceLoader::path_remap(inc_res) != inc_res) {
			r_err_file = p_res_path;
			r_err_line = directive_line;
			r_err_msg = vformat("remapped #include target rejected for confinement: '%s'", inc_res);
			return false;
		}

		if (p_fs_confined) {
#if FLINTWAKE_SHADER_VALIDATE_FS_CONFINED
			const String inc_global = ProjectSettings::get_singleton()->globalize_path(inc_res);
			bool is_dir = false;
			String c_err;
			const PathCheckStatus status = validate_confined_global_path(inc_global, p_root_global, p_real_root, is_dir, c_err);
			if (status == PathCheckStatus::CONFINEMENT_ERROR) {
				r_err_file = p_res_path;
				r_err_line = directive_line;
				r_err_msg = c_err;
				return false;
			}
			if (status == PathCheckStatus::NOT_FOUND) {
				// Not on host FS: only allow PCK-backed fallback when PackedData confirms the path;
				// fail closed if FileAccess::exists still sees an unconfined disk file.
				if (!packed_data_has_file(inc_res)) {
					if (FileAccess::exists(inc_res)) {
						r_err_file = p_res_path;
						r_err_line = directive_line;
						r_err_msg = vformat("unconfined #include path rejected: '%s'", inc_res);
						return false;
					}
					if (p_reject_cycles) {
						r_err_file = p_res_path;
						r_err_line = directive_line;
						r_err_msg = vformat("missing #include target: '%s'", inc_res);
						return false;
					}
					validated_quote_opens.insert(q_open);
					i = resume_i;
					line = resume_line;
					continue;
				}
			} else if (is_dir) {
				r_err_file = p_res_path;
				r_err_line = directive_line;
				r_err_msg = vformat("#include target is a directory: '%s'", inc_res);
				return false;
			}
#else
			(void)p_root_global;
			(void)p_real_root;
#endif
		}

		if (r_visiting.has(inc_res)) {
			if (p_reject_cycles) {
				r_err_file = p_res_path;
				r_err_line = directive_line;
				r_err_msg = vformat("cyclic #include detected: '%s'", inc_res);
				return false;
			}
			// Let ShaderPreprocessor produce its canonical cyclic-include diagnostic.
			validated_quote_opens.insert(q_open);
			i = resume_i;
			line = resume_line;
			continue;
		}
		if (r_validated.has(inc_res)) {
			// Already validated in this run — prevents exponential DAG blowup on shared headers.
			validated_quote_opens.insert(q_open);
			i = resume_i;
			line = resume_line;
			continue;
		}
		String inc_code;
		if (p_include_overrides && p_include_overrides->has(inc_res)) {
			inc_code = (*p_include_overrides)[inc_res];
			if (inc_code.utf8().length() > int64_t(MAX_SHADER_FILE_BYTES)) {
				r_err_file = inc_res;
				r_err_line = 1;
				r_err_msg = "included shader file exceeds 4 MiB bound";
				return false;
			}
		} else {
			Ref<FileAccess> f = FileAccess::open(inc_res, FileAccess::READ);
			if (f.is_null()) {
				if (p_reject_cycles) {
					r_err_file = p_res_path;
					r_err_line = directive_line;
					r_err_msg = vformat("unreadable #include target: '%s'", inc_res);
					return false;
				}
				validated_quote_opens.insert(q_open);
				i = resume_i;
				line = resume_line;
				continue;
			}
			if (f->get_length() > MAX_SHADER_FILE_BYTES) {
				r_err_file = inc_res;
				r_err_line = 1;
				r_err_msg = "included shader file exceeds 4 MiB bound";
				return false;
			}
			inc_code = f->get_as_utf8_string();
		}
		r_visiting.insert(inc_res);
		const bool ok = preflight_includes_recursive(inc_res, inc_code, p_root_global, p_real_root, p_fs_confined, p_depth + 1, r_visiting, r_validated, r_err_file, r_err_line, r_err_msg, p_reject_cycles, p_include_overrides);
		r_visiting.erase(inc_res);
		if (!ok) {
			return false;
		}
		r_validated.insert(inc_res);
		validated_quote_opens.insert(q_open);
		i = resume_i;
		line = resume_line;
	}
	return true;
}

// Find 1-based line of active shader_type declaration from preprocessed output (skips inactive #if 0 blocks!).
int find_shader_type_line(const String &p_preprocessed) {
	const String stripped = strip_comments_matching_preprocessor(p_preprocessed);
	const Vector<String> lines = stripped.split("\n");
	int include_depth = 0;
	int root_line = 0;
	for (int i = 0; i < lines.size(); i++) {
		const String t = lines[i].strip_edges();
		if (t.begins_with("@@>")) {
			include_depth++;
			continue;
		}
		if (t.begins_with("@@<")) {
			if (include_depth > 0) {
				include_depth--;
			}
			continue;
		}
		if (include_depth == 0) {
			root_line++;
			if (t.begins_with("shader_type") && (t.length() == 11 || !is_ident_char(t[11]))) {
				return root_line;
			}
		}
	}
	return -1;
}

bool map_shader_type(const String &p_type_str, RSE::ShaderMode &r_mode, uint32_t &r_base_varying) {
	if (p_type_str == "spatial") {
		r_mode = RSE::SHADER_SPATIAL;
		r_base_varying = 15;
		return true;
	}
	if (p_type_str == "canvas_item") {
		r_mode = RSE::SHADER_CANVAS_ITEM;
		r_base_varying = 9;
		return true;
	}
	if (p_type_str == "particles") {
		r_mode = RSE::SHADER_PARTICLES;
		r_base_varying = 10;
		return true;
	}
	if (p_type_str == "sky") {
		r_mode = RSE::SHADER_SKY;
		r_base_varying = 10;
		return true;
	}
	if (p_type_str == "fog") {
		r_mode = RSE::SHADER_FOG;
		r_base_varying = 0;
		return true;
	}
	if (p_type_str == "texture_blit") {
		r_mode = RSE::SHADER_TEXTURE_BLIT;
		r_base_varying = 0;
		return true;
	}
	return false;
}

void emit_shader_validation_event(
		const String &p_shader,
		const String &p_shader_type,
		bool p_ok,
		const String &p_stage,
		const String &p_file,
		int p_line,
		bool p_location_available,
		int p_root_line,
		const String &p_message,
		int p_warning_count) {
	String fields;
	fields += "\"shader\":" + ErrorPipe::json_escape(p_shader, 512);
	fields += ",\"shader_type\":" + ErrorPipe::json_escape(p_shader_type, 64);
	fields += vformat(",\"ok\":%s", p_ok ? "true" : "false");
	fields += ",\"stage\":" + ErrorPipe::json_escape(p_stage, 64);
	fields += ",\"file\":" + ErrorPipe::json_escape(p_file, 512);
	if (p_location_available && p_line > 0) {
		fields += vformat(",\"line\":%d,\"location_available\":true", p_line);
	} else {
		fields += ",\"line\":null,\"location_available\":false";
	}
	if (p_root_line > 0 && p_file != p_shader) {
		fields += vformat(",\"root_line\":%d", p_root_line);
	}
	fields += ",\"message\":" + ErrorPipe::json_escape(p_message, 1024);
	fields += vformat(",\"warning_count\":%d", p_warning_count);
	ErrorPipe::emit_event("shader_validation", p_ok ? "info" : "error", fields.utf8().get_data());
}

// Fix RFC 8259 control-character escapes in JSON::stringify (Godot's String::json_escape emits invalid "\v"
// and passes raw 0x00..0x1f control bytes unescaped).
String fix_rfc8259_json_line(const String &p_raw_json) {
	String out;
	const int n = p_raw_json.length();
	bool in_str = false;
	for (int i = 0; i < n; i++) {
		const char32_t c = p_raw_json[i];
		if (!in_str) {
			if (c == '"') {
				in_str = true;
			}
			out += c;
			continue;
		}
		if (c == '\\' && i + 1 < n) {
			const char32_t nx = p_raw_json[i + 1];
			if (nx == 'v') {
				out += "\\u000b";
				i++;
				continue;
			}
			out += c;
			out += nx;
			i++;
			continue;
		}
		if (c == '"') {
			in_str = false;
			out += c;
			continue;
		}
		if (c < 0x20) {
			out += vformat("\\u%04x", uint32_t(c));
			continue;
		}
		out += c;
	}
	return out;
}

void print_summary_json(const Dictionary &p_summary) {
	// Write canonical single-line JSON directly to stdout so quiet_stdout / CoreGlobals::print_line_enabled=false
	// suppresses all stray Godot banners/logs without silencing the structured JSON summary.
	const String line = fix_rfc8259_json_line(JSON::stringify(p_summary, "", true, true));
	const CharString utf8 = line.utf8();
	if (utf8.length() > 0) {
		std::fwrite(utf8.get_data(), 1, static_cast<size_t>(utf8.length()), stdout);
	}
	std::fputc('\n', stdout);
	std::fflush(stdout);
}

String get_project_rendering_method() {
	if (ProjectSettings::get_singleton() && ProjectSettings::get_singleton()->has_setting("rendering/renderer/rendering_method")) {
		return String(ProjectSettings::get_singleton()->get_setting("rendering/renderer/rendering_method"));
	}
	return String("forward_plus");
}

} // namespace

void AgentShaderValidate::emit_early_error(const String &p_target_path, const String &p_message) {
	const String renderer = RenderingServer::get_singleton()
			? RenderingServer::get_singleton()->get_current_rendering_method()
			: String();
	const String target_label = p_target_path.is_empty() ? String("res://") : p_target_path;
	emit_shader_validation_event(target_label, "", false, "target", target_label, -1, false, -1, p_message, 0);

	Dictionary summary;
	summary["ok"] = false;
	summary["target"] = target_label;
	summary["scanned"] = 0;
	summary["passed"] = 0;
	summary["failed"] = 1;
	summary["warnings"] = 0;
	summary["skipped_dirs"] = 0;
	summary["skipped_symlinks"] = 0;
	summary["renderer"] = renderer;
	summary["project_rendering_method"] = get_project_rendering_method();
	summary["validation"] = "shader_language";
	summary["error"] = p_message;
	Array failures;
	Dictionary f;
	f["shader"] = target_label;
	f["stage"] = "target";
	f["file"] = target_label;
	f["line"] = Variant();
	f["location_available"] = false;
	f["message"] = p_message;
	failures.push_back(f);
	summary["failures"] = failures;
	print_summary_json(summary);
}

Error AgentShaderValidate::run_cli(const String &p_target_path) {
	// Clear locale/translation remaps before validating so project translation_remaps cannot
	// redirect a confined res:// #include to an outside resource path during ResourceLoader::load.
	ResourceLoader::clear_translation_remaps();

	const String renderer = RenderingServer::get_singleton()
			? RenderingServer::get_singleton()->get_current_rendering_method()
			: String();
	const String proj_method = get_project_rendering_method();

	auto fail_early = [&](const String &p_target_label, const String &p_msg) -> Error {
		emit_early_error(p_target_label, p_msg);
		return FAILED;
	};

	if (!ShaderTypes::get_singleton()) {
		return fail_early(p_target_path.is_empty() ? "res://" : p_target_path, "ShaderTypes singleton unavailable");
	}
	if (!ProjectSettings::get_singleton()) {
		return fail_early(p_target_path.is_empty() ? "res://" : p_target_path, "ProjectSettings singleton unavailable");
	}

	String target_res;
	String err;
	if (!normalize_target_res_path(p_target_path, target_res, err)) {
		return fail_early(p_target_path, err);
	}

	const String root_global = ProjectSettings::get_singleton()->globalize_path("res://");
	String real_root = root_global;
	bool fs_confined = false;
#if FLINTWAKE_SHADER_VALIDATE_FS_CONFINED
	if (!root_global.is_empty() && DirAccess::dir_exists_absolute(root_global)) {
		if (!realpath_str(root_global, real_root)) {
			return fail_early(target_res, vformat("cannot resolve project root '%s'", root_global));
		}
		fs_confined = true;
	} else if (!ProjectSettings::get_singleton()->is_using_datapack() || DirAccess::open("res://").is_null()) {
		return fail_early(target_res, vformat("cannot resolve project root '%s'", root_global));
	}
#endif

	bool target_is_dir = false;
	if (fs_confined) {
#if FLINTWAKE_SHADER_VALIDATE_FS_CONFINED
		const String target_global = ProjectSettings::get_singleton()->globalize_path(target_res);
		const PathCheckStatus st = validate_confined_global_path(target_global, root_global, real_root, target_is_dir, err);
		if (st == PathCheckStatus::CONFINEMENT_ERROR) {
			return fail_early(target_res, err);
		}
		if (st == PathCheckStatus::NOT_FOUND) {
			// Check PCK-backed fallback ONLY when PackedData confirms the path exists in a loaded PCK.
			if (packed_data_has_dir(target_res) && DirAccess::open(target_res).is_valid()) {
				target_is_dir = true;
				fs_confined = false;
			} else if (packed_data_has_file(target_res) && FileAccess::exists(target_res)) {
				target_is_dir = false;
				fs_confined = false;
			} else {
				return fail_early(target_res, vformat("target path not found: '%s'", target_res));
			}
		}
#endif
	} else {
		if (DirAccess::open(target_res).is_valid()) {
			target_is_dir = true;
		} else if (FileAccess::exists(target_res)) {
			target_is_dir = false;
		} else {
			return fail_early(target_res, vformat("target path not found: '%s'", target_res));
		}
	}

	Vector<String> shader_files;
	DiscoveryStats disc;
	if (target_is_dir) {
		collect_gdshaders_recursive(target_res, real_root, fs_confined, shader_files, disc);
	} else {
		if (!may_hold_shaders(target_res)) {
			return fail_early(target_res, vformat("target file must be a .gdshader, .tscn or .tres (got '%s')", target_res));
		}
		shader_files.push_back(target_res);
	}
	Vector<ShaderSource> sources;
	for (const String &file : shader_files) {
		if (is_text_scene_or_resource(file)) {
			collect_embedded_shaders(file, sources);
		} else {
			ShaderSource source;
			source.name = file;
			sources.push_back(source);
		}
	}

	// Build safe global shader uniform lookup ONCE from RenderingServer.
	HashMap<StringName, ShaderLanguage::DataType> globals_map;
	if (RenderingServer *rs = RenderingServer::get_singleton()) {
		const Vector<StringName> names = rs->global_shader_parameter_get_list();
		for (const StringName &gname : names) {
			const RSE::GlobalShaderParameterType gvt = rs->global_shader_parameter_get_type(gname);
			if (gvt < RSE::GLOBAL_VAR_TYPE_MAX) {
				globals_map[gname] = ShaderLanguage::DataType(RenderingServer::global_shader_uniform_type_get_shader_datatype(gvt));
			}
		}
	}
	g_active_globals = &globals_map;

	int passed = 0;
	int failed = 0;
	int total_warnings = 0;
	Array invalid_numbers;
	Array failures;
	Array renderer_specific; // These ask which renderer is running, and only the answer for this one was checked.

	// Propagate any directory-discovery errors so partial scans never silently exit 0.
	for (const DiscoveryError &de : disc.errors) {
		failed++;
		emit_shader_validation_event(de.path, "", false, "discover", de.path, -1, false, -1, de.message, 0);
		Dictionary fd;
		fd["shader"] = de.path;
		fd["shader_type"] = "";
		fd["stage"] = "discover";
		fd["file"] = de.path;
		fd["line"] = Variant();
		fd["location_available"] = false;
		fd["message"] = de.message;
		failures.push_back(fd);
	}

	HashSet<String> validated_includes;

	for (const ShaderSource &source : sources) {
		const String &res_path = source.name;
		String shader_type;
		String stage = "ok";
		String err_file = res_path;
		int err_line = -1;
		int root_line = -1;
		bool loc_avail = false;
		String err_msg;
		int warn_count = 0;
		bool ok = true;

		Ref<FileAccess> f = source.embedded ? Ref<FileAccess>() : FileAccess::open(res_path, FileAccess::READ);
		if (!source.embedded && f.is_null()) {
			ok = false;
			stage = "read";
			err_msg = vformat("cannot open shader file '%s'", res_path);
		} else if ((source.embedded ? uint64_t(source.code.length()) : f->get_length()) > MAX_SHADER_FILE_BYTES) {
			ok = false;
			stage = "read";
			err_msg = "shader file exceeds 4 MiB bound";
		}

		String raw_code;
		if (ok) {
			raw_code = source.embedded ? source.code : f->get_as_utf8_string();
			HashSet<String> visiting;
			visiting.insert(res_path);
			if (!preflight_includes_recursive(res_path, raw_code, root_global, real_root, fs_confined, 0, visiting, validated_includes, err_file, err_line, err_msg)) {
				ok = false;
				stage = "include_confinement";
				loc_avail = (err_line > 0);
			}
		}

		String preprocessed;
		if (ok) {
			ShaderPreprocessor pp;
#ifdef TOOLS_ENABLED
			String pp_err;
			List<ShaderPreprocessor::FilePosition> pp_positions;
			const Error pp_res = pp.preprocess_for_editor(raw_code, res_path, preprocessed, &pp_err, &pp_positions);
			if (pp_res != OK) {
				ok = false;
				stage = "preprocess";
				err_msg = pp_err.is_empty() ? "Shader preprocessor error" : pp_err;
				if (!pp_positions.is_empty()) {
					err_file = pp_positions.back()->get().file.is_empty() ? res_path : pp_positions.back()->get().file;
					err_line = pp_positions.back()->get().line;
					root_line = pp_positions.front()->get().line;
					loc_avail = (err_line > 0);
				}
			}
#else
			const Error pp_res = pp.preprocess(raw_code, res_path, preprocessed);
			if (pp_res != OK) {
				ok = false;
				stage = "preprocess";
				err_file = res_path;
				err_line = -1;
				loc_avail = false;
				err_msg = "Shader preprocessor failed (exact diagnostic location requires editor/TOOLS_ENABLED build)";
			}
#endif
		}

		if (ok) {
			HashSet<Ref<ShaderInclude>> includes;
			String unused;
			ShaderPreprocessor().preprocess(raw_code, res_path, unused, &includes);
			bool asks_for_renderer = raw_code.contains("CURRENT_RENDERER");
			for (const Ref<ShaderInclude> &include : includes) {
				asks_for_renderer = asks_for_renderer || (include.is_valid() && include->get_code().contains("CURRENT_RENDERER"));
			}
			if (asks_for_renderer) {
				renderer_specific.push_back(res_path);
			}
		}

		RSE::ShaderMode mode = RSE::SHADER_SPATIAL;
		uint32_t base_varying = 0;
		if (ok) {
			shader_type = ShaderLanguage::get_shader_type(preprocessed);
			if (!map_shader_type(shader_type, mode, base_varying)) {
				ok = false;
				stage = "shader_type";
				err_file = res_path;
				err_line = find_shader_type_line(preprocessed);
				loc_avail = (err_line > 0);
				err_msg = shader_type.is_empty()
						? "Missing shader_type declaration"
						: vformat("Unsupported shader_type '%s'", shader_type);
			}
		}

		if (ok) {
			ShaderLanguage sl;
#ifdef DEBUG_ENABLED
			sl.enable_warning_checking(true);
			sl.set_warning_flags(0xFFFFFFFFu);
#endif
			ShaderLanguage::ShaderCompileInfo comp_info;
			comp_info.functions = ShaderTypes::get_singleton()->get_functions(mode);
			comp_info.render_modes = ShaderTypes::get_singleton()->get_modes(mode);
			comp_info.stencil_modes = ShaderTypes::get_singleton()->get_stencil_modes(mode);
			comp_info.shader_types = ShaderTypes::get_singleton()->get_types();
			comp_info.global_shader_uniform_type_func = &safe_get_global_shader_uniform_type;
			comp_info.base_varying_index = base_varying;

			const Error comp_err = sl.compile(preprocessed, comp_info);
			if (comp_err != OK) {
				ok = false;
				stage = "compile";
				err_msg = sl.get_error_text();
				const Vector<ShaderLanguage::FilePosition> inc_pos = sl.get_include_positions();
				if (inc_pos.size() > 1) {
					err_file = inc_pos[inc_pos.size() - 1].file.is_empty() ? res_path : inc_pos[inc_pos.size() - 1].file;
					err_line = inc_pos[inc_pos.size() - 1].line;
					root_line = inc_pos[0].line;
					loc_avail = (err_line > 0);
				} else {
					err_file = res_path;
					err_line = sl.get_error_line();
					loc_avail = (err_line > 0);
				}
			} else {
				// Explicit global uniform verification (ShaderLanguage only checks this when Engine::is_editor_hint()).
				if (const ShaderLanguage::ShaderNode *snode = sl.get_shader()) {
					for (const KeyValue<StringName, ShaderLanguage::ShaderNode::Uniform> &E : snode->uniforms) {
						if (E.value.scope != ShaderLanguage::ShaderNode::Uniform::SCOPE_GLOBAL) {
							continue;
						}
						if (!globals_map.has(E.key)) {
							ok = false;
							stage = "global_uniform";
							err_file = res_path;
							err_line = -1;
							loc_avail = false;
							err_msg = vformat("Global shader uniform '%s' is not defined in ProjectSettings", String(E.key));
							break;
						}
						if (globals_map[E.key] != E.value.type) {
							ok = false;
							stage = "global_uniform";
							err_file = res_path;
							err_line = -1;
							loc_avail = false;
							err_msg = vformat("Global shader uniform '%s' type mismatch (shader declares '%s', project defines '%s')",
									String(E.key),
									ShaderLanguage::get_datatype_name(E.value.type),
									ShaderLanguage::get_datatype_name(globals_map[E.key]));
							break;
						}
					}
				}
#ifdef DEBUG_ENABLED
				if (ok) {
					for (List<ShaderWarning>::Element *W = sl.get_warnings_ptr(); W; W = W->next()) {
						warn_count++;
						const ShaderWarning &warning = W->get();
						if (warning.get_code() == ShaderWarning::UNCLAMPED_INTERPOLATION) {
							const String included_from = warning.get_extra_args()[0];
							Dictionary found;
							found["shader"] = res_path;
							found["file"] = included_from.is_empty() ? res_path : included_from;
							found["line"] = warning.get_line();
							found["message"] = warning.get_message();
							invalid_numbers.push_back(found);
						}
					}
					total_warnings += warn_count;
				}
#endif
			}
		}

		emit_shader_validation_event(res_path, shader_type, ok, stage, err_file, err_line, loc_avail, root_line, err_msg, warn_count);

		if (ok) {
			passed++;
		} else {
			failed++;
			Dictionary fd;
			fd["shader"] = res_path;
			fd["shader_type"] = shader_type;
			fd["stage"] = stage;
			fd["file"] = err_file;
			fd["line"] = (loc_avail && err_line > 0) ? Variant(err_line) : Variant();
			fd["location_available"] = loc_avail;
			if (root_line > 0 && err_file != res_path) {
				fd["root_line"] = root_line;
			}
			fd["message"] = err_msg;
			failures.push_back(fd);
		}
	}

	g_active_globals = nullptr;

	Dictionary summary;
	summary["ok"] = (failed == 0);
	summary["target"] = target_res;
	summary["scanned"] = sources.size();
	summary["passed"] = passed;
	summary["failed"] = failed;
	summary["warnings"] = total_warnings;
	summary["possible_invalid_numbers"] = invalid_numbers;
	summary["skipped_dirs"] = disc.skipped_dirs;
	summary["skipped_symlinks"] = disc.skipped_symlinks;
	summary["renderer"] = renderer;
	summary["checked_for_this_renderer_only"] = renderer_specific;
	summary["project_rendering_method"] = proj_method;
	summary["validation"] = "shader_language";
	summary["failures"] = failures;
	print_summary_json(summary);
	return failed == 0 ? OK : FAILED;
}

bool AgentShaderValidate::validate_source_for_reload(const String &p_res_path, const String &p_code, bool p_is_include, String &r_err_file, int &r_err_line, String &r_err_msg, const HashMap<String, String> *p_include_overrides) {
	r_err_file = p_res_path;
	r_err_line = -1;
	r_err_msg = String();

	if (!ProjectSettings::get_singleton() || !ShaderTypes::get_singleton()) {
		r_err_msg = "ProjectSettings or ShaderTypes singleton unavailable";
		return false;
	}
	if (p_code.utf8().length() > int64_t(MAX_SHADER_FILE_BYTES)) {
		r_err_msg = "shader file exceeds 4 MiB bound";
		return false;
	}

	const String root_global = ProjectSettings::get_singleton()->globalize_path("res://");
	String real_root;
#if FLINTWAKE_SHADER_VALIDATE_FS_CONFINED
	if (!realpath_str(root_global, real_root)) {
		r_err_msg = "cannot resolve res:// project root";
		return false;
	}
	const bool fs_confined = true;
#else
	const bool fs_confined = false;
#endif

	HashSet<String> visiting;
	HashSet<String> validated_includes;
	visiting.insert(p_res_path);
	if (!preflight_includes_recursive(p_res_path, p_code, root_global, real_root, fs_confined, 0, visiting, validated_includes, r_err_file, r_err_line, r_err_msg, p_is_include, p_include_overrides)) {
		return false;
	}

	if (p_is_include) {
		return true;
	}

	String preprocessed;
	ShaderPreprocessor pp;
	pp.set_include_overrides(p_include_overrides);
#ifdef TOOLS_ENABLED
	String pp_err;
	List<ShaderPreprocessor::FilePosition> pp_positions;
	if (pp.preprocess_for_editor(p_code, p_res_path, preprocessed, &pp_err, &pp_positions) != OK) {
		r_err_msg = pp_err.is_empty() ? "Shader preprocessor error" : pp_err;
		if (!pp_positions.is_empty()) {
			r_err_file = pp_positions.back()->get().file.is_empty() ? p_res_path : pp_positions.back()->get().file;
			r_err_line = pp_positions.back()->get().line;
		}
		return false;
	}
#else
	if (pp.preprocess(p_code, p_res_path, preprocessed) != OK) {
		r_err_msg = "Shader preprocessor failed";
		return false;
	}
#endif

	RSE::ShaderMode mode = RSE::SHADER_SPATIAL;
	uint32_t base_varying = 0;
	const String shader_type = ShaderLanguage::get_shader_type(preprocessed);
	if (!map_shader_type(shader_type, mode, base_varying)) {
		r_err_line = find_shader_type_line(preprocessed);
		r_err_msg = shader_type.is_empty() ? "Missing shader_type declaration" : vformat("Unsupported shader_type '%s'", shader_type);
		return false;
	}

	HashMap<StringName, ShaderLanguage::DataType> globals_map;
	if (Engine::get_singleton() && Engine::get_singleton()->is_editor_hint() && RenderingServer::get_singleton()) {
		const Vector<StringName> names = RenderingServer::get_singleton()->global_shader_parameter_get_list();
		for (const StringName &gname : names) {
			const RSE::GlobalShaderParameterType gvt = RenderingServer::get_singleton()->global_shader_parameter_get_type(gname);
			if (gvt < RSE::GLOBAL_VAR_TYPE_MAX) {
				globals_map[gname] = ShaderLanguage::DataType(RenderingServer::global_shader_uniform_type_get_shader_datatype(gvt));
			}
		}
	} else if (ProjectSettings *ps = ProjectSettings::get_singleton()) {
		static const char *const GLOBAL_VAR_TYPE_NAMES[RSE::GLOBAL_VAR_TYPE_MAX] = {
			"bool",
			"bvec2",
			"bvec3",
			"bvec4",
			"int",
			"ivec2",
			"ivec3",
			"ivec4",
			"rect2i",
			"uint",
			"uvec2",
			"uvec3",
			"uvec4",
			"float",
			"vec2",
			"vec3",
			"vec4",
			"color",
			"rect2",
			"mat2",
			"mat3",
			"mat4",
			"transform_2d",
			"transform",
			"sampler2D",
			"sampler2DArray",
			"sampler3D",
			"samplerCube",
			"samplerExternalOES",
		};
		List<PropertyInfo> settings;
		ps->get_property_list(&settings);
		for (const PropertyInfo &E : settings) {
			if (!E.name.begins_with("shader_globals/")) {
				continue;
			}
			const StringName gname = E.name.get_slicec('/', 1);
			const Variant gv = ps->get_setting(E.name);
			if (gv.get_type() != Variant::DICTIONARY) {
				continue;
			}
			const Dictionary d = gv;
			if (!d.has("type") || !d.has("value")) {
				continue;
			}
			const String type_str = String(d["type"]);
			for (int ti = 0; ti < RSE::GLOBAL_VAR_TYPE_MAX; ti++) {
				if (type_str == GLOBAL_VAR_TYPE_NAMES[ti]) {
					globals_map[gname] = ShaderLanguage::DataType(RenderingServer::global_shader_uniform_type_get_shader_datatype(RSE::GlobalShaderParameterType(ti)));
					break;
				}
			}
		}
	}
	HashMap<StringName, ShaderLanguage::DataType> *prev_globals = g_active_globals;
	g_active_globals = &globals_map;

	ShaderLanguage sl;
	ShaderLanguage::ShaderCompileInfo comp_info;
	comp_info.functions = ShaderTypes::get_singleton()->get_functions(mode);
	comp_info.render_modes = ShaderTypes::get_singleton()->get_modes(mode);
	comp_info.stencil_modes = ShaderTypes::get_singleton()->get_stencil_modes(mode);
	comp_info.shader_types = ShaderTypes::get_singleton()->get_types();
	comp_info.global_shader_uniform_type_func = &safe_get_global_shader_uniform_type;
	comp_info.base_varying_index = base_varying;

	const Error comp_err = sl.compile(preprocessed, comp_info);
	g_active_globals = prev_globals;

	if (comp_err != OK) {
		r_err_msg = sl.get_error_text();
		const Vector<ShaderLanguage::FilePosition> inc_pos = sl.get_include_positions();
		if (inc_pos.size() > 1) {
			r_err_file = inc_pos[inc_pos.size() - 1].file.is_empty() ? p_res_path : inc_pos[inc_pos.size() - 1].file;
			r_err_line = inc_pos[inc_pos.size() - 1].line;
		} else {
			r_err_file = p_res_path;
			r_err_line = sl.get_error_line();
		}
		return false;
	}
	if (const ShaderLanguage::ShaderNode *snode = sl.get_shader()) {
		for (const KeyValue<StringName, ShaderLanguage::ShaderNode::Uniform> &E : snode->uniforms) {
			if (E.value.scope != ShaderLanguage::ShaderNode::Uniform::SCOPE_GLOBAL) {
				continue;
			}
			if (!globals_map.has(E.key)) {
				r_err_msg = vformat("Unknown global shader uniform '%s'", String(E.key));
				return false;
			}
			if (globals_map[E.key] != E.value.type) {
				r_err_msg = vformat("Global shader uniform '%s' type mismatch (shader expects %s, project defines %s)",
						String(E.key), ShaderLanguage::get_datatype_name(E.value.type), ShaderLanguage::get_datatype_name(globals_map[E.key]));
				return false;
			}
		}
	}
	return true;
}

void AgentShaderValidate::collect_direct_includes(const String &p_owner_res_path, const String &p_code, Vector<String> &r_includes) {
	r_includes.clear();
	const String stripped = strip_comments_matching_preprocessor(p_code);
	const int n = stripped.length();
	const String base_dir = p_owner_res_path.get_base_dir();
	int i = 0;
	while (i < n) {
		const int hash = stripped.find_char('#', i);
		if (hash < 0) {
			break;
		}
		int p = hash + 1;
		while (p < n && (stripped[p] == ' ' || stripped[p] == '\t')) {
			p++;
		}
		constexpr const char KW[] = "include";
		if (p + 7 <= n && stripped.substr(p, 7) == KW) {
			p += 7;
			const bool sep_ok = (p < n) && (stripped[p] == ' ' || stripped[p] == '\t' || stripped[p] == '"');
			if (sep_ok) {
				while (p < n && (stripped[p] == ' ' || stripped[p] == '\t')) {
					p++;
				}
				if (p < n && stripped[p] == '"') {
					const int q1 = p + 1;
					const int q2 = stripped.find_char('"', q1);
					if (q2 > q1) {
						String raw = stripped.substr(q1, q2 - q1).strip_edges().replace("\\", "/");
						if (raw.begins_with("uid://") && ResourceUID::get_singleton()) {
							ResourceUID::ID uid = ResourceUID::get_singleton()->text_to_id(raw);
							if (uid != ResourceUID::INVALID_ID && ResourceUID::get_singleton()->has_id(uid)) {
								raw = ResourceUID::get_singleton()->get_id_path(uid);
							} else {
								raw = String();
							}
						}
						if (!raw.is_empty()) {
							if (!raw.begins_with("res://")) {
								String bdir = base_dir;
								if (bdir == "res:") {
									bdir = "res://";
								}
								raw = bdir.path_join(raw);
							}
							raw = raw.simplify_path();
							if (raw.begins_with("res://") && !has_dotdot_segment(raw) && !r_includes.has(raw)) {
								r_includes.push_back(raw);
							}
						}
						i = q2 + 1;
						continue;
					}
				}
			}
		}
		i = hash + 1;
	}
}
