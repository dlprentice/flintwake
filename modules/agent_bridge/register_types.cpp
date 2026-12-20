/**************************************************************************/
/*  register_types.cpp                                                    */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "register_types.h"

#include "agent_bridge.h"

void initialize_agent_bridge_module(ModuleInitializationLevel p_level) {
	if (p_level != MODULE_INITIALIZATION_LEVEL_SCENE) {
		return;
	}
	// Pure C++ lifecycle — intentionally registers zero ClassDB types, singletons,
	// or ProjectSettings so stock Godot 4.x API / GDExtension / C# hashes stay byte-identical.
	AgentBridge::get_singleton()->initialize_module();
}

void uninitialize_agent_bridge_module(ModuleInitializationLevel p_level) {
	if (p_level != MODULE_INITIALIZATION_LEVEL_SCENE) {
		return;
	}
	AgentBridge::get_singleton()->shutdown();
}
