/**************************************************************************/
/*  agent_skills.cpp                                                      */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_skills.h"

#include "agent_commands.h"
#include "agent_journal.h"

#include "core/io/dir_access.h"
#include "core/io/json.h"
#include "core/object/class_db.h"
#include "core/templates/local_vector.h"
#include "core/variant/array.h"
#include "core/variant/dictionary.h"
#include "core/version.h"

#include <cmath>

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
#include <sys/stat.h>
#endif

namespace {

Error write_skill_file(const String &p_path, const String &p_text, String &r_err) {
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	struct stat st = {};
	if (::lstat(p_path.utf8().get_data(), &st) == 0 && S_ISLNK(st.st_mode)) {
		r_err = vformat("refusing to overwrite symlink '%s'", p_path);
		return ERR_UNAUTHORIZED;
	}
#endif
	CharString utf8 = p_text.utf8();
	return AgentJournal::write_bytes_atomic(
			p_path,
			reinterpret_cast<const uint8_t *>(utf8.get_data()),
			static_cast<size_t>(utf8.length()),
			r_err,
			0644);
}

String md_escape_cell(const String &p_text) {
	return p_text.replace("|", "\\|").replace("\r", " ").replace("\n", " ");
}

struct ClassInventory {
	uint64_t core_api_hash = 0;
	uint64_t editor_api_hash = 0;
	int total_classes = 0;
	int node_classes = 0;
	int node3d_classes = 0;
	int resource_classes = 0;
	Array key_classes;
};

ClassInventory collect_classdb_inventory() {
	ClassInventory inv;
	inv.core_api_hash = ClassDB::get_api_hash(ClassDB::API_CORE);
	inv.editor_api_hash = ClassDB::get_api_hash(ClassDB::API_EDITOR);

	LocalVector<StringName> all_classes;
	ClassDB::get_class_list(all_classes);
	inv.total_classes = static_cast<int>(all_classes.size());
	for (const StringName &cls : all_classes) {
		if (ClassDB::is_parent_class(cls, SNAME("Node"))) {
			inv.node_classes++;
		}
		if (ClassDB::is_parent_class(cls, SNAME("Node3D"))) {
			inv.node3d_classes++;
		}
		if (ClassDB::is_parent_class(cls, SNAME("Resource"))) {
			inv.resource_classes++;
		}
	}

	static const char *KEY_CLASS_NAMES[] = {
		"AudioServer",
		"Camera3D",
		"DirectionalLight3D",
		"DisplayServer",
		"MeshInstance3D",
		"Node",
		"Node3D",
		"PhysicsServer3D",
		"RenderingDevice",
		"RenderingServer",
		"ShaderMaterial",
		"StandardMaterial3D",
		"WorldEnvironment",
	};

	for (const char *cname : KEY_CLASS_NAMES) {
		StringName sn(cname);
		if (!ClassDB::class_exists(sn)) {
			continue;
		}
		List<PropertyInfo> props;
		List<MethodInfo> methods;
		List<MethodInfo> signals;
		ClassDB::get_property_list(sn, &props, true);
		ClassDB::get_method_list(sn, &methods, true);
		ClassDB::get_signal_list(sn, &signals, true);

		Dictionary entry;
		entry["name"] = String(cname);
		entry["parent"] = String(ClassDB::get_parent_class(sn));
		entry["instantiable"] = ClassDB::can_instantiate(sn);
		entry["own_properties"] = int(props.size());
		entry["own_methods"] = int(methods.size());
		entry["own_signals"] = int(signals.size());
		inv.key_classes.push_back(entry);
	}

	return inv;
}

String get_build_target_name() {
#if defined(TOOLS_ENABLED)
	return "editor";
#elif defined(RELEASE_PROFILE_ENABLED)
	return "template_release_profile";
#elif defined(DEBUG_ENABLED)
	return "template_debug";
#else
	return "template_release";
#endif
}

String strip_trailing_slashes(const String &p_path) {
	String out = p_path;
	while (out.length() > 1 && (out.ends_with("/") || out.ends_with("\\"))) {
		out = out.substr(0, out.length() - 1);
	}
	return out;
}

String build_skill_md(const ClassInventory &p_inv, int p_tool_count, size_t p_schema_bytes, int p_est_tokens, const String &p_schema_sha256) {
	const String target_name = get_build_target_name();
	String md;
	md += "---\n";
	md += "name: flintwake-engine\n";
	md += "description: Auto-generated Flintwake Engine agentic core skill (offscreen Vulkan, SimClock, --isolated-xdg, structured --error-fd, Unix-socket MCP, orbit_sweep, asset_reload, Baku rollback, replay_tape Time Machine, render_inspect GPU/pass inspector, --validate-shaders CLI, 3D UV/clipping lint, and NVlabs FLIP visual_diff). Regenerate with `--dump-skills <dir>`.\n";
	md += "---\n\n";
	md += "# Flintwake Engine - Live Agent Skill\n\n";
	md += "> **Auto-generated from live binary introspection** (`--dump-skills`). Do not hand-edit; regenerate from the compiled Flintwake binary.\n\n";
	md += "## Live Engine Identity\n\n";
	md += vformat("- **Build:** `%s` (`target=%s`)\n", String(GODOT_VERSION_FULL_BUILD), target_name);
	if (p_inv.core_api_hash != 0 || p_inv.editor_api_hash != 0) {
		md += vformat("- **Live ClassDB API Hashes:** `CORE=%s`, `EDITOR=%s`\n", uitos(p_inv.core_api_hash), uitos(p_inv.editor_api_hash));
	} else {
		md += "- **Live ClassDB API Hashes:** `unavailable` (release build without `DEBUG_ENABLED`)\n";
	}
	md += vformat("- **Live ClassDB Inventory:** `%d` classes (`%d` `Node`, `%d` `Node3D`, `%d` `Resource`)\n", p_inv.total_classes, p_inv.node_classes, p_inv.node3d_classes, p_inv.resource_classes);
	md += vformat("- **MCP Tool Catalog:** `%d/23` tools (`~%d/3000` est. tokens, `%d` bytes, schema SHA-256 `%s`)\n\n", p_tool_count, p_est_tokens, int64_t(p_schema_bytes), p_schema_sha256.substr(0, 16));

	md += "## Flintwake Headless & Agentic CLI Flags\n\n";
	md += "| Flag | Purpose |\n";
	md += "|---|---|\n";
	md += "| `--display-driver offscreen --audio-driver Dummy` | True headless Vulkan/Forward+ GPU rendering & Movie Maker with zero X11/Wayland/Hyprland windows. |\n";
	md += "| `--sim-clock --fixed-fps <N>` | Deterministic simulation clock (`_ready()` at tick 0) with exact rational physics & audio sample accounting, and the same random numbers in every run (`--random-seed <N>` for others). |\n";
	md += "| `--error-fd=<N>` | Streams structured JSONL engine/script errors, warnings, and backtraces to inherited FD `N` without polluting `stdout`. |\n";
	md += "| `--fail-on-error` | Exits with code 1 if any engine, script or shader error was recorded (warnings don't count) and the project didn't set an exit code itself. |\n";
	md += "| `--gpu <name>` | Uses the GPU whose name contains this text (`nvidia`, `llvmpipe`) and refuses to start without it, instead of drawing on another card. |\n";
	md += "| `--isolated-xdg <dir>` | Isolates user config/data/cache dirs under `<dir>/{config,data,cache}` before engine initialization (zero collisions on `~/.cache/godot`; on Windows maps `APPDATA=config`, `LOCALAPPDATA=cache`, keeping `data/` for layout symmetry). |\n";
	md += "| `--mcp-socket=<path> [--mcp-paused]` | Starts the Unix-domain JSON-RPC 2.0 MCP bridge (`0600`, same-UID peer auth). `--mcp-paused` gates stepping to `step_frames`/`capture_frame`/`render_pixel_probe`/`render_inspect` and enables step-aligned `replay_tape`. |\n";
	md += "| `--agent-journal=<dir>` | Durable Baku transaction journal, scene snapshots, and confined PNG capture directory (`0700`). |\n";
	md += "| `--dump-mcp-schema` | Prints the exact live `tools/list` JSON schema to `stdout` and exits (works with `--quiet`). |\n";
	md += "| `--dump-skills <dir>` | Regenerates `SKILL.md`, `tools_reference.md`, and `classdb_summary.json` from live `ClassDB` + command registry. |\n";
	md += "| `--validate-shaders [res://path]` | Headless check of `.gdshader` files and of shaders inside `.tscn`/`.tres` files, for the running renderer (streams JSONL `shader_validation` to `--error-fd`, JSON summary to `stdout`, exits 1 on failure). |\n";
	md += "| `--extra-gpu-memory-tracking` / `--gpu-profile` | Live Vulkan memory tracking (`editor` & `template_release_profile`) and per-pass GPU timing (all builds). |\n\n";

	md += "## Start Here\n\n";
	md += "- **Working on the look of a game:** `tools/flintwake/look.py` keeps the game waiting at one moment, shows a changed shader, texture or model beside the old one within seconds, and names the node and shader behind a pixel. It runs no snapshot, `visual_diff` or `scene_lint`; ask for those with `look.py say` (guide: `docs/flintwake/LOOK.md`).\n";
	md += "- **Judging a film of a game:** `tools/flintwake/review.py` measures flashing, repeated pictures, gaps and loudness, and prepares film and sound so that a model really sees and hears them (`docs/flintwake/REVIEW.md`).\n";
	md += "- **Models, materials and light:** `docs/flintwake/MODELS_AND_MATERIALS.md` and `docs/flintwake/LIGHTING.md`, with worked examples.\n";
	md += "- **A graphics card shared with other agents:** take turns as your project's guide says, build and import before your turn, and check that the log line `Using Device` names the card you meant.\n\n";
	md += "## Recommended Deterministic Agent Loop (<500 ms Warm)\n\n";
	md += "1. Launch offscreen with `--display-driver offscreen --audio-driver Dummy --resolution 640x360 --mcp-socket=<sock> --mcp-paused --agent-journal=<dir>` (unset `DISPLAY` and `WAYLAND_DISPLAY`).\n";
	md += "2. Settle initial shaders (`step_frames`), record baseline with `snapshot_create` and `capture_frame(step=1, save_png=false)`.\n";
	md += "3. Apply edits (`node_set` / `node_create` / `node_delete` / `asset_reload`), step & render (`capture_frame(step=1, save_png=false)` or `orbit_sweep`).\n";
	md += "4. Validate objectively in-engine: `visual_diff(ref=cap_a, test=cap_b)` (NVlabs LDR-FLIP), `render_inspect(debug_draw=..., profile=true)` (draw calls, GPU/CPU pass timings, environment & lights), `scene_lint` (structural + 3D UV stretch + mesh clipping), and `errors_tail`.\n";
	md += "5. Replay & compare with `replay_tape` (`bookmark` -> `record_start` -> `input_inject` -> `record_stop` -> `save` `.gdtape` -> edit scene/shaders -> `rewind` -> `play`), or keep/revert via `scene_save` / `snapshot_restore`.\n";
	md += "   - If another writer changed the scene, use `scene_save` with a **new path** and compare the files before merging. `force=true` can overwrite their changes or discard edits that cannot be saved.\n";
	md += "   - After a shader change, check `render_valid` on both the reload and the next capture. Repair every rejected shader and render again before comparing pictures. After `scene_load`, `snapshot_restore` or a rewind it doesn't see broken shaders of autoloads: look at `errors_tail` from the start of the game.\n";
	md += "   - `scene_save` names what a file doesn't get, except for two cases to check yourself: shared parts of a scene that a script changes after `scene_load` are saved as edits, and what a setter writes into a resource with a file of its own is saved nowhere.\n";
	md += "   - _Restore scope:_ `snapshot_restore` restores storage properties and post-step `RigidBody` transforms/velocities; `replay_tape` `rewind` additionally restores input baselines and `SimClock` physics phase. Because restores reload via stock `PackedScene`, non-unit mass/inertia recalculation, `_integrate_forces`, contact-monitor callbacks, newly-asleep residual velocity, and bodies added before their first physics tick may diverge from the recording starting on tick 1.\n\n";

	md += "## Companion Reference Files\n\n";
	md += "- [tools_reference.md](tools_reference.md) - Auto-generated exact schema for all MCP tools and Variant coercion rules.\n";
	md += "- [classdb_summary.json](classdb_summary.json) - Live machine-readable `ClassDB` hashes, counts, and key 3D/server class summaries.\n";
	return md;
}

String build_tools_reference_md(const Array &p_tools, size_t p_schema_bytes, int p_est_tokens, const String &p_schema_sha256) {
	String md;
	md += "# Flintwake MCP Tools Reference\n\n";
	md += vformat("> Auto-generated from `AgentCommands::build_tools_list_array()` - `%d/23` tools, `%d` bytes (`~%d/3000` tokens), SHA-256 `%s`.\n\n",
			p_tools.size(), int64_t(p_schema_bytes), p_est_tokens, p_schema_sha256.substr(0, 16));

	md += "## Tool Catalog\n\n";
	md += "| # | Tool | Description | Parameters |\n";
	md += "|---|---|---|---|\n";

	for (int i = 0; i < p_tools.size(); i++) {
		Dictionary tool = p_tools[i];
		String name = tool.get("name", "");
		String desc = tool.get("description", "");
		Dictionary schema = tool.get("inputSchema", Dictionary());
		Dictionary props = schema.get("properties", Dictionary());
		Array req_arr = schema.get("required", Array());

		Vector<String> req_names;
		for (int r = 0; r < req_arr.size(); r++) {
			req_names.push_back(String(req_arr[r]));
		}

		Array prop_keys = props.keys();
		prop_keys.sort();
		Vector<String> param_parts;
		for (int k = 0; k < prop_keys.size(); k++) {
			String pname = prop_keys[k];
			Dictionary pdef = props[pname];
			String ptype = pdef.get("type", "any");
			bool is_req = req_names.has(pname);
			param_parts.push_back(vformat("`%s` (%s%s)", pname, ptype, is_req ? ", req" : ""));
		}
		String params_cell = param_parts.is_empty() ? "_none_" : String(", ").join(param_parts);
		md += vformat("| %d | `%s` | %s | %s |\n", i + 1, md_escape_cell(name), md_escape_cell(desc), params_cell);
	}

	md += "\n## Parameter Details\n\n";
	for (int i = 0; i < p_tools.size(); i++) {
		Dictionary tool = p_tools[i];
		String name = tool.get("name", "");
		String desc = tool.get("description", "");
		Dictionary schema = tool.get("inputSchema", Dictionary());
		Dictionary props = schema.get("properties", Dictionary());
		Array req_arr = schema.get("required", Array());

		Vector<String> req_names;
		for (int r = 0; r < req_arr.size(); r++) {
			req_names.push_back(String(req_arr[r]));
		}

		md += vformat("### `%s`\n\n%s\n\n", name, desc);
		Array prop_keys = props.keys();
		prop_keys.sort();
		if (prop_keys.is_empty()) {
			md += "- _No parameters._\n\n";
			continue;
		}
		for (int k = 0; k < prop_keys.size(); k++) {
			String pname = prop_keys[k];
			Dictionary pdef = props[pname];
			String ptype = pdef.get("type", "any");
			String pdesc = pdef.get("description", "");
			bool is_req = req_names.has(pname);
			Vector<String> meta_parts;
			meta_parts.push_back(vformat("`%s`", ptype));
			meta_parts.push_back(is_req ? "required" : "optional");
			if (pdef.has("minimum") || pdef.has("maximum")) {
				String lo = pdef.has("minimum") ? String(pdef["minimum"]) : String("...");
				String hi = pdef.has("maximum") ? String(pdef["maximum"]) : String("...");
				meta_parts.push_back(vformat("range `%s..%s`", lo, hi));
			}
			if (pdef.has("enum") && pdef["enum"].get_type() == Variant::ARRAY) {
				Array en = pdef["enum"];
				Vector<String> vals;
				for (int e = 0; e < en.size(); e++) {
					vals.push_back(vformat("`%s`", String(en[e])));
				}
				if (!vals.is_empty()) {
					meta_parts.push_back("enum: " + String("|").join(vals));
				}
			}
			String meta_str = String(", ").join(meta_parts);
			if (pdesc.is_empty()) {
				md += vformat("- `%s` (%s)\n", pname, meta_str);
			} else {
				md += vformat("- `%s` (%s): %s\n", pname, meta_str, pdesc);
			}
		}
		md += "\n";
	}

	md += "## `node_set` Compact Variant Coercion\n\n";
	md += "- Arrays coerce automatically by property type: `[x,y]` -> `Vector2`/`Vector2i`, `[x,y,z]` -> `Vector3`/`Vector3i`, `[x,y,z,w]` -> `Vector4`/`Quaternion`, `[r,g,b,a]` -> `Color` (also accepts `#RRGGBB`/`#RRGGBBAA`).\n";
	md += "- Explicit tagged form: `{\"t\":\"Vector3\",\"v\":[1,2,3]}`, `{\"t\":\"Color\",\"v\":[1,0.5,0,1]}`; `Resource` properties accept confined `res://` or `user://` path strings directly (e.g. `\"res://mat.tres\"`).\n";
	md += "- Atomic rollback: if any property in a `node_set` batch fails validation or assignment, earlier properties in the batch are automatically restored.\n";
	return md;
}

String build_classdb_summary_json(const ClassInventory &p_inv, int p_tool_count, size_t p_schema_bytes, int p_est_tokens, const String &p_schema_sha256) {
	Dictionary root;
	root["build_target"] = get_build_target_name();
	root["engine_build"] = String(GODOT_VERSION_FULL_BUILD);
	root["core_api_hash"] = p_inv.core_api_hash != 0 ? Variant(uitos(p_inv.core_api_hash)) : Variant();
	root["editor_api_hash"] = p_inv.editor_api_hash != 0 ? Variant(uitos(p_inv.editor_api_hash)) : Variant();
	root["mcp_tool_count"] = p_tool_count;
	root["mcp_schema_bytes"] = int64_t(p_schema_bytes);
	root["mcp_schema_est_tokens"] = p_est_tokens;
	root["mcp_schema_sha256"] = p_schema_sha256;
	root["class_count"] = p_inv.total_classes;
	root["node_class_count"] = p_inv.node_classes;
	root["node3d_class_count"] = p_inv.node3d_classes;
	root["resource_class_count"] = p_inv.resource_classes;
	root["key_classes"] = p_inv.key_classes;
	return JSON::stringify(root, "  ", true, true) + "\n";
}

} // namespace

