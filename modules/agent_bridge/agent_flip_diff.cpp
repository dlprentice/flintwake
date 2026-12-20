/**************************************************************************/
/*  agent_flip_diff.cpp                                                   */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "agent_flip_diff.h"

#include "agent_bridge.h"
#include "agent_journal.h"

#include "core/io/marshalls.h"

#include <algorithm>
#include <cmath>
#include <cstring>

#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
#include <sys/stat.h>
#endif

#include "FLIP.h"

namespace {

constexpr int MAX_PIXELS = 3840 * 2160;

struct PixelView {
	PackedByteArray owned;
	const uint8_t *data = nullptr;
	int stride = 0; // 3 for RGB8, 4 for RGBA8
};

bool get_pixel_view(const Ref<Image> &p_image, PixelView &r_view) {
	const Image::Format fmt = p_image->get_format();
	if (fmt == Image::FORMAT_RGB8 || fmt == Image::FORMAT_RGBA8) {
		r_view.owned = p_image->get_data();
		r_view.data = r_view.owned.ptr();
		r_view.stride = fmt == Image::FORMAT_RGBA8 ? 4 : 3;
		return true;
	}
	// Capture artifacts are shared with the LRU. Never convert one in place.
	Ref<Image> copy = p_image->duplicate();
	if (copy.is_null()) {
		return false;
	}
	const bool has_alpha = copy->detect_alpha() != Image::ALPHA_NONE;
	copy->convert(has_alpha ? Image::FORMAT_RGBA8 : Image::FORMAT_RGB8);
	r_view.owned = copy->get_data();
	r_view.data = r_view.owned.ptr();
	r_view.stride = has_alpha ? 4 : 3;
	return true;
}

void evaluate_ldr_flip(const PixelView &p_ref, const PixelView &p_test, float p_ppd, FLIP::image<float> &r_map) {
	const int width = r_map.getWidth();
	const int height = r_map.getHeight();
	FLIP::image<FLIP::color3> ref(width, height);
	FLIP::image<FLIP::color3> test(width, height);
	// The vendored C++ LDR_FLIP calls LinearRGBToYCxCz directly. Convert sRGB
	// capture bytes once via LUT before any spatial filtering.
	float linear[256];
	for (int i = 0; i < 256; i++) {
		linear[i] = FLIP::color3::sRGBToLinearRGB(float(i) / 255.0f);
	}
	const uint8_t *rp = p_ref.data;
	const uint8_t *tp = p_test.data;
	const int rs = p_ref.stride;
	const int ts = p_test.stride;
	FLIP::color3 *rdst = ref.getHostData();
	FLIP::color3 *tdst = test.getHostData();
	const int count = width * height;
	for (int i = 0; i < count; i++, rp += rs, tp += ts) {
		rdst[i] = FLIP::color3(linear[rp[0]], linear[rp[1]], linear[rp[2]]);
		tdst[i] = FLIP::color3(linear[tp[0]], linear[tp[1]], linear[tp[2]]);
	}

	const float sigma = 0.5f * FLIP::FLIPConstants.gw * p_ppd;
	if (FLIP::Gaussian(1.0f, sigma) > 0.0f) {
		// Call LDR_FLIP directly on our disposable linear inputs — avoids the extra
		// full-resolution input copies & unused exposure map inside FLIP::evaluate().
		r_map.LDR_FLIP(ref, test, p_ppd);
		return;
	}

	// At very low PPD the two off-center Gaussian weights underflow to zero,
	// causing division by zero normalizing derivatives. Use the exact normalized
	// three-tap limit for this case, preserving PPD continuity.
	ref.LinearRGBToYCxCz();
	test.LinearRGBToYCxCz();
	const int radius = FLIP::calculateSpatialFilterRadius(p_ppd);
	FLIP::image<FLIP::color3> ycx(2 * radius + 1, 1);
	FLIP::image<FLIP::color3> cz(2 * radius + 1, 1);
	FLIP::image<float>::setSpatialFilters(ycx, cz, p_ppd, radius);
	r_map.computeColorDifference(ref, test, ycx, cz);
	FLIP::image<FLIP::color3> feature(3, 1);
	feature.set(0, 0, { 0.0f, 1.0f, 0.5f });
	feature.set(1, 0, { 1.0f, 0.0f, -1.0f });
	feature.set(2, 0, { 0.0f, -1.0f, 0.5f });
	r_map.computeFeatureDifferenceAndFinalError(ref, test, feature);
}

// Interpolate the two adjacent order statistics at q * (N - 1).
double percentile(float *p_data, int p_count, double p_q) {
	const double rank = p_q * (p_count - 1);
	const int upper = int(std::ceil(rank));
	std::nth_element(p_data, p_data + upper, p_data + p_count);
	const double hi = p_data[upper];
	if (rank == upper) {
		return hi;
	}
	const double lo = *std::max_element(p_data, p_data + upper);
	return hi + (lo - hi) * (upper - rank);
}

bool write_heatmap(const String &p_name, bool p_overwrite, FLIP::image<float> &p_map, String &r_path, String &r_err) {
	AgentJournal *journal = AgentBridge::get_singleton()->get_journal();
	if (!journal) {
		r_err = "journal unavailable for heatmap";
		return false;
	}
	if (journal->lookup_capture_path(p_name, r_path, r_err) != OK) {
		return false;
	}
#if defined(UNIX_ENABLED) && !defined(WEB_ENABLED)
	if (!p_overwrite) {
		struct stat st = {};
		if (::lstat(r_path.utf8().get_data(), &st) == 0) {
			r_err = vformat("heatmap '%s' already exists (pass overwrite=true to replace)", p_name);
			return false;
		}
	}
#endif
	const int width = p_map.getWidth();
	const int height = p_map.getHeight();
	PackedByteArray pixels;
	pixels.resize(width * height * 3);
	uint8_t *dst = pixels.ptrw();
	for (int i = 0; i < width * height; i++) {
		const FLIP::color3 &c = FLIP::MapMagma[int(p_map.getHostData()[i] * 255.0f + 0.5f)];
		*dst++ = uint8_t(c.r * 255.0f + 0.5f);
		*dst++ = uint8_t(c.g * 255.0f + 0.5f);
		*dst++ = uint8_t(c.b * 255.0f + 0.5f);
	}
	const Ref<Image> heatmap = Image::create_from_data(width, height, false, Image::FORMAT_RGB8, pixels);
	const PackedByteArray png = heatmap->save_png_to_buffer();
	if (png.is_empty()) {
		r_err = "failed to encode FLIP heatmap";
		return false;
	}
	return AgentJournal::write_bytes_atomic(r_path, png.ptr(), png.size(), r_err, 0600) == OK;
}

} // namespace

