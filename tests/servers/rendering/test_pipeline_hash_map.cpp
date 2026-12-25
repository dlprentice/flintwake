/**************************************************************************/
/*  test_pipeline_hash_map.cpp                                            */
/**************************************************************************/
/*                         This file is part of:                          */
/*                             GODOT ENGINE                               */
/*                        https://godotengine.org                         */
/**************************************************************************/
/* Copyright (c) 2014-present Godot Engine contributors (see AUTHORS.md). */
/* Copyright (c) 2007-2014 Juan Linietsky, Ariel Manzur.                  */
/*                                                                        */
/* Permission is hereby granted, free of charge, to any person obtaining  */
/* a copy of this software and associated documentation files (the        */
/* "Software"), to deal in the Software without restriction, including    */
/* without limitation the rights to use, copy, modify, merge, publish,    */
/* distribute, sublicense, and/or sell copies of the Software, and to     */
/* permit persons to whom the Software is furnished to do so, subject to  */
/* the following conditions:                                              */
/*                                                                        */
/* The above copyright notice and this permission notice shall be         */
/* included in all copies or substantial portions of the Software.        */
/*                                                                        */
/* THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,        */
/* EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF     */
/* MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. */
/* IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY   */
/* CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT,   */
/* TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE      */
/* SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.                 */
/**************************************************************************/

#include "tests/test_macros.h"

TEST_FORCE_LINK(test_pipeline_hash_map)

#include "core/os/thread.h"
#include "servers/rendering/renderer_rd/pipeline_hash_map_rd.h"

namespace TestPipelineHashMap {

struct Key {
	uint32_t id = 0;
	uint32_t hash() const { return id; }
};

class Creator {
public:
	void create(Key p_key) {} // Every build fails, so no graphics card is needed.
};

typedef PipelineHashMapRD<Key, Creator, void (Creator::*)(Key)> Map;

struct Loader {
	Map map;
	SafeFlag done;

	static void run(void *p_self) {
		Loader *self = static_cast<Loader *>(p_self);
		for (uint32_t i = 0; i < 100000; i++) {
			self->map.compile_pipeline({ i }, i, RSE::PIPELINE_SOURCE_MESH, false);
		}
		self->done.set();
	}
};

TEST_CASE("[PipelineHashMapRD] All pipelines are cleared while a loading thread submits more") {
	Creator creator;
	Loader loader;
	loader.map.set_creation_object_and_function(&creator, &Creator::create);
	Thread thread;
	thread.start(Loader::run, &loader);
	int cleared = 0;
	while (!loader.done.is_set()) {
		loader.map.clear_pipelines();
		cleared++;
	}
	thread.wait_to_finish();
	MESSAGE("Cleared ", cleared, " times.");
	loader.map.clear_pipelines();
	CHECK(RSG::pipelines_pending.get() == 0);
}

} // namespace TestPipelineHashMap
