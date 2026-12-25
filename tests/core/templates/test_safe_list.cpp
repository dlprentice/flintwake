/**************************************************************************/
/*  test_safe_list.cpp                                                    */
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

TEST_FORCE_LINK(test_safe_list)

#include "core/os/thread.h"
#include "core/templates/local_vector.h"
#include "core/templates/safe_list.h"
#include "core/templates/safe_refcount.h"

namespace TestSafeList {

struct Item {
	SafeFlag freed;
};

// Keeps freed nodes readable until the test ends, so the test can report a late read instead of crashing on it.
// Only the writing thread allocates and frees.
struct KeepingAllocator {
	static inline LocalVector<void *> blocks;
	static inline int freed = 0;

	static void *alloc(size_t p_bytes) {
		blocks.push_back(Memory::alloc_static(p_bytes));
		return blocks[blocks.size() - 1];
	}

	static void free(void *p_ptr) { freed++; }

	static void release_all() {
		for (void *block : blocks) {
			Memory::free_static(block);
		}
		blocks.reset();
		freed = 0;
	}
};

struct Shared {
	SafeList<Item *, KeepingAllocator> list;
	SafeFlag done;
	SafeNumeric<int> late_reads;
};

static void read_until_done(void *p_shared) {
	Shared *shared = static_cast<Shared *>(p_shared);
	while (!shared->done.is_set()) {
		for (Item *item : shared->list) {
			if (item->freed.is_set()) {
				shared->late_reads.increment();
			}
		}
	}
}

TEST_CASE("[SafeList] A reader never sees a node that was already freed") {
	const int ROUNDS = 200'000;
	LocalVector<Item> items;
	items.resize(ROUNDS);
	Shared shared;

	// The fault needs a reader to be interrupted between two instructions, so give it many chances.
	Thread readers[2];
	for (Thread &reader : readers) {
		reader.start(read_until_done, &shared);
	}
	for (Item &item : items) {
		shared.list.insert(&item);
		shared.list.erase(&item, [](Item *p_item) { p_item->freed.set(); });
		shared.list.maybe_cleanup();
	}
	shared.done.set();
	for (Thread &reader : readers) {
		reader.wait_to_finish();
	}

	CHECK_MESSAGE(KeepingAllocator::freed > 0, "No node was freed while the readers ran, so this proved nothing.");
	CHECK(shared.late_reads.get() == 0);
	shared.list.maybe_cleanup();
	CHECK(KeepingAllocator::freed == ROUNDS);
	KeepingAllocator::release_all();
}

} // namespace TestSafeList