Error AgentSkills::dump_to_dir(const String &p_dir, String &r_err) {
	String dir = strip_trailing_slashes(p_dir.strip_edges());
	if (dir.is_empty()) {
		r_err = "output directory is empty";
		return ERR_INVALID_PARAMETER;
	}

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	struct stat st = {};
	if (::lstat(dir.utf8().get_data(), &st) == 0) {
		if (S_ISLNK(st.st_mode)) {
			r_err = vformat("refusing to write skills into symlink '%s'", dir);
			return ERR_UNAUTHORIZED;
		}
		if (!S_ISDIR(st.st_mode)) {
			r_err = vformat("skills output path '%s' exists and is not a directory", dir);
			return ERR_ALREADY_EXISTS;
		}
	}
#endif

	Ref<DirAccess> da = DirAccess::create(DirAccess::ACCESS_FILESYSTEM);
	if (da.is_null()) {
		r_err = "cannot create filesystem DirAccess";
		return ERR_CANT_CREATE;
	}
	if (!da->dir_exists(dir)) {
		Error mk_err = da->make_dir_recursive(dir);
		if (mk_err != OK) {
			r_err = vformat("failed to create directory '%s' (err=%d)", dir, int(mk_err));
			return mk_err;
		}
	}

	const Array tools = AgentCommands::build_tools_list_array();
	const String schema_json = AgentCommands::build_tools_list_json();
	const CharString schema_utf8 = schema_json.utf8();
	const size_t schema_bytes = static_cast<size_t>(schema_utf8.length());
	const int est_tokens = static_cast<int>(std::ceil(double(schema_bytes) / 3.5));
	const String schema_sha256 = AgentJournal::sha256_hex(
			reinterpret_cast<const uint8_t *>(schema_utf8.get_data()),
			schema_bytes);

	const ClassInventory inv = collect_classdb_inventory();

	const String skill_md = build_skill_md(inv, tools.size(), schema_bytes, est_tokens, schema_sha256);
	const String tools_md = build_tools_reference_md(tools, schema_bytes, est_tokens, schema_sha256);
	const String classdb_json = build_classdb_summary_json(inv, tools.size(), schema_bytes, est_tokens, schema_sha256);

	Error err = write_skill_file(dir.path_join("SKILL.md"), skill_md, r_err);
	if (err != OK) {
		return err;
	}
	err = write_skill_file(dir.path_join("tools_reference.md"), tools_md, r_err);
	if (err != OK) {
		return err;
	}
	err = write_skill_file(dir.path_join("classdb_summary.json"), classdb_json, r_err);
	if (err != OK) {
		return err;
	}
	return OK;
}
