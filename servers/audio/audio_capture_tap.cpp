/**************************************************************************/
/*  audio_capture_tap.cpp                                                 */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "audio_capture_tap.h"

#include "core/error/error_pipe.h"
#include "core/io/dir_access.h"
#include "core/io/file_access.h"
#include "core/math/math_funcs.h"
#include "core/os/os.h"
#include "core/templates/vector.h"
#include "servers/audio/audio_driver_dummy.h"

#include <climits>
#include <cmath>
#include <cstdlib>
#include <cstring>

namespace {

struct TapState {
	bool configured = false;
	bool active = false;
	String path;
	int mix_rate_override = -1;
	bool float32 = false;

	Ref<FileAccess> file;
	int mix_rate = 0;
	uint32_t channels = 0;
	uint32_t fps = 0;
	uint32_t header_size = 44;
	uint32_t fact_offset = 0;
	uint32_t data_size_offset = 40;
	uint64_t audio_frame_accum = 0;
	uint64_t frames_written = 0;
	uint64_t steps = 0;
	uint64_t data_bytes_written = 0;
	double peak_abs = 0.0;
	double sum_sq = 0.0;
	uint64_t sample_count = 0;
	uint64_t clipped_samples = 0;
	bool truncated = false;
	bool write_error = false;

	Vector<int32_t> mix_buffer;
	Vector<uint8_t> out_bytes;
};

TapState g_tap;

constexpr int32_t Q31_CLIP_THRESHOLD = ((1 << 20) - 1) << 11; // Matches AudioServer::_driver_process clamp ceiling.

void write_le16(uint8_t *p_dst, uint16_t p_v) {
	p_dst[0] = uint8_t(p_v & 0xFFu);
	p_dst[1] = uint8_t((p_v >> 8) & 0xFFu);
}

void write_le32(uint8_t *p_dst, uint32_t p_v) {
	p_dst[0] = uint8_t(p_v & 0xFFu);
	p_dst[1] = uint8_t((p_v >> 8) & 0xFFu);
	p_dst[2] = uint8_t((p_v >> 16) & 0xFFu);
	p_dst[3] = uint8_t((p_v >> 24) & 0xFFu);
}

uint32_t channel_mask_for_count(uint32_t p_channels) {
	switch (p_channels) {
		case 1:
			return 0x4u; // FC
		case 2:
			return 0x3u; // FL | FR
		case 4:
			return 0x33u; // FL | FR | BL | BR
		case 6:
			return 0x3Fu; // 5.1
		case 8:
			return 0x63Fu; // 7.1
		default:
			return p_channels < 32 ? ((1u << p_channels) - 1u) : 0u;
	}
}

bool checked_store(const Ref<FileAccess> &p_file, const uint8_t *p_src, uint64_t p_len) {
	if (p_file.is_null()) {
		return false;
	}
	if (!p_file->store_buffer(p_src, p_len)) {
		return false;
	}
	return p_file->get_error() == OK;
}

} // namespace

void AudioCaptureTap::configure(const String &p_path, int p_mix_rate_override, bool p_float32) {
	g_tap.configured = !p_path.is_empty();
	g_tap.path = p_path;
	g_tap.mix_rate_override = p_mix_rate_override;
	g_tap.float32 = p_float32;
}

void AudioCaptureTap::reset() {
	if (g_tap.active) {
		end();
	}
	g_tap = TapState();
}

bool AudioCaptureTap::is_configured() {
	return g_tap.configured;
}

bool AudioCaptureTap::is_active() {
	return g_tap.active;
}

