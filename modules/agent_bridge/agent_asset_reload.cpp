/**************************************************************************/
/*  agent_asset_reload.cpp                                                */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_asset_reload.h"

#include "agent_bridge.h"
#include "agent_commands.h"
#include "agent_journal.h"
#include "agent_replay.h"
#include "agent_shader_validate.h"

#include "core/core_string_names.h"
#include "core/error/error_pipe.h"
#include "core/io/file_access.h"
#include "core/io/file_access_memory.h"
#include "core/io/image.h"
#include "core/io/image_loader.h"
#include "core/io/json.h"
#include "core/io/resource.h"
#include "core/io/resource_loader.h"
#include "core/os/os.h"
#include "core/templates/hash_map.h"
#include "core/templates/hash_set.h"
#include "core/templates/pair.h"
#include "scene/2d/sprite_2d.h"
#include "scene/gui/texture_button.h"
#include "scene/gui/texture_rect.h"
#include "scene/main/node.h"
#include "scene/main/scene_tree.h"
#include "scene/resources/atlas_texture.h"
#include "scene/resources/compressed_texture.h"
#include "scene/resources/image_texture.h"
#include "scene/resources/material.h"
#include "scene/resources/placeholder_textures.h"
#include "scene/resources/shader.h"
#include "scene/resources/shader_include.h"
#include "servers/display/display_server.h"
#include "servers/rendering/rendering_server.h"

#include "modules/modules_enabled.gen.h"
#ifndef _3D_DISABLED
#include "scene/3d/physics/collision_object_3d.h"
#include "scene/3d/fog_volume.h"
#include "scene/3d/gpu_particles_3d.h"
#include "scene/3d/mesh_instance_3d.h"
#include "scene/3d/multimesh_instance_3d.h"
#include "scene/3d/node_3d.h"
#include "scene/3d/sprite_3d.h"
#include "scene/3d/world_environment.h"
#include "scene/resources/environment.h"
#include "scene/resources/mesh.h"
#include "scene/resources/multimesh.h"
#include "scene/resources/sky.h"
#ifdef MODULE_GLTF_ENABLED
#include "modules/gltf/gltf_document.h"
#include "modules/gltf/gltf_state.h"
#endif
#endif

#include <cstring>

