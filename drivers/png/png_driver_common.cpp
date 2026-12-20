/**************************************************************************/
/*  png_driver_common.cpp                                                 */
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

#include "png_driver_common.h"

#ifdef TOOLS_ENABLED
#include "core/config/engine.h"
#endif

#include <png.h>
#include <csetjmp>
#include <cstdint>
#include <cstring>

namespace PNGDriverCommon {

namespace {

struct PngMemReader {
	const uint8_t *data = nullptr;
	size_t size = 0;
	size_t offset = 0;
};

static void png_mem_read_cb(png_structp p_png_ptr, png_bytep p_out, size_t p_count) {
	PngMemReader *reader = static_cast<PngMemReader *>(png_get_io_ptr(p_png_ptr));
	if (!reader || p_count > reader->size - reader->offset) {
		png_error(p_png_ptr, "Truncated PNG input buffer.");
		return;
	}
	memcpy(p_out, reader->data + reader->offset, p_count);
	reader->offset += p_count;
}

static void png_silent_warning_cb(png_structp, png_const_charp p_msg) {
	WARN_PRINT(p_msg);
}

static void png_silent_error_cb(png_structp p_png_ptr, png_const_charp p_msg) {
	ERR_PRINT(p_msg);
	png_longjmp(p_png_ptr, 1);
}

typedef uint8_t *(*PngAllocCallback)(void *p_ctx, size_t p_bytes);

static uint8_t *png_vec_alloc_cb(void *p_ctx, size_t p_bytes) {
	Vector<uint8_t> *vec = static_cast<Vector<uint8_t> *>(p_ctx);
	if (p_bytes > size_t(INT64_MAX) || vec->resize(int64_t(p_bytes)) != OK) {
		return nullptr;
	}
	return vec->ptrw();
}

// Reads a 16-bit PNG directly into the caller-owned buffer via p_alloc_cb without libpng
// simplified API alpha premultiplication or sRGB/gamma mangling.
// Uses plain heap/POD pointers across setjmp so no non-trivial C++ objects cross longjmp.
// Returns ERR_SKIP when the PNG is not 16-bit per channel (caller uses stock simplified API).
static Error read_raw_16bit_png(const uint8_t *p_source, size_t p_size, PngAllocCallback p_alloc_cb, void *p_alloc_ctx, uint32_t &r_width, uint32_t &r_height, Image::Format &r_format) {
	r_width = 0;
	r_height = 0;
	r_format = Image::FORMAT_L8;

	if (!p_source || p_size < 8 || png_sig_cmp(p_source, 0, 8) != 0) {
		return ERR_FILE_CORRUPT;
	}

	png_structp png_ptr = png_create_read_struct(PNG_LIBPNG_VER_STRING, nullptr, png_silent_error_cb, png_silent_warning_cb);
	if (!png_ptr) {
		return ERR_OUT_OF_MEMORY;
	}
	png_infop info_ptr = png_create_info_struct(png_ptr);
	if (!info_ptr) {
		png_destroy_read_struct(&png_ptr, nullptr, nullptr);
		return ERR_OUT_OF_MEMORY;
	}

	png_bytep *volatile row_ptrs = nullptr;

	if (setjmp(png_jmpbuf(png_ptr))) {
		if (row_ptrs) {
			memfree(row_ptrs);
		}
		png_destroy_read_struct(&png_ptr, &info_ptr, nullptr);
		return ERR_FILE_CORRUPT;
	}

	PngMemReader reader{ p_source, p_size, 0 };
	png_set_read_fn(png_ptr, &reader, png_mem_read_cb);
	png_read_info(png_ptr, info_ptr);

	const png_byte bit_depth = png_get_bit_depth(png_ptr, info_ptr);
	png_byte color_type = png_get_color_type(png_ptr, info_ptr);
	if (bit_depth != 16 || color_type == PNG_COLOR_TYPE_PALETTE) {
		png_destroy_read_struct(&png_ptr, &info_ptr, nullptr);
		return ERR_SKIP;
	}

	if (png_get_valid(png_ptr, info_ptr, PNG_INFO_tRNS)) {
		png_set_tRNS_to_alpha(png_ptr);
		if (color_type == PNG_COLOR_TYPE_GRAY) {
			color_type = PNG_COLOR_TYPE_GRAY_ALPHA;
		} else if (color_type == PNG_COLOR_TYPE_RGB) {
			color_type = PNG_COLOR_TYPE_RGB_ALPHA;
		}
	}

	Image::Format dest_format = Image::FORMAT_L8;
	size_t expected_bpp = 0;
	switch (color_type) {
		case PNG_COLOR_TYPE_GRAY:
			dest_format = Image::FORMAT_R16;
			expected_bpp = 2;
			break;
		case PNG_COLOR_TYPE_GRAY_ALPHA:
			// Image::FORMAT_RG16 swizzles to (R, G, 0, 1) with no alpha channel; expand to RGBA16 (L, L, L, A).
			png_set_gray_to_rgb(png_ptr);
			dest_format = Image::FORMAT_RGBA16;
			expected_bpp = 8;
			break;
		case PNG_COLOR_TYPE_RGB:
			dest_format = Image::FORMAT_RGB16;
			expected_bpp = 6;
			break;
		case PNG_COLOR_TYPE_RGB_ALPHA:
			dest_format = Image::FORMAT_RGBA16;
			expected_bpp = 8;
			break;
		default:
			png_destroy_read_struct(&png_ptr, &info_ptr, nullptr);
			return ERR_UNAVAILABLE;
	}

	const png_uint_32 width = png_get_image_width(png_ptr, info_ptr);
	const png_uint_32 height = png_get_image_height(png_ptr, info_ptr);
	if (width == 0 || height == 0 || width > Image::MAX_WIDTH || height > Image::MAX_HEIGHT || uint64_t(width) * uint64_t(height) > uint64_t(Image::MAX_PIXELS)) {
		png_destroy_read_struct(&png_ptr, &info_ptr, nullptr);
		return ERR_FILE_CORRUPT;
	}

	const uint16_t endian_probe = 1;
	if (*reinterpret_cast<const uint8_t *>(&endian_probe) == 1) {
		png_set_swap(png_ptr);
	}
	(void)png_set_interlace_handling(png_ptr);
	png_read_update_info(png_ptr, info_ptr);

	const size_t row_bytes = png_get_rowbytes(png_ptr, info_ptr);
	if (size_t(width) > SIZE_MAX / expected_bpp || row_bytes != size_t(width) * expected_bpp) {
		png_destroy_read_struct(&png_ptr, &info_ptr, nullptr);
		return ERR_FILE_CORRUPT;
	}
	if (row_bytes == 0 || size_t(height) > SIZE_MAX / row_bytes || size_t(height) > SIZE_MAX / sizeof(png_bytep)) {
		png_destroy_read_struct(&png_ptr, &info_ptr, nullptr);
		return ERR_OUT_OF_MEMORY;
	}
	const size_t total_bytes = row_bytes * size_t(height);

	uint8_t *dest = p_alloc_cb(p_alloc_ctx, total_bytes);
	row_ptrs = static_cast<png_bytep *>(memalloc(size_t(height) * sizeof(png_bytep)));
	if (!dest || !row_ptrs) {
		if (row_ptrs) {
			memfree(row_ptrs);
		}
		png_destroy_read_struct(&png_ptr, &info_ptr, nullptr);
		return ERR_OUT_OF_MEMORY;
	}

	for (png_uint_32 y = 0; y < height; y++) {
		row_ptrs[y] = dest + size_t(y) * row_bytes;
	}
	png_read_image(png_ptr, row_ptrs);
	png_read_end(png_ptr, nullptr);

	memfree(row_ptrs);
	row_ptrs = nullptr;
	png_destroy_read_struct(&png_ptr, &info_ptr, nullptr);

	r_width = width;
	r_height = height;
	r_format = dest_format;
	return OK;
}

} // namespace

// Print any warnings.
// On error, set explain and return true.
// Call should be wrapped in ERR_FAIL_COND
static bool check_error(const png_image &image) {
	const png_uint_32 failed = PNG_IMAGE_FAILED(image);
	if (failed & PNG_IMAGE_ERROR) {
		return true;
	} else if (failed) {
#ifdef TOOLS_ENABLED
		// suppress this warning, to avoid log spam when opening assetlib
		const static char *const noisy = "iCCP: known incorrect sRGB profile";
		const Engine *const eng = Engine::get_singleton();
		if (eng && eng->is_editor_hint() && !strcmp(image.message, noisy)) {
			return false;
		}
#endif
		WARN_PRINT(image.message);
	}
	return false;
}

Error png_to_image(const uint8_t *p_source, size_t p_size, bool p_force_linear, Ref<Image> p_image, bool p_preserve_16bit) {
	if (p_preserve_16bit) {
		Vector<uint8_t> buffer;
		uint32_t w = 0;
		uint32_t h = 0;
		Image::Format fmt = Image::FORMAT_L8;
		const Error raw_err = read_raw_16bit_png(p_source, p_size, png_vec_alloc_cb, &buffer, w, h, fmt);
		if (raw_err == OK) {
			p_image->set_data(int(w), int(h), false, fmt, buffer);
			if (p_image->is_empty()) {
				return ERR_FILE_CORRUPT;
			}
			return OK;
		}
		if (raw_err != ERR_SKIP) {
			buffer.clear();
			return raw_err;
		}
	}

	png_image png_img;
	memset(&png_img, 0, sizeof(png_img));
	png_img.version = PNG_IMAGE_VERSION;

	// fetch image properties
	int success = png_image_begin_read_from_memory(&png_img, p_source, p_size);
	ERR_FAIL_COND_V_MSG(check_error(png_img), ERR_FILE_CORRUPT, png_img.message);
	ERR_FAIL_COND_V(!success, ERR_FILE_CORRUPT);

	// flags to be masked out of input format to give target format
	const png_uint_32 format_mask = ~(
			// convert component order to RGBA
			PNG_FORMAT_FLAG_BGR | PNG_FORMAT_FLAG_AFIRST
			// convert 16 bit components to 8 bit
			| PNG_FORMAT_FLAG_LINEAR
			// convert indexed image to direct color
			| PNG_FORMAT_FLAG_COLORMAP);

	png_img.format &= format_mask;

	Image::Format dest_format;
	switch (png_img.format) {
		case PNG_FORMAT_GRAY:
			dest_format = Image::FORMAT_L8;
			break;
		case PNG_FORMAT_GA:
			dest_format = Image::FORMAT_LA8;
			break;
		case PNG_FORMAT_RGB:
			dest_format = Image::FORMAT_RGB8;
			break;
		case PNG_FORMAT_RGBA:
			dest_format = Image::FORMAT_RGBA8;
			break;
		default:
			png_image_free(&png_img); // only required when we return before finish_read
			ERR_PRINT("Unsupported png format.");
			return ERR_UNAVAILABLE;
	}

	if (!p_force_linear) {
		// assume 16 bit pngs without sRGB or gAMA chunks are in sRGB format
		png_img.flags |= PNG_IMAGE_FLAG_16BIT_sRGB;
	}

	const png_uint_32 stride = PNG_IMAGE_ROW_STRIDE(png_img);
	Vector<uint8_t> buffer;
	Error err = buffer.resize(PNG_IMAGE_BUFFER_SIZE(png_img, stride));
	if (err) {
		png_image_free(&png_img); // only required when we return before finish_read
		return err;
	}
	uint8_t *writer = buffer.ptrw();

	// read image data to buffer and release libpng resources
	success = png_image_finish_read(&png_img, nullptr, writer, stride, nullptr);
	ERR_FAIL_COND_V_MSG(check_error(png_img), ERR_FILE_CORRUPT, png_img.message);
	ERR_FAIL_COND_V(!success, ERR_FILE_CORRUPT);

	//print_line("png width: "+itos(png_img.width)+" height: "+itos(png_img.height));
	p_image->set_data(png_img.width, png_img.height, false, dest_format, buffer);

	return OK;
}

Error image_to_png(const Ref<Image> &p_image, Vector<uint8_t> &p_buffer, bool p_fast) {
	Ref<Image> source_image = p_image->duplicate();

	if (source_image->is_compressed()) {
		source_image->decompress();
	}

	ERR_FAIL_COND_V(source_image->is_compressed(), FAILED);

	png_image png_img;
	memset(&png_img, 0, sizeof(png_img));
	png_img.version = PNG_IMAGE_VERSION;
	png_img.width = source_image->get_width();
	png_img.height = source_image->get_height();
	if (p_fast) {
		png_img.flags = PNG_IMAGE_FLAG_FAST;
	}

	switch (source_image->get_format()) {
		case Image::FORMAT_L8:
			png_img.format = PNG_FORMAT_GRAY;
			break;
		case Image::FORMAT_LA8:
			png_img.format = PNG_FORMAT_GA;
			break;
		case Image::FORMAT_RGB8:
			png_img.format = PNG_FORMAT_RGB;
			break;
		case Image::FORMAT_RGBA8:
			png_img.format = PNG_FORMAT_RGBA;
			break;
		default:
			if (source_image->detect_alpha() != Image::ALPHA_NONE) {
				source_image->convert(Image::FORMAT_RGBA8);
				png_img.format = PNG_FORMAT_RGBA;
			} else {
				source_image->convert(Image::FORMAT_RGB8);
				png_img.format = PNG_FORMAT_RGB;
			}
	}

	const Vector<uint8_t> image_data = source_image->get_data();
	const uint8_t *reader = image_data.ptr();

	// we may be passed a buffer with existing content we're expected to append to
	const int buffer_offset = p_buffer.size();

	const size_t png_size_estimate = PNG_IMAGE_PNG_SIZE_MAX(png_img);

	// try with estimated size
	size_t compressed_size = png_size_estimate;
	int success = 0;
	{ // scope writer lifetime
		Error err = p_buffer.resize(buffer_offset + png_size_estimate);
		ERR_FAIL_COND_V(err, err);

		uint8_t *writer = p_buffer.ptrw();
		success = png_image_write_to_memory(&png_img, &writer[buffer_offset],
				&compressed_size, 0, reader, 0, nullptr);
		ERR_FAIL_COND_V_MSG(check_error(png_img), FAILED, png_img.message);
	}
	if (!success) {
		// buffer was big enough, must be some other error
		ERR_FAIL_COND_V(compressed_size <= png_size_estimate, FAILED);

		// write failed due to buffer size, resize and retry
		Error err = p_buffer.resize(buffer_offset + compressed_size);
		ERR_FAIL_COND_V(err, err);

		uint8_t *writer = p_buffer.ptrw();
		success = png_image_write_to_memory(&png_img, &writer[buffer_offset],
				&compressed_size, 0, reader, 0, nullptr);
		ERR_FAIL_COND_V_MSG(check_error(png_img), FAILED, png_img.message);
		ERR_FAIL_COND_V(!success, FAILED);
	}

	// trim buffer size to content
	Error err = p_buffer.resize(buffer_offset + compressed_size);
	ERR_FAIL_COND_V(err, err);

	return OK;
}
} // namespace PNGDriverCommon