Error AudioCaptureTap::begin(uint32_t p_fps) {
	if (!g_tap.configured) {
		return OK;
	}
	ERR_FAIL_COND_V_MSG(p_fps == 0, ERR_INVALID_PARAMETER, "AudioCaptureTap requires positive FPS.");

	AudioDriverDummy *dummy = AudioDriverDummy::get_dummy_singleton();
	ERR_FAIL_NULL_V_MSG(dummy, ERR_UNCONFIGURED, "AudioCaptureTap requires AudioDriverDummy.");

	const String base_dir = g_tap.path.get_base_dir();
	if (!base_dir.is_empty() && !DirAccess::dir_exists_absolute(base_dir)) {
		Error dir_err = DirAccess::make_dir_recursive_absolute(base_dir);
		ERR_FAIL_COND_V_MSG(dir_err != OK, dir_err, vformat("AudioCaptureTap failed to create directory '%s'.", base_dir));
	}

	Error open_err = OK;
	g_tap.file = FileAccess::open(g_tap.path, FileAccess::WRITE, &open_err);
	if (open_err != OK || g_tap.file.is_null()) {
		ERR_FAIL_V_MSG(open_err != OK ? open_err : ERR_CANT_CREATE,
				vformat("AudioCaptureTap failed to open '%s' for writing.", g_tap.path));
	}

	g_tap.mix_rate = dummy->get_mix_rate();
	g_tap.channels = dummy->get_channels();
	g_tap.fps = p_fps;
	g_tap.audio_frame_accum = 0;
	g_tap.frames_written = 0;
	g_tap.steps = 0;
	g_tap.data_bytes_written = 0;
	g_tap.peak_abs = 0.0;
	g_tap.sum_sq = 0.0;
	g_tap.sample_count = 0;
	g_tap.clipped_samples = 0;
	g_tap.truncated = false;
	g_tap.write_error = false;

	const uint16_t bits_per_sample = g_tap.float32 ? 32u : 16u;
	const uint16_t block_align = uint16_t(g_tap.channels * (bits_per_sample / 8u));
	const uint32_t byte_rate = uint32_t(g_tap.mix_rate) * uint32_t(block_align);

	uint8_t header[80] = {};
	uint32_t pos = 0;
	std::memcpy(header + pos, "RIFF", 4);
	pos += 4;
	write_le32(header + pos, 0u); // Patched at end()
	pos += 4;
	std::memcpy(header + pos, "WAVE", 4);
	pos += 4;

	if (g_tap.channels > 2) {
		// WAVE_FORMAT_EXTENSIBLE (40-byte fmt chunk) + fact chunk.
		std::memcpy(header + pos, "fmt ", 4);
		pos += 4;
		write_le32(header + pos, 40u);
		pos += 4;
		write_le16(header + pos, 0xFFFEu);
		pos += 2;
		write_le16(header + pos, uint16_t(g_tap.channels));
		pos += 2;
		write_le32(header + pos, uint32_t(g_tap.mix_rate));
		pos += 4;
		write_le32(header + pos, byte_rate);
		pos += 4;
		write_le16(header + pos, block_align);
		pos += 2;
		write_le16(header + pos, bits_per_sample);
		pos += 2;
		write_le16(header + pos, 22u); // cbSize
		pos += 2;
		write_le16(header + pos, bits_per_sample); // wValidBitsPerSample
		pos += 2;
		write_le32(header + pos, channel_mask_for_count(g_tap.channels));
		pos += 4;
		static const uint8_t SUBFMT_PCM[16] = { 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00, 0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71 };
		static const uint8_t SUBFMT_FLOAT[16] = { 0x03, 0x00, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00, 0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71 };
		std::memcpy(header + pos, g_tap.float32 ? SUBFMT_FLOAT : SUBFMT_PCM, 16);
		pos += 16;

		std::memcpy(header + pos, "fact", 4);
		pos += 4;
		write_le32(header + pos, 4u);
		pos += 4;
		g_tap.fact_offset = pos;
		write_le32(header + pos, 0u);
		pos += 4;
	} else if (g_tap.float32) {
		// IEEE float WAV: 18-byte fmt chunk (with cbSize = 0) + mandatory fact chunk.
		std::memcpy(header + pos, "fmt ", 4);
		pos += 4;
		write_le32(header + pos, 18u);
		pos += 4;
		write_le16(header + pos, 3u); // WAVE_FORMAT_IEEE_FLOAT
		pos += 2;
		write_le16(header + pos, uint16_t(g_tap.channels));
		pos += 2;
		write_le32(header + pos, uint32_t(g_tap.mix_rate));
		pos += 4;
		write_le32(header + pos, byte_rate);
		pos += 4;
		write_le16(header + pos, block_align);
		pos += 2;
		write_le16(header + pos, bits_per_sample);
		pos += 2;
		write_le16(header + pos, 0u); // cbSize
		pos += 2;

		std::memcpy(header + pos, "fact", 4);
		pos += 4;
		write_le32(header + pos, 4u);
		pos += 4;
		g_tap.fact_offset = pos;
		write_le32(header + pos, 0u);
		pos += 4;
	} else {
		// Classic 44-byte PCM16 WAV header.
		std::memcpy(header + pos, "fmt ", 4);
		pos += 4;
		write_le32(header + pos, 16u);
		pos += 4;
		write_le16(header + pos, 1u); // WAVE_FORMAT_PCM
		pos += 2;
		write_le16(header + pos, uint16_t(g_tap.channels));
		pos += 2;
		write_le32(header + pos, uint32_t(g_tap.mix_rate));
		pos += 4;
		write_le32(header + pos, byte_rate);
		pos += 4;
		write_le16(header + pos, block_align);
		pos += 2;
		write_le16(header + pos, bits_per_sample);
		pos += 2;
		g_tap.fact_offset = 0;
	}

	std::memcpy(header + pos, "data", 4);
	pos += 4;
	g_tap.data_size_offset = pos;
	write_le32(header + pos, 0u);
	pos += 4;

	g_tap.header_size = pos;
	write_le32(header + 4, g_tap.header_size - 8u);

	if (!checked_store(g_tap.file, header, g_tap.header_size)) {
		g_tap.file.unref();
		ERR_FAIL_V_MSG(ERR_FILE_CANT_WRITE, vformat("AudioCaptureTap failed to write WAV header to '%s'.", g_tap.path));
	}

	const uint32_t max_frames_per_step = (uint32_t(g_tap.mix_rate) + g_tap.fps - 1u) / g_tap.fps;
	g_tap.mix_buffer.resize(int64_t(max_frames_per_step) * int64_t(g_tap.channels));
	g_tap.out_bytes.resize(int64_t(max_frames_per_step) * int64_t(block_align));
	g_tap.active = true;
	return OK;
}

