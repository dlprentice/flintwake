/**************************************************************************/
/*  agent_scene_edits.cpp                                                 */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_scene_edits.h"

#include "core/io/file_access.h"
#include "core/io/resource_loader.h"
#include "core/io/resource_uid.h"
#include "core/object/class_db.h"
#include "core/object/script_language.h"
#include "scene/main/node.h"

#ifndef _3D_DISABLED
#include "scene/3d/node_3d.h"
#endif

// The live object may keep changing its arrays, so keep a copy.
static Variant own_copy(const Variant &p_value) {
	return (p_value.get_type() == Variant::ARRAY || p_value.get_type() == Variant::DICTIONARY) ? p_value.duplicate(true) : p_value;
}

static HashSet<StringName> get_stored_names(Node *p_node) {
	HashSet<StringName> names;
	List<PropertyInfo> properties;
	p_node->get_property_list(&properties);
	for (const PropertyInfo &property : properties) {
		if (property.usage & PROPERTY_USAGE_STORAGE) {
			names.insert(property.name);
		}
	}
	return names;
}

static bool is_from_script(const Node *p_node, const StringName &p_name) {
	const ScriptInstance *script = p_node->get_script_instance();
	if (!script) {
		return false;
	}
	bool found = false;
	script->get_property_type(p_name, &found);
	if (!found) { // C# only knows the properties of the class itself there, and lists those of its base classes too.
		List<PropertyInfo> properties;
		script->get_property_list(&properties);
		for (const PropertyInfo &property : properties) {
			found = found || property.name == p_name;
		}
	}
	return found;
}

// Whether two values would look the same in a file. Resources and other objects are compared by what they store.
static bool has_same_content(const Variant &p_a, const Variant &p_b, int p_depth = 0) {
	if (p_a.get_type() != p_b.get_type() || p_depth > 8) {
		return false;
	}
	if (p_a.get_type() == Variant::ARRAY) {
		const Array a = p_a, b = p_b;
		bool same = a.size() == b.size();
		for (int i = 0; same && i < a.size(); i++) {
			same = has_same_content(a[i], b[i], p_depth + 1);
		}
		return same;
	}
	if (p_a.get_type() == Variant::DICTIONARY) {
		const Dictionary a = p_a, b = p_b;
		bool same = a.size() == b.size();
		for (const KeyValue<Variant, Variant> &entry : a) {
			same = same && b.has(entry.key) && has_same_content(entry.value, b[entry.key], p_depth + 1);
		}
		return same;
	}
	const Object *a = p_a.get_validated_object(), *b = p_b.get_validated_object();
	if (p_a == p_b || !a || !b) {
		return p_a == p_b;
	}
	if (a->get_class_name() != b->get_class_name() || a->get_script() != b->get_script()) {
		return false;
	}
	static const HashSet<StringName> own_names = { "resource_local_to_scene", "resource_name", "resource_path", "resource_scene_unique_id" }; // Not content.
	List<PropertyInfo> properties;
	a->get_property_list(&properties);
	for (const PropertyInfo &property : properties) {
		if ((property.usage & PROPERTY_USAGE_STORAGE) && !own_names.has(property.name) && !has_same_content(a->get(property.name), b->get(property.name), p_depth + 1)) {
			return false;
		}
	}
	return true;
}

// Whether a property that isn't stored itself can be set again on a node outside the tree, with the same result.
static bool can_set_again(Node *p_node, const StringName &p_name) {
	if (p_name == SNAME("name")) {
		return true;
	}
#ifndef _3D_DISABLED
	// These make up the stored transform. Setting them one by one leaves out what physics did to the others.
	return Object::cast_to<Node3D>(p_node) && !String(p_name).begins_with("global_") && ClassDB::has_property("Node3D", p_name);
#else
	return false;
#endif
}

Ref<AgentSceneFile> AgentSceneFile::observe(const String &p_path) {
	if (p_path.is_empty() || !FileAccess::exists(p_path)) {
		return Ref<AgentSceneFile>();
	}
	Ref<AgentSceneFile> file;
	file.instantiate();
	file->path = p_path.simplify_path();
	file->digest = FileAccess::get_sha256(p_path);
	return file;
}