namespace {

constexpr int MAX_RELOAD_PATHS = 64;
constexpr uint64_t MAX_SHADER_BYTES = 4 * 1024 * 1024;
constexpr uint64_t MAX_TEXTURE_BYTES = 64 * 1024 * 1024;
constexpr int64_t MAX_DECODED_TEX_PIXELS = 3840LL * 2160LL * 4LL; // 33.1M px cap
constexpr int64_t MAX_DECODED_TEX_BYTES = 256LL * 1024LL * 1024LL; // 256 MiB pre-decode working cap
constexpr uint64_t MAX_GLTF_FILE_BYTES = 64 * 1024 * 1024;
constexpr uint64_t MAX_GLTF_JSON_BYTES = 32 * 1024 * 1024;
constexpr int MAX_DATA_URI_BYTES = 16 * 1024 * 1024;
constexpr uint32_t GLB_MAGIC = 0x46546C67u;
constexpr uint32_t GLB_CHUNK_JSON = 0x4E4F534Au;
constexpr uint32_t GLB_CHUNK_BIN = 0x004E4942u;
constexpr const char *META_RELOAD_SRC = "_flintwake_reload_src";
constexpr const char *META_RELOAD_REL = "_flintwake_reload_rel";

uint32_t read_le_u32(const uint8_t *p_ptr) {
	return uint32_t(p_ptr[0]) | (uint32_t(p_ptr[1]) << 8) | (uint32_t(p_ptr[2]) << 16) | (uint32_t(p_ptr[3]) << 24);
}

bool read_file_bytes_bounded(const String &p_global_path, uint64_t p_max_bytes, Vector<uint8_t> &r_bytes, String &r_err) {
	Ref<FileAccess> f = FileAccess::open(p_global_path, FileAccess::READ);
	if (f.is_null()) {
		r_err = vformat("cannot open file '%s'", p_global_path);
		return false;
	}
	const uint64_t len = f->get_length();
	if (len == 0) {
		r_err = "file is empty";
		return false;
	}
	if (len > p_max_bytes) {
		r_err = vformat("file exceeds max allowed size (%d bytes)", int64_t(p_max_bytes));
		return false;
	}
	r_bytes.resize(static_cast<int>(len));
	const uint64_t got = f->get_buffer(r_bytes.ptrw(), len);
	if (got != len) {
		r_err = "short read on file";
		return false;
	}
	return true;
}

bool decode_hex_char(char32_t p_c, int &r_val) {
	if (p_c >= '0' && p_c <= '9') {
		r_val = int(p_c - '0');
		return true;
	}
	if (p_c >= 'a' && p_c <= 'f') {
		r_val = 10 + int(p_c - 'a');
		return true;
	}
	if (p_c >= 'A' && p_c <= 'F') {
		r_val = 10 + int(p_c - 'A');
		return true;
	}
	return false;
}

bool percent_decode_safe(const String &p_in, String &r_out, String &r_err) {
	Vector<uint8_t> bytes;
	const CharString utf8 = p_in.utf8();
	const char *s = utf8.get_data();
	const int len = utf8.length();
	for (int i = 0; i < len; i++) {
		const unsigned char ch = static_cast<unsigned char>(s[i]);
		if (ch == 0) {
			r_err = "URI contains NUL byte";
			return false;
		}
		if (ch == '%') {
			if (i + 2 >= len) {
				r_err = "URI contains truncated percent-escape";
				return false;
			}
			int hi = 0;
			int lo = 0;
			if (!decode_hex_char(char32_t(static_cast<unsigned char>(s[i + 1])), hi) ||
					!decode_hex_char(char32_t(static_cast<unsigned char>(s[i + 2])), lo)) {
				r_err = "URI contains invalid percent-escape";
				return false;
			}
			const uint8_t dec = static_cast<uint8_t>((hi << 4) | lo);
			if (dec == 0) {
				r_err = "URI contains encoded NUL byte";
				return false;
			}
			bytes.push_back(dec);
			i += 2;
		} else {
			bytes.push_back(static_cast<uint8_t>(ch));
		}
	}
	String out;
	if (!bytes.is_empty() && out.append_utf8(reinterpret_cast<const char *>(bytes.ptr()), bytes.size()) != OK) {
		r_err = "URI is not valid UTF-8";
		return false;
	}
	r_out = out;
	return true;
}

// Validates BOTH .gltf text JSON AND .glb binary JSON chunks against external URI escapes,
// matching Godot GLTFDocument::_parse() and exact unstripped lowercase "data:" prefix checks.
bool validate_gltf_or_glb_uris(const AgentJournal *p_journal, const String &p_res_path, const Vector<uint8_t> &p_bytes, String &r_err) {
	if (p_bytes.size() < 2) {
		r_err = "glTF/GLB buffer is too small";
		return false;
	}
	String json_text;
	if (p_bytes.size() >= 4 && read_le_u32(p_bytes.ptr()) == GLB_MAGIC) {
		if (p_bytes.size() < 20) {
			r_err = "truncated GLB header";
			return false;
		}
		const uint32_t version = read_le_u32(p_bytes.ptr() + 4);
		const uint32_t total_len = read_le_u32(p_bytes.ptr() + 8);
		if (version != 2) {
			r_err = vformat("unsupported GLB version %d (expected 2)", int64_t(version));
			return false;
		}
		if (total_len < 20 || uint64_t(total_len) != uint64_t(p_bytes.size())) {
			r_err = "invalid GLB declared length (must equal exact file size)";
			return false;
		}
		const uint32_t chunk0_len = read_le_u32(p_bytes.ptr() + 12);
		const uint32_t chunk0_type = read_le_u32(p_bytes.ptr() + 16);
		if (chunk0_type != GLB_CHUNK_JSON) {
			r_err = "GLB first chunk is not JSON";
			return false;
		}
		if (chunk0_len == 0 || (chunk0_len & 3u) != 0u || uint64_t(chunk0_len) > MAX_GLTF_JSON_BYTES || uint64_t(20) + uint64_t(chunk0_len) > uint64_t(total_len)) {
			r_err = "GLB JSON chunk alignment or bounds invalid";
			return false;
		}
		const uint64_t chunk1_off = uint64_t(20) + uint64_t(chunk0_len);
		if (chunk1_off != uint64_t(total_len)) {
			if (chunk1_off + 8 > uint64_t(total_len)) {
				r_err = "truncated GLB BIN chunk header";
				return false;
			}
			const uint32_t chunk1_len = read_le_u32(p_bytes.ptr() + chunk1_off);
			const uint32_t chunk1_type = read_le_u32(p_bytes.ptr() + chunk1_off + 4);
			if (chunk1_type != GLB_CHUNK_BIN || (chunk1_len & 3u) != 0u || chunk1_off + 8 + uint64_t(chunk1_len) != uint64_t(total_len)) {
				r_err = "invalid GLB BIN chunk header, alignment, or trailing bytes";
				return false;
			}
		}
		if (json_text.append_utf8(reinterpret_cast<const char *>(p_bytes.ptr() + 20), int(chunk0_len)) != OK) {
			r_err = "GLB JSON chunk is not valid UTF-8";
			return false;
		}
	} else {
		if (uint64_t(p_bytes.size()) > MAX_GLTF_JSON_BYTES) {
			r_err = "glTF JSON exceeds 32 MiB bound";
			return false;
		}
		if (json_text.append_utf8(reinterpret_cast<const char *>(p_bytes.ptr()), p_bytes.size()) != OK) {
			r_err = ".gltf file is not valid UTF-8";
			return false;
		}
	}

	Variant parsed = JSON::parse_string(json_text);
	if (parsed.get_type() != Variant::DICTIONARY) {
		r_err = "glTF JSON root must be an object";
		return false;
	}
	const Dictionary root = parsed;
	const String base_dir = p_res_path.get_base_dir();
	const char *KEYS[] = { "buffers", "images" };
	for (const char *key : KEYS) {
		if (!root.has(key)) {
			continue;
		}
		const Variant arr_v = root[key];
		if (arr_v.get_type() != Variant::ARRAY) {
			r_err = vformat("glTF '%s' must be an array", key);
			return false;
		}
		const Array arr = arr_v;
		for (int i = 0; i < arr.size(); i++) {
			if (arr[i].get_type() != Variant::DICTIONARY) {
				r_err = vformat("glTF %s[%d] must be an object", key, i);
				return false;
			}
			const Dictionary item = arr[i];
			if (!item.has("uri")) {
				continue;
			}
			const Variant uv = item["uri"];
			if (uv.get_type() != Variant::STRING) {
				r_err = vformat("glTF %s[%d].uri must be a string", key, i);
				return false;
			}
			const String raw_uri = String(uv);
			// Exact match with Godot GLTFDocument::_parse_buffers/_parse_images (case-sensitive, unstripped).
			if (raw_uri.begins_with("data:")) {
				if (raw_uri.length() > MAX_DATA_URI_BYTES || raw_uri.utf8().length() > MAX_DATA_URI_BYTES) {
					r_err = vformat("glTF %s[%d].uri data: payload exceeds 16 MiB bound", key, i);
					return false;
				}
				continue;
			}
			if (raw_uri.strip_edges().to_lower().begins_with("data:")) {
				r_err = vformat("glTF %s[%d].uri non-canonical data: prefix rejected (must be lowercase unstripped 'data:')", key, i);
				return false;
			}
			if (raw_uri.is_empty() || raw_uri != raw_uri.strip_edges() || raw_uri.contains("?") || raw_uri.contains("#") || raw_uri.contains(":") || raw_uri.contains("\\")) {
				r_err = vformat("glTF %s[%d].uri rejected (empty/whitespace/scheme/query/fragment/backslash): '%s'", key, i, raw_uri);
				return false;
			}
			String decoded;
			if (!percent_decode_safe(raw_uri, decoded, r_err)) {
				return false;
			}
			if (decoded != decoded.strip_edges() || decoded.begins_with("/") || decoded.contains("\\") || decoded.contains(":")) {
				r_err = vformat("glTF %s[%d].uri rejected (whitespace/absolute/backslash/colon): '%s'", key, i, raw_uri);
				return false;
			}
			const Vector<String> segs = decoded.split("/");
			for (const String &seg : segs) {
				if (seg == "..") {
					r_err = vformat("glTF %s[%d].uri traversal '..' rejected: '%s'", key, i, raw_uri);
					return false;
				}
			}
			const String candidate_res = base_dir.path_join(decoded).simplify_path();
			if (!candidate_res.begins_with("res://")) {
				r_err = vformat("glTF %s[%d].uri escaped res://: '%s'", key, i, raw_uri);
				return false;
			}
			const String remapped = ResourceLoader::path_remap(candidate_res);
			if (!remapped.begins_with("res://") || remapped.contains("..")) {
				r_err = vformat("glTF %s[%d].uri path_remap escaped res://: '%s'", key, i, raw_uri);
				return false;
			}
			const String imp_remapped = ResourceLoader::import_remap(remapped);
			if (!imp_remapped.begins_with("res://") || imp_remapped.contains("..")) {
				r_err = vformat("glTF %s[%d].uri import_remap escaped res://: '%s'", key, i, raw_uri);
				return false;
			}
			String out_res;
			String out_global;
			if (p_journal->resolve_confined_res_file(candidate_res, out_res, out_global, r_err) != OK) {
				r_err = vformat("glTF %s[%d].uri escaped confinement: %s", key, i, r_err);
				return false;
			}
			if (remapped != candidate_res && p_journal->resolve_confined_res_file(remapped, out_res, out_global, r_err) != OK) {
				r_err = vformat("glTF %s[%d].uri path_remap escaped confinement: %s", key, i, r_err);
				return false;
			}
			if (imp_remapped != candidate_res && imp_remapped != remapped && p_journal->resolve_confined_res_file(imp_remapped, out_res, out_global, r_err) != OK) {
				r_err = vformat("glTF %s[%d].uri import_remap escaped confinement: %s", key, i, r_err);
				return false;
			}
		}
	}
	return true;
}

uint32_t read_be_u32(const uint8_t *p_ptr) {
	return (uint32_t(p_ptr[0]) << 24) | (uint32_t(p_ptr[1]) << 16) | (uint32_t(p_ptr[2]) << 8) | uint32_t(p_ptr[3]);
}

bool check_image_header_bounds(const Vector<uint8_t> &p_bytes, const String &p_ext, String &r_err) {
	const int64_t sz = p_bytes.size();
	const uint8_t *d = p_bytes.ptr();
	auto check_wh = [&](int64_t p_w, int64_t p_h, int64_t p_worst_bpp, const char *p_fmt) -> bool {
		if (p_w <= 0 || p_h <= 0 || p_w > 16384 || p_h > 16384 || p_w * p_h > MAX_DECODED_TEX_PIXELS) {
			r_err = vformat("%s header dimensions %dx%d exceed pre-decode pixel budget", p_fmt, p_w, p_h);
			return false;
		}
		int64_t total_px = p_w * p_h;
		int64_t mw = p_w;
		int64_t mh = p_h;
		while (mw > 1 || mh > 1) {
			mw = MAX(int64_t(1), mw >> 1);
			mh = MAX(int64_t(1), mh >> 1);
			total_px += mw * mh;
		}
		if (p_worst_bpp <= 0 || total_px > MAX_DECODED_TEX_BYTES / p_worst_bpp) {
			r_err = vformat("%s header estimated decode size (%dx%d, %d px incl. mips @ %d B/px) exceeds pre-decode byte budget", p_fmt, p_w, p_h, total_px, p_worst_bpp);
			return false;
		}
		return true;
	};
	if (p_ext == "png") {
		if (sz < 25 || std::memcmp(d, "\x89PNG\r\n\x1a\n", 8) != 0 || std::memcmp(d + 12, "IHDR", 4) != 0) {
			r_err = "invalid PNG header";
			return false;
		}
		const int64_t bpp = (d[24] == 16) ? 8 : 4;
		return check_wh(int64_t(read_be_u32(d + 16)), int64_t(read_be_u32(d + 20)), bpp, "PNG");
	}
	if (p_ext == "webp") {
		if (sz < 25 || std::memcmp(d, "RIFF", 4) != 0 || std::memcmp(d + 8, "WEBP", 4) != 0) {
			r_err = "invalid WebP header";
			return false;
		}
		if (std::memcmp(d + 12, "VP8X", 4) == 0) {
			if (sz < 30) {
				r_err = "truncated WebP VP8X header";
				return false;
			}
			const int64_t w = 1 + int64_t(d[24]) + (int64_t(d[25]) << 8) + (int64_t(d[26]) << 16);
			const int64_t h = 1 + int64_t(d[27]) + (int64_t(d[28]) << 8) + (int64_t(d[29]) << 16);
			return check_wh(w, h, 4, "WebP");
		}
		if (std::memcmp(d + 12, "VP8L", 4) == 0) {
			const uint32_t bits = read_le_u32(d + 21);
			return check_wh(int64_t((bits & 0x3FFFu) + 1u), int64_t(((bits >> 14) & 0x3FFFu) + 1u), 4, "WebP");
		}
		if (std::memcmp(d + 12, "VP8 ", 4) == 0) {
			if (sz < 30) {
				r_err = "truncated WebP VP8 header";
				return false;
			}
			const int64_t w = int64_t(d[26] | (uint16_t(d[27]) << 8)) & 0x3FFF;
			const int64_t h = int64_t(d[28] | (uint16_t(d[29]) << 8)) & 0x3FFF;
			return check_wh(w, h, 4, "WebP");
		}
		r_err = "unsupported or unknown WebP header chunk";
		return false;
	}
	if (p_ext == "jpg" || p_ext == "jpeg") {
		if (sz < 4 || d[0] != 0xFF || d[1] != 0xD8) {
			r_err = "invalid JPEG SOI header";
			return false;
		}
		int64_t pos = 2;
		while (pos < sz) {
			if (d[pos] != 0xFF) {
				r_err = "malformed JPEG marker stream (non-0xFF byte before SOF)";
				return false;
			}
			while (pos < sz && d[pos] == 0xFF) {
				pos++;
			}
			if (pos >= sz) {
				break;
			}
			const uint8_t marker = d[pos++];
			if (marker == 0xD9 || marker == 0xDA) {
				r_err = "JPEG missing SOF header before SOS/EOI";
				return false;
			}
			if (marker == 0x01 || (marker >= 0xD0 && marker <= 0xD7)) {
				continue;
			}
			if (pos + 2 > sz) {
				r_err = "truncated JPEG segment length";
				return false;
			}
			const int64_t seg_len = (int64_t(d[pos]) << 8) | int64_t(d[pos + 1]);
			if (seg_len < 2 || pos + seg_len > sz) {
				r_err = "truncated JPEG segment";
				return false;
			}
			if ((marker >= 0xC0 && marker <= 0xCF) && marker != 0xC4 && marker != 0xC8 && marker != 0xCC) {
				if (seg_len < 7) {
					r_err = "truncated JPEG SOF segment";
					return false;
				}
				const int64_t h = (int64_t(d[pos + 3]) << 8) | int64_t(d[pos + 4]);
				const int64_t w = (int64_t(d[pos + 5]) << 8) | int64_t(d[pos + 6]);
				return check_wh(w, h, 4, "JPEG");
			}
			pos += seg_len;
		}
		r_err = "JPEG missing SOF header";
		return false;
	}
	if (p_ext == "exr") {
		if (sz < 8 || read_le_u32(d) != 20000630u) {
			r_err = "invalid EXR magic header";
			return false;
		}
		const uint32_t ver_flags = read_le_u32(d + 4);
		if ((ver_flags & ~0xFFu) != 0u) {
			r_err = "unsupported EXR flags (tiled/long-name/deep/multipart rejected pre-decode)";
			return false;
		}
		int64_t pos = 8;
		bool found_dw = false;
		bool found_ch = false;
		bool has_r = false;
		bool has_g = false;
		bool has_b = false;
		bool has_a = false;
		bool has_y = false;
		int64_t exr_channels = 0;
		int64_t dw_w = 0;
		int64_t dw_h = 0;
		while (pos < sz && d[pos] != 0) {
			int64_t name_end = pos;
			while (name_end < sz && d[name_end] != 0) {
				name_end++;
			}
			const int64_t type_start = name_end + 1;
			int64_t type_end = type_start;
			while (type_end < sz && d[type_end] != 0) {
				type_end++;
			}
			if (type_end + 5 > sz) {
				r_err = "truncated EXR header attribute";
				return false;
			}
			const int64_t attr_len = int64_t(read_le_u32(d + type_end + 1));
			const int64_t val_off = type_end + 5;
			if (attr_len < 0 || val_off + attr_len > sz) {
				r_err = "invalid EXR attribute bounds";
				return false;
			}
			if (name_end - pos == 10 && std::memcmp(d + pos, "dataWindow", 10) == 0) {
				if (found_dw || attr_len != 16) {
					r_err = "duplicate or malformed EXR dataWindow attribute";
					return false;
				}
				const int32_t x0 = int32_t(read_le_u32(d + val_off));
				const int32_t y0 = int32_t(read_le_u32(d + val_off + 4));
				const int32_t x1 = int32_t(read_le_u32(d + val_off + 8));
				const int32_t y1 = int32_t(read_le_u32(d + val_off + 12));
				dw_w = int64_t(x1) - int64_t(x0) + 1;
				dw_h = int64_t(y1) - int64_t(y0) + 1;
				found_dw = true;
			} else if (name_end - pos == 8 && std::memcmp(d + pos, "channels", 8) == 0) {
				if (found_ch || type_end - type_start != 6 || std::memcmp(d + type_start, "chlist", 6) != 0 || attr_len <= 1) {
					r_err = "duplicate or malformed EXR channels attribute";
					return false;
				}
				const int64_t val_end = val_off + attr_len;
				int64_t cp = val_off;
				while (cp < val_end && d[cp] != 0) {
					int64_t cname_end = cp;
					while (cname_end < val_end && d[cname_end] != 0) {
						cname_end++;
					}
					if (cname_end == cp || cname_end + 17 > val_end) {
						r_err = "malformed EXR chlist entry";
						return false;
					}
					const uint32_t pix_type = read_le_u32(d + cname_end + 1);
					const uint8_t p_linear = d[cname_end + 5];
					const int32_t x_samp = int32_t(read_le_u32(d + cname_end + 9));
					const int32_t y_samp = int32_t(read_le_u32(d + cname_end + 13));
					if (pix_type > 2u || p_linear > 1u || d[cname_end + 6] != 0 || d[cname_end + 7] != 0 || d[cname_end + 8] != 0 || x_samp <= 0 || y_samp <= 0) {
						r_err = "invalid EXR chlist channel descriptor";
						return false;
					}
					if (cname_end - cp == 1) {
						switch (d[cp]) {
							case 'R':
								has_r = true;
								break;
							case 'G':
								has_g = true;
								break;
							case 'B':
								has_b = true;
								break;
							case 'A':
								has_a = true;
								break;
							case 'Y':
								has_y = true;
								break;
							default:
								break;
						}
					}
					exr_channels++;
					if (exr_channels > 256) {
						r_err = "EXR channel count exceeds pre-decode budget";
						return false;
					}
					cp = cname_end + 17;
				}
				if (cp != val_end - 1 || d[cp] != 0 || exr_channels < 1) {
					r_err = "malformed or empty EXR chlist terminator";
					return false;
				}
				found_ch = true;
			}
			pos = val_off + attr_len;
		}
		if (!found_dw || !found_ch || pos >= sz || d[pos] != 0) {
			r_err = "EXR missing terminating header, dataWindow, or channels attribute";
			return false;
		}
		const bool exr_ch_ok = (has_r && has_g && has_b) || has_y || (!has_a && !has_b && has_r);
		if (!exr_ch_ok) {
			r_err = "unsupported EXR channel combination (requires RGB[A], RG, R, or Y[A])";
			return false;
		}
		return check_wh(dw_w, dw_h, exr_channels * 4 + 16, "EXR");
	}
	r_err = vformat("unsupported image extension '.%s' for pre-decode bounds check", p_ext);
	return false;
}

bool format_can_have_alpha(Image::Format p_fmt) {
	switch (p_fmt) {
		case Image::FORMAT_L8:
		case Image::FORMAT_R8:
		case Image::FORMAT_RG8:
		case Image::FORMAT_RGB8:
		case Image::FORMAT_RGB565:
		case Image::FORMAT_RF:
		case Image::FORMAT_RGF:
		case Image::FORMAT_RGBF:
		case Image::FORMAT_RH:
		case Image::FORMAT_RGH:
		case Image::FORMAT_RGBH:
		case Image::FORMAT_RGBE9995:
		case Image::FORMAT_R16:
		case Image::FORMAT_RG16:
		case Image::FORMAT_RGB16:
		case Image::FORMAT_R16I:
		case Image::FORMAT_RG16I:
		case Image::FORMAT_RGB16I:
			return false;
		default:
			return true;
	}
}

void collect_material_ids_from_node(Node *p_node, HashSet<ObjectID> &r_visited_mats, Vector<ObjectID> &r_mat_ids) {
	auto add_mat = [&](const Ref<Material> &p_mat) {
		Ref<Material> cur = p_mat;
		int guard = 0;
		while (cur.is_valid() && guard < 16) {
			guard++;
			const ObjectID id = cur->get_instance_id();
			if (!r_visited_mats.has(id)) {
				r_visited_mats.insert(id);
				r_mat_ids.push_back(id);
			}
			cur = cur->get_next_pass();
		}
	};

	// Snapshot child ObjectIDs and self ObjectID before virtual mesh/material getters.
	const ObjectID self_id = p_node->get_instance_id();
	Vector<ObjectID> child_ids;
	const int child_cnt = p_node->get_child_count();
	child_ids.resize(child_cnt);
	for (int i = 0; i < child_cnt; i++) {
		child_ids.write[i] = p_node->get_child(i)->get_instance_id();
	}

#ifndef _3D_DISABLED
	if (MeshInstance3D *mi = Object::cast_to<MeshInstance3D>(p_node)) {
		add_mat(mi->get_material_override());
		add_mat(mi->get_material_overlay());
		for (int i = 0; i < mi->get_surface_override_material_count(); i++) {
			add_mat(mi->get_surface_override_material(i));
		}
		Ref<Mesh> mesh = mi->get_mesh();
		if (mesh.is_valid()) {
			for (int i = 0; i < mesh->get_surface_count(); i++) {
				add_mat(mesh->surface_get_material(i));
			}
		}
	} else if (MultiMeshInstance3D *mmi = Object::cast_to<MultiMeshInstance3D>(p_node)) {
		add_mat(mmi->get_material_override());
		Ref<MultiMesh> mm = mmi->get_multimesh();
		if (mm.is_valid() && mm->get_mesh().is_valid()) {
			Ref<Mesh> mesh = mm->get_mesh();
			for (int i = 0; i < mesh->get_surface_count(); i++) {
				add_mat(mesh->surface_get_material(i));
			}
		}
	} else if (WorldEnvironment *we = Object::cast_to<WorldEnvironment>(p_node)) {
		Ref<Environment> env = we->get_environment();
		if (env.is_valid() && env->get_sky().is_valid()) {
			add_mat(env->get_sky()->get_material());
		}
	} else if (FogVolume *fv = Object::cast_to<FogVolume>(p_node)) {
		add_mat(fv->get_material());
	} else if (GPUParticles3D *gp = Object::cast_to<GPUParticles3D>(p_node)) {
		// Snapshot pass meshes BEFORE virtual add_mat()/surface getters that could free gp.
		const int draw_passes = gp->get_draw_passes();
		Vector<Ref<Mesh>> pass_meshes;
		pass_meshes.resize(draw_passes);
		for (int i = 0; i < draw_passes; i++) {
			pass_meshes.write[i] = gp->get_draw_pass_mesh(i);
		}
		add_mat(gp->get_material_override());
		add_mat(gp->get_process_material());
		for (const Ref<Mesh> &pm : pass_meshes) {
			if (pm.is_valid()) {
				for (int s = 0; s < pm->get_surface_count(); s++) {
					add_mat(pm->surface_get_material(s));
				}
			}
		}
	}
#endif
	if (Node *self_now = Object::cast_to<Node>(ObjectDB::get_instance(self_id))) {
		if (CanvasItem *ci = Object::cast_to<CanvasItem>(self_now)) {
			add_mat(ci->get_material());
		}
	}
	for (const ObjectID cid : child_ids) {
		if (Node *ch = Object::cast_to<Node>(ObjectDB::get_instance(cid))) {
			collect_material_ids_from_node(ch, r_visited_mats, r_mat_ids);
		}
	}
}

bool tex_matches_res_path(const Texture2D *p_tex, const String &p_res_path) {
	if (!p_tex) {
		return false;
	}
	if (p_tex->get_path() == p_res_path) {
		return true;
	}
	return p_tex->has_meta(META_RELOAD_SRC) && String(p_tex->get_meta(META_RELOAD_SRC)) == p_res_path;
}

enum SpriteTexSlot {
	SPRITE_SLOT_SINGLE = 0,
	SPRITE_SLOT_TB_NORMAL = 1,
	SPRITE_SLOT_TB_PRESSED = 2,
	SPRITE_SLOT_TB_HOVER = 3,
	SPRITE_SLOT_TB_DISABLED = 4,
	SPRITE_SLOT_TB_FOCUSED = 5,
};

void collect_sprite_textures_in_scene(Node *p_node, const String &p_res_path, Vector<ObjectID> &r_node_ids, Vector<int> &r_slots, Vector<Ref<Texture2D>> &r_textures) {
	if (TextureButton *tb = Object::cast_to<TextureButton>(p_node)) {
		const Pair<SpriteTexSlot, Ref<Texture2D>> slots[5] = {
			{ SPRITE_SLOT_TB_NORMAL, tb->get_texture_normal() },
			{ SPRITE_SLOT_TB_PRESSED, tb->get_texture_pressed() },
			{ SPRITE_SLOT_TB_HOVER, tb->get_texture_hover() },
			{ SPRITE_SLOT_TB_DISABLED, tb->get_texture_disabled() },
			{ SPRITE_SLOT_TB_FOCUSED, tb->get_texture_focused() },
		};
		for (int si = 0; si < 5; si++) {
			if (slots[si].second.is_valid() && tex_matches_res_path(slots[si].second.ptr(), p_res_path)) {
				r_node_ids.push_back(p_node->get_instance_id());
				r_slots.push_back(int(slots[si].first));
				r_textures.push_back(slots[si].second);
			}
		}
	} else {
		Ref<Texture2D> t;
		if (Sprite2D *s2 = Object::cast_to<Sprite2D>(p_node)) {
			t = s2->get_texture();
		} else if (TextureRect *tr = Object::cast_to<TextureRect>(p_node)) {
			t = tr->get_texture();
		}
#ifndef _3D_DISABLED
		else if (Sprite3D *s3 = Object::cast_to<Sprite3D>(p_node)) {
			t = s3->get_texture();
		}
#endif
		if (t.is_valid() && tex_matches_res_path(t.ptr(), p_res_path)) {
			r_node_ids.push_back(p_node->get_instance_id());
			r_slots.push_back(int(SPRITE_SLOT_SINGLE));
			r_textures.push_back(t);
		}
	}
	for (int i = 0; i < p_node->get_child_count(); i++) {
		collect_sprite_textures_in_scene(p_node->get_child(i), p_res_path, r_node_ids, r_slots, r_textures);
	}
}

Ref<Texture2D> get_sprite_texture(Node *p_node, int p_slot) {
	if (TextureButton *tb = Object::cast_to<TextureButton>(p_node)) {
		switch (p_slot) {
			case SPRITE_SLOT_TB_NORMAL:
				return tb->get_texture_normal();
			case SPRITE_SLOT_TB_PRESSED:
				return tb->get_texture_pressed();
			case SPRITE_SLOT_TB_HOVER:
				return tb->get_texture_hover();
			case SPRITE_SLOT_TB_DISABLED:
				return tb->get_texture_disabled();
			case SPRITE_SLOT_TB_FOCUSED:
				return tb->get_texture_focused();
			default:
				return Ref<Texture2D>();
		}
	}
	if (Sprite2D *s2 = Object::cast_to<Sprite2D>(p_node)) {
		return s2->get_texture();
	}
	if (TextureRect *tr = Object::cast_to<TextureRect>(p_node)) {
		return tr->get_texture();
	}
#ifndef _3D_DISABLED
	if (Sprite3D *s3 = Object::cast_to<Sprite3D>(p_node)) {
		return s3->get_texture();
	}
#endif
	return Ref<Texture2D>();
}

void set_sprite_texture(Node *p_node, int p_slot, const Ref<Texture2D> &p_replacement) {
	if (TextureButton *tb = Object::cast_to<TextureButton>(p_node)) {
		switch (p_slot) {
			case SPRITE_SLOT_TB_NORMAL:
				tb->set_texture_normal(p_replacement);
				break;
			case SPRITE_SLOT_TB_PRESSED:
				tb->set_texture_pressed(p_replacement);
				break;
			case SPRITE_SLOT_TB_HOVER:
				tb->set_texture_hover(p_replacement);
				break;
			case SPRITE_SLOT_TB_DISABLED:
				tb->set_texture_disabled(p_replacement);
				break;
			case SPRITE_SLOT_TB_FOCUSED:
				tb->set_texture_focused(p_replacement);
				break;
			default:
				break;
		}
		return;
	}
	if (Sprite2D *s2 = Object::cast_to<Sprite2D>(p_node)) {
		s2->set_texture(p_replacement);
	} else if (TextureRect *tr = Object::cast_to<TextureRect>(p_node)) {
		tr->set_texture(p_replacement);
	}
#ifndef _3D_DISABLED
	else if (Sprite3D *s3 = Object::cast_to<Sprite3D>(p_node)) {
		s3->set_texture(p_replacement);
	}
#endif
}

bool texture_is_proxy_or_unsupported(const Texture2D *p_tex) {
	if (!p_tex) {
		return true;
	}
	if (Object::cast_to<AtlasTexture>(p_tex) != nullptr || Object::cast_to<PlaceholderTexture2D>(p_tex) != nullptr) {
		return true;
	}
	const String cls = p_tex->get_class();
	return cls == "ViewportTexture" || cls == "ExternalTexture" || cls == "CameraTexture";
}

bool apply_image_to_texture(
		const Ref<Texture2D> &p_tex,
		const Ref<Image> &p_src_img,
		const String &p_res_path,
		Ref<ImageTexture> &r_shared_fresh_tex,
		bool &r_needs_ref_swap,
		String &r_err) {
	r_needs_ref_swap = false;
	if (p_tex.is_null() || p_src_img.is_null() || p_src_img->is_empty()) {
		r_err = "null or empty decoded image";
		return false;
	}
	if (texture_is_proxy_or_unsupported(p_tex.ptr())) {
		r_err = vformat("unsupported/proxy texture class '%s' for in-place reload", p_tex->get_class());
		return false;
	}
	Ref<Image> img = p_src_img->duplicate();
	if (img.is_null()) {
		r_err = "failed duplicating decoded image";
		return false;
	}
	if (ImageTexture *it = Object::cast_to<ImageTexture>(p_tex.ptr())) {
		if (it->get_image().is_valid() && it->get_image()->has_mipmaps() && !img->has_mipmaps() && !img->is_compressed()) {
			img->generate_mipmaps();
		}
		it->set_image(img);
		it->set_meta(META_RELOAD_SRC, p_res_path);
		return true;
	}
	// Only call texture_replace on non-proxy CompressedTexture2D with matching dimensions/format/mipmaps.
	// When metadata differs, swap references to a fresh ImageTexture (keeping CPU width/height/format accurate).
	const bool is_ctex = Object::cast_to<CompressedTexture2D>(p_tex.ptr()) != nullptr;
	const bool want_mips = p_tex->has_mipmaps();
	if (want_mips && !img->has_mipmaps() && !img->is_compressed()) {
		img->generate_mipmaps();
	}
	// Only use texture_replace when CompressedTexture2D format cannot carry an alpha cache
	// (CompressedTexture2D::has_alpha() is hardcoded false!) and matches dims/format/mipmaps.
	const bool img_has_alpha = (img->detect_alpha() != Image::ALPHA_NONE);
	const bool meta_matches = is_ctex &&
			!format_can_have_alpha(p_tex->get_format()) &&
			!img_has_alpha &&
			p_tex->get_width() == img->get_width() &&
			p_tex->get_height() == img->get_height() &&
			p_tex->get_format() == img->get_format() &&
			p_tex->has_mipmaps() == img->has_mipmaps();
	if (meta_matches) {
		const RID old_rid = p_tex->get_rid();
		RenderingServer *rs = RenderingServer::get_singleton();
		if (rs && old_rid.is_valid()) {
			const RID new_rid = rs->texture_2d_create(img);
			if (!new_rid.is_valid()) {
				r_err = "texture_2d_create failed";
				return false;
			}
			rs->texture_replace(old_rid, new_rid);
			p_tex->emit_changed();
			return true;
		}
	}
	if (r_shared_fresh_tex.is_null()) {
		r_shared_fresh_tex = ImageTexture::create_from_image(img);
		if (r_shared_fresh_tex.is_null()) {
			r_err = "ImageTexture::create_from_image failed";
			return false;
		}
		// Defer set_path(p_res_path, true) until AFTER all material/sprite swaps complete so
		// clearing ctex->path_cache cannot break tex_matches_res_path() during reference collection.
		r_shared_fresh_tex->set_meta(META_RELOAD_SRC, p_res_path);
	}
	r_needs_ref_swap = true;
	return true;
}

bool shader_depends_transitively_on(AgentJournal *p_journal, const String &p_owner_res_path, const String &p_code, const String &p_target_inc, int p_depth, HashSet<String> &r_visiting) {
	if (p_depth > 25) {
		return false;
	}
	Vector<String> directs;
	AgentShaderValidate::collect_direct_includes(p_owner_res_path, p_code, directs);
	for (const String &inc : directs) {
		if (inc == p_target_inc) {
			return true;
		}
		if (r_visiting.has(inc)) {
			continue;
		}
		r_visiting.insert(inc);
		String inc_code;
		Ref<Resource> cached = ResourceCache::get_ref(inc);
		if (ShaderInclude *si = Object::cast_to<ShaderInclude>(cached.ptr())) {
			inc_code = si->get_code();
		} else {
			String conf_res, conf_global, conf_err;
			if (p_journal && p_journal->resolve_confined_res_file(inc, conf_res, conf_global, conf_err) == OK) {
				Ref<FileAccess> f = FileAccess::open(conf_global, FileAccess::READ);
				if (f.is_valid() && f->get_length() <= MAX_SHADER_BYTES) {
					inc_code = f->get_as_utf8_string();
				}
			}
		}
		if (!inc_code.is_empty() && shader_depends_transitively_on(p_journal, inc, inc_code, p_target_inc, p_depth + 1, r_visiting)) {
			return true;
		}
	}
	return false;
}

#if !defined(_3D_DISABLED) && defined(MODULE_GLTF_ENABLED)
bool mesh_matches_res_path(const Ref<Mesh> &p_mesh, const String &p_res_path) {
	if (p_mesh.is_null()) {
		return false;
	}
	if (p_mesh->has_meta(META_RELOAD_SRC) && String(p_mesh->get_meta(META_RELOAD_SRC)) == p_res_path) {
		return true;
	}
	const String mp = p_mesh->get_path();
	return mp == p_res_path || mp.begins_with(p_res_path + "::");
}

bool node_has_authored_state_recursive(const Node *p_node, const Node *p_inst_root, const Node *p_old_owner) {
	if (!p_node) {
		return false;
	}
	if (!p_node->get_script().is_null() || p_node->is_unique_name_in_owner()) {
		return true;
	}
	if (p_node == p_inst_root && p_old_owner && p_old_owner->is_editable_instance(p_inst_root)) {
		return true;
	}
	if (Object::cast_to<CollisionObject3D>(p_node) != nullptr) {
		return true;
	}
	const String nm = String(p_node->get_name());
	if (nm.ends_with("-col") || nm.ends_with("-colonly") || nm.ends_with("-convcol") || nm.ends_with("-convcolonly")) {
		return true;
	}
	if (const MeshInstance3D *mi = Object::cast_to<MeshInstance3D>(p_node)) {
		if (mi->get_material_override().is_valid() || mi->get_material_overlay().is_valid()) {
			return true;
		}
		for (int si = 0; si < mi->get_surface_override_material_count(); si++) {
			if (mi->get_surface_override_material(si).is_valid()) {
				return true;
			}
		}
	}
	List<Node::GroupInfo> groups;
	p_node->get_groups(&groups);
	for (const Node::GroupInfo &gi : groups) {
		if (!gi.name.is_empty() && !String(gi.name).begins_with("_")) {
			return true;
		}
	}
	List<MethodInfo> signals;
	p_node->get_signal_list(&signals);
	for (const MethodInfo &si : signals) {
		List<Object::Connection> conns;
		p_node->get_signal_connection_list(si.name, &conns);
		for (const Object::Connection &c : conns) {
			Object *target = c.callable.get_object();
			Node *tnode = Object::cast_to<Node>(target);
			if (!tnode || (tnode != p_inst_root && !p_inst_root->is_ancestor_of(tnode))) {
				return true;
			}
		}
	}
	List<Object::Connection> incoming;
	p_node->get_signals_connected_to_this(&incoming);
	for (const Object::Connection &c : incoming) {
		Object *src = c.signal.get_object();
		// Exact native callable_mp match skips ONLY MeshInstance3D's built-in ArrayMesh::changed -> _mesh_changed hook.
		if (const MeshInstance3D *mi = Object::cast_to<MeshInstance3D>(p_node); mi && src && src == mi->get_mesh().ptr() && c.signal.get_name() == CoreStringName(changed) && mi->is_internal_mesh_changed_callable(c.callable)) {
			continue;
		}
		Node *snode = Object::cast_to<Node>(src);
		if (!snode || (snode != p_inst_root && !p_inst_root->is_ancestor_of(snode))) {
			return true;
		}
	}
	for (int i = 0; i < p_node->get_child_count(); i++) {
		Node *ch = p_node->get_child(i);
		// GLTFDocument::generate_scene sets internal node owners to p_inst_root; any child
		// owned by p_old_owner or nullptr is locally/dynamically added and must not be wiped.
		if (ch->get_owner() != p_inst_root) {
			return true;
		}
		if (node_has_authored_state_recursive(ch, p_inst_root, p_old_owner)) {
			return true;
		}
	}
	return false;
}

bool node_has_authored_state(const Node *p_node, const Node *p_old_owner) {
	return node_has_authored_state_recursive(p_node, p_node, p_old_owner);
}

void collect_gltf_instance_ids(Node *p_node, const String &p_res_path, Vector<ObjectID> &r_ids) {
	if (p_node->get_scene_file_path() == p_res_path) {
		r_ids.push_back(p_node->get_instance_id());
		return;
	}
	for (int i = 0; i < p_node->get_child_count(); i++) {
		collect_gltf_instance_ids(p_node->get_child(i), p_res_path, r_ids);
	}
}

void collect_meshes_index(
		Node *p_root,
		Node *p_node,
		const String &p_res_path,
		HashMap<String, Ref<Mesh>> &r_by_rel,
		HashMap<String, Ref<Mesh>> &r_by_name,
		HashMap<String, int> &r_name_counts,
		Vector<Ref<Mesh>> &r_all) {
	if (MeshInstance3D *mi = Object::cast_to<MeshInstance3D>(p_node)) {
		Ref<Mesh> m = mi->get_mesh();
		if (m.is_valid()) {
			const String rel = (p_node == p_root) ? String(".") : String(p_root->get_path_to(p_node));
			if (!m->has_meta(META_RELOAD_SRC)) {
				m->set_meta(META_RELOAD_SRC, p_res_path);
			}
			if (!m->has_meta(META_RELOAD_REL)) {
				m->set_meta(META_RELOAD_REL, rel);
			}
			r_by_rel[rel] = m;
			const String nm = String(mi->get_name());
			r_name_counts[nm] = r_name_counts.has(nm) ? (r_name_counts[nm] + 1) : 1;
			r_by_name[nm] = m;
			r_all.push_back(m);
		}
	}
	for (int i = 0; i < p_node->get_child_count(); i++) {
		collect_meshes_index(p_root, p_node->get_child(i), p_res_path, r_by_rel, r_by_name, r_name_counts, r_all);
	}
}

void collect_mesh_instance_ids_referencing(Node *p_node, const String &p_res_path, Vector<ObjectID> &r_ids) {
	if (MeshInstance3D *mi = Object::cast_to<MeshInstance3D>(p_node)) {
		if (mesh_matches_res_path(mi->get_mesh(), p_res_path)) {
			r_ids.push_back(mi->get_instance_id());
		}
	}
	for (int i = 0; i < p_node->get_child_count(); i++) {
		collect_mesh_instance_ids_referencing(p_node->get_child(i), p_res_path, r_ids);
	}
}

bool mesh_overrides_compatible(const MeshInstance3D *p_mi, const Ref<Mesh> &p_replacement) {
	if (!p_mi || p_replacement.is_null()) {
		return false;
	}
	const int surf_cnt = p_replacement->get_surface_count();
	for (int si = 0; si < p_mi->get_surface_override_material_count(); si++) {
		if (p_mi->get_surface_override_material(si).is_valid() && si >= surf_cnt) {
			return false;
		}
	}
	return true;
}

void plan_child_mesh_swaps(
		Node *p_root,
		Node *p_node,
		const String &p_res_path,
		const HashMap<String, Ref<Mesh>> &p_by_rel,
		const HashMap<String, Ref<Mesh>> &p_by_name,
		const HashMap<String, int> &p_name_counts,
		Vector<Pair<ObjectID, Ref<Mesh>>> &r_plan,
		int &r_total_refs) {
	if (MeshInstance3D *mi = Object::cast_to<MeshInstance3D>(p_node)) {
		Ref<Mesh> cur_m = mi->get_mesh();
		// Match explicit res_path/META_RELOAD_SRC meshes, OR internal runtime GLTFDocument::generate_scene()
		// meshes owned by p_root (empty path, non-PrimitiveMesh). Unrelated local children (owner != p_root) are never touched.
		const bool is_runtime_glb_child = (mi == p_root || mi->get_owner() == p_root) &&
				cur_m.is_valid() && cur_m->get_path().is_empty() && !cur_m->is_class("PrimitiveMesh");
		if (mesh_matches_res_path(cur_m, p_res_path) || is_runtime_glb_child) {
			r_total_refs++;
			const String rel = (p_node == p_root) ? String(".") : String(p_root->get_path_to(p_node));
			const String nm = String(mi->get_name());
			Ref<Mesh> rep;
			// Try exact node rel path FIRST so two nodes sharing one mesh never collide on META_RELOAD_REL.
			if (p_by_rel.has(rel)) {
				rep = p_by_rel[rel];
			} else if (cur_m.is_valid() && cur_m->has_meta(META_RELOAD_REL)) {
				const String meta_rel = String(cur_m->get_meta(META_RELOAD_REL));
				if (p_by_rel.has(meta_rel)) {
					rep = p_by_rel[meta_rel];
				}
			}
			if (rep.is_null() && p_name_counts.has(nm) && p_name_counts[nm] == 1 && p_by_name.has(nm)) {
				rep = p_by_name[nm];
			}
			if (rep.is_valid() && mesh_overrides_compatible(mi, rep)) {
				r_plan.push_back(Pair<ObjectID, Ref<Mesh>>(mi->get_instance_id(), rep));
			}
		}
	}
	for (int c = 0; c < p_node->get_child_count(); c++) {
		plan_child_mesh_swaps(p_root, p_node->get_child(c), p_res_path, p_by_rel, p_by_name, p_name_counts, r_plan, r_total_refs);
	}
}
#endif

} // namespace

