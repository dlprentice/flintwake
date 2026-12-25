/**************************************************************************/
/*  test_audio_server.cpp                                                 */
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

TEST_FORCE_LINK(test_audio_server)

#include "core/io/marshalls.h"
#include "core/os/os.h"
#include "core/os/semaphore.h"
#include "core/os/thread.h"
#include "scene/resources/audio/audio_stream.h"
#include "scene/resources/audio/audio_stream_polyphonic.h"
#include "scene/resources/audio/audio_stream_wav.h"
#include "servers/audio/audio_server.h"
#include "servers/audio/effects/audio_effect_capture.h"

class TestAudioServerInternalsAccessor {
public:
	static int count_retired_bus_details() {
		int count = 0;
		for (AudioServer::RetiredBusDetails *retired : AudioServer::get_singleton()->bus_details_graveyard) {
			count += retired ? 1 : 0;
		}
		return count;
	}
};

namespace TestAudioServer {

// Plays silence. While armed, it stops the audio thread inside its next mix step until it's told to go on.
class HeldPlayback : public AudioStreamPlayback {
	GDSOFTCLASS(HeldPlayback, AudioStreamPlayback);

public:
	SafeFlag armed;
	Semaphore entered;
	Semaphore go_on;

	virtual void start(double p_from_pos = 0.0) override {}
	virtual void stop() override {}
	virtual bool is_playing() const override { return true; }
	virtual int mix(AudioFrame *p_buffer, float p_rate_scale, int p_frames) override {
		if (armed.is_set()) {
			armed.clear();
			entered.post();
			go_on.wait();
		}
		for (int i = 0; i < p_frames; i++) {
			p_buffer[i] = AudioFrame(0, 0);
		}
		return p_frames;
	}
};

static Vector<AudioFrame> make_volumes(float p_volume) {
	Vector<AudioFrame> volumes;
	volumes.resize(AuSC::MAX_CHANNELS_PER_BUS);
	volumes.fill(AudioFrame(p_volume, p_volume));
	return volumes;
}

TEST_CASE("[Audio][AudioServer] Replaced volumes outlive the mix step that may be reading them") {
	AudioServer *server = AudioServer::get_singleton();
	Ref<HeldPlayback> playback;
	playback.instantiate();
	server->start_playback_stream(playback, SNAME("Master"), make_volumes(1.0));

	// Stop the audio thread in the middle of a mix step.
	playback->armed.set();
	playback->entered.wait();

	const int changes = 5;
	for (int i = 0; i < changes; i++) {
		server->set_playback_all_bus_volumes_linear(playback, make_volumes(0.1 * i));
		server->update();
	}
	for (int i = 0; i < 5; i++) {
		server->update();
	}
	CHECK_MESSAGE(TestAudioServerInternalsAccessor::count_retired_bus_details() == changes, "Nothing may be freed while the mix step is running, however many frames pass.");

	// The audio thread holds the lock for the whole step, so getting it means that the step has finished.
	playback->go_on.post();
	server->lock();
	server->unlock();
	server->update();
	CHECK_MESSAGE(TestAudioServerInternalsAccessor::count_retired_bus_details() == 0, "Everything is freed once the step has finished.");

	server->stop_playback_stream(playback);
}

struct LockHolder {
	Semaphore locked;
	SafeFlag released;

	static void run(void *p_self) {
		LockHolder *self = static_cast<LockHolder *>(p_self);
		AudioServer::get_singleton()->lock();
		self->locked.post();
		OS::get_singleton()->delay_usec(50'000);
		self->released.set();
		AudioServer::get_singleton()->unlock();
	}
};

// True if the call returned only after another thread had let go of the audio lock.
template <typename F>
static bool waits_for_audio_lock(F p_call) {
	LockHolder holder;
	Thread thread;
	thread.start(LockHolder::run, &holder);
	holder.locked.wait();
	p_call();
	const bool waited = holder.released.is_set();
	thread.wait_to_finish();
	return waited;
}

TEST_CASE("[Audio][AudioServer] Changes to the bus list wait for the mixer") {
	AudioServer *server = AudioServer::get_singleton();
	server->set_bus_count(1); // Drop the names from an earlier run.
	server->set_bus_count(3);
	server->set_bus_name(1, "A");
	server->set_bus_name(2, "B");

	CHECK(waits_for_audio_lock([&]() { server->add_bus(); }));
	CHECK(server->get_bus_count() == 4);
	CHECK(waits_for_audio_lock([&]() { server->move_bus(2, 1); }));
	CHECK(server->get_bus_name(1) == "B");
	CHECK(waits_for_audio_lock([&]() { server->set_bus_send(2, SNAME("B")); }));
	CHECK(server->get_bus_send(2) == StringName("B"));
	CHECK(waits_for_audio_lock([&]() { server->remove_bus(3); }));
	CHECK(server->get_bus_count() == 3);
}

TEST_CASE("[Audio][AudioServer] Removing a mix callback waits for the mixer") {
	AudioServer *server = AudioServer::get_singleton();
	const AudioServer::AudioCallback callback = [](void *) {};
	server->add_mix_callback(callback, nullptr);
	CHECK(waits_for_audio_lock([&]() { server->remove_mix_callback(callback, nullptr); }));
}

// Plays a fixed number of frames at a fixed level, then ends.
class LevelPlayback : public AudioStreamPlayback {
	GDSOFTCLASS(LevelPlayback, AudioStreamPlayback);

public:
	float level = 0;
	int frames_left = 0;