// Without the nodes that a script made while the scene was instantiated. They have no owner and are never saved.
static void give_keys(Node *p_node, const String &p_key, HashMap<ObjectID, String> &r_keys) {
	r_keys[p_node->get_instance_id()] = p_key;
	for (int i = 0; i < p_node->get_child_count(); i++) {
		Node *child = p_node->get_child(i);
		if (child->get_owner()) {
			give_keys(child, p_key.path_join(child->get_name()), r_keys);
		}
	}
}

static const char *ROOT_KEY = ".";

typedef HashMap<String, Ref<Script>> Scripts;

// Which node has which script according to the file. A running game leaves out a script that has an error, without a word.
static void get_scripts(const Ref<PackedScene> &p_scene, const String &p_key, Scripts &r_scripts) {
	const Ref<SceneState> state = p_scene.is_valid() ? p_scene->get_state() : Ref<SceneState>();
	for (int i = 0; state.is_valid() && i < state->get_node_count(); i++) {
		const String path = String(state->get_node_path(i)).trim_prefix("./");
		const String key = path == "." ? p_key : p_key.path_join(path);
		get_scripts(state->get_node_instance(i), key, r_scripts); // For the first node it's the scene that this one inherits.
		for (int j = 0; j < state->get_node_property_count(i); j++) {
			if (state->get_node_property_name(i, j) == SNAME("script")) {
				r_scripts[key] = state->get_node_property_value(i, j);
			}
		}
	}
}

static String get_script_name(const Ref<Script> &p_script, const String &p_key) {
	return p_script->get_path().is_empty() ? vformat("built into '%s'", p_key) : p_script->get_path();
}

static String find_missing_script(Node *p_root, const HashMap<ObjectID, String> &p_keys, const Scripts &p_scripts, bool p_all) {
	for (const KeyValue<ObjectID, String> &entry : p_keys) {
		const Ref<Script> *script = p_scripts.getptr(entry.value);
		const Node *node = script && script->is_valid() ? ObjectDB::get_instance<Node>(entry.key) : nullptr;
		if (node && (node == p_root || p_root->is_ancestor_of(node)) && node->get_script().is_null() && (p_all || !(*script)->can_instantiate())) {
			return get_script_name(*script, entry.value);
		}
	}
	return String();
}

// For a scene that was just loaded: a script with an error that no node has, so it belongs to a resource inside the file.
static String find_unusable_script(const Ref<PackedScene> &p_scene, const String &p_path) {
	Scripts of_nodes;
	get_scripts(p_scene, ROOT_KEY, of_nodes);
	HashSet<String> known;
	for (const KeyValue<String, Ref<Script>> &entry : of_nodes) {
		if (entry.value.is_valid()) {
			known.insert(entry.value->get_path());
		}
	}
	List<String> files;
	ResourceLoader::get_dependencies(p_path, &files, true);
	for (const String &file : files) { // "path::type", or "uid::type::path".
		if (!ClassDB::is_parent_class(file.get_slice("::", 1), "Script")) {
			continue;
		}
		String source = file.get_slice("::", 0);
		if (source.begins_with("uid://") && !ResourceUID::get_singleton()->has_id(ResourceUID::get_singleton()->text_to_id(source))) {
			source = file.get_slice("::", 2); // The loader of the scene does the same.
		}
		const Ref<Script> script = ResourceLoader::load(source, "Script");
		if (script.is_valid() && !known.has(script->get_path()) && !script->is_abstract() && !script->can_instantiate()) {
			return script->get_path();
		}
	}
	return String();
}