Dictionary AgentAssetReload::execute(AgentBridge *p_bridge, SceneTree *p_tree, const Dictionary &p_args, bool &r_is_error) {
	const uint64_t start_usec = OS::get_singleton()->get_ticks_usec();
	r_is_error = false;
	Dictionary out;

	if (AgentReplay *replay = p_bridge ? p_bridge->get_replay() : nullptr; replay && replay->is_active_session()) {
		r_is_error = true;
		out["error"] = "cannot call asset_reload while replay_tape recording or playback is active";
		return out;
	}
	AgentJournal *journal = p_bridge ? p_bridge->get_journal() : nullptr;
	if (!p_tree || !journal || !journal->is_initialized()) {
		r_is_error = true;
		out["error"] = "asset_reload requires an active SceneTree and initialized agent journal";
		return out;
	}

	if (!p_args.has("paths") || p_args["paths"].get_type() != Variant::ARRAY) {
		r_is_error = true;
		out["error"] = "argument 'paths' must be a non-empty array of res:// paths";
		return out;
	}
	const Array paths = p_args["paths"];
	if (paths.is_empty() || paths.size() > MAX_RELOAD_PATHS) {
		r_is_error = true;
		out["error"] = vformat("argument 'paths' must contain 1..%d entries", MAX_RELOAD_PATHS);
		return out;
	}
	bool run_lint = true;
	if (p_args.has("lint")) {
		if (p_args["lint"].get_type() != Variant::BOOL) {
			r_is_error = true;
			out["error"] = "argument 'lint' must be a boolean";
			return out;
		}
		run_lint = bool(p_args["lint"]);
	}

	Node *cur_scene = p_tree->get_current_scene();
	ObjectID cur_scene_id = cur_scene ? cur_scene->get_instance_id() : ObjectID();
	HashSet<ObjectID> visited_mats;
	Vector<ObjectID> scene_mat_ids;
	bool mats_dirty = false;
	if (cur_scene) {
		collect_material_ids_from_node(cur_scene, visited_mats, scene_mat_ids);
	}
	auto sync_scene_cache = [&](bool p_force_rebuild = false) {
		Node *now = p_tree->get_current_scene();
		const ObjectID now_id = now ? now->get_instance_id() : ObjectID();
		if (p_force_rebuild || now_id != cur_scene_id) {
			cur_scene = now;
			cur_scene_id = now_id;
			visited_mats.clear();
			scene_mat_ids.clear();
			if (cur_scene) {
				collect_material_ids_from_node(cur_scene, visited_mats, scene_mat_ids);
				// Re-check current scene after virtual mesh/material getters inside collect_material_ids_from_node().
				Node *after = p_tree->get_current_scene();
				const ObjectID after_id = after ? after->get_instance_id() : ObjectID();
				if (after_id != cur_scene_id) {
					cur_scene = after;
					cur_scene_id = after_id;
					visited_mats.clear();
					scene_mat_ids.clear();
					mats_dirty = true;
				}
			}
		}
	};

	Vector<String> dummy_err_lines;
	uint64_t seq_before = 0;
	uint64_t gap_before = 0;
	ErrorPipe::tail_ring(UINT64_MAX, 1, dummy_err_lines, seq_before, gap_before, false);
	const ErrorPipe::Counts counts_before = ErrorPipe::get_counts();
	bool shader_errors_truncated = false;
	uint64_t shader_error_gap = 0;

	Array reloaded;
	Array failed;
	Array shader_errors;
	int updated_nodes = 0;
	int updated_resources = 0;
	bool any_shader_error = false;
	bool mutated_scene = false;

	auto push_failure = [&](const String &p_path, const String &p_msg) {
		Dictionary fd;
		fd["path"] = p_path;
		fd["error"] = p_msg;
		failed.push_back(fd);
	};

	auto push_shader_error = [&](const String &p_path, const String &p_file, int p_line, const String &p_msg) {
		any_shader_error = true;
		Dictionary se;
		se["path"] = p_path;
		se["file"] = p_file;
		se["line"] = p_line > 0 ? Variant(p_line) : Variant();
		se["message"] = p_msg;
		shader_errors.push_back(se);
		push_failure(p_path, p_msg);
	};

	for (int i = 0; i < paths.size(); i++) {
		const bool force_sync = mats_dirty;
		mats_dirty = false;
		sync_scene_cache(force_sync);
		if (mats_dirty) {
			mats_dirty = false;
			sync_scene_cache(true);
		}
		if (paths[i].get_type() != Variant::STRING) {
			push_failure(String(paths[i]), "path entry must be a string");
			continue;
		}
		const String raw_path = String(paths[i]);
		String res_path;
		String global_path;
		String err;
		const String raw_ext = raw_path.get_extension().to_lower();
		if (journal->resolve_confined_res_file(raw_path, res_path, global_path, err) != OK) {
			if (raw_ext == "gdshader" || raw_ext == "gdshaderinc") {
				push_shader_error(raw_path, raw_path, -1, err);
			} else {
				push_failure(raw_path, err);
			}
			continue;
		}
		const String ext = res_path.get_extension().to_lower();

		if (ext == "gdshader" || ext == "gdshaderinc") {
			const bool is_inc = (ext == "gdshaderinc");
			Vector<uint8_t> raw_bytes;
			if (!read_file_bytes_bounded(global_path, MAX_SHADER_BYTES, raw_bytes, err)) {
				push_shader_error(res_path, res_path, -1, err);
				continue;
			}
			if (std::memchr(raw_bytes.ptr(), 0, static_cast<size_t>(raw_bytes.size())) != nullptr) {
				push_shader_error(res_path, res_path, -1, "shader file contains NUL byte");
				continue;
			}
			String code;
			if (code.append_utf8(reinterpret_cast<const char *>(raw_bytes.ptr()), raw_bytes.size()) != OK) {
				push_shader_error(res_path, res_path, -1, "shader file is not valid UTF-8");
				continue;
			}

			String err_file;
			int err_line = -1;
			String err_msg;
			if (!AgentShaderValidate::validate_source_for_reload(res_path, code, is_inc, err_file, err_line, err_msg)) {
				push_shader_error(res_path, err_file, err_line, err_msg);
				continue;
			}

			if (is_inc) {
				// Stage and validate EVERY exact transitive live Shader consumer (plus all Shaders
				// connected to this ShaderInclude's changed signal) BEFORE committing set_code()
				// so broken .gdshaderinc edits never poison ErrorPipe::active_shader_errors.
				HashSet<ObjectID> dep_shader_ids;
				HashSet<ObjectID> connected_by_si;
				Vector<ObjectID> dep_list;
				Ref<Resource> cached_inc = ResourceCache::get_ref(res_path);
				if (ShaderInclude *si = Object::cast_to<ShaderInclude>(cached_inc.ptr())) {
					List<Object::Connection> conns;
					si->get_signal_connection_list(CoreStringName(changed), &conns);
					for (const Object::Connection &c : conns) {
						if (Shader *sh = Object::cast_to<Shader>(c.callable.get_object())) {
							const ObjectID sid = sh->get_instance_id();
							connected_by_si.insert(sid);
							if (!dep_shader_ids.has(sid)) {
								dep_shader_ids.insert(sid);
								dep_list.push_back(sid);
							}
						}
					}
				}
				for (const ObjectID mid : scene_mat_ids) {
					Ref<ShaderMaterial> sm(Object::cast_to<ShaderMaterial>(ObjectDB::get_instance(mid)));
					if (sm.is_null() || sm->get_shader().is_null()) {
						continue;
					}
					Ref<Shader> sh = sm->get_shader();
					const ObjectID sid = sh->get_instance_id();
					if (dep_shader_ids.has(sid)) {
						continue;
					}
					const String owner = sh->get_path().is_empty() ? res_path : sh->get_path();
					HashSet<String> visiting;
					visiting.insert(owner);
					if (shader_depends_transitively_on(journal, owner, sh->get_code(), res_path, 0, visiting)) {
						dep_shader_ids.insert(sid);
						dep_list.push_back(sid);
					}
				}
				bool dep_failed = false;
				HashMap<String, String> inc_overrides;
				inc_overrides.insert(res_path, code);
				for (const ObjectID sid : dep_list) {
					Ref<Shader> sh(Object::cast_to<Shader>(ObjectDB::get_instance(sid)));
					if (sh.is_null()) {
						continue;
					}
					const String spath = sh->get_path().is_empty() ? res_path : sh->get_path();
					if (!AgentShaderValidate::validate_source_for_reload(spath, sh->get_code(), false, err_file, err_line, err_msg, &inc_overrides)) {
						push_shader_error(res_path, err_file, err_line, vformat("dependent shader '%s': %s", spath, err_msg));
						dep_failed = true;
					}
				}
				if (dep_failed) {
					continue;
				}
				if (ShaderInclude *si = Object::cast_to<ShaderInclude>(cached_inc.ptr())) {
					si->set_code(code);
					updated_resources++;
					mutated_scene = true;
					mats_dirty = true;
					sync_scene_cache();
				}
				for (const ObjectID sid : dep_list) {
					if (connected_by_si.has(sid)) {
						// Already recompiled via ShaderInclude::emit_changed(); avoid double compile.
						updated_resources++;
						mutated_scene = true;
						continue;
					}
					if (Ref<Shader> sh(Object::cast_to<Shader>(ObjectDB::get_instance(sid))); sh.is_valid()) {
						sh->set_code(sh->get_code());
						updated_resources++;
						mutated_scene = true;
						mats_dirty = true;
						sync_scene_cache();
					}
				}
			} else {
				HashSet<ObjectID> updated_shaders;
				Ref<Resource> cached = ResourceCache::get_ref(res_path);
				if (Shader *sh = Object::cast_to<Shader>(cached.ptr())) {
					updated_shaders.insert(sh->get_instance_id());
					sh->set_code(code);
					updated_resources++;
					mutated_scene = true;
					mats_dirty = true;
					sync_scene_cache();
				}
				const Vector<ObjectID> mat_snapshot = scene_mat_ids;
				for (const ObjectID mid : mat_snapshot) {
					Ref<ShaderMaterial> sm(Object::cast_to<ShaderMaterial>(ObjectDB::get_instance(mid)));
					if (sm.is_null() || sm->get_shader().is_null()) {
						continue;
					}
					Ref<Shader> sh = sm->get_shader();
					if (sh->get_path() == res_path && !updated_shaders.has(sh->get_instance_id())) {
						updated_shaders.insert(sh->get_instance_id());
						sh->set_code(code);
						updated_resources++;
						mutated_scene = true;
						mats_dirty = true;
						sync_scene_cache();
					}
				}
			}
			reloaded.push_back(res_path);
			continue;
		}

		if (ext == "png" || ext == "exr" || ext == "webp" || ext == "jpg" || ext == "jpeg") {
			Vector<uint8_t> tex_bytes;
			if (!read_file_bytes_bounded(global_path, MAX_TEXTURE_BYTES, tex_bytes, err)) {
				push_failure(res_path, err);
				continue;
			}
			if (!check_image_header_bounds(tex_bytes, ext, err)) {
				push_failure(res_path, err);
				continue;
			}
			Ref<FileAccessMemory> mem_fa;
			mem_fa.instantiate();
			if (mem_fa->open_custom(tex_bytes.ptr(), tex_bytes.size()) != OK) {
				push_failure(res_path, "failed opening in-memory texture buffer");
				continue;
			}
			Ref<Image> img;
			img.instantiate();
			const Error lerr = ImageLoader::load_image(global_path, img, mem_fa, ImageFormatLoader::FLAG_NONE);
			if (lerr != OK || img.is_null() || img->is_empty()) {
				push_failure(res_path, vformat("failed decoding image '%s' (err=%d)", res_path, int(lerr)));
				continue;
			}
			const int64_t pixels = int64_t(img->get_width()) * int64_t(img->get_height());
			if (img->get_width() <= 0 || img->get_height() <= 0 || pixels > MAX_DECODED_TEX_PIXELS) {
				push_failure(res_path, vformat("decoded texture dimensions %dx%d exceed max pixel budget", img->get_width(), img->get_height()));
				continue;
			}

			HashSet<ObjectID> updated_tex_ids;
			HashSet<ObjectID> swapped_tex_ids;
			Ref<ImageTexture> shared_fresh;
			String tex_err;
			bool any_tex_err = false;

			auto handle_tex_failure = [&](const String &p_msg) {
				push_failure(res_path, p_msg.is_empty() ? "texture reload failed" : p_msg);
				any_tex_err = true;
			};

			// Collect sprite/node refs BEFORE any set_path(..., true) takeover so path_cache stays intact.
			Vector<ObjectID> sprite_node_ids;
			Vector<int> sprite_slots;
			Vector<Ref<Texture2D>> sprite_textures;
			if (cur_scene) {
				collect_sprite_textures_in_scene(cur_scene, res_path, sprite_node_ids, sprite_slots, sprite_textures);
			}

			Ref<Resource> cached = ResourceCache::get_ref(res_path);
			if (Texture2D *ctex = Object::cast_to<Texture2D>(cached.ptr())) {
				bool need_swap = false;
				if (apply_image_to_texture(Ref<Texture2D>(ctex), img, res_path, shared_fresh, need_swap, tex_err)) {
					const ObjectID cid = ctex->get_instance_id();
					updated_tex_ids.insert(cid);
					if (need_swap) {
						swapped_tex_ids.insert(cid);
					}
					updated_resources++;
					mutated_scene = true;
				} else {
					handle_tex_failure(tex_err);
					continue;
				}
			}
			for (const ObjectID mid : scene_mat_ids) {
				Object *mo = ObjectDB::get_instance(mid);
				if (Ref<BaseMaterial3D> bm(Object::cast_to<BaseMaterial3D>(mo)); bm.is_valid()) {
					for (int slot = 0; slot < BaseMaterial3D::TEXTURE_MAX; slot++) {
						const BaseMaterial3D::TextureParam tp = static_cast<BaseMaterial3D::TextureParam>(slot);
						Ref<Texture2D> t = bm->get_texture(tp);
						if (t.is_null() || !tex_matches_res_path(t.ptr(), res_path)) {
							continue;
						}
						const ObjectID tid = t->get_instance_id();
						if (updated_tex_ids.has(tid)) {
							if (swapped_tex_ids.has(tid) && shared_fresh.is_valid()) {
								bm->set_texture(tp, shared_fresh);
							}
							continue;
						}
						bool need_swap = false;
						String local_err;
						if (apply_image_to_texture(t, img, res_path, shared_fresh, need_swap, local_err)) {
							updated_tex_ids.insert(tid);
							updated_resources++;
							mutated_scene = true;
							if (need_swap && shared_fresh.is_valid()) {
								swapped_tex_ids.insert(tid);
								bm->set_texture(tp, shared_fresh);
							}
						} else {
							handle_tex_failure(local_err);
						}
					}
				} else if (Ref<ShaderMaterial> sm(Object::cast_to<ShaderMaterial>(mo)); sm.is_valid()) {
					Ref<Shader> sm_shader = sm->get_shader();
					if (sm_shader.is_valid()) {
						List<PropertyInfo> ulist;
						sm_shader->get_shader_uniform_list(&ulist, false);
						for (const PropertyInfo &pi : ulist) {
							const Variant pv = sm->get_shader_parameter(pi.name);
							if (pv.get_type() == Variant::OBJECT) {
								if (Texture2D *st = Object::cast_to<Texture2D>(Object::cast_to<Object>(pv))) {
									if (!tex_matches_res_path(st, res_path)) {
										continue;
									}
									const ObjectID sid = st->get_instance_id();
									if (updated_tex_ids.has(sid)) {
										if (swapped_tex_ids.has(sid) && shared_fresh.is_valid()) {
											sm->set_shader_parameter(pi.name, shared_fresh);
										}
										continue;
									}
									bool need_swap = false;
									String local_err;
									if (apply_image_to_texture(Ref<Texture2D>(st), img, res_path, shared_fresh, need_swap, local_err)) {
										updated_tex_ids.insert(sid);
										updated_resources++;
										mutated_scene = true;
										if (need_swap && shared_fresh.is_valid()) {
											swapped_tex_ids.insert(sid);
											sm->set_shader_parameter(pi.name, shared_fresh);
										}
									} else {
										handle_tex_failure(local_err);
									}
								}
							}
						}
						List<StringName> def_names;
						sm_shader->get_default_texture_parameter_list(&def_names);
						for (const StringName &dn : def_names) {
							Ref<Texture> dt = sm_shader->get_default_texture_parameter(dn);
							if (Texture2D *t2 = Object::cast_to<Texture2D>(dt.ptr())) {
								if (!tex_matches_res_path(t2, res_path)) {
									continue;
								}
								const ObjectID t2id = t2->get_instance_id();
								if (updated_tex_ids.has(t2id)) {
									if (swapped_tex_ids.has(t2id) && shared_fresh.is_valid()) {
										sm_shader->set_default_texture_parameter(dn, shared_fresh);
									}
									continue;
								}
								bool need_swap = false;
								String local_err;
								if (apply_image_to_texture(Ref<Texture2D>(t2), img, res_path, shared_fresh, need_swap, local_err)) {
									updated_tex_ids.insert(t2id);
									updated_resources++;
									mutated_scene = true;
									if (need_swap && shared_fresh.is_valid()) {
										swapped_tex_ids.insert(t2id);
										sm_shader->set_default_texture_parameter(dn, shared_fresh);
									}
								} else {
									handle_tex_failure(local_err);
								}
							}
						}
					}
				}
			}
			// Handle Sprite2D/TextureRect/Sprite3D/TextureButton per-texture (never overwrite in-place ImageTexture).
			for (int si = 0; si < sprite_node_ids.size(); si++) {
				const int sslot = sprite_slots[si];
				Ref<Texture2D> st = sprite_textures[si];
				const ObjectID stid = st->get_instance_id();
				if (updated_tex_ids.has(stid)) {
					if (swapped_tex_ids.has(stid) && shared_fresh.is_valid()) {
						if (Node *sn = Object::cast_to<Node>(ObjectDB::get_instance(sprite_node_ids[si])); sn && sn->is_inside_tree() && get_sprite_texture(sn, sslot) == st) {
							set_sprite_texture(sn, sslot, shared_fresh);
							mats_dirty = true;
						}
					}
					continue;
				}
				bool need_swap = false;
				String local_err;
				if (apply_image_to_texture(st, img, res_path, shared_fresh, need_swap, local_err)) {
					updated_tex_ids.insert(stid);
					updated_resources++;
					mutated_scene = true;
					mats_dirty = true;
					if (need_swap && shared_fresh.is_valid()) {
						swapped_tex_ids.insert(stid);
						// Re-resolve sn AFTER apply_image_to_texture() (script-virtual has_mipmaps() may mutate scene).
						if (Node *sn = Object::cast_to<Node>(ObjectDB::get_instance(sprite_node_ids[si])); sn && sn->is_inside_tree() && get_sprite_texture(sn, sslot) == st) {
							set_sprite_texture(sn, sslot, shared_fresh);
						}
					}
				} else {
					handle_tex_failure(local_err);
				}
			}
			// Now safe to transfer ResourceCache ownership to shared_fresh (all swapped refs already updated).
			if (!swapped_tex_ids.is_empty() && shared_fresh.is_valid()) {
				shared_fresh->set_path(res_path, true);
			}
			if (mutated_scene) {
				mats_dirty = true;
			}
			if (!any_tex_err) {
				reloaded.push_back(res_path);
			}
			continue;
		}

		if (ext == "glb" || ext == "gltf") {
#if defined(_3D_DISABLED) || !defined(MODULE_GLTF_ENABLED)
			push_failure(res_path, "glTF reload unavailable (3D or glTF module disabled)");
			continue;
#else
			Vector<uint8_t> gltf_bytes;
			if (!read_file_bytes_bounded(global_path, MAX_GLTF_FILE_BYTES, gltf_bytes, err)) {
				push_failure(res_path, err);
				continue;
			}
			if (!validate_gltf_or_glb_uris(journal, res_path, gltf_bytes, err)) {
				push_failure(res_path, err);
				continue;
			}
			PackedByteArray pba;
			pba.resize(gltf_bytes.size());
			memcpy(pba.ptrw(), gltf_bytes.ptr(), size_t(gltf_bytes.size()));

			Ref<GLTFDocument> doc;
			doc.instantiate();
			Ref<GLTFState> state;
			state.instantiate();
			state->set_filename(global_path.get_file().get_basename());
			// GLTFDocument::append_from_buffer calls p_base_path.get_base_dir() internally (gltf_document.cpp:7360),
			// so pass the full file path (global_path), NOT global_path.get_base_dir()!
			mats_dirty = true;
			const Error gerr = doc->append_from_buffer(pba, global_path, state, GLTFDocument::IMPORT_FLAG_GENERATE_TANGENT_ARRAYS);
			sync_scene_cache();
			if (gerr != OK) {
				push_failure(res_path, vformat("GLTFDocument::append_from_buffer failed (err=%d)", int(gerr)));
				continue;
			}
			if (state->get_base_path() != global_path.get_base_dir()) {
				push_failure(res_path, vformat("GLTFState base_path mismatch ('%s' != '%s')", state->get_base_path(), global_path.get_base_dir()));
				continue;
			}
			mats_dirty = true;
			Node *proto = doc->generate_scene(state);
			sync_scene_cache();
			if (!proto) {
				push_failure(res_path, "GLTFDocument::generate_scene returned null");
				continue;
			}
			HashMap<String, Ref<Mesh>> meshes_by_rel;
			HashMap<String, Ref<Mesh>> meshes_by_name;
			HashMap<String, int> name_counts;
			Vector<Ref<Mesh>> all_meshes;
			collect_meshes_index(proto, proto, res_path, meshes_by_rel, meshes_by_name, name_counts, all_meshes);

			bool proto_consumed = false;
			bool inst_error = false;
			bool glb_mutated = false;
			HashSet<ObjectID> replaced_inst_roots;
			if (cur_scene) {
				Vector<ObjectID> inst_ids;
				collect_gltf_instance_ids(cur_scene, res_path, inst_ids);
				for (int ni = 0; ni < inst_ids.size(); ni++) {
					Node *old_node = Object::cast_to<Node>(ObjectDB::get_instance(inst_ids[ni]));
					if (!old_node || !old_node->is_inside_tree() || old_node->is_internal()) {
						continue;
					}
					const ObjectID old_id = old_node->get_instance_id();
					Node *old_owner = old_node->get_owner();
					const bool has_authored = node_has_authored_state(old_node, old_owner);
					auto apply_in_place_swaps = [&](Node *p_target, bool p_has_authored) {
						Vector<Pair<ObjectID, Ref<Mesh>>> plan;
						int total_refs = 0;
						plan_child_mesh_swaps(p_target, p_target, res_path, meshes_by_rel, meshes_by_name, name_counts, plan, total_refs);
						replaced_inst_roots.insert(old_id);
						if (plan.size() < total_refs || (p_has_authored && total_refs == 0 && !all_meshes.is_empty())) {
							push_failure(res_path, vformat("node '%s' skipped partial/unmatched in-place mutation (%d/%d meshes matched)", String(p_target->get_name()), plan.size(), total_refs));
							inst_error = true;
							return;
						}
						for (const Pair<ObjectID, Ref<Mesh>> &entry : plan) {
							MeshInstance3D *mi = Object::cast_to<MeshInstance3D>(ObjectDB::get_instance(entry.first));
							if (!mi || !mi->is_inside_tree()) {
								push_failure(res_path, "planned MeshInstance3D invalidated before set_mesh");
								inst_error = true;
								continue;
							}
							if (!mesh_overrides_compatible(mi, entry.second)) {
								push_failure(res_path, vformat("planned MeshInstance3D '%s' became surface-override incompatible before set_mesh", String(mi->get_name())));
								inst_error = true;
								continue;
							}
							mi->set_mesh(entry.second);
							updated_nodes++;
							mutated_scene = true;
							glb_mutated = true;
							mats_dirty = true;
						}
						sync_scene_cache();
					};
					if (old_node == cur_scene || !old_node->get_parent() || has_authored) {
						apply_in_place_swaps(old_node, has_authored);
						continue;
					}
					const String old_name_hint = old_node->get_name();
					Node *fresh = nullptr;
					if (!proto_consumed && ni == inst_ids.size() - 1) {
						fresh = proto;
						proto_consumed = true;
					} else {
						mats_dirty = true;
						fresh = doc->generate_scene(state);
						sync_scene_cache();
					}
					if (!fresh) {
						push_failure(res_path, vformat("GLTFDocument::generate_scene returned null for node '%s'", old_name_hint));
						inst_error = true;
						replaced_inst_roots.insert(old_id);
						sync_scene_cache();
						continue;
					}
					// Re-resolve old_node AND re-check cur_scene/authored state after generate_scene().
					old_node = Object::cast_to<Node>(ObjectDB::get_instance(old_id));
					if (!old_node || !old_node->is_inside_tree() || !old_node->get_parent() || old_node->is_internal()) {
						if (fresh == proto) {
							proto_consumed = true;
						}
						if (!fresh->is_inside_tree() && fresh->get_parent() == nullptr && !fresh->is_queued_for_deletion()) {
							memdelete(fresh);
						}
						replaced_inst_roots.insert(old_id);
						sync_scene_cache();
						continue;
					}
					old_owner = old_node->get_owner();
					const ObjectID cur_owner_id = old_owner ? old_owner->get_instance_id() : ObjectID();
					const bool now_authored = node_has_authored_state(old_node, old_owner);
					if (old_node == cur_scene || !old_node->get_parent() || now_authored) {
						if (fresh == proto) {
							proto_consumed = true;
						}
						if (!fresh->is_inside_tree() && fresh->get_parent() == nullptr && !fresh->is_queued_for_deletion()) {
							memdelete(fresh);
						}
						// Re-resolve cur_scene & old_node after memdelete(fresh) (NOTIFICATION_PREDELETE may unload/detach either).
						sync_scene_cache();
						old_node = Object::cast_to<Node>(ObjectDB::get_instance(old_id));
						if (old_node && old_node->is_inside_tree()) {
							apply_in_place_swaps(old_node, now_authored);
						} else {
							replaced_inst_roots.insert(old_id);
						}
						continue;
					}
					// Stamp reload source metadata on all generated meshes so reload #2+ always match.
					{
						HashMap<String, Ref<Mesh>> tmp_rel, tmp_name;
						HashMap<String, int> tmp_cnt;
						Vector<Ref<Mesh>> tmp_all;
						collect_meshes_index(fresh, fresh, res_path, tmp_rel, tmp_name, tmp_cnt, tmp_all);
					}
					Node *parent = old_node->get_parent();
					const ObjectID parent_id = parent->get_instance_id();
					const ObjectID fresh_id = fresh->get_instance_id();
					const int idx = MAX(0, old_node->get_index(false));
					const String old_name = old_node->get_name();
					fresh->set_name(old_name);
					fresh->set_scene_file_path(res_path);
					fresh->set_process_mode(old_node->get_process_mode());
					if (Node3D *old_3d = Object::cast_to<Node3D>(old_node)) {
						if (Node3D *new_3d = Object::cast_to<Node3D>(fresh)) {
							new_3d->set_transform(old_3d->get_transform());
							new_3d->set_visible(old_3d->is_visible());
							new_3d->reset_physics_interpolation();
						}
					}
					List<StringName> meta_keys;
					old_node->get_meta_list(&meta_keys);
					for (const StringName &mk : meta_keys) {
						fresh->set_meta(mk, old_node->get_meta(mk));
					}
					auto rollback_or_delete_old = [&]() {
						Node *p_now = Object::cast_to<Node>(ObjectDB::get_instance(parent_id));
						Node *o_now = Object::cast_to<Node>(ObjectDB::get_instance(old_id));
						if (!o_now || o_now->is_inside_tree() || o_now->get_parent() != nullptr) {
							return;
						}
						if (p_now && p_now->is_inside_tree()) {
							p_now->add_child(o_now);
							p_now = Object::cast_to<Node>(ObjectDB::get_instance(parent_id));
							o_now = Object::cast_to<Node>(ObjectDB::get_instance(old_id));
							if (p_now && o_now && o_now->get_parent() == p_now) {
								if (String(o_now->get_name()) != old_name) {
									o_now->set_name(old_name);
									p_now = Object::cast_to<Node>(ObjectDB::get_instance(parent_id));
									o_now = Object::cast_to<Node>(ObjectDB::get_instance(old_id));
								}
								if (p_now && o_now && o_now->get_parent() == p_now) {
									const int r_max = MAX(0, p_now->get_child_count(false) - 1);
									p_now->move_child(o_now, CLAMP(idx, 0, r_max));
									p_now = Object::cast_to<Node>(ObjectDB::get_instance(parent_id));
									o_now = Object::cast_to<Node>(ObjectDB::get_instance(old_id));
									Node *owner_now = cur_owner_id.is_valid() ? Object::cast_to<Node>(ObjectDB::get_instance(cur_owner_id)) : nullptr;
									if (p_now && o_now && o_now->get_parent() == p_now && owner_now) {
										o_now->set_owner(owner_now);
									}
								} else if (o_now && !o_now->is_inside_tree() && o_now->get_parent() == nullptr && !o_now->is_queued_for_deletion()) {
									memdelete(o_now);
								}
							} else if (o_now && !o_now->is_inside_tree() && o_now->get_parent() == nullptr && !o_now->is_queued_for_deletion()) {
								memdelete(o_now);
							}
						} else if (!o_now->is_queued_for_deletion()) {
							memdelete(o_now);
						}
					};
					parent->remove_child(old_node);
					mutated_scene = true;
					glb_mutated = true;
					mats_dirty = true;
					// Re-resolve via ObjectDB after exit_tree callbacks before mutating or deleting.
					parent = Object::cast_to<Node>(ObjectDB::get_instance(parent_id));
					Node *fresh_live = Object::cast_to<Node>(ObjectDB::get_instance(fresh_id));
					if (!parent || !fresh_live) {
						if (fresh == proto) {
							proto_consumed = true;
						}
						if (fresh_live && !fresh_live->is_inside_tree() && fresh_live->get_parent() == nullptr && !fresh_live->is_queued_for_deletion()) {
							memdelete(fresh_live);
						}
						rollback_or_delete_old();
						replaced_inst_roots.insert(old_id);
						replaced_inst_roots.insert(fresh_id);
						push_failure(res_path, vformat("node '%s' parent or replacement invalidated during exit_tree; original restored if live", old_name));
						inst_error = true;
						sync_scene_cache();
						continue;
					}
					parent->add_child(fresh_live);
					// Re-resolve BOTH parent and fresh_live after synchronous enter_tree/node_added callbacks.
					parent = Object::cast_to<Node>(ObjectDB::get_instance(parent_id));
					fresh_live = Object::cast_to<Node>(ObjectDB::get_instance(fresh_id));
					if (parent && fresh_live && fresh_live->get_parent() == parent) {
						const int max_idx = MAX(0, parent->get_child_count(false) - 1);
						parent->move_child(fresh_live, CLAMP(idx, 0, max_idx));
						parent = Object::cast_to<Node>(ObjectDB::get_instance(parent_id));
						fresh_live = Object::cast_to<Node>(ObjectDB::get_instance(fresh_id));
						Node *owner_live = cur_owner_id.is_valid() ? Object::cast_to<Node>(ObjectDB::get_instance(cur_owner_id)) : nullptr;
						if (parent && fresh_live && fresh_live->get_parent() == parent && owner_live) {
							fresh_live->set_owner(owner_live);
						}
						parent = Object::cast_to<Node>(ObjectDB::get_instance(parent_id));
						fresh_live = Object::cast_to<Node>(ObjectDB::get_instance(fresh_id));
						if (parent && fresh_live && fresh_live->get_parent() == parent && !fresh_live->is_queued_for_deletion()) {
							replaced_inst_roots.insert(fresh_id);
							updated_nodes++;
							// Direct delete only after confirmed replacement & confirming old_node is still valid and detached.
							if (Node *old_live = Object::cast_to<Node>(ObjectDB::get_instance(old_id))) {
								if (!old_live->is_inside_tree() && old_live->get_parent() == nullptr) {
									memdelete(old_live);
								}
							}
						} else {
							if (fresh == proto) {
								proto_consumed = true;
							}
							if (fresh_live) {
								// Detach BEFORE rollback so restored old_node keeps exact old_name (delete queue still frees queued fresh_live).
								if (Node *fp = fresh_live->get_parent()) {
									fp->remove_child(fresh_live);
								}
								fresh_live = Object::cast_to<Node>(ObjectDB::get_instance(fresh_id));
								if (fresh_live && !fresh_live->is_inside_tree() && fresh_live->get_parent() == nullptr && !fresh_live->is_queued_for_deletion()) {
									memdelete(fresh_live);
								}
							}
							rollback_or_delete_old();
							replaced_inst_roots.insert(old_id);
							replaced_inst_roots.insert(fresh_id);
							push_failure(res_path, vformat("node '%s' replacement invalidated or queued for deletion during add_child/move_child callbacks", old_name));
							inst_error = true;
						}
					} else {
						if (fresh == proto) {
							proto_consumed = true;
						}
						if (fresh_live && !fresh_live->is_inside_tree() && fresh_live->get_parent() == nullptr && !fresh_live->is_queued_for_deletion()) {
							memdelete(fresh_live);
						}
						rollback_or_delete_old();
						replaced_inst_roots.insert(old_id);
						replaced_inst_roots.insert(fresh_id);
						push_failure(res_path, vformat("node '%s' replacement invalidated during add_child callbacks", old_name));
						inst_error = true;
					}
					sync_scene_cache();
				}

				// Standalone MeshInstance3Ds referencing exact res_path / res_path:: / _flintwake_reload_src.
				sync_scene_cache();
				if (cur_scene) {
					Vector<ObjectID> direct_ids;
					collect_mesh_instance_ids_referencing(cur_scene, res_path, direct_ids);
					for (const ObjectID mid : direct_ids) {
						MeshInstance3D *mi = Object::cast_to<MeshInstance3D>(ObjectDB::get_instance(mid));
						if (!mi || !mi->is_inside_tree()) {
							continue;
						}
						bool inside_handled = false;
						for (Node *walk = mi; walk != nullptr; walk = walk->get_parent()) {
							if (replaced_inst_roots.has(walk->get_instance_id())) {
								inside_handled = true;
								break;
							}
						}
						if (inside_handled) {
							continue;
						}
						Ref<Mesh> cur_m = mi->get_mesh();
						Ref<Mesh> replacement;
						if (cur_m.is_valid() && cur_m->has_meta(META_RELOAD_REL)) {
							const String rel = String(cur_m->get_meta(META_RELOAD_REL));
							if (meshes_by_rel.has(rel)) {
								replacement = meshes_by_rel[rel];
							}
						}
						if (replacement.is_null()) {
							const String nm = String(mi->get_name());
							if (name_counts.has(nm) && name_counts[nm] == 1 && meshes_by_name.has(nm)) {
								replacement = meshes_by_name[nm];
							}
						}
						if (replacement.is_valid()) {
							if (!mesh_overrides_compatible(mi, replacement)) {
								push_failure(res_path, vformat("standalone MeshInstance3D '%s' skipped incompatible surface count (%d overrides vs %d surfaces)", String(mi->get_name()), mi->get_surface_override_material_count(), replacement->get_surface_count()));
								inst_error = true;
								continue;
							}
							mi->set_mesh(replacement);
							updated_nodes++;
							mutated_scene = true;
							glb_mutated = true;
							mats_dirty = true;
							sync_scene_cache();
						}
					}
				}
			}
			if (!proto_consumed) {
				memdelete(proto);
			}
			if (glb_mutated) {
				sync_scene_cache(true);
			}
			if (!inst_error) {
				reloaded.push_back(res_path);
			}
			continue;
#endif
		}

		push_failure(res_path, vformat("unsupported asset_reload extension '.%s'", ext));
	}

	if (mutated_scene) {
		p_bridge->bump_scene_revision();
		if (AgentReplay *replay = p_bridge->get_replay()) {
			replay->on_scene_mutated();
		}
		Dictionary log_d;
		log_d["reloaded"] = reloaded;
		log_d["updated_nodes"] = updated_nodes;
		log_d["updated_resources"] = updated_resources;
		if (const Error jerr = journal->log_mutation("asset_reload", log_d); jerr != OK) {
			out["journal_error"] = vformat("journal log_mutation failed (err=%d)", int(jerr));
			push_failure("journal", String(out["journal_error"]));
		}
	}

	if (DisplayServer::get_singleton() && DisplayServer::get_singleton()->can_any_window_draw()) {
		RenderingServer *rs = RenderingServer::get_singleton();
		rs->_force_draw(true, 0.0);
		rs->sync();
		p_bridge->mark_scene_drawn();
	}

	const ErrorPipe::Counts counts_after = ErrorPipe::get_counts();
	if (counts_after.shader_errors > counts_before.shader_errors) {
		any_shader_error = true;
		Vector<String> new_lines;
		uint64_t next_seq = 0;
		uint64_t dropped = 0;
		ErrorPipe::tail_ring(seq_before, 64, new_lines, next_seq, dropped, false);
		uint64_t seq_head = 0;
		uint64_t head_gap = 0;
		Vector<String> head_dummy;
		ErrorPipe::tail_ring(UINT64_MAX, 1, head_dummy, seq_head, head_gap, false);
		if (dropped > 0 || seq_head > next_seq) {
			shader_errors_truncated = true;
			shader_error_gap = dropped + (seq_head > next_seq ? (seq_head - next_seq) : 0);
		}
		for (const String &ln : new_lines) {
			Variant parsed = JSON::parse_string(ln);
			if (parsed.get_type() == Variant::DICTIONARY) {
				Dictionary rec = parsed;
				const String rec_type = String(rec.get("type", ""));
				if (rec_type == "shader") {
					Dictionary se;
					se["path"] = String(rec.get("file", ""));
					String msg = String(rec.get("message", ""));
					if (msg.is_empty()) {
						msg = String(rec.get("error", ln));
					}
					se["message"] = msg;
					shader_errors.push_back(se);
				}
			}
		}
	}

	Dictionary lint_summary;
	sync_scene_cache();
	if (run_lint && cur_scene) {
		Dictionary lres = AgentCommands::default_structural_lint(p_tree, Dictionary());
		const AgentLintProvider &prov = p_bridge->get_lint_provider();
		int err_cnt = 0;
		int warn_cnt = 0;
		bool truncated = lres.has("budget_truncated") && bool(lres["budget_truncated"]);
		Array all_findings;
		if (lres.has("findings") && lres["findings"].get_type() == Variant::ARRAY) {
			Array sf = lres["findings"];
			for (int i = 0; i < sf.size(); i++) {
				all_findings.push_back(sf[i]);
			}
		}
		String provider_name = lres.get("provider", "structural_1b");
		if (prov) {
			Dictionary geom = prov(p_tree, Dictionary());
			if (geom.has("error")) {
				lint_summary["provider_error"] = String(geom["error"]);
			} else {
				if (geom.has("budget_truncated") && bool(geom["budget_truncated"])) {
					truncated = true;
				}
				if (geom.has("invalid_triangles")) {
					lint_summary["invalid_triangles"] = geom["invalid_triangles"];
				}
				if (geom.has("findings") && geom["findings"].get_type() == Variant::ARRAY) {
					Array gf = geom["findings"];
					for (int i = 0; i < gf.size(); i++) {
						all_findings.push_back(gf[i]);
					}
				}
				provider_name = geom.get("provider", provider_name);
			}
		}
		Dictionary code_counts;
		for (int i = 0; i < all_findings.size(); i++) {
			if (all_findings[i].get_type() == Variant::DICTIONARY) {
				const Dictionary fd = all_findings[i];
				const String sev = String(fd.get("severity", "warning")).to_lower();
				if (sev == "error") {
					err_cnt++;
				} else {
					warn_cnt++;
				}
				const String code_k = String(fd.get("code", "UNKNOWN"));
				if (code_counts.has(code_k) || code_counts.size() < 16) {
					code_counts[code_k] = int(code_counts.get(code_k, 0)) + 1;
				}
			}
		}
		lint_summary["provider"] = provider_name;
		lint_summary["finding_count"] = all_findings.size();
		lint_summary["errors"] = err_cnt;
		lint_summary["warnings"] = warn_cnt;
		lint_summary["budget_truncated"] = truncated;
		lint_summary["codes"] = code_counts;
	}

	const double elapsed_ms = double(OS::get_singleton()->get_ticks_usec() - start_usec) / 1000.0;
	out["reloaded"] = reloaded;
	out["failed"] = failed;
	out["shader_errors"] = shader_errors;
	if (shader_errors_truncated) {
		out["shader_errors_truncated"] = true;
		out["shader_error_delta"] = int64_t(counts_after.shader_errors - counts_before.shader_errors);
		out["shader_error_gap"] = int64_t(shader_error_gap);
	}
	out["updated_nodes"] = updated_nodes;
	out["updated_resources"] = updated_resources;
	out["mutated"] = mutated_scene;
	out["scene_revision"] = int64_t(p_bridge->get_scene_revision());
	out["scene_lint_summary"] = lint_summary;
	out["render_valid"] = (!any_shader_error && counts_after.active_shader_errors == 0);
	out["elapsed_ms"] = elapsed_ms;
	return out;
}
