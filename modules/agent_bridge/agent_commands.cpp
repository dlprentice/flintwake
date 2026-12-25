/**************************************************************************/
/*  agent_commands.cpp                                                    */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_commands.h"

#include "agent_asset_reload.h"
#include "agent_bridge.h"
#include "agent_flip_diff.h"
#include "agent_journal.h"
#include "agent_lint_3d.h"
#include "agent_orbit_sweep.h"
#include "agent_render_inspect.h"
#include "agent_render_probe.h"
#include "agent_replay.h"

#include "core/config/engine.h"
#include "core/error/error_pipe.h"
#include "core/io/json.h"
#include "core/io/resource_loader.h"
#include "core/object/callable_mp.h"
#include "core/object/class_db.h"
#include "core/object/object.h"
#include "core/os/os.h"
#include "scene/main/node.h"
#include "scene/main/scene_tree.h"
#include "scene/main/window.h"
#include "scene/resources/packed_scene.h"
#include "servers/audio/audio_capture_tap.h"
#include "servers/display/display_server.h"
#ifdef RD_ENABLED
#include "servers/rendering/rendering_device.h"
#endif
#include "servers/rendering/rendering_server.h"

#include "modules/modules_enabled.gen.h"
#ifdef MODULE_TEXTURE_STREAMING_ENABLED
#include "modules/texture_streaming/texture_streaming.h"
#endif

#ifndef _3D_DISABLED
#include "scene/3d/mesh_instance_3d.h"
#include "scene/3d/node_3d.h"
#endif

#include <climits>
#include <cmath>
#include <limits>