// For a scene that was packed while it ran. The scene's own nodes keep their names. Parts of an instance come back with
// the names from their own scene, whatever the game had called them.
static void restore_keys(Node *p_root, Node *p_node, const HashMap<NodePath, String> &p_saved, HashMap<ObjectID, String> &r_keys) {
	Node *owner = p_node->get_owner();
	String key;
	if (p_node == p_root || owner == p_root) {
		const String *saved = p_saved.getptr(p_root->get_path_to(p_node));
		key = saved ? *saved : String();
	} else if (!owner) {
		return;
	} else if (const String *owner_key = r_keys.getptr(owner->get_instance_id())) {
		key = owner_key->path_join(String(owner->get_path_to(p_node)));
	}
	if (!key.is_empty()) {
		r_keys[p_node->get_instance_id()] = key;
	}
	for (int i = 0; i < p_node->get_child_count(); i++) {
		restore_keys(p_root, p_node->get_child(i), p_saved, r_keys);
	}
}

// For a scene that was just saved as it runs, so that its own nodes are in the file under their present paths. A part
// of an instance is only there under the same name if the game didn't make or rename it.
static void keys_after_live_save(Node *p_root, Node *p_node, const HashMap<ObjectID, String> &p_old, HashMap<ObjectID, String> &r_keys) {
	Node *owner = p_node->get_owner();
	if (p_node == p_root) {
		r_keys[p_node->get_instance_id()] = ROOT_KEY;
	} else if (!owner) {
		return;
	} else if (owner == p_root) {
		r_keys[p_node->get_instance_id()] = String(ROOT_KEY).path_join(String(p_root->get_path_to(p_node)));
	} else {
		const String *old_key = p_old.getptr(p_node->get_instance_id());
		const String *old_owner_key = p_old.getptr(owner->get_instance_id());
		const String *owner_key = r_keys.getptr(owner->get_instance_id());
		const String path = String(owner->get_path_to(p_node));
		if (old_key && old_owner_key && owner_key && *old_key == old_owner_key->path_join(path)) {
			r_keys[p_node->get_instance_id()] = String(*owner_key).path_join(path);
		}
	}
	for (int i = 0; i < p_node->get_child_count(); i++) {
		keys_after_live_save(p_root, p_node->get_child(i), p_old, r_keys);
	}
}

String AgentSceneEdits::get_key(Node *p_node) const {
	const String *key = current_keys.getptr(p_node->get_instance_id());
	return key ? *key : String();
}

void AgentSceneEdits::observe(Node *p_root, bool p_certain) {
	const ObjectID id = p_root->get_instance_id();
	if (id == current_root || id == prepared_root || id == observed_root) {
		return;
	}
	observed_root = id;
	observed = AgentSceneHistory();
	observed.file = AgentSceneFile::observe(p_root->get_scene_file_path());
	observed.certain = p_certain;
	observed_keys.clear();
	give_keys(p_root, ROOT_KEY, observed_keys);
}

AgentSceneHistory &AgentSceneEdits::track(Node *p_root) {
	if (p_root->get_instance_id() == current_root) {
		return current;
	}
	observe(p_root, false);
	// The tools leave a scene on purpose. The game doesn't know about the edits.
	const int unsaved = p_root->get_instance_id() == prepared_root ? 0 : current.unsaved;
	for (int i = MAX(0, current.edits.size() - unsaved); i < current.edits.size(); i++) {
		const AgentSceneEdit &edit = current.edits[i];
		const String path = edit.type == AgentSceneEdit::CREATE ? String(edit.path).path_join(edit.name).trim_prefix("./") : String(edit.path);
		if (!dropped.has(path)) {
			dropped.push_back(path);
		}
	}
	current_root = p_root->get_instance_id();
	if (current_root == prepared_root) {
		current = prepared;
		current_keys = prepared_keys;
	} else {
		// The game opened this scene itself.
		current = observed;
		current_keys = observed_keys;
		const String path = p_root->get_scene_file_path();
		if (!path.is_empty() && ResourceLoader::exists(path, "PackedScene")) {
			current.loaded = ResourceLoader::load(path, "PackedScene", ResourceFormatLoader::CACHE_MODE_IGNORE);
			current.unusable_script = find_unusable_script(current.loaded, path);
		}
	}
	prepared = AgentSceneHistory();
	prepared_root = ObjectID();
	prepared_keys.clear();
	return current;
}