void AudioCaptureTap::step_frame() {
	if (!g_tap.active || g_tap.file.is_null() || g_tap.fps == 0) {
		return;
	}

	AudioDriverDummy *dummy = AudioDriverDummy::get_dummy_singleton();
	if (!dummy) {
		return;
	}

	g_tap.audio_frame_accum += uint64_t(g_tap.mix_rate);
	const uint32_t frames_this_step = uint32_t(g_tap.audio_frame_accum / uint64_t(g_tap.fps));
	g_tap.audio_frame_accum %= uint64_t(g_tap.fps);
	if (frames_this_step == 0) {
		g_tap.steps++;
		return;
	}

	const uint64_t total_samples = uint64_t(frames_this_step) * uint64_t(g_tap.channels);
	if (uint64_t(g_tap.mix_buffer.size()) < total_samples) {
		g_tap.mix_buffer.resize(int64_t(total_samples));
	}

	int32_t *src = g_tap.mix_buffer.ptrw();
	dummy->mix_audio(int(frames_this_step), src);

	if (g_tap.write_error || g_tap.truncated) {
		g_tap.steps++;
		return;
	}

	const uint32_t bytes_per_sample = g_tap.float32 ? 4u : 2u;
	const uint64_t block_align = uint64_t(g_tap.channels) * uint64_t(bytes_per_sample);
	const uint64_t max_wav_data_bytes = uint64_t(UINT32_MAX) - uint64_t(g_tap.header_size - 8u);
	const uint64_t remaining_bytes = (g_tap.data_bytes_written < max_wav_data_bytes) ? (max_wav_data_bytes - g_tap.data_bytes_written) : 0u;
	const uint64_t remaining_frames = block_align > 0 ? (remaining_bytes / block_align) : 0u;

	uint32_t writable_frames = frames_this_step;
	if (uint64_t(writable_frames) > remaining_frames) {
		writable_frames = uint32_t(remaining_frames);
		g_tap.truncated = true;
		WARN_PRINT("AudioCaptureTap reached 4 GiB RIFF WAV limit; remaining audio frames were truncated.");
	}

	if (writable_frames > 0) {
		const uint64_t writable_samples = uint64_t(writable_frames) * uint64_t(g_tap.channels);
		const uint64_t bytes_to_write = writable_samples * uint64_t(bytes_per_sample);
		if (uint64_t(g_tap.out_bytes.size()) < bytes_to_write) {
			g_tap.out_bytes.resize(int64_t(bytes_to_write));
		}

		uint8_t *dst = g_tap.out_bytes.ptrw();
		double step_peak = g_tap.peak_abs;
		double step_sum_sq = 0.0;
		uint64_t step_clipped = 0;

		for (uint64_t i = 0; i < writable_samples; i++) {
			const int32_t s = src[i];
			const double norm = double(s) / 2147483648.0;
			const double abs_norm = std::fabs(norm);
			if (abs_norm > step_peak) {
				step_peak = abs_norm;
			}
			step_sum_sq += norm * norm;
			if (s >= Q31_CLIP_THRESHOLD || s <= -Q31_CLIP_THRESHOLD) {
				step_clipped++;
			}

			if (g_tap.float32) {
				float fv = float(norm);
				uint32_t bits = 0;
				std::memcpy(&bits, &fv, sizeof(bits));
				write_le32(dst + i * 4u, bits);
			} else {
				const int32_t rounded = (s <= INT32_MAX - 32768) ? (s + 32768) : INT32_MAX;
				const int32_t q15 = CLAMP(rounded >> 16, -32768, 32767);
				write_le16(dst + i * 2u, uint16_t(int16_t(q15)));
			}
		}

		if (!checked_store(g_tap.file, dst, bytes_to_write)) {
			g_tap.write_error = true;
			ERR_PRINT(vformat("AudioCaptureTap failed writing PCM data to '%s'.", g_tap.path));
		} else {
			g_tap.data_bytes_written += bytes_to_write;
			g_tap.frames_written += writable_frames;
			g_tap.peak_abs = step_peak;
			g_tap.sum_sq += step_sum_sq;
			g_tap.sample_count += writable_samples;
			g_tap.clipped_samples += step_clipped;
		}
	}
	g_tap.steps++;
}