Ref<Image> AgentFlipDiff::resolve_image(AgentBridge *p_bridge, const String &p_name, String &r_err) {
	AgentCaptureArtifact artifact;
	if (p_bridge->get_capture_artifact(p_name, artifact)) {
		return artifact.image;
	}
	PackedByteArray png;
	if (p_bridge->get_journal()->read_capture_png(p_name, png, r_err) != OK) {
		return Ref<Image>();
	}
	// Check IHDR before libpng allocates the decoded image. Decode the same
	// bytes because Image::load_from_file would reopen a replaceable pathname.
	const uint8_t header[] = { 137, 'P', 'N', 'G', 13, 10, 26, 10, 0, 0, 0, 13, 'I', 'H', 'D', 'R' };
	if (png.size() < 33 || std::memcmp(png.ptr(), header, sizeof(header)) != 0) {
		r_err = "invalid capture PNG header";
		return Ref<Image>();
	}
	const uint32_t width = BSWAP32(decode_uint32(png.ptr() + 16));
	const uint32_t height = BSWAP32(decode_uint32(png.ptr() + 20));
	if (!width || !height || uint64_t(width) * height > MAX_PIXELS) {
		r_err = "capture dimensions must be positive with at most 3840 * 2160 pixels";
		return Ref<Image>();
	}
	Ref<Image> image;
	image.instantiate();
	if (image->load_png_from_buffer(png) != OK) {
		r_err = "failed to decode capture PNG";
		return Ref<Image>();
	}
	return image;
}