void AgentSceneEdits::prepare(Node *p_root, const AgentSceneHistory &p_history) {
	prepared_root = p_root->get_instance_id();
	prepared = p_history;
	if (prepared.file.is_valid() && prepared.edits.is_empty()) {
		prepared.unusable_script = find_unusable_script(prepared.loaded, prepared.file->path);
	}
	prepared.keys.clear();
	prepared_keys.clear();
	if (p_history.keys.is_empty()) {
		give_keys(p_root, ROOT_KEY, prepared_keys);
	} else {
		restore_keys(p_root, p_root, p_history.keys, prepared_keys);
	}
}

AgentSceneHistory AgentSceneEdits::get_snapshot(Node *p_root) {
	AgentSceneHistory snapshot = track(p_root);
	for (const KeyValue<ObjectID, String> &entry : current_keys) {
		Node *node = ObjectDB::get_instance<Node>(entry.key);
		if (node && (node == p_root || p_root->is_ancestor_of(node))) {
			snapshot.keys[p_root->get_path_to(node)] = entry.value;
		}
	}
	return snapshot;
}

const Vector<String> &AgentSceneEdits::get_dropped(Node *p_root) {
	track(p_root);
	return dropped;
}

String AgentSceneEdits::find_lost_script(Node *p_root, bool p_all) {
	const AgentSceneHistory &history = track(p_root);
	Scripts scripts;
	get_scripts(history.loaded, ROOT_KEY, scripts);
	for (const AgentSceneEdit &edit : history.edits) {
		if (edit.type == AgentSceneEdit::CREATE && !edit.scene_path.is_empty()) {
			get_scripts(ResourceLoader::load(edit.scene_path, "PackedScene", ResourceFormatLoader::CACHE_MODE_IGNORE), edit.key, scripts);
		}
		for (const Pair<StringName, Variant> &value : edit.values) {
			if (value.first == SNAME("script")) {
				scripts[edit.target] = value.second; // Null if the script was taken off on purpose.
			}
		}
	}
	const String script = find_missing_script(p_root, current_keys, scripts, p_all);
	return script.is_empty() ? history.unusable_script : script;
}

AgentSceneEdits::Keys &AgentSceneEdits::get_keys(Node *p_root) {
	const ObjectID id = p_root->get_instance_id();
	if (id == current_root) {
		return current_keys;
	}
	if (id == prepared_root) {
		return prepared_keys;
	}
	observe(p_root, false);
	return observed_keys;
}

void AgentSceneEdits::replaced(Node *p_root, Node *p_old, Node *p_new) {
	Keys &keys = get_keys(p_root);
	const String *old_key = keys.getptr(p_old->get_instance_id());
	if (!old_key) {
		return;
	}
	const String key = *old_key;
	// Also those of parts that the game has moved out of the old node. The new one brings them again.
	Vector<ObjectID> old_parts;
	for (const KeyValue<ObjectID, String> &entry : keys) {
		if (entry.value == key || entry.value.begins_with(key + "/")) {
			old_parts.push_back(entry.key);
		}
	}
	for (const ObjectID &id : old_parts) {
		keys.erase(id);
	}
	give_keys(p_new, key, keys);
}

void AgentSceneEdits::saved(Node *p_root, const String &p_target, const String &p_digest, const Ref<PackedScene> &p_live) {
	AgentSceneHistory &history = track(p_root);
	history.unsaved = 0;
	history.not_stored.clear();
	dropped.clear();
	if (p_live.is_valid()) {
		history.loaded = p_live;
		history.edits.clear();
		Keys old;
		if (history.certain) {
			old = current_keys;
		}
		history.certain = true;
		current_keys.clear();
		keys_after_live_save(p_root, p_root, old, current_keys);
	}
	if (history.file.is_null() || history.file->path != p_target.simplify_path()) {
		history.file.instantiate();
		history.file->path = p_target.simplify_path();
	}
	history.file->digest = p_digest;
}