void AudioCaptureTap::end() {
	if (!g_tap.active) {
		return;
	}
	g_tap.active = false;

	if (g_tap.file.is_valid()) {
		const uint64_t max_wav_data_bytes = uint64_t(UINT32_MAX) - uint64_t(g_tap.header_size - 8u);
		const uint32_t data_bytes = uint32_t(MIN(g_tap.data_bytes_written, max_wav_data_bytes));
		const uint32_t riff_size = (g_tap.header_size - 8u) + data_bytes;
		uint8_t le[4] = {};

		g_tap.file->seek(4);
		write_le32(le, riff_size);
		if (!checked_store(g_tap.file, le, 4)) {
			g_tap.write_error = true;
		}

		if (g_tap.fact_offset > 0) {
			g_tap.file->seek(g_tap.fact_offset);
			write_le32(le, uint32_t(MIN(g_tap.frames_written, uint64_t(UINT32_MAX))));
			if (!checked_store(g_tap.file, le, 4)) {
				g_tap.write_error = true;
			}
		}

		g_tap.file->seek(g_tap.data_size_offset);
		write_le32(le, data_bytes);
		if (!checked_store(g_tap.file, le, 4)) {
			g_tap.write_error = true;
		}

		g_tap.file->flush();
		if (g_tap.file->get_error() != OK || g_tap.file->get_length() != uint64_t(g_tap.header_size) + uint64_t(data_bytes)) {
			g_tap.write_error = true;
		}
		g_tap.file.unref();
	}

	const bool ok = !g_tap.write_error && !g_tap.truncated;
	if (!ok && OS::get_singleton() && OS::get_singleton()->get_exit_code() == EXIT_SUCCESS) {
		OS::get_singleton()->set_exit_code(EXIT_FAILURE);
	}

	if (ErrorPipe::is_enabled()) {
		const double rms = g_tap.sample_count > 0 ? std::sqrt(g_tap.sum_sq / double(g_tap.sample_count)) : 0.0;
		const double duration_sec = g_tap.mix_rate > 0 ? (double(g_tap.frames_written) / double(g_tap.mix_rate)) : 0.0;
		const String fields =
				String("\"path\":") + ErrorPipe::json_escape(g_tap.path) +
				vformat(",\"ok\":%s,\"format\":\"%s\",\"mix_rate\":%d,\"channels\":%d,\"fps\":%d",
						ok ? "true" : "false", g_tap.float32 ? "f32" : "pcm16",
						g_tap.mix_rate, int64_t(g_tap.channels), int64_t(g_tap.fps)) +
				vformat(",\"frames_written\":%d,\"steps\":%d,\"duration_sec\":%.6f",
						int64_t(g_tap.frames_written), int64_t(g_tap.steps), duration_sec) +
				vformat(",\"peak_abs\":%.6f,\"rms\":%.6f,\"clipped_samples\":%d,\"truncated\":%s,\"write_error\":%s",
						g_tap.peak_abs, rms, int64_t(g_tap.clipped_samples),
						g_tap.truncated ? "true" : "false", g_tap.write_error ? "true" : "false");
		ErrorPipe::emit_event("audio_capture", ok ? "info" : "error", fields.utf8().get_data());
	}
}

AudioCaptureTap::Status AudioCaptureTap::get_status() {
	Status st;
	st.configured = g_tap.configured;
	st.active = g_tap.active;
	st.path = g_tap.path;
	st.format = g_tap.float32 ? "f32" : "pcm16";
	st.mix_rate = g_tap.mix_rate;
	st.channels = g_tap.channels;
	st.fps = g_tap.fps;
	st.frames_written = g_tap.frames_written;
	st.steps = g_tap.steps;
	st.peak_abs = g_tap.peak_abs;
	st.rms = g_tap.sample_count > 0 ? std::sqrt(g_tap.sum_sq / double(g_tap.sample_count)) : 0.0;
	st.clipped_samples = g_tap.clipped_samples;
	st.truncated = g_tap.truncated;
	st.write_error = g_tap.write_error;
	return st;
}