namespace {

bool read_strict_string(const Dictionary &p_args, const char *p_key, bool p_required, String &r_val, String &r_err) {
	const Variant v = p_args.get(p_key, "");
	if (v.get_type() != Variant::STRING || (p_required && String(v).is_empty())) {
		r_err = vformat("argument '%s' must be %s", p_key, p_required ? "a non-empty string" : "a string");
		return false;
	}
	r_val = String(v);
	return true;
}

bool read_strict_bool(const Dictionary &p_args, const char *p_key, bool p_default, bool &r_val, String &r_err) {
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

bool read_strict_int(const Dictionary &p_args, const char *p_key, int64_t p_default, int64_t p_min, int64_t p_max, int64_t &r_val, String &r_err) {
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

bool read_strict_number(const Dictionary &p_args, const char *p_key, double p_default, double p_min, double p_max, double &r_val, String &r_err) {
	const Variant v = p_args.get(p_key, p_default);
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

Dictionary prop_schema(const char *p_type, const char *p_desc = nullptr) {
	Dictionary d;
	d["type"] = String(p_type);
	if (p_desc && *p_desc) {
		d["description"] = String(p_desc);
	}
	return d;
}

Dictionary prop_enum_schema(const Vector<String> &p_values, const char *p_desc = nullptr) {
	Dictionary d;
	d["type"] = String("string");
	Array vals;
	for (const String &v : p_values) {
		vals.push_back(v);
	}
	d["enum"] = vals;
	if (p_desc && *p_desc) {
		d["description"] = String(p_desc);
	}
	return d;
}

Dictionary prop_int_schema(int64_t p_min, int64_t p_max, const char *p_desc = nullptr) {
	Dictionary d;
	d["type"] = String("integer");
	d["minimum"] = p_min;
	if (p_max >= p_min) {
		d["maximum"] = p_max;
	}
	if (p_desc && *p_desc) {
		d["description"] = String(p_desc);
	}
	return d;
}

Dictionary make_tool(const char *p_name, const char *p_desc, const Dictionary &p_props, const Vector<String> &p_required = Vector<String>(), bool p_no_additional = false) {
	Dictionary t;
	t["name"] = String(p_name);
	t["description"] = String(p_desc);
	Dictionary schema;
	schema["type"] = "object";
	schema["properties"] = p_props;
	if (!p_required.is_empty()) {
		Array req;
		for (const String &r : p_required) {
			req.push_back(r);
		}
		schema["required"] = req;
	}
	if (p_no_additional) {
		schema["additionalProperties"] = false;
	}
	t["inputSchema"] = schema;
	return t;
}

Node *resolve_node(SceneTree *p_tree, const String &p_path, String &r_err) {
	if (!p_tree) {
		r_err = "no active SceneTree";
		return nullptr;
	}
	Window *root = p_tree->get_root();
	Node *cur = p_tree->get_current_scene();
	String p = p_path.strip_edges();
	if (p.is_empty() || p == "." || p == "/") {
		if (cur) {
			return cur;
		}
		return root;
	}
	if (p.begins_with("/root")) {
		Node *found = root->get_node_or_null(NodePath(p));
		if (!found) {
			r_err = vformat("node not found: '%s'", p);
		}
		return found;
	}
	Node *base = cur ? cur : static_cast<Node *>(root);
	Node *found = base->get_node_or_null(NodePath(p));
	if (!found) {
		r_err = vformat("node not found: '%s'", p);
	}
	return found;
}

bool is_within_current_scene(SceneTree *p_tree, Node *p_node) {
	Node *cur = p_tree ? p_tree->get_current_scene() : nullptr;
	return cur && p_node && (p_node == cur || cur->is_ancestor_of(p_node));
}

String node_rel_path(SceneTree *p_tree, Node *p_node) {
	if (!p_node) {
		return "";
	}
	Node *cur = p_tree ? p_tree->get_current_scene() : nullptr;
	if (cur && (p_node == cur || cur->is_ancestor_of(p_node))) {
		return String(cur->get_path_to(p_node));
	}
	return String(p_node->get_path());
}

void mark_owning_instance_chain_editable(Node *p_scene_root, Node *p_node) {
	if (!p_scene_root || !p_node || p_node == p_scene_root) {
		return;
	}
	Node *owner = p_node->get_owner();
	while (owner && owner != p_scene_root && p_scene_root->is_ancestor_of(owner)) {
		if (!owner->get_scene_file_path().is_empty()) {
			p_scene_root->set_editable_instance(owner, true);
		}
		owner = owner->get_owner();
	}
}

bool read_finite_reals(const Variant &p_v, int p_expected, Vector<real_t> &r_out) {
	if (p_v.get_type() != Variant::ARRAY) {
		return false;
	}
	Array arr = p_v;
	if (arr.size() != p_expected) {
		return false;
	}
	r_out.resize(p_expected);
	for (int i = 0; i < p_expected; i++) {
		Variant elem = arr[i];
		if (elem.get_type() != Variant::INT && elem.get_type() != Variant::FLOAT) {
			return false;
		}
		double d = double(elem);
		real_t r = static_cast<real_t>(d);
		if (!std::isfinite(d) || !std::isfinite(r)) {
			return false;
		}
		r_out.write[i] = r;
	}
	return true;
}

bool read_exact_int32s(const Variant &p_v, int p_expected, Vector<int32_t> &r_out) {
	if (p_v.get_type() != Variant::ARRAY) {
		return false;
	}
	Array arr = p_v;
	if (arr.size() != p_expected) {
		return false;
	}
	r_out.resize(p_expected);
	for (int i = 0; i < p_expected; i++) {
		Variant elem = arr[i];
		int64_t iv = 0;
		if (elem.get_type() == Variant::INT) {
			iv = int64_t(elem);
		} else if (elem.get_type() == Variant::FLOAT) {
			double d = double(elem);
			if (!std::isfinite(d) || std::floor(d) != d || d < double(INT32_MIN) || d > double(INT32_MAX)) {
				return false;
			}
			iv = static_cast<int64_t>(d);
		} else {
			return false;
		}
		if (iv < INT32_MIN || iv > INT32_MAX) {
			return false;
		}
		r_out.write[i] = static_cast<int32_t>(iv);
	}
	return true;
}

bool resolve_enum_hint(const String &p_hint, const Variant &p_json, bool p_is_bitfield, int64_t &r_val) {
	if (p_json.get_type() == Variant::INT) {
		r_val = int64_t(p_json);
		return true;
	}
	if (p_json.get_type() == Variant::FLOAT) {
		double d = double(p_json);
		if (std::isfinite(d) && std::floor(d) == d && d >= -9007199254740991.0 && d <= 9007199254740991.0) {
			r_val = static_cast<int64_t>(d);
			return true;
		}
		return false;
	}
	HashMap<String, int64_t> map;
	Vector<String> items = p_hint.split(",", false);
	int64_t next_val = 0;
	for (int i = 0; i < items.size(); i++) {
		String item = items[i].strip_edges();
		int colon = item.find(":");
		if (colon >= 0) {
			String name = item.substr(0, colon).strip_edges();
			int64_t val = item.substr(colon + 1).strip_edges().to_int();
			map[name] = val;
			next_val = val + 1;
		} else {
			int64_t val = p_is_bitfield ? (int64_t(1) << i) : next_val;
			map[item] = val;
			next_val++;
		}
	}
	if (p_json.get_type() == Variant::STRING) {
		String s = String(p_json).strip_edges();
		if (map.has(s)) {
			r_val = map[s];
			return true;
		}
		return false;
	}
	if (p_is_bitfield && p_json.get_type() == Variant::ARRAY) {
		Array arr = p_json;
		int64_t mask = 0;
		for (int i = 0; i < arr.size(); i++) {
			String s = String(arr[i]).strip_edges();
			if (!map.has(s)) {
				return false;
			}
			mask |= map[s];
		}
		r_val = mask;
		return true;
	}
	return false;
}

bool tag_to_variant_type(const String &p_tag, Variant::Type &r_type) {
	if (p_tag == "Vector2") {
		r_type = Variant::VECTOR2;
	} else if (p_tag == "Vector2i") {
		r_type = Variant::VECTOR2I;
	} else if (p_tag == "Vector3") {
		r_type = Variant::VECTOR3;
	} else if (p_tag == "Vector3i") {
		r_type = Variant::VECTOR3I;
	} else if (p_tag == "Vector4") {
		r_type = Variant::VECTOR4;
	} else if (p_tag == "Quaternion") {
		r_type = Variant::QUATERNION;
	} else if (p_tag == "Color") {
		r_type = Variant::COLOR;
	} else if (p_tag == "Basis") {
		r_type = Variant::BASIS;
	} else if (p_tag == "Transform3D") {
		r_type = Variant::TRANSFORM3D;
	} else if (p_tag == "NodePath") {
		r_type = Variant::NODE_PATH;
	} else if (p_tag == "StringName") {
		r_type = Variant::STRING_NAME;
	} else if (p_tag == "int") {
		r_type = Variant::INT;
	} else {
		return false;
	}
	return true;
}

bool coerce_variant_by_type(const Variant &p_json, Variant::Type p_type, const PropertyInfo *p_pi, const AgentJournal *p_journal, Variant &r_out, String &r_err) {
	// Explicit escape hatch {"t":"Vector3","v":[x,y,z]}; enforces compatibility with declared p_type.
	if (p_json.get_type() == Variant::DICTIONARY) {
		Dictionary d = p_json;
		if (d.size() == 2 && d.has("t") && d.has("v") && d["t"].get_type() == Variant::STRING) {
			String tag = d["t"];
			Variant::Type tagged_type = Variant::NIL;
			if (!tag_to_variant_type(tag, tagged_type)) {
				r_err = vformat("unsupported Variant tag '%s'", tag);
				return false;
			}
			if (p_type != Variant::NIL && p_type != tagged_type) {
				r_err = vformat("Variant tag '%s' does not match target property type %s", tag, Variant::get_type_name(p_type));
				return false;
			}
			return coerce_variant_by_type(d["v"], tagged_type, nullptr, p_journal, r_out, r_err);
		}
	}

	switch (p_type) {
		case Variant::NIL: {
			r_out = p_json;
			return true;
		}
		case Variant::BOOL: {
			if (p_json.get_type() != Variant::BOOL) {
				r_err = "expected bool";
				return false;
			}
			r_out = bool(p_json);
			return true;
		}
		case Variant::INT: {
			if (p_pi && (p_pi->hint == PROPERTY_HINT_ENUM || p_pi->hint == PROPERTY_HINT_FLAGS)) {
				int64_t ev = 0;
				if (resolve_enum_hint(p_pi->hint_string, p_json, p_pi->hint == PROPERTY_HINT_FLAGS, ev)) {
					r_out = ev;
					return true;
				}
				r_err = vformat("expected integer or enum label (%s)", p_pi->hint_string);
				return false;
			}
			if (p_json.get_type() == Variant::INT) {
				r_out = int64_t(p_json);
				return true;
			}
			if (p_json.get_type() == Variant::FLOAT) {
				double d = double(p_json);
				if (!std::isfinite(d) || std::floor(d) != d || d < -9007199254740991.0 || d > 9007199254740991.0) {
					r_err = "expected finite safe integer (use decimal string for |int| >= 2^53)";
					return false;
				}
				r_out = static_cast<int64_t>(d);
				return true;
			}
			if (p_json.get_type() == Variant::STRING && String(p_json).is_valid_int()) {
				r_out = String(p_json).to_int();
				return true;
			}
			r_err = "expected int";
			return false;
		}
		case Variant::FLOAT: {
			if (p_json.get_type() != Variant::INT && p_json.get_type() != Variant::FLOAT) {
				r_err = "expected float";
				return false;
			}
			double d = double(p_json);
			if (!std::isfinite(d)) {
				r_err = "float must be finite";
				return false;
			}
			r_out = d;
			return true;
		}
		case Variant::STRING: {
			if (p_json.get_type() != Variant::STRING) {
				r_err = "expected string";
				return false;
			}
			r_out = String(p_json);
			return true;
		}
		case Variant::STRING_NAME: {
			if (p_json.get_type() != Variant::STRING) {
				r_err = "expected string for StringName";
				return false;
			}
			r_out = StringName(String(p_json));
			return true;
		}
		case Variant::NODE_PATH: {
			if (p_json.get_type() != Variant::STRING) {
				r_err = "expected string for NodePath";
				return false;
			}
			r_out = NodePath(String(p_json));
			return true;
		}
		case Variant::VECTOR2: {
			Vector<real_t> v;
			if (!read_finite_reals(p_json, 2, v)) {
				r_err = "expected [x,y] finite floats for Vector2";
				return false;
			}
			r_out = Vector2(v[0], v[1]);
			return true;
		}
		case Variant::VECTOR2I: {
			Vector<int32_t> v;
			if (!read_exact_int32s(p_json, 2, v)) {
				r_err = "expected [x,y] exact int32s for Vector2i";
				return false;
			}
			r_out = Vector2i(v[0], v[1]);
			return true;
		}
		case Variant::VECTOR3: {
			Vector<real_t> v;
			if (!read_finite_reals(p_json, 3, v)) {
				r_err = "expected [x,y,z] finite floats for Vector3";
				return false;
			}
			r_out = Vector3(v[0], v[1], v[2]);
			return true;
		}
		case Variant::VECTOR3I: {
			Vector<int32_t> v;
			if (!read_exact_int32s(p_json, 3, v)) {
				r_err = "expected [x,y,z] exact int32s for Vector3i";
				return false;
			}
			r_out = Vector3i(v[0], v[1], v[2]);
			return true;
		}
		case Variant::VECTOR4: {
			Vector<real_t> v;
			if (!read_finite_reals(p_json, 4, v)) {
				r_err = "expected [x,y,z,w] finite floats for Vector4";
				return false;
			}
			r_out = Vector4(v[0], v[1], v[2], v[3]);
			return true;
		}
		case Variant::QUATERNION: {
			Vector<real_t> v;
			if (!read_finite_reals(p_json, 4, v)) {
				r_err = "expected [x,y,z,w] finite floats for Quaternion";
				return false;
			}
			Quaternion q{ v[0], v[1], v[2], v[3] };
			if (!q.is_normalized()) {
				if (q.length_squared() < real_t(1e-6)) {
					r_err = "Quaternion cannot be zero-length";
					return false;
				}
				q.normalize();
			}
			r_out = q;
			return true;
		}
		case Variant::COLOR: {
			if (p_json.get_type() == Variant::STRING) {
				String s = String(p_json);
				if (!Color::html_is_valid(s)) {
					r_err = "expected '#RRGGBB[AA]' or [r,g,b,a] for Color";
					return false;
				}
				r_out = Color::html(s);
				return true;
			}
			Vector<real_t> v;
			if (read_finite_reals(p_json, 4, v)) {
				r_out = Color(float(v[0]), float(v[1]), float(v[2]), float(v[3]));
				return true;
			}
			if (read_finite_reals(p_json, 3, v)) {
				r_out = Color(float(v[0]), float(v[1]), float(v[2]), 1.0f);
				return true;
			}
			r_err = "expected [r,g,b(,a)] or '#RRGGBB[AA]' for Color";
			return false;
		}
		case Variant::BASIS: {
			Vector<real_t> v;
			if (!read_finite_reals(p_json, 9, v)) {
				r_err = "expected 9 finite floats (3 column vectors) for Basis";
				return false;
			}
			Basis b;
			b.set_column(0, Vector3(v[0], v[1], v[2]));
			b.set_column(1, Vector3(v[3], v[4], v[5]));
			b.set_column(2, Vector3(v[6], v[7], v[8]));
			r_out = b;
			return true;
		}
		case Variant::TRANSFORM3D: {
			Vector<real_t> v;
			if (!read_finite_reals(p_json, 12, v)) {
				r_err = "expected 12 finite floats (basis columns + origin) for Transform3D";
				return false;
			}
			Basis b;
			b.set_column(0, Vector3(v[0], v[1], v[2]));
			b.set_column(1, Vector3(v[3], v[4], v[5]));
			b.set_column(2, Vector3(v[6], v[7], v[8]));
			r_out = Transform3D(b, Vector3(v[9], v[10], v[11]));
			return true;
		}
		case Variant::OBJECT: {
			if (p_json.get_type() == Variant::NIL) {
				r_out = Variant();
				return true;
			}
			if (!p_journal) {
				r_err = "resource path confinement unavailable (fail closed)";
				return false;
			}
			if (!p_pi || p_pi->hint != PROPERTY_HINT_RESOURCE_TYPE) {
				r_err = "setting non-Resource Object properties is forbidden";
				return false;
			}
			if (p_json.get_type() != Variant::STRING) {
				r_err = "expected resource path string ('res://...') or null";
				return false;
			}
			String res_path = String(p_json);
			String global_p;
			if (p_journal->resolve_path(res_path, AGENT_PATH_READ_RESOURCE, global_p, r_err) != OK) {
				return false;
			}
			Ref<Resource> res = ResourceLoader::load(res_path);
			if (res.is_null()) {
				r_err = vformat("failed to load resource '%s'", res_path);
				return false;
			}
			if (!p_pi->hint_string.is_empty()) {
				Vector<String> allowed = p_pi->hint_string.split(",", false);
				bool match = false;
				for (const String &cls : allowed) {
					if (res->is_class(cls.strip_edges())) {
						match = true;
						break;
					}
				}
				if (!match) {
					r_err = vformat("resource '%s' (%s) does not match expected type(s): %s", res_path, res->get_class(), p_pi->hint_string);
					return false;
				}
			}
			r_out = res;
			return true;
		}
		case Variant::ARRAY: {
			if (p_json.get_type() != Variant::ARRAY) {
				r_err = "expected array";
				return false;
			}
			if (p_pi && p_pi->hint == PROPERTY_HINT_ARRAY_TYPE && !p_pi->hint_string.is_empty()) {
				r_err = vformat("typed Array[%s] assignment is not supported via raw JSON yet", p_pi->hint_string);
				return false;
			}
			r_out = p_json;
			return true;
		}
		case Variant::DICTIONARY: {
			if (p_json.get_type() != Variant::DICTIONARY) {
				r_err = "expected object";
				return false;
			}
			r_out = p_json;
			return true;
		}
		case Variant::CALLABLE:
		case Variant::SIGNAL:
		case Variant::RID: {
			r_err = "Callable, Signal, and RID properties cannot be set over MCP";
			return false;
		}
		default: {
			r_err = vformat("unsupported target Variant type %s", Variant::get_type_name(p_type));
			return false;
		}
	}
}

// The first value if all have its type, else nil.
Variant shared_sample(const Array &p_values) {
	for (const Variant &value : p_values) {
		if (value.get_type() != p_values[0].get_type()) {
			return Variant();
		}
	}
	return p_values.is_empty() ? Variant() : p_values[0];
}

// JSON has only decimal numbers, texts, lists and objects: gives each element the type of the one that it replaces.
bool keep_element_types(const Variant &p_json, const Variant &p_old, const AgentJournal *p_journal, const String &p_at, int p_depth, Variant &r_out, String &r_err) {
	if (p_depth > 64) { // Deeper than any property, far from the end of the stack.
		r_err = p_at + ": nested too deeply";
		return false;
	}
	const Variant::Type type = p_old.get_type();
	if (p_json.get_type() == Variant::ARRAY && (type == Variant::NIL || type == Variant::ARRAY)) {
		const Array list = p_json, old = type == Variant::NIL ? Array() : Array(p_old);
		Array out;
		Variant sample = shared_sample(old); // For new elements.
		if (sample.get_type() == Variant::NIL) {
			bool whole = true;
			for (const Variant &value : list) {
				whole = whole && value.get_type() == Variant::FLOAT && std::floor(double(value)) == double(value) && std::abs(double(value)) < 9007199254740992.0;
			}
			sample = whole ? Variant(0) : Variant();
		}
		for (int i = 0; i < list.size(); i++) {
			Variant value;
			if (!keep_element_types(list[i], i < old.size() ? old[i] : sample, p_journal, vformat("%s[%d]", p_at, i), p_depth + 1, value, r_err)) {
				return false;
			}
			out.push_back(value);
		}
		r_out = out;
	} else if (p_json.get_type() == Variant::DICTIONARY && (type == Variant::NIL || type == Variant::DICTIONARY)) {
		const Dictionary dict = p_json, old = type == Variant::NIL ? Dictionary() : Dictionary(p_old);
		Dictionary keys, out; // JSON has every key as a text.
		for (const Variant &key : old.keys()) {
			keys[String(key)] = key;
		}
		if (keys.size() != old.size()) {
			r_err = p_at + ": two keys read the same, so one would be lost";
			return false;
		}
		for (const KeyValue<Variant, Variant> &kv : dict) {
			const String at = vformat("%s['%s']", p_at, kv.key);
			Variant key = keys.get(kv.key, kv.key), value;
			if (!keys.has(kv.key) && !old.is_empty() && shared_sample(old.keys()).get_type() != Variant::NIL && !keep_element_types(kv.key, shared_sample(old.keys()), p_journal, at, p_depth + 1, key, r_err)) {
				return false;
			}
			if (out.has(key)) {
				r_err = at + ": another entry has this key already";
				return false;
			}
			if (!keep_element_types(kv.value, old.has(key) ? old[key] : shared_sample(old.values()), p_journal, at, p_depth + 1, value, r_err)) {
				return false;
			}
			out[key] = value;
		}
		r_out = out;
	} else if (type == Variant::NIL || (type != Variant::ARRAY && type != Variant::DICTIONARY && AgentCommands::variant_to_compact_json(p_old) == p_json)) {
		r_out = type == Variant::NIL ? p_json : p_old; // Sent back as node_inspect shows it, such as a resource or a Rect2.
	} else {
		const PropertyInfo resource(Variant::OBJECT, "", PROPERTY_HINT_RESOURCE_TYPE, "Resource");
		if (!coerce_variant_by_type(p_json, type, Object::cast_to<Resource>(p_old.get_validated_object()) ? &resource : nullptr, p_journal, r_out, r_err)) {
			r_err = p_at + ": " + r_err;
			return false;
		}
	}
	return true;
}

constexpr int MAX_ITEMS = 128;

// Whether `p_new` is the shortened form of `p_old` that node_inspect shows. Setting it would delete the other entries.
bool lacks_cut_entries(const Variant &p_old, const Variant &p_new) {
	if (p_old.get_type() == Variant::ARRAY && p_new.get_type() == Variant::ARRAY) {
		const Array before = p_old;
		const Array after = p_new;
		if (before.size() > MAX_ITEMS && after.size() == MAX_ITEMS) {
			return true;
		}
		for (int i = 0; i < MIN(before.size(), after.size()); i++) {
			if (lacks_cut_entries(before[i], after[i])) {
				return true;
			}
		}
	} else if (p_old.get_type() == Variant::DICTIONARY && p_new.get_type() == Variant::DICTIONARY) {
		const Dictionary before = p_old;
		const Dictionary after = p_new;
		if (before.size() > MAX_ITEMS && after.size() == MAX_ITEMS) {
			return true;
		}
		for (const KeyValue<Variant, Variant> &kv : after) {
			if (before.has(kv.key) && lacks_cut_entries(before[kv.key], kv.value)) {
				return true;
			}
		}
	}
	return false;
}

Variant variant_to_compact_json_depth(const Variant &p_val, int p_depth, bool &r_cut) {
	constexpr int MAX_DEPTH = 6;

	switch (p_val.get_type()) {
		case Variant::NIL:
		case Variant::BOOL:
		case Variant::STRING:
			return p_val;
		case Variant::INT: {
			int64_t iv = int64_t(p_val);
			if (iv > 9007199254740991LL || iv < -9007199254740991LL) {
				return itos(iv);
			}
			return iv;
		}
		case Variant::FLOAT: {
			double d = double(p_val);
			return std::isfinite(d) ? Variant(d) : Variant();
		}
		case Variant::STRING_NAME:
		case Variant::NODE_PATH:
			return String(p_val);
		case Variant::VECTOR2: {
			Vector2 v = p_val;
			Array a;
			a.push_back(v.x);
			a.push_back(v.y);
			return a;
		}
		case Variant::VECTOR2I: {
			Vector2i v = p_val;
			Array a;
			a.push_back(v.x);
			a.push_back(v.y);
			return a;
		}
		case Variant::VECTOR3: {
			Vector3 v = p_val;
			Array a;
			a.push_back(v.x);
			a.push_back(v.y);
			a.push_back(v.z);
			return a;
		}
		case Variant::VECTOR3I: {
			Vector3i v = p_val;
			Array a;
			a.push_back(v.x);
			a.push_back(v.y);
			a.push_back(v.z);
			return a;
		}
		case Variant::VECTOR4: {
			Vector4 v = p_val;
			Array a;
			a.push_back(v.x);
			a.push_back(v.y);
			a.push_back(v.z);
			a.push_back(v.w);
			return a;
		}
		case Variant::QUATERNION: {
			Quaternion q = p_val;
			Array a;
			a.push_back(q.x);
			a.push_back(q.y);
			a.push_back(q.z);
			a.push_back(q.w);
			return a;
		}
		case Variant::COLOR: {
			Color c = p_val;
			Array a;
			a.push_back(c.r);
			a.push_back(c.g);
			a.push_back(c.b);
			a.push_back(c.a);
			return a;
		}
		case Variant::BASIS: {
			Basis b = p_val;
			Array a;
			for (int col = 0; col < 3; col++) {
				Vector3 c = b.get_column(col);
				a.push_back(c.x);
				a.push_back(c.y);
				a.push_back(c.z);
			}
			return a;
		}
		case Variant::TRANSFORM3D: {
			Transform3D t = p_val;
			Array a;
			for (int col = 0; col < 3; col++) {
				Vector3 c = t.basis.get_column(col);
				a.push_back(c.x);
				a.push_back(c.y);
				a.push_back(c.z);
			}
			a.push_back(t.origin.x);
			a.push_back(t.origin.y);
			a.push_back(t.origin.z);
			return a;
		}
		case Variant::ARRAY: {
			if (p_depth >= MAX_DEPTH) {
				return "<array:depth_limit>";
			}
			Array src = p_val;
			Array out;
			const int n = MIN(src.size(), MAX_ITEMS);
			r_cut = r_cut || src.size() > n;
			for (int i = 0; i < n; i++) {
				out.push_back(variant_to_compact_json_depth(src[i], p_depth + 1, r_cut));
			}
			return out;
		}
		case Variant::DICTIONARY: {
			if (p_depth >= MAX_DEPTH) {
				return "<dict:depth_limit>";
			}
			Dictionary src = p_val;
			Dictionary out;
			Array keys = src.keys();
			const int n = MIN(keys.size(), MAX_ITEMS);
			r_cut = r_cut || keys.size() > n;
			for (int i = 0; i < n; i++) {
				out[String(keys[i])] = variant_to_compact_json_depth(src[keys[i]], p_depth + 1, r_cut);
			}
			return out;
		}
		case Variant::OBJECT: {
			Object *obj = p_val;
			if (!obj) {
				return Variant();
			}
			if (Resource *res = Object::cast_to<Resource>(obj)) {
				if (!res->get_path().is_empty()) {
					return res->get_path();
				}
				return vformat("<%s#%s>", res->get_class(), itos(int64_t(res->get_instance_id())));
			}
			return vformat("<%s#%s>", obj->get_class(), itos(int64_t(obj->get_instance_id())));
		}
		default:
			return String(p_val);
	}
}

void build_tree_recursive(SceneTree *p_tree, Node *p_node, int p_depth, int p_max_depth, int p_max_nodes, int &r_count, bool &r_truncated, Dictionary &r_out) {
	r_count++;
	r_out["name"] = String(p_node->get_name());
	r_out["path"] = node_rel_path(p_tree, p_node);
	r_out["class"] = p_node->get_class();
	if (!p_node->get_scene_file_path().is_empty()) {
		r_out["scene"] = p_node->get_scene_file_path();
	}
#ifndef _3D_DISABLED
	if (Node3D *n3 = Object::cast_to<Node3D>(p_node)) {
		r_out["local_pos"] = AgentCommands::variant_to_compact_json(n3->get_position());
		r_out["visible"] = n3->is_visible_in_tree();
	}
#endif
	const int cc = p_node->get_child_count();
	if (cc == 0) {
		return;
	}
	if (p_depth >= p_max_depth) {
		r_out["children_truncated"] = cc;
		r_truncated = true;
		return;
	}
	Array children;
	for (int i = 0; i < cc; i++) {
		if (r_count >= p_max_nodes) {
			r_out["children_truncated"] = cc - i;
			r_truncated = true;
			break;
		}
		Dictionary cd;
		build_tree_recursive(p_tree, p_node->get_child(i), p_depth + 1, p_max_depth, p_max_nodes, r_count, r_truncated, cd);
		children.push_back(cd);
	}
	r_out["children"] = children;
}

bool is_safe_node_class(const StringName &p_class, String &r_err) {
	if (!ClassDB::class_exists(p_class)) {
		r_err = vformat("unknown class '%s'", String(p_class));
		return false;
	}
	if (!ClassDB::is_parent_class(p_class, SNAME("Node"))) {
		r_err = vformat("refusing to instantiate non-Node class '%s'", String(p_class));
		return false;
	}
	if (!ClassDB::can_instantiate(p_class) || !ClassDB::is_class_exposed(p_class) || !ClassDB::is_class_enabled(p_class)) {
		r_err = vformat("class '%s' cannot be instantiated", String(p_class));
		return false;
	}
	if (ClassDB::get_api_type(p_class) != ClassDB::API_CORE) {
		r_err = vformat("class '%s' is not an API_CORE Node class", String(p_class));
		return false;
	}
	if (p_class == SNAME("Window") || ClassDB::is_parent_class(p_class, SNAME("Window")) ||
			p_class == SNAME("Viewport") || ClassDB::is_parent_class(p_class, SNAME("Viewport"))) {
		r_err = vformat("creating Window/Viewport subclass '%s' is disallowed over MCP", String(p_class));
		return false;
	}
	return true;
}

void lint_node_recursive(SceneTree *p_tree, Node *p_node, Node *p_scene_root, int p_limit, Array &r_findings, int &r_checked) {
	if (!p_node) {
		return;
	}
	r_checked++;
	String rel = node_rel_path(p_tree, p_node);
	if (p_node != p_scene_root && p_node->get_owner() == nullptr) {
		Dictionary f;
		f["code"] = "UNOWNED_NODE";
		f["severity"] = "warning";
		f["path"] = rel;
		f["message"] = "Node has null owner and will be skipped by PackedScene::pack()";
		r_findings.push_back(f);
	}
#ifndef _3D_DISABLED
	if (Node3D *n3 = Object::cast_to<Node3D>(p_node)) {
		Transform3D xf = n3->get_global_transform();
		Vector3 s = xf.basis.get_scale();
		if (!xf.origin.is_finite() || !s.is_finite()) {
			Dictionary f;
			f["code"] = "NON_FINITE_TRANSFORM";
			f["severity"] = "error";
			f["path"] = rel;
			r_findings.push_back(f);
		} else if (Math::is_zero_approx(s.x) || Math::is_zero_approx(s.y) || Math::is_zero_approx(s.z)) {
			Dictionary f;
			f["code"] = "DEGENERATE_SCALE";
			f["severity"] = "warning";
			f["path"] = rel;
			r_findings.push_back(f);
		}
	}
	if (MeshInstance3D *mi = Object::cast_to<MeshInstance3D>(p_node)) {
		if (mi->get_mesh().is_null()) {
			Dictionary f;
			f["code"] = "EMPTY_MESH_INSTANCE";
			f["severity"] = "warning";
			f["path"] = rel;
			r_findings.push_back(f);
		}
	}
#endif
	for (int i = 0; i < p_node->get_child_count() && r_findings.size() <= p_limit; i++) {
		lint_node_recursive(p_tree, p_node->get_child(i), p_scene_root, p_limit, r_findings, r_checked);
	}
}

} // namespace

bool AgentLint3D::Options::parse(SceneTree *p_tree, const Dictionary &p_args, String &r_err) {
	const Options defaults;
	String path;
	if (!read_strict_string(p_args, "root_path", false, path, r_err) ||
			!read_strict_bool(p_args, "check_uv", defaults.check_uv, check_uv, r_err) ||
			!read_strict_bool(p_args, "check_clipping", defaults.check_clipping, check_clipping, r_err) ||
			!read_strict_bool(p_args, "include_hidden", defaults.include_hidden, include_hidden, r_err) ||
			!read_strict_bool(p_args, "skip_hierarchy", defaults.skip_hierarchy, skip_hierarchy, r_err) ||
			!read_strict_bool(p_args, "skip_same_instance", defaults.skip_same_instance, skip_same_instance, r_err) ||
			!read_strict_number(p_args, "uv_stretch_threshold", defaults.uv_stretch_threshold, 1.05, 100.0, uv_stretch_threshold, r_err) ||
			!read_strict_number(p_args, "clip_epsilon", defaults.clip_epsilon, 0.0001, 0.5, clip_epsilon, r_err) ||
			!read_strict_int(p_args, "max_findings", defaults.max_findings, 1, 256, max_findings, r_err)) {
		return false;
	}
	root = resolve_node(p_tree, path, r_err);
	if (!root) {
		return false;
	}
	if (!is_within_current_scene(p_tree, root)) {
		r_err = "root_path must be inside the current scene";
		return false;
	}
	scene = p_tree->get_current_scene();
	return true;
}

Variant AgentCommands::variant_to_compact_json(const Variant &p_val, bool *r_cut) {
	bool cut = false;
	const Variant json = variant_to_compact_json_depth(p_val, 0, cut);
	if (r_cut) {
		*r_cut = cut;
	}
	return json;
}

bool AgentCommands::json_to_variant_for_property(const Variant &p_json, const PropertyInfo &p_pi, const AgentJournal *p_journal, Variant &r_out, String &r_err) {
	return coerce_variant_by_type(p_json, p_pi.type, &p_pi, p_journal, r_out, r_err);
}

Array AgentCommands::build_tools_list_array() {
	Array tools;

	// 1. scene_info
	tools.push_back(make_tool("scene_info", "Get active scene, viewport size, frame, SimClock ticks, and CPU/GPU render ms.", Dictionary()));

	// 2. scene_tree
	{
		Dictionary p;
		p["root_path"] = prop_schema("string", "Start node path (default current_scene)");
		p["max_depth"] = prop_schema("integer", "Max depth (default 6)");
		p["max_nodes"] = prop_schema("integer", "Max nodes (default 200)");
		tools.push_back(make_tool("scene_tree", "List scene hierarchy with classes, paths, and 3D positions.", p));
	}

	// 3. node_inspect
	{
		Dictionary p;
		p["path"] = prop_schema("string", "Node path relative to current_scene or /root");
		p["include_defaults"] = prop_schema("boolean", "Include default values (default false)");
		tools.push_back(make_tool("node_inspect", "Inspect editable properties (including transform aliases) of a node.", p, { "path" }));
	}

	// 4. node_set
	{
		Dictionary p;
		p["path"] = prop_schema("string", "Target node path inside current_scene");
		p["set"] = prop_schema("object", "Property map; vectors as [x,y,z], colors as [r,g,b,a]/#hex, resources as res://");
		tools.push_back(make_tool("node_set", "Set one or more typed properties on a node.", p, { "path", "set" }));
	}

	// 5. node_create
	{
		Dictionary p;
		p["parent_path"] = prop_schema("string", "Parent node path (default current_scene)");
		p["class_name"] = prop_schema("string", "Core Node class name (e.g. MeshInstance3D, OmniLight3D)");
		p["scene_path"] = prop_schema("string", "PackedScene res:// path to instantiate");
		p["name"] = prop_schema("string", "Optional node name");
		tools.push_back(make_tool("node_create", "Create a Node or instantiate a PackedScene under parent_path.", p));
	}

	// 6. node_delete
	{
		Dictionary p;
		p["path"] = prop_schema("string", "Node path inside current_scene to delete");
		tools.push_back(make_tool("node_delete", "Delete a node and log the transaction.", p, { "path" }));
	}

	// 7. scene_save
	{
		Dictionary p;
		p["path"] = prop_schema("string", "Optional res:// or user:// .tscn/.scn path");
		p["force"] = prop_schema("boolean", "May overwrite changes or lose edits");
		p["live"] = prop_schema("boolean", "Save the running state instead");
		tools.push_back(make_tool("scene_save", "Save your edits to .tscn/.scn. Check shared parts that scripts change and other files that setters write into.", p));
	}

	// 8. scene_load
	{
		Dictionary p;
		p["path"] = prop_schema("string", "Confined res:// or user:// .tscn/.scn path");
		tools.push_back(make_tool("scene_load", "Load scene with fresh resources and swap current_scene. render_valid then misses autoload shaders.", p, { "path" }));
	}

	// 9. snapshot_create
	{
		Dictionary p;
		p["label"] = prop_schema("string", "Optional snapshot label");
		tools.push_back(make_tool("snapshot_create", "Create a durable Baku storage-property snapshot in the journal.", p));
	}

	// 10. snapshot_restore
	{
		Dictionary p;
		p["snapshot_id"] = prop_schema("string", "Opaque snapshot_id from snapshot_create/snapshot_list");
		tools.push_back(make_tool("snapshot_restore", "Restore a snapshot with fresh resources (render_valid: see scene_load).", p, { "snapshot_id" }));
	}

	// 11. snapshot_list
	tools.push_back(make_tool("snapshot_list", "List available snapshots recorded in the durable journal.", Dictionary()));

	// 12. step_frames
	{
		Dictionary p;
		p["count"] = prop_schema("integer", "Process frames to advance (1..600)");
		tools.push_back(make_tool("step_frames", "Advance N deterministic frames (exact only with --mcp-paused).", p, { "count" }));
	}

	// 13. capture_frame
	{
		Dictionary p;
		p["step"] = prop_schema("integer", "Frames to step before capture (0=last drawn, >=1=step+draw)");
		p["name"] = prop_schema("string", "Optional bare filename.png saved under journal captures/");
		p["save_png"] = prop_schema("boolean", "Write PNG file to disk (default true; false=artifact-only)");
		p["width"] = prop_schema("integer", "Optional resize width (requires step>=1)");
		p["height"] = prop_schema("integer", "Optional resize height (requires step>=1)");
		p["inline"] = prop_schema("boolean", "Also include base64 PNG image content block");
		tools.push_back(make_tool("capture_frame", "Capture offscreen viewport to PNG + in-memory artifact for visual diff.", p));
	}

	// 14. input_inject
	{
		Dictionary p;
		p["kind"] = prop_enum_schema({ "key", "action", "mouse_button", "mouse_motion", "focus_in", "focus_out", "window_resize", "gamepad" });
		p["key"] = prop_schema("string", "Key name (kind=key)");
		p["physical_key"] = prop_schema("string");
		p["action"] = prop_schema("string", "Action name or gamepad sub-op: connect|disconnect|button|axis");
		p["pressed"] = prop_schema("boolean", "Pressed state (default true)");
		p["position"] = prop_schema("array", "[x,y] for mouse or [w,h] for window_resize");
		p["width"] = prop_schema("integer");
		p["height"] = prop_schema("integer");
		p["button"] = prop_schema("integer", "Mouse (1..9) or JoyButton (0..31)");
		p["device"] = prop_schema("integer", "Gamepad device index (0..15)");
		p["name"] = prop_schema("string");
		p["guid"] = prop_schema("string");
		p["axis"] = prop_schema("integer", "JoyAxis index (0..9)");
		p["value"] = prop_schema("number", "JoyAxis value (-1..1)");
		tools.push_back(make_tool("input_inject", "Inject synthetic keyboard, mouse, focus, resize, or gamepad event.", p, { "kind" }));
	}

	// 15. errors_tail
	{
		Dictionary p;
		p["since_seq"] = prop_schema("integer", "Return records with seq >= since_seq (default 0)");
		p["max"] = prop_schema("integer", "Max records (default 64)");
		p["clear"] = prop_schema("boolean", "Clear returned records from ring");
		tools.push_back(make_tool("errors_tail", "Read recent engine errors/warnings.", p));
	}

	// 16. scene_lint
	{
		Dictionary p;
		p["root_path"] = prop_schema("string", "Subtree root path (default current_scene)");
		p["check_uv"] = prop_schema("boolean", "Default true");
		p["check_clipping"] = prop_schema("boolean", "Default true");
		p["include_hidden"] = prop_schema("boolean", "Default false");
		p["skip_hierarchy"] = prop_schema("boolean", "Skip ancestor pairs (default true)");
		p["skip_same_instance"] = prop_schema("boolean", "Skip sibling meshes inside same instanced scene (default true)");
		p["uv_stretch_threshold"] = prop_schema("number", "1.05..100 (default 3)");
		p["clip_epsilon"] = prop_schema("number", "0.0001..0.5 m (default 0.002)");
		p["max_findings"] = prop_schema("integer", "1..256 (default 64)");
		tools.push_back(make_tool("scene_lint", "Run structural/3D geometry & UV lint checks on the active scene.", p));
	}

	// 17. visual_diff
	{
		Dictionary p;
		p["ref"] = prop_schema("string", "Reference capture artifact_id or bare filename.png in captures/");
		p["test"] = prop_schema("string", "Test capture artifact_id or bare filename.png in captures/");
		p["ppd"] = prop_schema("number", "Pixels per degree, 1..500 (default 67.0206)");
		p["heatmap"] = prop_schema("string", "Optional Magma output filename.png in captures/");
		p["overwrite"] = prop_schema("boolean", "Allow replacing an existing heatmap file (default false)");
		tools.push_back(make_tool("visual_diff", "Compare two capture artifact IDs or bare PNG names in captures/ with LDR-FLIP.", p, { "ref", "test" }));
	}

	// 18. diag_viewports
	tools.push_back(make_tool("diag_viewports", "List viewports, update modes, ViewportTexture deps, waste flags, CPU/GPU ms.", Dictionary()));

	// 19. render_pixel_probe
	{
		Dictionary p;
		p["x"] = prop_schema("integer", "Pixel X");
		p["y"] = prop_schema("integer", "Pixel Y");
		p["radius"] = prop_schema("integer", "Disk radius 0..16");
		p["max_hits"] = prop_schema("integer", "Max hits 1..32");
		p["viewport"] = prop_schema("string", "SubViewport path");
		p["step"] = prop_schema("integer", "Pre-probe steps 0..60");
#ifndef _3D_DISABLED
		p["camera_pos"] = prop_schema("array");
		p["camera_look_at"] = prop_schema("array");
		p["camera_fov"] = prop_schema("number");
#endif
		tools.push_back(make_tool("render_pixel_probe", "Sample RGBA pixel/region + 3D Mesh/MultiMesh hits, material, flintwake_source.", p, { "x", "y" }));
	}

	// 20. replay_tape
	{
		Dictionary p;
		p["op"] = prop_enum_schema({ "record_start", "record_stop", "save", "load", "play", "play_stop", "status", "bookmark", "rewind" });
		p["name"] = prop_schema("string", "Bare .gdtape in tapes/");
		p["bookmark"] = prop_schema("string", "Bookmark id/label (default latest)");
		p["label"] = prop_schema("string", "Bookmark label");
		p["from_step"] = prop_int_schema(0, 10000000, "Play start step");
		p["overwrite"] = prop_schema("boolean", "Replace on save");
		tools.push_back(make_tool("replay_tape", "Record/save/load/play .gdtape inputs and bookmark/rewind Baku snapshots.", p, { "op" }, true));
	}

	// 21. render_inspect
	{
		Dictionary p;
		p["viewport"] = prop_schema("string", "SubViewport path (default root)");
		p["debug_draw"] = prop_enum_schema({ "disabled", "unshaded", "lighting", "overdraw", "wireframe", "normal_buffer", "motion_vectors", "internal_buffer", "decal_atlas", "cluster_omni_lights", "cluster_spot_lights", "voxel_gi_albedo", "voxel_gi_lighting" });
		p["step"] = prop_int_schema(0, 60, "Steps before sample");
		p["profile"] = prop_schema("boolean", "Capture pass timings (default true)");
		p["max_passes"] = prop_int_schema(1, 128, "Max passes (default 48)");
		tools.push_back(make_tool("render_inspect", "Switch debug_draw, inspect render_info, GPU/CPU pass timings, environment, lights.", p, Vector<String>(), true));
	}

	// 22. orbit_sweep
	{
		Dictionary p;
		p["viewport"] = prop_schema("string", "SubViewport path");
		p["center"] = prop_schema("array");
		p["radius"] = prop_schema("number");
		p["height"] = prop_schema("number");
		p["elevations"] = prop_schema("array");
		p["count"] = prop_int_schema(1, 64);
		p["fov"] = prop_schema("number");
		p["poses"] = prop_schema("array", "{name,pos,look_at,fov}");
		p["dir"] = prop_schema("string", "slug or user:// dir");
		p["tile_width"] = prop_int_schema(64, 1024);
		p["settle"] = prop_int_schema(1, 8);
		tools.push_back(make_tool("orbit_sweep", "Capture multi-angle PNGs + contact sheet + manifest.json (bypasses LRU).", p, Vector<String>(), true));
	}

	// 23. asset_reload
	{
		Dictionary p;
		p["paths"] = prop_schema("array", "res:// paths");
		p["lint"] = prop_schema("boolean");
		tools.push_back(make_tool("asset_reload", "Hot-reload res:// .glb/.gltf, texture, or .gdshader/.gdshaderinc live.", p, { "paths" }, true));
	}

	return tools;
}

String AgentCommands::build_tools_list_json() {
	Dictionary wrapper;
	wrapper["tools"] = build_tools_list_array();
	return JSON::stringify(wrapper, "", false);
}

bool AgentCommands::is_known_tool(const String &p_name) {
	static const char *KNOWN[] = {
		"scene_info",
		"scene_tree",
		"node_inspect",
		"node_set",
		"node_create",
		"node_delete",
		"scene_save",
		"scene_load",
		"snapshot_create",
		"snapshot_restore",
		"snapshot_list",
		"step_frames",
		"capture_frame",
		"input_inject",
		"errors_tail",
		"scene_lint",
		"visual_diff",
		"diag_viewports",
		"render_pixel_probe",
		"replay_tape",
		"render_inspect",
		"orbit_sweep",
		"asset_reload",
	};
	for (const char *k : KNOWN) {
		if (p_name == String(k)) {
			return true;
		}
	}
	return false;
}

bool AgentCommands::is_io_thread_tool(const String &p_name) {
	return p_name == "errors_tail";
}

Dictionary AgentCommands::execute_io_thread_tool(const String &p_name, const Dictionary &p_args, bool &r_is_error) {
	r_is_error = false;
	if (p_name == "errors_tail") {
		String err;
		int64_t since_seq = 0;
		int64_t max_n = 64;
		bool clear = false;
		if (!read_strict_int(p_args, "since_seq", 0, 0, 9007199254740991LL, since_seq, err) ||
				!read_strict_int(p_args, "max", 64, 1, 256, max_n, err) ||
				!read_strict_bool(p_args, "clear", false, clear, err)) {
			r_is_error = true;
			Dictionary d;
			d["error"] = err;
			return d;
		}
		Vector<String> lines;
		uint64_t next_seq = 0;
		uint64_t gap = 0;
		ErrorPipe::tail_ring(static_cast<uint64_t>(since_seq), static_cast<uint32_t>(max_n), lines, next_seq, gap, clear);
		Array recs;
		for (const String &ln : lines) {
			Variant parsed = JSON::parse_string(ln);
			recs.push_back(parsed.get_type() == Variant::DICTIONARY ? parsed : Variant(ln));
		}
		Dictionary out;
		out["records"] = recs;
		out["count"] = recs.size();
		out["next_seq"] = int64_t(next_seq);
		out["dropped_gap"] = int64_t(gap);
		return out;
	}
	r_is_error = true;
	Dictionary err;
	err["error"] = vformat("tool '%s' is not an I/O-thread tool", p_name);
	return err;
}

static Dictionary count_by_code(const Array &p_findings) {
	Dictionary totals;
	for (const Variant &finding : p_findings) {
		const Variant code = Dictionary(finding)["code"];
		totals[code] = int(totals.get(code, 0)) + 1;
	}
	return totals;
}

// Shortens the list, and lets every kind of finding keep a fair share of it.
static Array limit_findings(const Array &p_findings, int p_limit) {
	const Dictionary totals = count_by_code(p_findings);
	Dictionary shares;
	int left = MIN(p_limit, int(p_findings.size()));
	while (left > 0) {
		for (const KeyValue<Variant, Variant> &total : totals) {
			const int share = shares.get(total.key, 0);
			if (left > 0 && share < int(total.value)) {
				shares[total.key] = share + 1;
				left--;
			}
		}
	}
	Array shown;
	for (const Variant &finding : p_findings) {
		const Variant code = Dictionary(finding)["code"];
		const int share = shares.get(code, 0);
		if (share > 0) {
			shares[code] = share - 1;
			shown.push_back(finding);
		}
	}
	return shown;
}

Dictionary AgentCommands::default_structural_lint(SceneTree *p_tree, const Dictionary &p_args) {
	Dictionary out;
	String err;
	AgentLint3D::Options options;
	if (!options.parse(p_tree, p_args, err)) {
		out["error"] = err;
		return out;
	}
	Array findings;
	int checked = 0;
	constexpr int MAX_FOUND = 4096; // More than the answer shows, so that common findings don't hide rare ones.
	lint_node_recursive(p_tree, options.root, options.scene, MAX_FOUND, findings, checked);
	const Array shown = limit_findings(findings, options.max_findings);
	if (shown.size() < findings.size()) {
		out["budget_truncated"] = true;
		out["finding_totals"] = count_by_code(findings);
	}
	out["provider"] = "structural_1b";
	out["geometry_lint_enabled"] = false;
	out["nodes_checked"] = checked;
	out["finding_count"] = shown.size();
	out["findings"] = shown;
	return out;
}

Dictionary AgentCommands::execute_main_thread_tool(AgentBridge *p_bridge, SceneTree *p_tree, const String &p_name, const Dictionary &p_args, bool &r_is_error) {
	r_is_error = false;
	Dictionary out;
	AgentJournal *journal = p_bridge->get_journal();

	if (p_name == "scene_info") {
		Node *cur = p_tree ? p_tree->get_current_scene() : nullptr;
		Window *root = p_tree ? p_tree->get_root() : nullptr;
		out["scene_file_path"] = cur ? cur->get_scene_file_path() : String();
		out["root_name"] = cur ? String(cur->get_name()) : String();
		out["root_class"] = cur ? cur->get_class() : String();
		out["scene_revision"] = int64_t(p_bridge->get_scene_revision());
		out["last_drawn_scene_revision"] = int64_t(p_bridge->get_last_drawn_scene_revision());
		out["steps_since_load"] = int64_t(p_bridge->get_steps_since_load());
		out["process_frames"] = int64_t(Engine::get_singleton()->get_process_frames());
		out["physics_frames"] = int64_t(Engine::get_singleton()->get_physics_frames());
		out["sim_clock_enabled"] = Engine::get_singleton()->is_sim_clock_enabled();
		out["sim_ticks_usec"] = int64_t(Engine::get_singleton()->get_sim_clock_ticks_usec());
		out["display_driver"] = DisplayServer::get_singleton() ? DisplayServer::get_singleton()->get_name() : String();
		if (root) {
			Size2i sz = root->get_size();
			Array vp;
			vp.push_back(sz.x);
			vp.push_back(sz.y);
			out["viewport_size"] = vp;
			RID vp_rid = root->get_viewport_rid();
			AgentRenderProbe::ensure_viewport_measured(vp_rid);
			out["render_cpu_ms"] = RenderingServer::get_singleton()->viewport_get_measured_render_time_cpu(vp_rid);
			out["render_gpu_ms"] = RenderingServer::get_singleton()->viewport_get_measured_render_time_gpu(vp_rid);
		}
		out["rendering_method"] = RenderingServer::get_singleton() ? RenderingServer::get_singleton()->get_current_rendering_method() : String();
		const ErrorPipe::Counts ec = ErrorPipe::get_counts();
		Dictionary err_summary;
		err_summary["errors"] = int64_t(ec.errors);
		err_summary["warnings"] = int64_t(ec.warnings);
		err_summary["shader_errors"] = int64_t(ec.shader_errors);
		err_summary["script_errors"] = int64_t(ec.script_errors);
		err_summary["printerrs"] = int64_t(ec.printerrs);
		err_summary["dropped_errors"] = int64_t(ec.dropped_errors);
		err_summary["dropped_telemetry"] = int64_t(ec.dropped_telemetry);
		out["error_counts"] = err_summary;

#ifdef RD_ENABLED
		if (RenderingDevice *rd = RenderingDevice::get_singleton()) {
			out["gpu_device"] = rd->get_device_name();
			out["gpu_vendor"] = rd->get_device_vendor_name();
			out["gpu_api"] = rd->get_device_api_name() + " " + rd->get_device_api_version();

			if (RenderingServer::get_singleton()) {
				RenderingServer::get_singleton()->call_on_render_thread(callable_mp(rd, &RenderingDevice::refresh_memory_budget_on_render_thread));
				RenderingServer::get_singleton()->sync();
			}
			const FlintwakeMemoryBudgetStatus v = rd->get_memory_budget_status();
			Dictionary vram;
			vram["source"] = v.snapshot.heap_count == 0 ? "unavailable" : (v.snapshot.supported ? "vk_ext_memory_budget" : "vma_estimate");
			vram["budget_extension_supported"] = v.snapshot.supported;
			vram["is_uma"] = v.snapshot.is_uma;
			vram["adaptive_enabled"] = v.adaptive_enabled;
			vram["pressure_state"] = String(RenderingDeviceMemoryBudget::pressure_state_name(v.pressure));
			vram["target_ratio"] = double(v.target_ratio);
			vram["quality_scale"] = double(v.quality_scale);
			vram["primary_heap_index"] = v.primary_heap_index;
			vram["primary_usage_ratio"] = v.primary_usage_ratio;
			vram["effective_budget_bytes"] = int64_t(v.effective_budget_bytes);
			vram["target_stream_budget_mb"] = (v.target_stream_budget_bytes == UINT64_MAX) ? int64_t(-1) : int64_t(v.target_stream_budget_bytes / (1024ULL * 1024ULL));
			vram["pending_free_bytes"] = int64_t(v.pending_free_bytes);
			vram["spill_count"] = int64_t(v.snapshot.device_local_spill_count);
			vram["spill_bytes"] = int64_t(v.snapshot.device_local_spill_bytes);
			vram["oom_events"] = int64_t(v.oom_events);
			vram["oom_recovered"] = int64_t(v.oom_recovered);
			vram["transitions"] = int64_t(v.pressure_transitions);
			vram["rd_texture_bytes"] = int64_t(rd->get_memory_usage(RenderingDevice::MEMORY_TEXTURES));
			vram["rd_buffer_bytes"] = int64_t(rd->get_memory_usage(RenderingDevice::MEMORY_BUFFERS));
			vram["rd_total_bytes"] = int64_t(rd->get_memory_usage(RenderingDevice::MEMORY_TOTAL));
#ifdef MODULE_TEXTURE_STREAMING_ENABLED
			if (TextureStreaming *ts = TextureStreaming::get_singleton()) {
				vram["texture_streaming_bytes_used"] = int64_t(ts->get_memory_budget_bytes_used());
				const uint32_t adap = ts->get_adaptive_memory_budget_mb();
				vram["texture_streaming_adaptive_cap_mb"] = (adap == UINT32_MAX) ? int64_t(-1) : int64_t(adap);
			}
#endif
			Array heaps;
			for (uint32_t i = 0; i < v.snapshot.heap_count && i < FLINTWAKE_MAX_MEMORY_HEAPS; i++) {
				const FlintwakeMemoryHeapBudget &h = v.snapshot.heaps[i];
				Dictionary hd;
				hd["index"] = int64_t(h.heap_index);
				hd["device_local"] = h.device_local;
				hd["host_visible"] = h.host_visible;
				hd["estimated"] = h.estimated;
				hd["size_bytes"] = int64_t(h.size_bytes);
				hd["budget_bytes"] = int64_t(h.budget_bytes);
				hd["usage_bytes"] = int64_t(h.usage_bytes);
				hd["allocation_bytes"] = int64_t(h.allocation_bytes);
				hd["block_bytes"] = int64_t(h.block_bytes);
				hd["usage_ratio"] = h.budget_bytes > 0 ? (double(h.usage_bytes) / double(h.budget_bytes)) : 0.0;
				heaps.push_back(hd);
			}
			vram["heaps"] = heaps;
			out["vram"] = vram;

			FlintwakePsoTelemetryStats pso_stats;
			if (rd->get_pso_telemetry_stats(pso_stats)) {
				Dictionary pso;
				pso["enabled"] = pso_stats.enabled;
				pso["feedback_ext_supported"] = pso_stats.feedback_ext_supported;
				pso["graphics_count"] = int64_t(pso_stats.graphics_count);
				pso["compute_count"] = int64_t(pso_stats.compute_count);
				pso["total_wall_us"] = int64_t(pso_stats.total_wall_us);
				pso["max_wall_us"] = int64_t(pso_stats.max_wall_us);
				pso["cache_hits"] = int64_t(pso_stats.cache_hits);
				pso["cache_misses"] = int64_t(pso_stats.cache_misses);
				out["pso"] = pso;
			}
		}
#endif
		const AudioCaptureTap::Status ast = AudioCaptureTap::get_status();
		if (ast.configured) {
			Dictionary aud;
			aud["active"] = ast.active;
			aud["path"] = ast.path;
			aud["format"] = ast.format;
			aud["mix_rate"] = ast.mix_rate;
			aud["channels"] = int64_t(ast.channels);
			aud["fps"] = int64_t(ast.fps);
			aud["frames_written"] = int64_t(ast.frames_written);
			aud["steps"] = int64_t(ast.steps);
			aud["peak_abs"] = ast.peak_abs;
			aud["rms"] = ast.rms;
			aud["clipped_samples"] = int64_t(ast.clipped_samples);
			aud["truncated"] = ast.truncated;
			out["audio_capture"] = aud;
		}
		out["frame_pacing"] = p_bridge->get_frame_pacing_stats();
		return out;
	}

	if (p_name == "visual_diff") {
		const uint64_t start = OS::get_singleton()->get_ticks_usec();
		const AgentDiffProvider &provider = p_bridge->get_diff_provider();
		if (!provider || !journal || !journal->is_initialized()) {
			r_is_error = true;
			out["error"] = "visual_diff provider or journal unavailable";
			return out;
		}
		String err, ref_name, test_name, heatmap, heatmap_path;
		double ppd;
		bool overwrite = false;
		if (!read_strict_string(p_args, "ref", true, ref_name, err) ||
				!read_strict_string(p_args, "test", true, test_name, err) ||
				!read_strict_string(p_args, "heatmap", false, heatmap, err) ||
				!read_strict_bool(p_args, "overwrite", false, overwrite, err) ||
				!read_strict_number(p_args, "ppd", 67.0206, 1.0, 500.0, ppd, err) ||
				(!heatmap.is_empty() && journal->lookup_capture_path(heatmap, heatmap_path, err) != OK)) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		if (!heatmap.is_empty()) {
			// Refuse to overwrite ref/test inputs (by bare filename OR by artifact backing file_path).
			auto collides_with_input = [&](const String &p_input) -> bool {
				if (p_input == heatmap) {
					return true;
				}
				AgentCaptureArtifact art;
				if (p_bridge->get_capture_artifact(p_input, art) && !art.file_path.is_empty() && art.file_path == heatmap_path) {
					return true;
				}
				String inp_path, dummy_err;
				if (journal->lookup_capture_path(p_input, inp_path, dummy_err) == OK && inp_path == heatmap_path) {
					return true;
				}
				return false;
			};
			if (collides_with_input(ref_name) || collides_with_input(test_name)) {
				r_is_error = true;
				out["error"] = vformat("heatmap '%s' cannot overwrite input capture ref/test", heatmap);
				return out;
			}
		}
		const Ref<Image> ref = AgentFlipDiff::resolve_image(p_bridge, ref_name, err);
		const Ref<Image> test = ref.is_valid() ? AgentFlipDiff::resolve_image(p_bridge, test_name, err) : Ref<Image>();
		if (ref.is_null() || test.is_null()) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		Dictionary args;
		args["ppd"] = ppd;
		args["heatmap"] = heatmap;
		args["overwrite"] = overwrite;
		out = provider(ref, test, args);
		r_is_error = out.has("error");
		if (!r_is_error) {
			out["diff_ms"] = double(OS::get_singleton()->get_ticks_usec() - start) / 1000.0;
		}
		return out;
	}

	if (!p_tree && p_name != "snapshot_list" && p_name != "input_inject" && p_name != "replay_tape") {
		r_is_error = true;
		out["error"] = "no active SceneTree";
		return out;
	}

	if (p_name == "scene_tree") {
		String err;
		int64_t max_depth = 6;
		int64_t max_nodes = 200;
		if (!read_strict_int(p_args, "max_depth", 6, 0, 32, max_depth, err) ||
				!read_strict_int(p_args, "max_nodes", 200, 1, 1000, max_nodes, err)) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		Node *start = resolve_node(p_tree, p_args.get("root_path", ""), err);
		if (!start) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		int count = 0;
		bool truncated = false;
		Dictionary tree;
		build_tree_recursive(p_tree, start, 0, int(max_depth), int(max_nodes), count, truncated, tree);
		out["tree"] = tree;
		out["node_count"] = count;
		out["truncated"] = truncated;
		return out;
	}

	if (p_name == "node_inspect") {
		String err;
		bool include_defaults = false;
		if (!read_strict_bool(p_args, "include_defaults", false, include_defaults, err)) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		Node *n = resolve_node(p_tree, p_args.get("path", ""), err);
		if (!n) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		List<PropertyInfo> props;
		n->get_property_list(&props);
		Dictionary prop_vals;
		PackedStringArray cut_names;
		for (const PropertyInfo &pi : props) {
			if (pi.usage & (PROPERTY_USAGE_CATEGORY | PROPERTY_USAGE_GROUP | PROPERTY_USAGE_SUBGROUP | PROPERTY_USAGE_INTERNAL)) {
				continue;
			}
			if (!(pi.usage & (PROPERTY_USAGE_STORAGE | PROPERTY_USAGE_EDITOR))) {
				continue;
			}
			bool valid = false;
			Variant v = n->get(pi.name, &valid);
			if (!valid) {
				continue;
			}
			if (!include_defaults) {
				bool def_valid = false;
				Variant def_v = ClassDB::class_get_default_property_value(n->get_class_name(), pi.name, &def_valid);
				if (def_valid && def_v == v) {
					continue;
				}
			}
			bool cut = false;
			prop_vals[pi.name] = variant_to_compact_json(v, &cut);
			if (cut) {
				cut_names.push_back(pi.name);
			}
		}
#ifndef _3D_DISABLED
		// Explicitly include Node3D convenience transform aliases for symmetry with node_set.
		if (Node3D *n3 = Object::cast_to<Node3D>(n)) {
			if (include_defaults || n3->get_position() != Vector3()) {
				prop_vals["position"] = variant_to_compact_json(n3->get_position());
			}
			if (include_defaults || n3->get_rotation_degrees() != Vector3()) {
				prop_vals["rotation_degrees"] = variant_to_compact_json(n3->get_rotation_degrees());
			}
			if (include_defaults || n3->get_scale() != Vector3(1, 1, 1)) {
				prop_vals["scale"] = variant_to_compact_json(n3->get_scale());
			}
			if (include_defaults && n3->is_inside_tree()) {
				prop_vals["global_transform"] = variant_to_compact_json(n3->get_global_transform());
			}
		}
#endif
		out["path"] = node_rel_path(p_tree, n);
		out["name"] = String(n->get_name());
		out["class"] = n->get_class();
		out["owner"] = n->get_owner() ? node_rel_path(p_tree, n->get_owner()) : String();
		out["properties"] = prop_vals;
		if (!cut_names.is_empty()) {
			out[vformat("cut_to_%d_entries", MAX_ITEMS)] = cut_names;
		}
		return out;
	}

	if (p_name == "node_set") {
		if (AgentReplay *replay = p_bridge->get_replay(); replay && replay->is_active_session()) {
			r_is_error = true;
			out["error"] = "cannot call node_set while replay_tape recording or playback is active (stop session first)";
			return out;
		}
		String err;
		Node *n = resolve_node(p_tree, p_args.get("path", ""), err);
		if (!n) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		if (!is_within_current_scene(p_tree, n)) {
			r_is_error = true;
			out["error"] = "refusing to mutate node outside current_scene (e.g. autoload or /root)";
			return out;
		}
		Variant set_v = p_args.get("set", Variant());
		if (set_v.get_type() != Variant::DICTIONARY) {
			r_is_error = true;
			out["error"] = "expected object for 'set'";
			return out;
		}
		Dictionary patch = set_v;
		List<PropertyInfo> prop_list;
		n->get_property_list(&prop_list);
		HashMap<String, PropertyInfo> prop_map;
		for (const PropertyInfo &pi : prop_list) {
			if (pi.usage & (PROPERTY_USAGE_CATEGORY | PROPERTY_USAGE_GROUP | PROPERTY_USAGE_SUBGROUP | PROPERTY_USAGE_READ_ONLY)) {
				continue;
			}
			prop_map[pi.name] = pi;
		}
#ifndef _3D_DISABLED
		if (Object::cast_to<Node3D>(n)) {
			if (!prop_map.has("rotation_degrees")) {
				prop_map["rotation_degrees"] = PropertyInfo(Variant::VECTOR3, "rotation_degrees");
			}
		}
#endif

		// Two-phase validate ALL entries before mutating, and record prior values for rollback on failure.
		Vector<Pair<StringName, Variant>> validated;
		Vector<Pair<StringName, Variant>> previous;
		Array keys = patch.keys();
		for (int i = 0; i < keys.size(); i++) {
			String k = keys[i];
			if (!prop_map.has(k)) {
				r_is_error = true;
				out["error"] = vformat("unknown or non-writable property '%s' on %s", k, n->get_class());
				out["property"] = k;
				return out;
			}
			const PropertyInfo &pi = prop_map[k];
			Variant coerced;
			String cerr;
			if (!json_to_variant_for_property(patch[k], pi, journal, coerced, cerr)) {
				r_is_error = true;
				out["error"] = cerr;
				out["property"] = k;
				out["expected"] = Variant::get_type_name(pi.type);
				return out;
			}
			StringName sn(k);
			const Variant before = n->get(sn);
			if ((coerced.get_type() == Variant::ARRAY || coerced.get_type() == Variant::DICTIONARY) && (before.get_type() == coerced.get_type() || before.get_type() == Variant::NIL) &&
					!keep_element_types(patch[k], before, journal, k, 0, coerced, cerr)) {
				r_is_error = true;
				out["error"] = cerr;
				out["property"] = k;
				return out;
			}
			if (lacks_cut_entries(before, coerced)) {
				r_is_error = true;
				out["error"] = vformat("'%s' has more entries than the %d that node_inspect shows, and this would delete the others. To shorten it on purpose, set it to an empty value first", k, MAX_ITEMS);
				out["property"] = k;
				return out;
			}
			validated.push_back({ sn, coerced });
			previous.push_back({ sn, before });
		}

		Node *cur = p_tree->get_current_scene();
		mark_owning_instance_chain_editable(cur, n);
		if (journal) {
			journal->get_scene_edits().before_set(cur, n, validated);
		}

		Dictionary applied;
		for (int i = 0; i < validated.size(); i++) {
			bool ok = false;
			n->set(validated[i].first, validated[i].second, &ok);
			if (!ok) {
				// Restore earlier applied properties so node_set stays atomic.
				for (int j = i - 1; j >= 0; j--) {
					n->set(previous[j].first, previous[j].second);
				}
				r_is_error = true;
				out["error"] = vformat("Object::set failed for '%s' (prior values restored)", String(validated[i].first));
				return out;
			}
			if (journal) {
				journal->get_scene_edits().after_one(n, validated[i].first);
			}
			applied[String(validated[i].first)] = variant_to_compact_json(n->get(validated[i].first));
		}

		if (journal) {
			journal->get_scene_edits().after_set(cur, n);
		}
		// Tell the physics servers now. Otherwise the next physics step puts a rigid body back where it was.
		p_tree->flush_transform_notifications();
		p_bridge->bump_scene_revision();
		if (AgentReplay *replay = p_bridge->get_replay()) {
			replay->on_scene_mutated();
		}
		if (journal && journal->is_initialized()) {
			Dictionary log_d;
			log_d["path"] = node_rel_path(p_tree, n);
			log_d["applied"] = applied;
			if (journal->log_mutation("node_set", log_d) != OK) {
				out["journal_error"] = "done, but not written to the journal";
			}
		}
		out["path"] = node_rel_path(p_tree, n);
		out["applied"] = applied;
		out["scene_revision"] = int64_t(p_bridge->get_scene_revision());
		return out;
	}

	if (p_name == "node_create") {
		if (AgentReplay *replay = p_bridge->get_replay(); replay && replay->is_active_session()) {
			r_is_error = true;
			out["error"] = "cannot call node_create while replay_tape recording or playback is active (stop session first)";
			return out;
		}
		String err;
		String cls_str = p_args.get("class_name", "");
		String scene_path = p_args.get("scene_path", "");
		String desired_name = p_args.get("name", "");
		if (cls_str.is_empty() == scene_path.is_empty()) {
			r_is_error = true;
			out["error"] = "specify exactly one of 'class_name' or 'scene_path'";
			return out;
		}
		if (p_tree->is_scene_change_pending()) {
			r_is_error = true;
			out["error"] = "scene_change_pending: cannot create nodes while a scene transition is pending";
			return out;
		}

		Node *cur = p_tree->get_current_scene();
		Node *parent = nullptr;
		String parent_str = p_args.get("parent_path", "");
		if (!cur && parent_str.is_empty()) {
			parent = nullptr;
		} else {
			parent = resolve_node(p_tree, parent_str, err);
			if (!parent) {
				r_is_error = true;
				out["error"] = err;
				return out;
			}
			if (cur && !is_within_current_scene(p_tree, parent)) {
				r_is_error = true;
				out["error"] = "refusing to add child outside current_scene";
				return out;
			}
		}

		Node *created = nullptr;
		if (!cls_str.is_empty()) {
			StringName sn(cls_str);
			if (!is_safe_node_class(sn, err)) {
				r_is_error = true;
				out["error"] = err;
				return out;
			}
			Object *obj = ClassDB::instantiate(sn);
			created = Object::cast_to<Node>(obj);
			if (!created) {
				if (obj) {
					memdelete(obj);
				}
				r_is_error = true;
				out["error"] = vformat("failed to instantiate Node '%s'", cls_str);
				return out;
			}
		} else {
			String global_p;
			if (!journal || journal->resolve_path(scene_path, AGENT_PATH_READ_SCENE, global_p, err) != OK) {
				r_is_error = true;
				out["error"] = err;
				return out;
			}
			Ref<PackedScene> ps = ResourceLoader::load(scene_path, "PackedScene", ResourceFormatLoader::CACHE_MODE_IGNORE_DEEP);
			if (ps.is_null()) {
				r_is_error = true;
				out["error"] = vformat("failed to load scene '%s'", scene_path);
				return out;
			}
			created = ps->instantiate();
			if (!created) {
				r_is_error = true;
				out["error"] = vformat("failed to instantiate scene '%s'", scene_path);
				return out;
			}
			created->set_scene_file_path(scene_path);
		}

		if (!desired_name.is_empty()) {
			created->set_name(desired_name);
		}

		const ObjectID created_id = created->get_instance_id();
		const ObjectID parent_id = parent ? parent->get_instance_id() : p_tree->get_root()->get_instance_id();
		const auto has_left = [&]() {
			created = ObjectDB::get_instance<Node>(created_id);
			if (created && created->get_parent() && created->get_parent()->get_instance_id() == parent_id) {
				return false;
			}
			r_is_error = true;
			out["error"] = "a script of the new node freed or moved it while it was added, so there's nothing to edit or save";
			p_bridge->bump_scene_revision();
			return true;
		};
		if (!parent) {
			if (journal) {
				journal->get_scene_edits().observe(created, true);
			}
			p_tree->add_current_scene(created);
			if (has_left()) {
				return out;
			}
		} else {
			if (cur) {
				mark_owning_instance_chain_editable(cur, parent);
				if (journal) {
					journal->get_scene_edits().before_create(cur, created);
				}
			}
			parent->add_child(created, true);
			if (has_left()) {
				return out;
			}
			Node *scene_owner = cur ? cur : parent;
			if (scene_owner && scene_owner != created && scene_owner->is_ancestor_of(created)) {
				created->set_owner(scene_owner);
			}
			if (cur && journal) {
				journal->get_scene_edits().created(cur, created, scene_path);
			}
		}

		// Tell the physics servers now. Otherwise the next physics step puts a rigid body back where it was.
		p_tree->flush_transform_notifications();
		p_bridge->bump_scene_revision();
		if (AgentReplay *replay = p_bridge->get_replay()) {
			replay->on_scene_mutated();
		}
		String rel = node_rel_path(p_tree, created);
		if (journal && journal->is_initialized()) {
			Dictionary log_d;
			log_d["path"] = rel;
			log_d["class"] = created->get_class();
			if (journal->log_mutation("node_create", log_d) != OK) {
				out["journal_error"] = "done, but not written to the journal";
			}
		}
		out["path"] = rel;
		out["name"] = String(created->get_name());
		out["class"] = created->get_class();
		out["scene_revision"] = int64_t(p_bridge->get_scene_revision());
		return out;
	}

	if (p_name == "node_delete") {
		if (AgentReplay *replay = p_bridge->get_replay(); replay && replay->is_active_session()) {
			r_is_error = true;
			out["error"] = "cannot call node_delete while replay_tape recording or playback is active (stop session first)";
			return out;
		}
		String err;
		Node *n = resolve_node(p_tree, p_args.get("path", ""), err);
		if (!n) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		if (n == p_tree->get_root() || n == p_tree->get_current_scene() || !is_within_current_scene(p_tree, n)) {
			r_is_error = true;
			out["error"] = "cannot delete root, current_scene, or nodes outside current_scene";
			return out;
		}
		Node *cur = p_tree->get_current_scene();
		if (Node *owner = n->get_owner(); owner && owner != cur && cur->is_ancestor_of(owner)) {
			r_is_error = true;
			out["error"] = vformat("this node belongs to the instanced scene '%s' and would be back after a save or restore; change that scene, or hide the node", owner->get_scene_file_path());
			return out;
		}
		String rel = node_rel_path(p_tree, n);
		if (journal) {
			journal->get_scene_edits().before_remove(cur, n);
		}
		if (Node *parent = n->get_parent()) {
			parent->remove_child(n);
		}
		n->queue_free();
		p_bridge->bump_scene_revision();
		if (AgentReplay *replay = p_bridge->get_replay()) {
			replay->on_scene_mutated();
		}
		if (journal && journal->is_initialized()) {
			Dictionary log_d;
			log_d["path"] = rel;
			if (journal->log_mutation("node_delete", log_d) != OK) {
				out["journal_error"] = "done, but not written to the journal";
			}
		}
		out["deleted"] = rel;
		out["scene_revision"] = int64_t(p_bridge->get_scene_revision());
		return out;
	}

	if (p_name == "scene_save") {
		String err;
		bool force = false;
		bool live = false;
		if (!read_strict_bool(p_args, "force", false, force, err) || !read_strict_bool(p_args, "live", false, live, err)) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		if (!journal || journal->scene_save(p_tree, p_args.get("path", ""), force, live, p_bridge->get_steps_since_load(), out, err) != OK) {
			r_is_error = true;
			out["error"] = err;
		}
		return out;
	}

	if (p_name == "snapshot_create") {
		String err;
		if (!journal || journal->snapshot_create(p_tree, p_args.get("label", ""), p_bridge->get_steps_since_load(), p_bridge->get_physics_steps_since_load(), p_bridge->is_physics_query_sync_pending(), out, err) != OK) {
			r_is_error = true;
			out["error"] = err;
		}
		return out;
	}

	if (p_name == "snapshot_list") {
		out["snapshots"] = journal ? journal->list_snapshots() : Array();
		return out;
	}

	if (p_name == "input_inject") {
		AgentReplay *replay = p_bridge->get_replay();
		if (!replay) {
			r_is_error = true;
			out["error"] = "AgentReplay unavailable";
			return out;
		}
		return replay->execute_input_inject(p_tree, p_args, true, r_is_error);
	}

	if (p_name == "replay_tape") {
		AgentReplay *replay = p_bridge->get_replay();
		if (!replay) {
			r_is_error = true;
			out["error"] = "AgentReplay unavailable";
			return out;
		}
		return replay->execute_replay_tape(p_bridge, p_tree, p_args, r_is_error);
	}

	if (p_name == "scene_lint") {
		const uint64_t start = OS::get_singleton()->get_ticks_usec();
		Dictionary base = default_structural_lint(p_tree, p_args);
		if (base.has("error")) {
			r_is_error = true;
			return base;
		}
		const AgentLintProvider &prov = p_bridge->get_lint_provider();
		if (prov) {
			Dictionary geom = prov(p_tree, p_args);
			if (geom.has("error")) {
				r_is_error = true;
				return geom;
			}
			Array sf = base["findings"];
			Array gf = (geom.has("findings") && geom["findings"].get_type() == Variant::ARRAY) ? Array(geom["findings"]) : Array();
			const int limit = p_args.get("max_findings", AgentLint3D::Options().max_findings);
			if (base.has("budget_truncated")) {
				geom["budget_truncated"] = true;
			}
			Dictionary totals = geom.get("finding_totals", Dictionary());
			totals.merge(base.get("finding_totals", count_by_code(sf))); // The two checks have no codes in common.
			sf.append_array(gf);
			const Array shown = limit_findings(sf, limit);
			if (shown.size() < sf.size() || geom.get("budget_truncated", false)) {
				geom["budget_truncated"] = true;
				geom["finding_totals"] = totals; // Tells what the list leaves out.
			} else {
				geom.erase("finding_totals");
			}
			geom["findings"] = shown;
			geom["finding_count"] = shown.size();
			geom["nodes_checked"] = base["nodes_checked"];
			geom["geometry_lint_enabled"] = !geom.has("skipped_3d_disabled");
			geom["lint_ms"] = double(OS::get_singleton()->get_ticks_usec() - start) / 1000.0;
			return geom;
		}
		return base;
	}

	if (p_name == "diag_viewports") {
		return AgentRenderProbe::diag_viewports(p_tree, p_args, r_is_error);
	}

	if (p_name == "render_pixel_probe") {
		return AgentRenderProbe::render_pixel_probe(p_tree, p_args, r_is_error, p_bridge->get_scene_revision(), p_bridge->get_last_drawn_scene_revision());
	}

	if (p_name == "render_inspect") {
		AgentRenderInspectState state;
		String err;
		if (!AgentRenderInspect::validate_and_prepare(p_tree, p_args, state, err)) {
			r_is_error = true;
			out["error"] = err;
			return out;
		}
		return AgentRenderInspect::collect(p_tree, state, r_is_error);
	}

	if (p_name == "orbit_sweep") {
		return AgentOrbitSweep::execute(p_bridge, p_tree, p_args, r_is_error);
	}

	if (p_name == "asset_reload") {
		return AgentAssetReload::execute(p_bridge, p_tree, p_args, r_is_error);
	}

	r_is_error = true;
	out["error"] = vformat("unhandled tool '%s'", p_name);
	return out;
}