void AgentSceneEdits::before_set(Node *p_root, Node *p_node, const Vector<Pair<StringName, Variant>> &p_values) {
	track(p_root);
	pending = AgentSceneEdit();
	pending.path = p_root->get_path_to(p_node);
	pending.target = get_key(p_node);
	indirect.clear();
	indirect_before.clear();
	reached_file.clear();
	stored_before.clear();
	const HashSet<StringName> stored = get_stored_names(p_node);
	for (const Pair<StringName, Variant> &value : p_values) {
		if (stored.has(value.first) || can_set_again(p_node, value.first)) {
			pending.values.push_back({ value.first, own_copy(value.second) });
		} else {
			indirect.push_back(value.first);
			indirect_before[value.first] = own_copy(p_node->get(value.first));
		}
	}
	if (!indirect.is_empty()) {
		for (const StringName &name : stored) {
			stored_before[name] = own_copy(p_node->get(name));
		}
	}
	stored_last = stored_before;
}

void AgentSceneEdits::after_one(Node *p_node, const StringName &p_name) {
	bool changed = false;
	for (KeyValue<StringName, Variant> &last : stored_last) {
		const Variant now = own_copy(p_node->get(last.key));
		changed = changed || now != last.value;
		last.value = now;
	}
	if (changed && !is_from_script(p_node, p_name)) { // A variable of a script has a value of its own, whatever else its setter does.
		reached_file.insert(p_name);
	}
}

void AgentSceneEdits::after_set(Node *p_root, Node *p_node) {
	for (Pair<StringName, Variant> &value : pending.values) {
		if (value.first == SNAME("name")) {
			value.second = p_node->get_name(); // The tree may have changed it to keep names unique.
		}
	}
	const int direct = pending.values.size();
	// A property like `global_position` isn't stored itself. Keep the stored properties that it changed.
	for (const KeyValue<StringName, Variant> &before : stored_before) {
		const Variant now = own_copy(p_node->get(before.key));
		bool is_recorded = now == before.value;
		for (int i = 0; i < direct && !is_recorded; i++) {
			is_recorded = pending.values[i].first == before.key && pending.values[i].second == now;
		}
		if (!is_recorded) {
			pending.values.push_back({ before.key, now });
		}
	}
	// Some properties, such as theme overrides, are only stored once they are set.
	const HashSet<StringName> stored = indirect.is_empty() ? HashSet<StringName>() : get_stored_names(p_node);
	for (const StringName &name : indirect) {
		if (stored.has(name)) {
			pending.values.push_back({ name, own_copy(p_node->get(name)) });
		}
	}
	for (const StringName &name : indirect) {
		const String place = String(pending.path) + ":" + String(name);
		if (!stored.has(name) && !reached_file.has(name) && p_node->get(name) != indirect_before[name] && !track(p_root).not_stored.has(place)) {
			track(p_root).not_stored.push_back(place);
		}
	}
	for (int i = 0; i < pending.values.size(); i++) {
		const Variant result = own_copy(p_node->get(pending.values[i].first));
		const Resource *made = result != pending.values[i].second ? Object::cast_to<Resource>(result.get_validated_object()) : nullptr;
		pending.results.push_back(result);
		pending.contents.push_back(made && made->is_built_in() && is_from_script(p_node, pending.values[i].first) ? Variant(made->duplicate_deep()) : Variant());
	}
	if (!pending.values.is_empty()) {
		track(p_root).edits.push_back(pending);
		track(p_root).unsaved++;
	}
	pending = AgentSceneEdit();
	stored_before.clear();
	stored_last.clear();
}

void AgentSceneEdits::before_create(Node *p_root, Node *p_node) {
	track(p_root);
	give_keys(p_node, vformat(":%d", ++created_count), current_keys);
}

void AgentSceneEdits::created(Node *p_root, Node *p_node, const String &p_scene_path) {
	if (p_node == p_root) {
		return; // The first node of an empty tree. It has no earlier state.
	}
	AgentSceneEdit edit;
	edit.type = AgentSceneEdit::CREATE;
	edit.path = p_root->get_path_to(p_node->get_parent());
	edit.target = get_key(p_node->get_parent());
	edit.key = get_key(p_node);
	edit.name = p_node->get_name();
	edit.class_name = p_node->get_class_name();
	edit.scene_path = p_scene_path;
	track(p_root).edits.push_back(edit);
	track(p_root).unsaved++;
}