	virtual void start(double p_from_pos = 0.0) override {}
	virtual void stop() override {}
	virtual bool is_playing() const override { return true; }
	virtual int mix(AudioFrame *p_buffer, float p_rate_scale, int p_frames) override {
		const int frames = MIN(p_frames, frames_left);
		for (int i = 0; i < p_frames; i++) {
			p_buffer[i] = i < frames ? AudioFrame(level, level) : AudioFrame(0, 0);
		}
		frames_left -= frames;
		return frames == p_frames ? frames + full_error : (frames == 0 ? empty_error : frames);
	}

	// What a faulty script or extension adds to its count for a full buffer, and what it returns for an empty one.
	int full_error = 0;
	int empty_error = 0;
};

// Plays the sound to its end and returns every frame that reached the Master bus.
static PackedVector2Array record(const Ref<AudioStreamPlayback> &p_playback, float p_pitch_scale) {
	AudioServer *server = AudioServer::get_singleton();
	Ref<AudioEffectCapture> capture;
	capture.instantiate();
	capture->set_buffer_length(1.0); // Long enough for the silence around the sound too.
	server->add_bus_effect(0, capture);

	server->start_playback_stream(p_playback, SNAME("Master"), make_volumes(1.0), 0, p_pitch_scale);
	while (server->is_playback_active(p_playback)) {
		OS::get_singleton()->delay_usec(1000);
	}
	// The sound ends inside a mix step, so wait for the lock before reading what that step recorded.
	server->lock();
	server->unlock();
	PackedVector2Array recorded = capture->get_buffer(capture->get_frames_available());
	server->remove_bus_effect(0, 0);
	return recorded;
}

static PackedVector2Array record(float p_level, int p_frames) {
	Ref<LevelPlayback> playback;
	playback.instantiate();
	playback->level = p_level;
	playback->frames_left = p_frames;
	return record(playback, 1.0);
}

static Ref<AudioStreamWAV> make_level_wav(int p_rate, int p_frames) {
	Vector<uint8_t> data;
	data.resize(p_frames * 2);
	for (int i = 0; i < p_frames; i++) {
		encode_uint16(19661, &data.write[i * 2]); // 0.6 of full level.
	}
	Ref<AudioStreamWAV> wav;
	wav.instantiate();
	wav->set_format(AudioStreamWAV::FORMAT_16_BITS);
	wav->set_mix_rate(p_rate);
	wav->set_data(data);
	return wav;
}

// The largest change between two frames in a row in the second half of a sound, as a share of its level.
static float largest_end_step(const PackedVector2Array &p_recorded, float p_level) {
	int first = 0;
	while (first < p_recorded.size() && p_recorded[first].x == 0) {
		first++;
	}
	float largest = 0;
	for (int i = first + 500; i < p_recorded.size(); i++) {
		largest = MAX(largest, Math::abs(p_recorded[i].x - p_recorded[i - 1].x));
	}
	return largest / p_level;
}

TEST_CASE("[Audio][AudioServer] A sound that ends away from silence plays in full and fades out") {
	const float level = 0.6;
	const int mix_step = AudioServer::get_singleton()->thread_get_mix_buffer_size();
	const int fade = AuSC::LOOKAHEAD_BUFFER_SIZE;

	// Ends at the start of a mix step, in the middle, and at every edge between the stream, the fade and the next step.
	for (const int offset : { 0, 1, 100, mix_step - 2 * fade - 1, mix_step - 2 * fade, mix_step - 2 * fade + 1, mix_step - fade - 1, mix_step - fade, mix_step - fade + 1, mix_step - 1 }) {
		const int length = mix_step * 2 + offset;
		const PackedVector2Array recorded = record(level, length);

		int full = 0;
		int faded = 0;
		float largest_step = 0;
		bool started = false;
		for (int i = 0; i < recorded.size(); i++) {
			const float now = recorded[i].x;
			const float before = i > 0 ? recorded[i - 1].x : 0;
			if (started) {
				largest_step = MAX(largest_step, Math::abs(now - before));
			}
			started = started || now > 0;
			full += now == level ? 1 : 0;
			faded += now > 0 && now < level ? 1 : 0;
		}
		CHECK_MESSAGE(full == length, vformat("Every frame is played unchanged (length %d).", length));
		CHECK_MESSAGE(faded == fade - 1, vformat("The fade is complete (length %d).", length));
		CHECK_MESSAGE(largest_step < level * 0.05, vformat("There is no click at the end (length %d).", length));
	}
}

struct ResampledCase {
	const char *name;
	float file_rate; // As a share of the mix rate.
	float pitch;
};
static const ResampledCase resampled_cases[] = {
	{ "same rate", 1.0, 1.0 },
	{ "lower pitch", 1.0, 0.95 },
	{ "higher pitch", 1.0, 1.05 },
	{ "much higher pitch", 1.0, 2.7 },
	{ "half the file rate", 0.5, 1.0 },
	{ "44.1 kHz file", 0.91875, 1.0 },
};

TEST_CASE("[Audio][AudioServer] A resampled sound that ends away from silence fades out") {
	const int mix_rate = AudioServer::get_singleton()->get_mix_rate();
	for (const ResampledCase &test : resampled_cases) {
		// Different lengths put the end at different places between two samples and in the resampler's own buffer.
		for (const int length : { 3000, 3037, 3071, 3072, 3073, 3074, 3075, 3111 }) {
			const PackedVector2Array recorded = record(make_level_wav(mix_rate * test.file_rate, length)->instantiate_playback(), test.pitch);
			REQUIRE(recorded.size() > 1000);
			CHECK_MESSAGE(largest_end_step(recorded, 0.6) < 0.05, vformat("There is no click at the end (%s, length %d).", test.name, length));
		}
	}
}

TEST_CASE("[Audio][AudioStreamPolyphonic] A voice that ends away from silence fades out") {
	const int mix_rate = AudioServer::get_singleton()->get_mix_rate();
	for (const ResampledCase &test : resampled_cases) {
		for (const int length : { 3000, 3037, 3072, 3073, 3111 }) {
			Ref<AudioStreamPolyphonic> stream;
			stream.instantiate();
			Ref<AudioStreamPlaybackPolyphonic> playback = stream->instantiate_playback();
			playback->start();
			const AudioStreamPlaybackPolyphonic::ID voice = playback->play_stream(make_level_wav(mix_rate * test.file_rate, length), 0, 0, test.pitch);
			PackedVector2Array recorded;
			while (playback->is_stream_playing(voice) && recorded.size() < mix_rate) {
				AudioFrame frames[512];
				playback->mix(frames, 1.0, 512);
				for (const AudioFrame &frame : frames) {
					recorded.push_back(Vector2(frame.left, frame.right));
				}
			}
			CHECK_FALSE(playback->is_stream_playing(voice));
			CHECK_MESSAGE(largest_end_step(recorded, 0.6) < 0.05, vformat("There is no click at the end (%s, length %d).", test.name, length));
		}
	}
}

struct LockTaker {
	SafeFlag done;

