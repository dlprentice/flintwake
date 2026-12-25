/**************************************************************************/
/*  agent_scene_edits.h                                                   */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/object/object_id.h"
#include "core/object/ref_counted.h"
#include "core/string/node_path.h"
#include "core/templates/hash_map.h"
#include "core/templates/pair.h"
#include "scene/resources/packed_scene.h"

class Node;

struct AgentSceneEdit {
	enum Type {
		SET,
		CREATE,
		REMOVE,
	};

	Type type = SET;
	NodePath path; // For messages: where the node was in the running scene. For CREATE it's the parent.
	String target; // Key of that node, see AgentSceneEdits. Empty if the game made it.
	String key; // For CREATE: the key of the new node.
	Vector<Pair<StringName, Variant>> values; // For SET.
	Vector<Variant> results; // For SET: what the running node made of them.
	Vector<Variant> contents; // For SET: a copy of each resource that a setter made or changed. The game goes on changing the resource itself.
	StringName name, class_name; // For CREATE.
	String scene_path; // For CREATE.
};

// In-memory snapshots of the same edit session share the last successful write.
// Restoring one rewinds the edits, without mistaking our own save for somebody else's.
struct AgentSceneFile : public RefCounted {
	String path;
	String digest;

	static Ref<AgentSceneFile> observe(const String &p_path);
};

// A scene as it was loaded, and what the tools changed in it since. `loaded` is null if the scene doesn't come from a file.
struct AgentSceneHistory {
	Ref<PackedScene> loaded;
	Vector<AgentSceneEdit> edits;
	Ref<AgentSceneFile> file;
	bool certain = true; // False if the game's scripts ran before the keys were given.
	HashMap<NodePath, String> keys; // Only in snapshots: which node was where.
	int unsaved = 0; // So many of the last edits are in no file yet.
	Vector<String> not_stored; // "path:property" of values set since the last save that a scene file never holds.
	String unusable_script; // Of a resource inside the scene file. It had an error when `loaded` was loaded, so the resource came without it.
};

// Lets scene_save write the edits made through the tools without anything that scripts and physics changed in the running scene.
//
// A running game can delete, rename and replace nodes, so a path doesn't say which node of the file an edit belongs to.
// Each node gets a key right after the scene was instantiated: its path in the file, or ":1", ":1/Door" for a node made
// with the tools. A node that the game makes later has none. An edit finds its node in the file through this key only.
class AgentSceneEdits {
	typedef HashMap<ObjectID, String> Keys;

	AgentSceneHistory current, prepared, observed;
	ObjectID current_root, prepared_root, observed_root;
	Keys current_keys, prepared_keys, observed_keys;
	uint64_t created_count = 0;

	AgentSceneEdit pending;
	Vector<StringName> indirect; // What was set although it wasn't stored itself.
	Vector<String> dropped; // Nodes with unsaved edits in a scene that the game has left or reloaded.
	HashMap<StringName, Variant> stored_before, stored_last, indirect_before;
	HashSet<StringName> reached_file; // The indirect ones that changed something stored.

	AgentSceneHistory &track(Node *p_root);
	String get_key(Node *p_node) const;
	Keys &get_keys(Node *p_root);

public:
	// For a loaded or restored scene that is about to become the current one.
	void prepare(Node *p_root, const AgentSceneHistory &p_history);
	// For a scene of the game. `p_certain` if none of its scripts could change it yet.
	void observe(Node *p_root, bool p_certain);
	const AgentSceneHistory &get_history(Node *p_root) { return track(p_root); }
	AgentSceneHistory get_snapshot(Node *p_root);
	const Vector<String> &get_dropped(Node *p_root);
	void forget_dropped() { dropped.clear(); }
	// For asset_reload: `p_new` takes the place of `p_old`.
	void replaced(Node *p_root, Node *p_old, Node *p_new);
	void saved(Node *p_root, const String &p_target, const String &p_digest, const Ref<PackedScene> &p_live);

	void before_set(Node *p_root, Node *p_node, const Vector<Pair<StringName, Variant>> &p_values);
	void after_one(Node *p_node, const StringName &p_name); // After each value, so that a change is counted for the property that made it.
	void after_set(Node *p_root, Node *p_node);
	void before_create(Node *p_root, Node *p_node);
	void created(Node *p_root, Node *p_node, const String &p_scene_path);
	void before_remove(Node *p_root, Node *p_node);

	// The scene as it was loaded, with the edits. Null if there's no such scene. `r_lost` gets the nodes that aren't in it.
	// `r_conflict` gets a name that a node has in the running scene, but can't have in the file.
	// `r_script` gets a script that couldn't be used, so that the scene came without it. Saving would delete it from the file.
	Node *build(Node *p_root, Vector<String> &r_lost, String &r_conflict, String &r_script);
	// The same for the running scene. `p_all` also names scripts that work by now, but are still missing there.
	String find_lost_script(Node *p_root, bool p_all);
};