// Whether the file has the node `p_key` somewhere below `p_target`. A node made with the tools is below the parent that it was made for.
static bool is_below(const Vector<AgentSceneEdit> &p_edits, String p_key, const String &p_target) {
	while (!p_key.begins_with(p_target + "/")) {
		const String made = p_key.get_slicec('/', 0);
		String parent;
		for (const AgentSceneEdit &edit : p_edits) {
			if (edit.type == AgentSceneEdit::CREATE && edit.key == made) {
				parent = edit.target;
			}
		}
		if (parent.is_empty() || parent == p_target) {
			return !parent.is_empty();
		}
		p_key = parent;
	}
	return true;
}

static bool is_going_away(const Node *p_node) {
	for (; p_node; p_node = p_node->get_parent()) {
		if (p_node->is_queued_for_deletion()) {
			return true;
		}
	}
	return false;
}

void AgentSceneEdits::before_remove(Node *p_root, Node *p_node) {
	AgentSceneEdit edit;
	edit.type = AgentSceneEdit::REMOVE;
	edit.path = p_root->get_path_to(p_node);
	AgentSceneHistory &history = track(p_root);
	edit.target = get_key(p_node);
	// In the file this would also delete the nodes that the game has moved out of it since.
	for (const KeyValue<ObjectID, String> &entry : current_keys) {
		Node *part = ObjectDB::get_instance<Node>(entry.key);
		if (part && !p_node->is_ancestor_of(part) && !is_going_away(part) && !edit.target.is_empty() && is_below(history.edits, entry.value, edit.target)) {
			edit.target = String();
		}
	}
	history.edits.push_back(edit);
	history.unsaved++;
}

#ifdef TOOLS_ENABLED

static Node *create_node(const AgentSceneEdit &p_edit, Scripts &r_scripts) {
	if (p_edit.scene_path.is_empty()) {
		return Object::cast_to<Node>(ClassDB::instantiate(p_edit.class_name));
	}
	const Ref<PackedScene> scene = ResourceLoader::load(p_edit.scene_path, "PackedScene", ResourceFormatLoader::CACHE_MODE_IGNORE);
	get_scripts(scene, p_edit.key, r_scripts);
	Node *node = scene.is_valid() ? scene->instantiate(PackedScene::GEN_EDIT_STATE_INSTANCE) : nullptr;
	if (node) {
		node->set_scene_file_path(p_edit.scene_path);
	}
	return node;
}

// Nodes inside an instanced scene are only stored if the instance is marked as editable.
static void mark_instances_editable(Node *p_root, Node *p_node) {
	for (Node *owner = p_node->get_owner(); owner && owner != p_root; owner = owner->get_owner()) {
		p_root->set_editable_instance(owner, true);
	}
}

// A scene file can only delete or rename its own nodes. The rest comes from an instanced or inherited scene and is back after loading.
static bool is_own(Node *p_root, Node *p_node, const String &p_key) {
	const Ref<SceneState> inherited = p_root->get_scene_inherited_state();
	return p_node == p_root || (p_node->get_owner() == p_root && (inherited.is_null() || p_key.begins_with(":") || inherited->find_node_by_path(p_key.trim_prefix("./")) < 0));
}