Dictionary AgentFlipDiff::compare(const Ref<Image> &p_ref, const Ref<Image> &p_test, const Dictionary &p_args) {
	Dictionary out;
	if (p_ref.is_null() || p_test.is_null() || p_ref->is_empty() || p_test->is_empty()) {
		out["error"] = "visual_diff requires two non-empty images";
		return out;
	}
	const int width = p_ref->get_width();
	const int height = p_ref->get_height();
	if (width != p_test->get_width() || height != p_test->get_height()) {
		out["error"] = "visual_diff requires matching image dimensions";
		return out;
	}
	if (width < 1 || height < 1 || int64_t(width) * height > MAX_PIXELS) {
		out["error"] = "capture dimensions must be positive with at most 3840 * 2160 pixels";
		return out;
	}
	const int count = width * height;
	PixelView ref, test;
	if (!get_pixel_view(p_ref, ref) || !get_pixel_view(p_test, test) ||
			ref.owned.size() < count * ref.stride || test.owned.size() < count * test.stride) {
		out["error"] = "invalid RGB/RGBA capture data";
		return out;
	}

	bool rgb_identical = true;
	int alpha_diff_pixels = 0;
	if (ref.stride == test.stride && std::memcmp(ref.data, test.data, size_t(count) * ref.stride) == 0) {
		rgb_identical = true;
		alpha_diff_pixels = 0;
	} else {
		const uint8_t *rp = ref.data;
		const uint8_t *tp = test.data;
		for (int i = 0; i < count; i++, rp += ref.stride, tp += test.stride) {
			if (rp[0] != tp[0] || rp[1] != tp[1] || rp[2] != tp[2]) {
				rgb_identical = false;
			}
			const uint8_t ra = ref.stride == 4 ? rp[3] : 255;
			const uint8_t ta = test.stride == 4 ? tp[3] : 255;
			if (ra != ta) {
				alpha_diff_pixels++;
			}
		}
	}

	const double ppd = p_args.get("ppd", 67.0206);
	FLIP::image<float> map(width, height, 0.0f);
	if (!rgb_identical) {
		evaluate_ldr_flip(ref, test, float(ppd), map);
	}

	double sum = 0.0;
	float maximum = 0.0f;
	int above = 0;
	float *data = map.getHostData();
	for (int i = 0; i < count; i++) {
		if (!std::isfinite(data[i])) {
			out["error"] = "FLIP returned a non-finite error";
			return out;
		}
		data[i] = std::clamp(data[i], 0.0f, 1.0f);
		sum += data[i];
		maximum = std::max(maximum, data[i]);
		above += data[i] > 0.1f;
	}

	// Write before percentile selection permutes the raw map.
	const String heatmap = p_args.get("heatmap", "");
	const bool overwrite = bool(p_args.get("overwrite", false));
	if (!heatmap.is_empty()) {
		String path, err;
		if (!write_heatmap(heatmap, overwrite, map, path, err)) {
			out["error"] = err;
			return out;
		}
		out["heatmap_path"] = path;
	}
	out["identical"] = rgb_identical && alpha_diff_pixels == 0;
	out["rgb_identical"] = rgb_identical;
	out["alpha_diff_pixels"] = alpha_diff_pixels;
	out["width"] = width;
	out["height"] = height;
	out["ppd"] = ppd;
	out["mean_flip"] = sum / count;
	out["p50_flip"] = rgb_identical ? 0.0 : percentile(data, count, 0.50);
	out["p95_flip"] = rgb_identical ? 0.0 : percentile(data, count, 0.95);
	out["p99_flip"] = rgb_identical ? 0.0 : percentile(data, count, 0.99);
	out["max_flip"] = maximum;
	out["pixels_over_0_1"] = double(above) / count;
	return out;
}