	static void run(void *p_self) {
		AudioServer::get_singleton()->lock();
		AudioServer::get_singleton()->unlock();
		static_cast<LockTaker *>(p_self)->done.set();
	}
};

TEST_CASE("[Audio][AudioStreamPolyphonic] Stopping several voices lets the mixer go on") {
	Ref<AudioStreamPolyphonic> stream;
	stream.instantiate();
	Ref<AudioStreamPlaybackPolyphonic> playback = stream->instantiate_playback();
	playback->start();
	const int voices = 3;
	for (int i = 0; i < voices; i++) {
		playback->play_stream(make_level_wav(44100, 3000));
	}
	playback->stop();

	LockTaker taker;
	Thread thread;
	thread.start(LockTaker::run, &taker);
	for (int i = 0; i < 1000 && !taker.done.is_set(); i++) {
		OS::get_singleton()->delay_usec(1000);
	}
	const bool free = taker.done.is_set();
	CHECK_MESSAGE(free, "Another thread gets the audio lock.");
	for (int i = 1; i < voices && !free; i++) {
		AudioServer::get_singleton()->unlock(); // Lets the other tests go on.
	}
	thread.wait_to_finish();
}

TEST_CASE("[Audio][AudioServer] A stream that reports too many frames plays to its end") {
	Ref<LevelPlayback> playback;
	playback.instantiate();
	playback->level = 0.5;
	playback->frames_left = 10000;
	playback->full_error = 1000;
	int audible = 0;
	for (const Vector2 &frame : record(playback, 1.0)) {
		audible += Math::is_equal_approx(frame.x, 0.5f) ? 1 : 0;
	}
	CHECK(audible == 10000);
}

TEST_CASE("[Audio][AudioServer] A stream that reports a negative number of frames ends") {
	Ref<LevelPlayback> playback;
	playback.instantiate();
	playback->level = 0.5;
	playback->frames_left = 8192; // Full buffers only, so that the last call finds nothing left.
	playback->empty_error = -100000000;
	int audible = 0;
	for (const Vector2 &frame : record(playback, 1.0)) {
		audible += Math::is_equal_approx(frame.x, 0.5f) ? 1 : 0;
	}
	CHECK(audible == 8192);
}

TEST_CASE("[Audio][AudioServer] A sound that ends in silence gets no fade") {
	const PackedVector2Array recorded = record(0.0005, 600);
	int audible = 0;
	for (const Vector2 &frame : recorded) {
		audible += frame.x > 0 ? 1 : 0;
	}
	CHECK(audible == 600);
}

} // namespace TestAudioServer