// A value can name nodes, and those of an edit belong to the running scene. Gives the ones with the same key in the copy.
static Variant with_nodes_of_copy(const Variant &p_value, const HashMap<ObjectID, String> &p_running, const HashMap<String, ObjectID> &p_copy, bool &r_complete) {
	if (p_value.get_type() == Variant::OBJECT) {
		bool freed = false;
		const Node *node = Object::cast_to<Node>(p_value.get_validated_object_with_check(freed));
		if (!node && !freed) {
			return p_value;
		}
		const String *key = node ? p_running.getptr(node->get_instance_id()) : nullptr;
		const ObjectID *id = key ? p_copy.getptr(*key) : nullptr;
		Node *twin = id ? ObjectDB::get_instance<Node>(*id) : nullptr;
		r_complete = r_complete && twin;
		return twin;
	}
	if (p_value.get_type() == Variant::ARRAY) {
		Array array = Array(p_value).duplicate();
		for (int i = 0; i < array.size(); i++) {
			array[i] = with_nodes_of_copy(array[i], p_running, p_copy, r_complete);
		}
		return array;
	}
	if (p_value.get_type() == Variant::DICTIONARY) {
		const Dictionary from = p_value;
		Dictionary to = from.duplicate();
		to.clear(); // Still has the types.
		for (const KeyValue<Variant, Variant> &entry : from) {
			to[with_nodes_of_copy(entry.key, p_running, p_copy, r_complete)] = with_nodes_of_copy(entry.value, p_running, p_copy, r_complete);
		}
		return to;
	}
	return p_value;
}

// The setter of a script can need the running game, for example `await ready`. Then the copy doesn't get the value and keeps `p_before`.
static bool has_arrived(const Node *p_node, const StringName &p_name, const Variant &p_value, const Variant &p_result, const Variant &p_content, const Variant &p_before) {
	if (!is_from_script(p_node, p_name)) {
		return true;
	}
	const Variant now = p_node->get(p_name);
	if (p_value.get_type() == Variant::OBJECT && p_result != p_value) {
		if (p_value.is_null() || now.is_null()) {
			return now.is_null() == p_value.is_null() || now.is_null() == p_result.is_null();
		}
		if (Object::cast_to<Node>(now.get_validated_object())) {
			return now == p_result;
		}
		const Resource *resource = Object::cast_to<Resource>(now.get_validated_object());
		if (resource && !resource->is_built_in()) {
			return now == p_result && now != p_before; // It has a file of its own, which isn't written. So the setter must have changed which one it is.
		}
		return has_same_content(now, p_content) || has_same_content(now, p_value); // The setter may take a copy, or change the one it has.
	}
	return now == p_value || now == p_result; // The setter may limit the value.
}

Node *AgentSceneEdits::build(Node *p_root, Vector<String> &r_lost, String &r_conflict, String &r_script) {
	const AgentSceneHistory &history = track(p_root);
	Node *root = history.loaded.is_valid() ? history.loaded->instantiate(PackedScene::GEN_EDIT_STATE_MAIN) : nullptr;
	if (!root) {
		return nullptr;
	}
	Scripts scripts;
	get_scripts(history.loaded, ROOT_KEY, scripts);
	HashMap<ObjectID, String> keys;
	give_keys(root, ROOT_KEY, keys);
	HashMap<String, ObjectID> nodes;
	for (const KeyValue<ObjectID, String> &entry : keys) {
		nodes[entry.value] = entry.key;
	}
	auto find = [&](const String &p_key) {
		const ObjectID *id = nodes.getptr(p_key);
		return id ? ObjectDB::get_instance<Node>(*id) : nullptr;
	};
	HashMap<String, StringName> names;
	HashMap<String, ObjectID> running_nodes;
	for (const KeyValue<ObjectID, String> &entry : current_keys) {
		running_nodes[entry.value] = entry.key;
	}
	HashMap<String, const AgentSceneEdit *> last_edits; // Of each property.
	for (const AgentSceneEdit &edit : history.edits) {
		for (const Pair<StringName, Variant> &value : edit.values) {
			last_edits[edit.target + ":" + value.first] = &edit;
		}
	}

	for (const AgentSceneEdit &edit : history.edits) {
		Node *node = find(edit.target);
		bool done = false;
		if (node && edit.type == AgentSceneEdit::SET) {
			mark_instances_editable(root, node);
			done = true;
			for (int i = 0; i < edit.values.size(); i++) {
				bool complete = true, ignored = true;
				const Pair<StringName, Variant> value(edit.values[i].first, with_nodes_of_copy(edit.values[i].second, current_keys, nodes, complete));
				const Variant result = with_nodes_of_copy(edit.results[i], current_keys, nodes, ignored);
				const bool is_name = value.first == SNAME("name");
				bool valid = false;
				if (complete && (!is_name || is_own(root, node, edit.target))) {
					const Variant before = value.second.get_type() == Variant::OBJECT ? node->get(value.first) : Variant();
					node->set(value.first, own_copy(value.second), &valid);
					valid = valid && (is_name || has_arrived(node, value.first, value.second, result, edit.contents[i], before));
					// A setter that waits first has the value only now, and the copy keeps the old one.
					if (valid && edit.results[i] != edit.values[i].second && last_edits[edit.target + ":" + value.first] == &edit && is_from_script(node, value.first)) {
						const ObjectID *id = running_nodes.getptr(edit.target);
						const Node *running = id ? ObjectDB::get_instance<Node>(*id) : nullptr;
						valid = !running || running->get(value.first) != edit.values[i].second || node->get(value.first) == value.second;
					}
				}
				if (value.first == SNAME("script")) {
					scripts[edit.target] = value.second;
				}
				if (is_name && valid) {
					names[edit.target] = value.second;
				}
				done = done && valid;
			}
		} else if (node && edit.type == AgentSceneEdit::CREATE) {
			if (Node *child = create_node(edit, scripts)) {
				mark_instances_editable(root, node);
				keys.clear();
				give_keys(child, edit.key, keys);
				for (const KeyValue<ObjectID, String> &entry : keys) {
					nodes[entry.value] = entry.key;
				}
				child->set_name(edit.name);
				node->add_child(child, true);
				child->set_owner(root);
				names[edit.key] = edit.name;
				done = true;
			}
		} else if (node && node != root) {
			done = is_own(root, node, edit.target);
			if (done) {
				node->get_parent()->remove_child(node);
				memdelete(node);
			}
		}
		const String path = edit.type == AgentSceneEdit::CREATE ? String(edit.path).path_join(edit.name) : String(edit.path);
		if (!done && !r_lost.has(path)) {
			r_lost.push_back(path);
		}
	}

	// A name that was free in the running scene can still belong to another node in the file. That may have changed with
	// a later edit, so look at the end. First let go of all wrong names, which may be in each other's way.
	Vector<Pair<Node *, StringName>> renamed;
	for (const KeyValue<String, StringName> &wanted : names) {
		if (Node *node = find(wanted.key); node && node->get_name() != wanted.value) {
			renamed.push_back({ node, wanted.value });
			node->set_name(vformat("scene_save_%d", int64_t(node->get_instance_id())));
		}
	}
	for (const Pair<Node *, StringName> &entry : renamed) {
		entry.first->set_name(entry.second);
	}
	HashSet<String> running;
	for (const KeyValue<ObjectID, String> &entry : current_keys) {
		Node *live = ObjectDB::get_instance<Node>(entry.key);
		if (live && (live == p_root || p_root->is_ancestor_of(live))) {
			running.insert(entry.value);
		}
	}
	for (const KeyValue<String, StringName> &wanted : names) {
		if (Node *node = find(wanted.key); node && node->get_name() != wanted.value) {
			const String path = node == root ? String(wanted.value) : String(root->get_path_to(node->get_parent())).path_join(wanted.value).trim_prefix("./");
			if (running.has(wanted.key)) {
				r_conflict = path;
				break;
			}
			// The game has taken the node away, so nobody can rename it any more.
			if (!r_lost.has(path)) {
				r_lost.push_back(path);
			}
		}
	}
	keys.clear();
	for (const KeyValue<String, ObjectID> &entry : nodes) {
		keys[entry.value] = entry.key;
	}
	r_script = find_missing_script(root, keys, scripts, true);
	if (r_script.is_empty()) {
		r_script = history.unusable_script;
	}
	return root;
}

#else

Node *AgentSceneEdits::build(Node *p_root, Vector<String> &r_lost, String &r_conflict, String &r_script) {
	return nullptr; // Scenes can only be loaded for editing in builds with tools.
}

#endif // TOOLS_ENABLED
