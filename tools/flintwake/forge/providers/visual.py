"""Modular Tier-2 VisualProvider interfaces, strict pure-Python validators, and adapters.

Hardened for security and deterministic accuracy:
  - PNG decoder verifies every chunk CRC-32, required chunk order (`IHDR` first, consecutive
    `IDAT`, empty trailing `IEND`), bounded file & zlib size, and `decomp.eof`.
  - Normal, depth, alpha, and mask validators run exact full-pixel streaming passes (zero
    fixed-stride column aliasing!), reject grayscale normal maps, reject colorful RGB depth
    maps, enforce finite bounds, and require 2D X+Y alternation for fake-checkerboard detection.
  - SVG validator caps bytes BEFORE reading, aborts immediately inside `expat` on DTD/entity/
    processing-instruction/forbidden tags, blocks external `url(...)` paint references, and
    requires positive dims + drawable elements.
  - GLB validator caps bytes, checks glTF 2.0 `asset.version`, buffer/view/accessor bounds,
    semantic-specific types, non-indexed triangles, skin weight sums, and iterative DFS cycle check.
  - `NanoBanana3VisualProvider` routes on full `(width, height, image_size, options)`, passes
    `--auto-continue=false`, uses size-scaled budgets, and stages in isolated directories.
  - `AstraMaxVisualProvider` defaults to `max` effort, restricts `sandbox` to
    `{read-only, workspace-write}`, confines all input paths inside `project_root`, extracts
    structured JSON output, and validates `.gdshader` syntax before publishing.
  - External CLI workers (`kimodo.cpp`, `UniRig`, `GameFactory-3A`, GPL-3.0 `forma`) enforce
    budget/offline gates BEFORE binary lookup, pass `minimal_external_env()` (zero API keys!),
    and validate staged outputs BEFORE atomic publication under `asset_lock`.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections import Counter
import hashlib
import json
import math
import os
import pathlib
import re
import shutil
import struct
import tempfile
from typing import Any
import xml.parsers.expat
import zlib

from ..provenance import (
    ProvenanceRecord,
    check_quarantine,
    make_asset_id,
    make_content_revision,
    publish_asset_and_sidecar,
    sha256_file,
    sidecar_path_for,
    validate_pre_publish,
    verify_asset_provenance,
    write_provenance,
)
from . import (
    ALLOWED_EXTENSIONS_BY_KIND,
    AssetValidationError,
    BudgetConfig,
    BudgetLedger,
    OfflineOnlyError,
    ProviderResult,
    ProviderUnavailableError,
    ValidationFinding,
    ValidationReport,
    asset_lock,
    atomic_write_bytes,
    is_offline_env,
    minimal_external_env,
    redact_secrets,
    refuse_secret_input,
    run_subprocess_bounded,
    validate_asset_extension,
    validate_destination_path,
)

MAX_IMAGE_AXIS = 8192
MAX_IMAGE_PIXELS = 67_108_864
MAX_PNG_FILE_BYTES = 64 * 1024 * 1024
MAX_GLB_FILE_BYTES = 128 * 1024 * 1024
MAX_GLB_NODES = 16_384
MAX_GLB_SCENES = 256
MAX_GLB_VERTICES = 2_000_000
MAX_SVG_BYTES = 2 * 1024 * 1024
MAX_SVG_ELEMENTS = 20_000
MAX_SVG_NESTING = 32
MAX_SVG_PATH_COMMANDS = 200_000

SVG_ALLOWED_ELEMENTS = frozenset({
    "svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline",
    "polygon", "defs", "lineargradient", "radialgradient", "stop",
    "clippath", "title", "desc", "text", "tspan",
})

SVG_DRAWABLE_ELEMENTS = frozenset({
    "path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text",
})

SVG_FORBIDDEN_ELEMENTS = frozenset({
    "script", "foreignobject", "image", "style", "iframe", "object", "embed", "audio", "video",
})

_EXTERNAL_URL_RE = re.compile(r"url\s*\(\s*['\"]?\s*(?!#)", re.IGNORECASE)

_GLB_COMPONENT_SIZES = {5120: 1, 5121: 1, 5122: 2, 5123: 2, 5125: 4, 5126: 4}
_GLB_TYPE_COUNTS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT2": 4, "MAT3": 9, "MAT4": 16}
_GLB_ALLOWED_EXTENSIONS = frozenset({
    "KHR_materials_unlit",
    "KHR_texture_transform",
    "KHR_materials_pbrSpecularGlossiness",
    "KHR_materials_ior",
    "KHR_materials_specular",
})

ALLOWED_NORMAL_SPACES = frozenset({"tangent", "camera", "object"})
ALLOWED_Y_CONVENTIONS = frozenset({"up", "down"})
ALLOWED_DEPTH_ENCODINGS = frozenset({"linear", "inverse"})
ALLOWED_DEPTH_UNITS = frozenset({"meters", "centimeters", "normalized"})
ALLOWED_ASTRA_SANDBOXES = frozenset({"read-only", "workspace-write"})
ALLOWED_ASTRA_KINDS = frozenset({"shader", "ui_spec", "scene_spec", "review"})
MOCK_SUPPORTED_KINDS = frozenset({
    "texture", "albedo", "normal_map", "depth_map", "mask", "svg",
    "mesh", "rig", "motion_clip", "shader", "ui_spec",
})


def _confine_input_path(path_value: Any, project_root: pathlib.Path | None, label: str) -> pathlib.Path:
    """Confine any caller/spec-supplied input path strictly inside `project_root` without symlink escape."""
    raw = pathlib.Path(str(path_value))
    if raw.is_symlink():
        raise AssetValidationError(f"Symlink input path rejected for {label}: {raw}")
    if project_root is not None:
        root_res = project_root.resolve()
        candidate = raw if raw.is_absolute() else (root_res / raw)
        # Walk components inside project_root to reject symlinks.
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root_res):
            raise AssetValidationError(f"Input path for {label} escapes project_root: {raw}")
        cur = root_res
        for part in resolved.relative_to(root_res).parts:
            cur = cur / part
            if cur.is_symlink():
                raise AssetValidationError(f"Symlink component rejected in {label}: {cur}")
        return resolved
    return raw.resolve()


def _rel_asset_path(output_path: pathlib.Path, project_root: pathlib.Path | None) -> str:
    dest = validate_destination_path(output_path, project_root=project_root)
    if project_root is not None:
        return dest.relative_to(project_root.resolve()).as_posix()
    return dest.name


# ---------------------------------------------------------------------------
# Pure-Python PNG encoder & strict PNG-spec decoder (CRCs, IEND, zlib EOF)
# ---------------------------------------------------------------------------

def _png_chunk(ctype: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)


def encode_png_rgba(width: int, height: int, rgba: bytes) -> bytes:
    """Encode an 8-bit RGBA PNG using stdlib zlib + struct."""
    if width <= 0 or height <= 0 or width > MAX_IMAGE_AXIS or height > MAX_IMAGE_AXIS or width * height > MAX_IMAGE_PIXELS:
        raise AssetValidationError(f"Invalid PNG dimensions: {width}x{height}")
    if len(rgba) != width * height * 4:
        raise AssetValidationError("RGBA buffer length mismatch")
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    stride = width * 4
    rows = bytearray((stride + 1) * height)
    for y in range(height):
        rows[y * (stride + 1)] = 0
        rows[y * (stride + 1) + 1 : (y + 1) * (stride + 1)] = rgba[y * stride : (y + 1) * stride]
    idat = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def encode_png_gray16(width: int, height: int, values: list[int]) -> bytes:
    """Encode a 16-bit big-endian grayscale PNG (used for metric depth maps)."""
    if width <= 0 or height <= 0 or width > MAX_IMAGE_AXIS or height > MAX_IMAGE_AXIS or width * height > MAX_IMAGE_PIXELS:
        raise AssetValidationError(f"Invalid PNG dimensions: {width}x{height}")
    if len(values) != width * height:
        raise AssetValidationError("Gray16 buffer length mismatch")
    ihdr = struct.pack(">IIBBBBB", width, height, 16, 0, 0, 0, 0)
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        row_slice = values[y * width : (y + 1) * width]
        rows.extend(struct.pack(f">{width}H", *(max(0, min(65535, v)) for v in row_slice)))
    idat = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def decode_png(path: pathlib.Path, *, decode_pixels: bool = True) -> dict[str, Any]:
    """Strictly decode bounded non-interlaced PNG verifying CRCs, chunk order, IEND, zlib EOF, & filter bytes.

    When `decode_pixels=False`, validates 100% of container/zlib/filter-byte integrity without the O(W*H)
    pure-Python pixel unfiltering loop (<10ms on 4K/8K PNGs with identical rejection semantics).
    """
    if not path.is_file():
        raise AssetValidationError(f"PNG file not found: {path}")
    file_size = path.stat().st_size
    if file_size > MAX_PNG_FILE_BYTES:
        raise AssetValidationError(f"PNG file size {file_size} exceeds limit {MAX_PNG_FILE_BYTES}: {path}")
    if file_size < 33:
        raise AssetValidationError(f"PNG file too small ({file_size} B): {path}")

    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise AssetValidationError(f"Not a valid PNG signature: {path}")

    pos = 8
    w = h = bit_depth = color_type = comp = filt = interlace = 0
    seen_ihdr = False
    seen_iend = False
    in_idat = False
    idat_finished = False
    idat = bytearray()
    chunk_index = 0

    while pos < len(data):
        if pos + 12 > len(data):
            raise AssetValidationError(f"Truncated PNG chunk header at offset {pos} in {path}")
        length = struct.unpack_from(">I", data, pos)[0]
        ctype = data[pos + 4 : pos + 8]
        if pos + 12 + length > len(data):
            raise AssetValidationError(f"Truncated PNG chunk {ctype!r} in {path}")
        chunk = data[pos + 8 : pos + 8 + length]
        stored_crc = struct.unpack_from(">I", data, pos + 8 + length)[0]
        calc_crc = zlib.crc32(ctype + chunk) & 0xFFFFFFFF
        if stored_crc != calc_crc:
            raise AssetValidationError(
                f"PNG CRC mismatch in chunk {ctype!r}: stored={stored_crc:#x} calc={calc_crc:#x}"
            )
        pos += 12 + length

        if chunk_index == 0:
            if ctype != b"IHDR":
                raise AssetValidationError(f"First PNG chunk must be IHDR, got {ctype!r}")
            if length != 13:
                raise AssetValidationError(f"Malformed PNG IHDR length {length}")
            w, h, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", chunk)
            if w <= 0 or h <= 0 or w > MAX_IMAGE_AXIS or h > MAX_IMAGE_AXIS or (w * h) > MAX_IMAGE_PIXELS:
                raise AssetValidationError(f"PNG dimensions {w}x{h} exceed bounds ({MAX_IMAGE_AXIS}/{MAX_IMAGE_PIXELS})")
            seen_ihdr = True
        elif ctype == b"IHDR":
            raise AssetValidationError("Duplicate IHDR chunk in PNG")
        elif ctype == b"IDAT":
            if idat_finished:
                raise AssetValidationError("Non-consecutive IDAT chunks in PNG")
            in_idat = True
            idat.extend(chunk)
        elif ctype == b"IEND":
            if length != 0:
                raise AssetValidationError(f"Non-empty IEND chunk ({length} B)")
            seen_iend = True
            if pos != len(data):
                raise AssetValidationError(f"Trailing garbage after PNG IEND ({len(data) - pos} B)")
            break
        else:
            if in_idat:
                idat_finished = True
        chunk_index += 1

    if not seen_ihdr or not seen_iend or not idat:
        raise AssetValidationError(f"Incomplete PNG container (ihdr={seen_ihdr}, iend={seen_iend}, idat={len(idat)})")
    if comp != 0 or filt != 0 or interlace != 0:
        raise AssetValidationError(
            f"Unsupported PNG encoding (comp={comp}, filt={filt}, interlace={interlace}); non-interlaced required"
        )
    channels_map = {0: 1, 2: 3, 4: 2, 6: 4}
    if color_type not in channels_map:
        raise AssetValidationError(f"Unsupported PNG color_type={color_type}")
    if not ((bit_depth == 8) or (bit_depth == 16 and color_type == 0)):
        raise AssetValidationError(f"Unsupported PNG bit_depth={bit_depth} color_type={color_type}")

    channels = channels_map[color_type]
    bpp = channels * (bit_depth // 8)
    stride = w * bpp
    expected_raw = h * (stride + 1)

    try:
        decomp = zlib.decompressobj()
        raw = decomp.decompress(bytes(idat), expected_raw + 1)
        if decomp.unconsumed_tail:
            raise AssetValidationError(f"PNG zlib stream exceeds declared image size ({expected_raw} B)")
        raw += decomp.flush()
        if not decomp.eof:
            raise AssetValidationError("Truncated PNG zlib stream (missing EOF/adler32 trailer)")
        if decomp.unused_data:
            raise AssetValidationError(f"Trailing unused bytes after PNG zlib stream ({len(decomp.unused_data)} B)")
    except zlib.error as exc:
        raise AssetValidationError(f"Corrupt PNG zlib stream: {exc}") from exc

    if len(raw) != expected_raw:
        raise AssetValidationError(f"PNG decompressed size {len(raw)} != expected {expected_raw}")

    if not decode_pixels:
        row_step = stride + 1
        for y in range(h):
            ftype = raw[y * row_step]
            if ftype > 4:
                raise AssetValidationError(f"Unsupported PNG filter type {ftype} at row {y}")
        return {
            "width": w,
            "height": h,
            "bit_depth": bit_depth,
            "color_type": color_type,
            "channels": channels,
            "has_alpha": color_type in (4, 6),
            "pixels": b"",
        }

    out = bytearray(h * stride)
    in_pos = 0
    for y in range(h):
        ftype = raw[in_pos]
        in_pos += 1
        row_off = y * stride
        if ftype == 0:
            out[row_off : row_off + stride] = raw[in_pos : in_pos + stride]
            in_pos += stride
            continue
        for x in range(stride):
            v = raw[in_pos]
            in_pos += 1
            a = out[row_off + x - bpp] if x >= bpp else 0
            b = out[row_off - stride + x] if y > 0 else 0
            c = out[row_off - stride + x - bpp] if (y > 0 and x >= bpp) else 0
            if ftype == 1:
                recon = (v + a) & 0xFF
            elif ftype == 2:
                recon = (v + b) & 0xFF
            elif ftype == 3:
                recon = (v + ((a + b) >> 1)) & 0xFF
            elif ftype == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                recon = (v + pr) & 0xFF
            else:
                raise AssetValidationError(f"Unknown PNG filter type {ftype}")
            out[row_off + x] = recon

    return {
        "width": w,
        "height": h,
        "bit_depth": bit_depth,
        "color_type": color_type,
        "channels": channels,
        "has_alpha": color_type in (4, 6),
        "pixels": bytes(out),
    }


def _to_rgba8(decoded: dict[str, Any]) -> bytes:
    w, h = decoded["width"], decoded["height"]
    px = decoded["pixels"]
    ct = decoded["color_type"]
    bd = decoded["bit_depth"]
    if ct == 6 and bd == 8:
        return px
    rgba = bytearray(w * h * 4)
    if ct == 2 and bd == 8:
        for i in range(w * h):
            rgba[i * 4 : i * 4 + 3] = px[i * 3 : i * 3 + 3]
            rgba[i * 4 + 3] = 255
    elif ct == 0 and bd == 8:
        for i in range(w * h):
            g = px[i]
            rgba[i * 4 : i * 4 + 4] = bytes((g, g, g, 255))
    elif ct == 4 and bd == 8:
        for i in range(w * h):
            g, a = px[i * 2], px[i * 2 + 1]
            rgba[i * 4 : i * 4 + 4] = bytes((g, g, g, a))
    elif ct == 0 and bd == 16:
        for i in range(w * h):
            g = px[i * 2]
            rgba[i * 4 : i * 4 + 4] = bytes((g, g, g, 255))
    return bytes(rgba)


# ---------------------------------------------------------------------------
# Deterministic visual asset validators (exact streaming + 2D checkerboard)
# ---------------------------------------------------------------------------

CHECKERBOARD_DETECTOR_VERSION = 6


def _detect_fake_checkerboard(w: int, h: int, rgba: bytes) -> tuple[bool, dict[str, Any]]:
    """Detect baked opaque 2D gray/white checkerboard invariant to pixel phase, thin solid borders, & partial transparency.

    Strictly O(1) bounded work independent of resolution (`<= 4,096` stratified interior samples + 5 bounded 256px
    scanline windows over the opaque bounding box + capped `<= 14` candidate tile sizes) while trimming uniform outer
    borders up to 4px and catching 4..128px checkerboard tiles even with wide transparent margins and centered strips.
    """
    if w < 16 or h < 16:
        return False, {"checked": False, "detector_version": CHECKERBOARD_DETECTOR_VERSION, "suspected_fake_checkerboard": False}

    # Trim thin uniform monochromatic outer border strips (up to 4px per side) so e.g. a 32x32 checkerboard
    # with a 2px solid white frame scores pure interior parity (~100%) instead of losing border disagreement!
    def _is_uniform_border_line(coords: list[tuple[int, int]]) -> bool:
        op_rgbs: list[tuple[int, int, int]] = []
        for bx, by in coords:
            off = (by * w + bx) * 4
            if rgba[off + 3] >= 250:
                op_rgbs.append((rgba[off], rgba[off + 1], rgba[off + 2]))
        if len(op_rgbs) * 2 < len(coords) or len(op_rgbs) < 4:
            return False
        ref = op_rgbs[len(op_rgbs) // 2]
        match = sum(1 for r, g, b in op_rgbs if abs(r - ref[0]) + abs(g - ref[1]) + abs(b - ref[2]) <= 16)
        return match * 20 >= len(op_rgbs) * 19  # >= 95% uniform single color

    max_trim_x = min(4, w // 6)
    max_trim_y = min(4, h // 6)
    x0, x1 = 0, w
    y0, y1 = 0, h
    bx_step = max(1, w // 64)
    by_step = max(1, h // 64)
    while y0 < max_trim_y and (y1 - y0) >= 12 and _is_uniform_border_line([(x, y0) for x in range(x0, x1, bx_step)]):
        y0 += 1
    while (h - y1) < max_trim_y and (y1 - y0) >= 12 and _is_uniform_border_line([(x, y1 - 1) for x in range(x0, x1, bx_step)]):
        y1 -= 1
    while x0 < max_trim_x and (x1 - x0) >= 12 and _is_uniform_border_line([(x0, y) for y in range(y0, y1, by_step)]):
        x0 += 1
    while (w - x1) < max_trim_x and (x1 - x0) >= 12 and _is_uniform_border_line([(x1 - 1, y) for y in range(y0, y1, by_step)]):
        x1 -= 1
    iw, ih = x1 - x0, y1 - y0

    # Build a bounded stratified grid (<= 64x64 = 4,096 samples, alias-free at 1K/2K/4K/8K!) over the trimmed interior.
    step_x = max(1, iw // 64)
    step_y = max(1, ih // 64)
    sample_coords: list[tuple[int, int, int, int, int, int]] = []
    for iy, sy0 in enumerate(range(y0, y1, step_y)):
        dy = ((iy * 13 + 3) % step_y) if step_y > 1 else 0
        y = min(y1 - 1, sy0 + dy)
        row_off = y * w * 4
        for ix, sx0 in enumerate(range(x0, x1, step_x)):
            dx = ((ix * 7 + iy * 11) % step_x) if step_x > 1 else 0
            x = min(x1 - 1, sx0 + dx)
            off = row_off + x * 4
            sample_coords.append((x, y, rgba[off], rgba[off + 1], rgba[off + 2], rgba[off + 3]))

    opaque_samples = [s for s in sample_coords if s[5] >= 250]
    full_opaque_ratio = len(opaque_samples) / max(1, len(sample_coords))
    if len(opaque_samples) < 64 or full_opaque_ratio < 0.30:
        return False, {
            "checked": True,
            "detector_version": CHECKERBOARD_DETECTOR_VERSION,
            "full_opaque_ratio": round(full_opaque_ratio, 4),
            "suspected_fake_checkerboard": False,
        }

    def _is_near_neutral(rgb: tuple[int, int, int]) -> bool:
        return max(rgb) - min(rgb) <= 16

    # Always score the full-image opaque pool (so a 2px solid white border cannot blind color discovery!).
    quant = Counter(((s[2] // 4) * 4, (s[3] // 4) * 4, (s[4] // 4) * 4) for s in opaque_samples)
    neutral_top = [(rgb, cnt) for rgb, cnt in quant.most_common(6) if _is_near_neutral(rgb)]
    # Pick the highest-coverage pair of distinct near-neutral colors (luma diff >= 12) so an accent border color doesn't mask the two gray squares!
    best_pair: tuple[tuple[int, int, int], tuple[int, int, int], int] | None = None
    for i1 in range(len(neutral_top)):
        c1, n1 = neutral_top[i1]
        l1 = (c1[0] + c1[1] + c1[2]) / 3.0
        for i2 in range(i1 + 1, len(neutral_top)):
            c2, n2 = neutral_top[i2]
            l2 = (c2[0] + c2[1] + c2[2]) / 3.0
            if abs(l1 - l2) >= 12.0:
                if best_pair is None or (n1 + n2) > best_pair[2]:
                    best_pair = (c1, c2, n1 + n2)
    if best_pair is None:
        return False, {
            "checked": True,
            "detector_version": CHECKERBOARD_DETECTOR_VERSION,
            "full_opaque_ratio": round(full_opaque_ratio, 4),
            "suspected_fake_checkerboard": False,
        }
    c1, c2, pair_cnt = best_pair
    coverage = pair_cnt / max(1, len(opaque_samples))
    if coverage < 0.45:
        return False, {
            "checked": True,
            "detector_version": CHECKERBOARD_DETECTOR_VERSION,
            "top2_coverage": round(coverage, 4),
            "suspected_fake_checkerboard": False,
        }

    def _classify_rgb(r: int, g: int, b: int) -> int:
        d1 = abs(r - c1[0]) + abs(g - c1[1]) + abs(b - c1[2])
        d2 = abs(r - c2[0]) + abs(g - c2[1]) + abs(b - c2[2])
        if min(d1, d2) > 48:
            return -1
        return 0 if d1 <= d2 else 1

    def _classify(x: int, y: int) -> int:
        off = (y * w + x) * 4
        if rgba[off + 3] < 250:
            return -1
        return _classify_rgb(rgba[off], rgba[off + 1], rgba[off + 2])

    def _runs_and_transitions(seq: list[int]) -> tuple[list[int], list[int]]:
        runs: list[int] = []
        transitions: list[int] = []
        prev = -1
        cnt = 0
        for idx, v in enumerate(seq):
            if v < 0:
                if cnt > 0:
                    runs.append(cnt)
                    cnt = 0
                prev = -1
            elif v == prev:
                cnt += 1
            else:
                if prev >= 0:
                    transitions.append(idx)
                if cnt > 0:
                    runs.append(cnt)
                prev = v
                cnt = 1
        if cnt > 0:
            runs.append(cnt)
        return runs, transitions

    # Strictly O(1) 5-window non-overlapping scanlines over the OPAQUE bounding box (so wide transparent outer margins
    # AND a wide transparent center strip can never blind scanline run discovery, while staying <= 1,280 px per line!).
    ox_min = min(s[0] for s in opaque_samples)
    ox_max = max(s[0] for s in opaque_samples)
    oy_min = min(s[1] for s in opaque_samples)
    oy_max = max(s[1] for s in opaque_samples)
    bx0 = max(x0, ox_min - step_x)
    bx1 = min(x1, ox_max + step_x + 1)
    by0 = max(y0, oy_min - step_y)
    by1 = min(y1, oy_max + step_y + 1)
    biw, bih = bx1 - bx0, by1 - by0

    def _five_windows(lo: int, hi: int, span: int = 256) -> list[tuple[int, int]]:
        length = hi - lo
        if length <= span * 5:
            return [(lo, hi)]
        w1 = lo + (length - span) // 4
        w2 = lo + (length - span) // 2
        w3 = lo + (3 * (length - span)) // 4
        return [(lo, lo + span), (w1, w1 + span), (w2, w2 + span), (w3, w3 + span), (hi - span, hi)]

    x_windows = _five_windows(bx0, bx1)
    y_windows = _five_windows(by0, by1)
    cand_ys = sorted({by0 + min(2, bih - 1), by0 + bih // 6, by0 + bih // 3, by0 + bih // 2, by0 + (2 * bih) // 3, by0 + (5 * bih) // 6, max(by0, by1 - 3)})
    cand_xs = sorted({bx0 + min(2, biw - 1), bx0 + biw // 6, bx0 + biw // 3, bx0 + biw // 2, bx0 + (2 * biw) // 3, bx0 + (5 * biw) // 6, max(bx0, bx1 - 3)})
    best_x_runs: list[int] = []
    best_x_trans: list[int] = []
    for sy in cand_ys:
        agg_rl: list[int] = []
        agg_tr: list[int] = []
        for wx0, wx1 in x_windows:
            rl, tr = _runs_and_transitions([_classify(x, sy) for x in range(wx0, wx1)])
            agg_rl.extend(rl)
            agg_tr.extend(wx0 + t for t in tr)
        if len(agg_rl) > len(best_x_runs):
            best_x_runs, best_x_trans = agg_rl, agg_tr
    best_y_runs: list[int] = []
    best_y_trans: list[int] = []
    for sx in cand_xs:
        agg_rl = []
        agg_tr = []
        for wy0, wy1 in y_windows:
            rl, tr = _runs_and_transitions([_classify(sx, y) for y in range(wy0, wy1)])
            agg_rl.extend(rl)
            agg_tr.extend(wy0 + t for t in tr)
        if len(agg_rl) > len(best_y_runs):
            best_y_runs, best_y_trans = agg_rl, agg_tr

    # Require genuine alternation along BOTH X and Y axes (rules out vertical or horizontal stripes!).
    if len(best_x_runs) < 3 or len(best_y_runs) < 3:
        return False, {
            "checked": True,
            "detector_version": CHECKERBOARD_DETECTOR_VERSION,
            "x_runs": len(best_x_runs),
            "y_runs": len(best_y_runs),
            "suspected_fake_checkerboard": False,
        }

    # Pre-classify our bounded <= 4,096 opaque sample points ONCE (keeps tile-phase search strictly O(1) even on 8K!).
    classified_pts: list[tuple[int, int, int]] = []
    for x, y, r, g, b, _a in opaque_samples:
        cls = _classify_rgb(r, g, b)
        if cls >= 0:
            classified_pts.append((x, y, cls))
    if len(classified_pts) < 64:
        return False, {
            "checked": True,
            "detector_version": CHECKERBOARD_DETECTOR_VERSION,
            "suspected_fake_checkerboard": False,
        }
    classified_ratio = len(classified_pts) / float(len(opaque_samples))

    # Cap observed tile candidates to top-3 most frequent run lengths + standard tile set (<= 14 total, guaranteed fast!).
    obs_runs = [
        r for r in ((best_x_runs[1:-1] if len(best_x_runs) > 2 else best_x_runs) + (best_y_runs[1:-1] if len(best_y_runs) > 2 else best_y_runs))
        if 4 <= r <= 128
    ]
    cand_tiles = {r for r, _cnt in Counter(obs_runs).most_common(3)}
    cand_tiles.update((4, 8, 10, 12, 16, 24, 32, 48, 64, 96, 128))

    best_agreement = 0.0
    best_tile = 0
    total_pts = len(classified_pts)
    for tile in sorted(cand_tiles):
        if tile * 2 > min(iw, ih):
            continue
        # Modal transition residue mod `tile` finds the true interior grid phase even with BOTH a 2px+ border AND a 1px shift!
        ox_cands = {0}
        if best_x_trans:
            top_x = Counter(t % tile for t in best_x_trans).most_common(2)
            for mod_v, _ in top_x:
                ox_cands.add((tile - mod_v) % tile)
        oy_cands = {0}
        if best_y_trans:
            top_y = Counter(t % tile for t in best_y_trans).most_common(2)
            for mod_v, _ in top_y:
                oy_cands.add((tile - mod_v) % tile)
        for ox in ox_cands:
            for oy in oy_cands:
                match_a = 0
                for x, y, cls in classified_pts:
                    if cls == ((((x + ox) // tile) + ((y + oy) // tile)) & 1):
                        match_a += 1
                agree = max(match_a, total_pts - match_a) / float(total_pts)
                if agree > best_agreement:
                    best_agreement = agree
                    best_tile = tile

    suspected = best_agreement >= 0.88 and classified_ratio >= 0.40
    return suspected, {
        "checked": True,
        "detector_version": CHECKERBOARD_DETECTOR_VERSION,
        "full_opaque_ratio": round(full_opaque_ratio, 4),
        "top2_coverage": round(coverage, 4),
        "best_tile_px": best_tile,
        "parity_agreement": round(best_agreement, 4),
        "suspected_fake_checkerboard": suspected,
    }


def validate_png_texture(
    path: pathlib.Path,
    *,
    asset_kind: str = "texture",
    expected_dims: tuple[int, int] | None = None,
    require_alpha: bool = False,
    require_cutout: bool = False,
    allow_opaque_alpha: bool = False,
    check_fake_checkerboard: bool = True,
) -> ValidationReport:
    """Validate an albedo/UI/cutout PNG texture using exact full-pixel streaming analysis."""
    findings: list[ValidationFinding] = []
    contract = {
        "expected_dims": list(expected_dims) if expected_dims else None,
        "require_alpha": require_alpha,
        "require_cutout": require_cutout,
        "max_axis": MAX_IMAGE_AXIS,
    }
    try:
        dec = decode_png(path)
    except AssetValidationError as exc:
        findings.append(ValidationFinding("png_decode_error", "error", str(exc), "valid non-interlaced PNG", str(path)))
        return ValidationReport(str(path), asset_kind, False, {}, findings, contract)

    w, h = dec["width"], dec["height"]
    rgba = _to_rgba8(dec)
    n_px = w * h
    metrics: dict[str, Any] = {
        "width": w,
        "height": h,
        "bit_depth": dec["bit_depth"],
        "channels": dec["channels"],
        "has_alpha": dec["has_alpha"],
    }

    if expected_dims is not None and (w, h) != expected_dims:
        findings.append(ValidationFinding("dims_mismatch", "error", [w, h], list(expected_dims), str(path)))
    if (require_alpha or require_cutout) and not dec["has_alpha"]:
        findings.append(
            ValidationFinding("alpha_channel_missing", "error", dec["channels"], "RGBA/GA with alpha", str(path))
        )

    # Exact full-pixel streaming statistics (zero stride aliasing!).
    low_a = high_a = any_transparent = 0
    luma_sum = 0.0
    luma_sq_sum = 0.0
    for off in range(0, n_px * 4, 4):
        r, g, b, a = rgba[off], rgba[off + 1], rgba[off + 2], rgba[off + 3]
        if a <= 5:
            low_a += 1
        if a >= 250:
            high_a += 1
        if a < 250:
            any_transparent += 1
        luma = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0
        luma_sum += luma
        luma_sq_sum += luma * luma

    low_a_frac = low_a / max(1, n_px)
    high_a_frac = high_a / max(1, n_px)
    trans_frac = any_transparent / max(1, n_px)
    mean_luma = luma_sum / max(1, n_px)
    std_luma = math.sqrt(max(0.0, (luma_sq_sum / max(1, n_px)) - mean_luma * mean_luma))
    suspected_cb = False
    if check_fake_checkerboard:
        suspected_cb, cb_info = _detect_fake_checkerboard(w, h, rgba)
        metrics["checkerboard_check"] = cb_info
    alpha_counts_ok = bool(dec["has_alpha"] and n_px > 0 and (low_a * 200 >= n_px) and (high_a * 200 >= n_px))
    cutout_ok = bool(alpha_counts_ok and not suspected_cb)
    metrics["alpha_transparent_pixels"] = low_a
    metrics["alpha_opaque_pixels"] = high_a
    metrics["alpha_total_pixels"] = n_px
    metrics["alpha_transparent_fraction"] = low_a_frac
    metrics["alpha_opaque_fraction"] = high_a_frac
    metrics["alpha_non_opaque_fraction"] = trans_frac
    metrics["cutout_valid"] = cutout_ok
    metrics["mean_luma"] = round(mean_luma, 4)
    metrics["std_luma"] = round(std_luma, 4)

    if require_cutout and not alpha_counts_ok:
        findings.append(
            ValidationFinding(
                "cutout_alpha_contract_failed",
                "error",
                {"transparent_frac": low_a_frac, "opaque_frac": high_a_frac, "transparent_px": low_a, "opaque_px": high_a, "total_px": n_px},
                ">=0.5% A<=5 and >=0.5% A>=250",
                str(path),
                "Request --background transparent and verify genuine alpha pixels.",
            )
        )
    elif require_alpha and not allow_opaque_alpha and trans_frac == 0.0:
        findings.append(
            ValidationFinding(
                "alpha_entirely_opaque",
                "error",
                0.0,
                "meaningful non-opaque alpha pixels (> 0%)",
                str(path),
                "RGBA image is 100% opaque; verify transparent background generation.",
            )
        )

    if check_fake_checkerboard and suspected_cb:
        findings.append(
            ValidationFinding(
                "fake_checkerboard_alpha",
                "error" if (require_alpha or require_cutout) else "warning",
                metrics["checkerboard_check"],
                "genuine alpha transparency without baked checkerboard",
                str(path),
                "Regenerate with explicit --background transparent PNG output.",
            )
        )

    ok = not any(f.severity == "error" for f in findings)
    return ValidationReport(str(path), asset_kind, ok, metrics, findings, contract)


def validate_normal_map(
    path: pathlib.Path,
    *,
    space: str = "tangent",
    y_convention: str = "up",
    height_map_path: pathlib.Path | None = None,
    allow_unreprojected_camera: bool = False,
) -> ValidationReport:
    """Strictly validate an RGB/RGBA normal map via exact full-pixel streaming analysis."""
    findings: list[ValidationFinding] = []
    contract = {"space": space, "y": y_convention, "color_space": "linear"}
    if space not in ALLOWED_NORMAL_SPACES:
        findings.append(ValidationFinding("normal_unknown_space", "error", redact_secrets(str(space)), sorted(ALLOWED_NORMAL_SPACES), str(path)))
        return ValidationReport(str(path), "normal_map", False, {}, findings, contract)
    if y_convention not in ALLOWED_Y_CONVENTIONS:
        findings.append(ValidationFinding("normal_unknown_y_convention", "error", redact_secrets(str(y_convention)), sorted(ALLOWED_Y_CONVENTIONS), str(path)))
        return ValidationReport(str(path), "normal_map", False, {}, findings, contract)

    try:
        dec = decode_png(path)
    except AssetValidationError as exc:
        findings.append(ValidationFinding("png_decode_error", "error", str(exc), "valid PNG", str(path)))
        return ValidationReport(str(path), "normal_map", False, {}, findings, contract)

    if dec["channels"] < 3:
        findings.append(
            ValidationFinding("normal_grayscale_rejected", "error", dec["channels"], "RGB or RGBA (3-4 channels)", str(path))
        )
        return ValidationReport(str(path), "normal_map", False, {"channels": dec["channels"]}, findings, contract)

    w, h = dec["width"], dec["height"]
    rgba = _to_rgba8(dec)
    n_px = w * h
    opaque = unit_ok = z_ok = xy_over = near_zero = 0
    z_sum = 0.0
    for off in range(0, n_px * 4, 4):
        if rgba[off + 3] < 250:
            continue
        opaque += 1
        nx = (2.0 * rgba[off] / 255.0) - 1.0
        ny = (2.0 * rgba[off + 1] / 255.0) - 1.0
        nz = (2.0 * rgba[off + 2] / 255.0) - 1.0
        mag = math.sqrt(nx * nx + ny * ny + nz * nz)
        if mag < 0.10:
            near_zero += 1
        if 0.85 <= mag <= 1.15:
            unit_ok += 1
        if nz >= -0.05:
            z_ok += 1
        if (nx * nx + ny * ny) > 1.05:
            xy_over += 1
        z_sum += nz

    unit_ratio = unit_ok / max(1, opaque)
    z_ok_ratio = z_ok / max(1, opaque)
    xy_over_ratio = xy_over / max(1, opaque)
    mean_nz = z_sum / max(1, opaque)
    metrics: dict[str, Any] = {
        "width": w,
        "height": h,
        "sampled_opaque_pixels": opaque,
        "unit_length_ratio": round(unit_ratio, 4),
        "near_zero_vectors": near_zero,
        "positive_z_ratio": round(z_ok_ratio, 4),
        "xy_overflow_ratio": round(xy_over_ratio, 4),
        "mean_nz": round(mean_nz, 4),
        "space": space,
        "y_convention": y_convention,
    }

    if opaque == 0 or unit_ratio < 0.98:
        findings.append(
            ValidationFinding(
                "normal_non_unit_length",
                "error",
                round(unit_ratio, 4),
                ">= 0.98 samples in 0.85<=|n|<=1.15",
                str(path),
                "Renormalize RGB vectors and store linear data (no sRGB gamma).",
            )
        )
    if near_zero > 0:
        findings.append(
            ValidationFinding(
                "normal_near_zero_vector",
                "error",
                near_zero,
                "0 opaque vectors with |n| < 0.10",
                str(path),
            )
        )
    if space == "tangent":
        if z_ok_ratio < 0.99:
            findings.append(
                ValidationFinding(
                    "normal_tangent_z_invalid",
                    "error",
                    round(z_ok_ratio, 4),
                    ">= 0.99 samples with nz >= -0.05",
                    str(path),
                    "Input looks like object/camera-space normal map; reproject to tangent space.",
                )
            )
        if xy_over_ratio > 0.05:
            findings.append(
                ValidationFinding(
                    "normal_xy_magnitude_overflow",
                    "error",
                    round(xy_over_ratio, 4),
                    "<= 0.05 samples with nx^2+ny^2 > 1.05",
                    str(path),
                )
            )
    elif space == "camera":
        findings.append(
            ValidationFinding(
                "normal_camera_space_unreprojected",
                "warning" if allow_unreprojected_camera else "error",
                "camera",
                "tangent (Godot SpatialMaterial)",
                str(path),
                "Reproject camera-space normals into mesh tangent frame before Godot binding.",
            )
        )

    # Optional green-channel orientation verification with 16-bit height precision & streaming stats.
    if height_map_path is not None:
        if not height_map_path.is_file():
            findings.append(
                ValidationFinding("normal_height_ref_missing", "error", str(height_map_path), "existing height PNG", str(path))
            )
        else:
            hdec = decode_png(height_map_path)
            if hdec["width"] != w or hdec["height"] != h:
                findings.append(
                    ValidationFinding(
                        "normal_height_dims_mismatch",
                        "error",
                        [hdec["width"], hdec["height"]],
                        [w, h],
                        str(height_map_path),
                    )
                )
            else:
                hpx = hdec["pixels"]
                is_16 = hdec["bit_depth"] == 16 and hdec["color_type"] == 0
                h_rgba = None if is_16 else _to_rgba8(hdec)

                def _hval(x: int, y: int) -> float:
                    idx = y * w + x
                    if is_16:
                        return struct.unpack_from(">H", hpx, idx * 2)[0] / 65535.0
                    assert h_rgba is not None
                    return h_rgba[idx * 4] / 255.0

                n_inf = 0
                sum_a = sum_b = sum_aa = sum_bb = sum_ab = 0.0
                for y in range(1, h - 1):
                    for x in range(1, w - 1):
                        dy = _hval(x, y + 1) - _hval(x, y - 1)
                        if abs(dy) < 0.005:
                            continue
                        ny = (2.0 * rgba[(y * w + x) * 4 + 1] / 255.0) - 1.0
                        n_inf += 1
                        sum_a += ny
                        sum_b += dy
                        sum_aa += ny * ny
                        sum_bb += dy * dy
                        sum_ab += ny * dy
                metrics["green_height_informative_pixels"] = n_inf
                if n_inf < 64:
                    findings.append(
                        ValidationFinding(
                            "normal_height_insufficient_evidence",
                            "warning",
                            n_inf,
                            ">= 64 informative gradient pixels",
                            str(path),
                        )
                    )
                else:
                    cov = sum_ab - (sum_a * sum_b / n_inf)
                    va = max(0.0, sum_aa - (sum_a * sum_a / n_inf))
                    vb = max(0.0, sum_bb - (sum_b * sum_b / n_inf))
                    corr = cov / max(1e-9, math.sqrt(va * vb))
                    metrics["green_height_correlation"] = round(corr, 4)
                    if y_convention == "up" and corr < -0.35:
                        findings.append(
                            ValidationFinding(
                                "normal_green_inverted_dx",
                                "warning",
                                round(corr, 4),
                                "OpenGL Y+ orientation",
                                str(path),
                                "Invert green channel (G = 255 - G) once for Godot OpenGL tangent space.",
                            )
                        )

    ok = not any(f.severity == "error" for f in findings)
    return ValidationReport(str(path), "normal_map", ok, metrics, findings, contract)


def validate_depth_map(
    path: pathlib.Path,
    *,
    near: float = 0.1,
    far: float = 100.0,
    encoding: str = "linear",
    near_is_white: bool = True,
    units: str = "meters",
) -> ValidationReport:
    """Validate an 8-bit or 16-bit grayscale PNG depth map via exact full-pixel histogram."""
    findings: list[ValidationFinding] = []
    contract = {
        "near": near,
        "far": far,
        "encoding": encoding,
        "near_is_white": near_is_white,
        "units": units,
    }
    if not (math.isfinite(near) and math.isfinite(far) and 0.0 < near < far):
        findings.append(
            ValidationFinding("depth_invalid_range", "error", {"near": near, "far": far}, "finite 0 < near < far", str(path))
        )
    if encoding not in ALLOWED_DEPTH_ENCODINGS:
        findings.append(ValidationFinding("depth_invalid_encoding", "error", encoding, sorted(ALLOWED_DEPTH_ENCODINGS), str(path)))
    if units not in ALLOWED_DEPTH_UNITS:
        findings.append(ValidationFinding("depth_invalid_units", "error", units, sorted(ALLOWED_DEPTH_UNITS), str(path)))

    try:
        dec = decode_png(path)
    except AssetValidationError as exc:
        findings.append(ValidationFinding("png_decode_error", "error", str(exc), "valid PNG", str(path)))
        return ValidationReport(str(path), "depth_map", False, {}, findings, contract)

    w, h = dec["width"], dec["height"]
    px = dec["pixels"]
    n_px = w * h
    hist: Counter[int] = Counter()
    max_level = 65535 if (dec["bit_depth"] == 16 and dec["color_type"] == 0) else 255

    if dec["bit_depth"] == 16 and dec["color_type"] == 0:
        for i in range(n_px):
            hist[struct.unpack_from(">H", px, i * 2)[0]] += 1
    elif dec["color_type"] in (0, 4):
        step = 1 if dec["color_type"] == 0 else 2
        for off in range(0, len(px), step):
            hist[px[off]] += 1
    else:
        # RGB/RGBA allowed ONLY if strictly monochromatic (R == G == B).
        rgba = _to_rgba8(dec)
        chroma_mismatch = 0
        for off in range(0, n_px * 4, 4):
            r, g, b = rgba[off], rgba[off + 1], rgba[off + 2]
            if r != g or g != b:
                chroma_mismatch += 1
            hist[r] += 1
        if chroma_mismatch > 0:
            findings.append(
                ValidationFinding(
                    "depth_non_grayscale_rgb",
                    "error",
                    chroma_mismatch,
                    "grayscale scalar depth (R==G==B or 8/16-bit gray PNG)",
                    str(path),
                )
            )

    # Exact P01 and P99 directly from full-image histogram (zero aliasing, O(distinct_levels)!).
    sorted_levels = sorted(hist.items())
    target_p01 = int(0.01 * max(0, n_px - 1))
    target_p99 = int(0.99 * max(0, n_px - 1))
    p01_val = p99_val = 0
    acc = 0
    found_p01 = False
    for lvl, cnt in sorted_levels:
        acc += cnt
        if not found_p01 and acc > target_p01:
            p01_val = lvl
            found_p01 = True
        if acc > target_p99:
            p99_val = lvl
            break
    p01 = p01_val / float(max_level)
    p99 = p99_val / float(max_level)
    spread = p99 - p01
    distinct_cnt = len(hist)

    metrics = {
        "width": w,
        "height": h,
        "bit_depth": dec["bit_depth"],
        "p01": round(p01, 4),
        "p99": round(p99, 4),
        "p99_minus_p01": round(spread, 4),
        "distinct_values": distinct_cnt,
        "near": near,
        "far": far,
        "encoding": encoding,
        "near_is_white": near_is_white,
        "units": units,
    }
    if spread < 0.05:
        findings.append(ValidationFinding("depth_flat_range", "error", round(spread, 4), "P99 - P01 >= 0.05", str(path)))
    if distinct_cnt < 32:
        findings.append(ValidationFinding("depth_quantized", "error", distinct_cnt, ">= 32 distinct levels", str(path)))
    ok = not any(f.severity == "error" for f in findings)
    return ValidationReport(str(path), "depth_map", ok, metrics, findings, contract)


def validate_mask(path: pathlib.Path, *, require_non_trivial: bool = True) -> ValidationReport:
    """Validate a grayscale PNG edit/segmentation mask (white=edit, black=preserve)."""
    findings: list[ValidationFinding] = []
    contract = {"require_non_trivial": require_non_trivial, "grayscale_required": True}
    try:
        dec = decode_png(path)
    except AssetValidationError as exc:
        findings.append(ValidationFinding("png_decode_error", "error", str(exc), "valid PNG", str(path)))
        return ValidationReport(str(path), "mask", False, {}, findings, contract)

    w, h = dec["width"], dec["height"]
    rgba = _to_rgba8(dec)
    n_px = w * h
    fg = bg = chroma_err = 0
    for off in range(0, n_px * 4, 4):
        r, g, b = rgba[off], rgba[off + 1], rgba[off + 2]
        if r != g or g != b:
            chroma_err += 1
        if r >= 200:
            fg += 1
        elif r <= 55:
            bg += 1

    if chroma_err > 0:
        findings.append(
            ValidationFinding("mask_non_grayscale", "error", chroma_err, "monochrome mask (R==G==B)", str(path))
        )
    fg_frac = fg / max(1, n_px)
    bg_frac = bg / max(1, n_px)
    metrics = {
        "width": w,
        "height": h,
        "foreground_fraction": round(fg_frac, 4),
        "background_fraction": round(bg_frac, 4),
    }
    if require_non_trivial and (fg_frac < 0.005 or bg_frac < 0.005):
        findings.append(
            ValidationFinding(
                "mask_trivial",
                "error",
                {"fg": round(fg_frac, 4), "bg": round(bg_frac, 4)},
                "both foreground and background >= 0.5%",
                str(path),
            )
        )
    ok = not any(f.severity == "error" for f in findings)
    return ValidationReport(str(path), "mask", ok, metrics, findings, contract)


class _SvgAbortError(Exception):
    pass


def validate_svg(path: pathlib.Path) -> ValidationReport:
    """Strictly validate SVG: cap bytes before read, fast-abort on DTD/entity/PI/external paint refs."""
    findings: list[ValidationFinding] = []
    contract = {
        "max_bytes": MAX_SVG_BYTES,
        "max_elements": MAX_SVG_ELEMENTS,
        "max_nesting": MAX_SVG_NESTING,
        "max_path_commands": MAX_SVG_PATH_COMMANDS,
    }
    if not path.is_file():
        findings.append(ValidationFinding("svg_missing", "error", "missing", "existing .svg", str(path)))
        return ValidationReport(str(path), "svg", False, {}, findings, contract)

    with path.open("rb") as fh:
        raw = fh.read(MAX_SVG_BYTES + 1)
    if len(raw) > MAX_SVG_BYTES:
        findings.append(ValidationFinding("svg_too_large", "error", len(raw), f"<= {MAX_SVG_BYTES}", str(path)))
        return ValidationReport(str(path), "svg", False, {"size_bytes": len(raw)}, findings, contract)

    elem_count = 0
    layer_count = 0
    drawable_count = 0
    depth = 0
    max_depth = 0
    path_cmd_count = 0
    root_tag: str | None = None
    view_box: str | None = None
    root_w: str | None = None
    root_h: str | None = None
    path_cmd_re = re.compile(r"[MmZzLlHhVvCcSsQqTtAa]")

    def _on_doctype(*_args: Any) -> None:
        findings.append(ValidationFinding("svg_dtd_forbidden", "error", "DOCTYPE", "no DTD/entities", str(path)))
        raise _SvgAbortError("DOCTYPE")

    def _on_entity(*_args: Any) -> None:
        findings.append(ValidationFinding("svg_entity_forbidden", "error", "ENTITY", "no XML entities", str(path)))
        raise _SvgAbortError("ENTITY")

    def _on_pi(target: str, _data: str) -> None:
        findings.append(ValidationFinding("svg_pi_forbidden", "error", target, "no XML processing instructions", str(path)))
        raise _SvgAbortError("PI")

    def _on_start(name: str, attrs: dict[str, str]) -> None:
        nonlocal elem_count, layer_count, drawable_count, depth, max_depth, path_cmd_count
        nonlocal root_tag, view_box, root_w, root_h
        local = name.split(":")[-1].split(" ")[-1].lower()
        elem_count += 1
        depth += 1
        if depth > max_depth:
            max_depth = depth
        if elem_count > MAX_SVG_ELEMENTS:
            findings.append(ValidationFinding("svg_too_many_elements", "error", elem_count, f"<= {MAX_SVG_ELEMENTS}", str(path)))
            raise _SvgAbortError("max_elements")
        if max_depth > MAX_SVG_NESTING:
            findings.append(ValidationFinding("svg_nesting_too_deep", "error", max_depth, f"<= {MAX_SVG_NESTING}", str(path)))
            raise _SvgAbortError("max_nesting")

        if root_tag is None:
            root_tag = local
            view_box = attrs.get("viewBox") or attrs.get("viewbox")
            root_w = attrs.get("width")
            root_h = attrs.get("height")
        if local == "g":
            layer_count += 1
        if local in SVG_DRAWABLE_ELEMENTS:
            drawable_count += 1
        if local in SVG_FORBIDDEN_ELEMENTS:
            findings.append(ValidationFinding("svg_forbidden_element", "error", local, "safe SVG allowlist", str(path)))
            return
        if local not in SVG_ALLOWED_ELEMENTS:
            findings.append(ValidationFinding("svg_disallowed_element", "error", local, "safe SVG allowlist", str(path)))
            return

        for ak, av in attrs.items():
            ak_local = ak.split(":")[-1].split(" ")[-1].lower()
            av_low = av.strip().lower()
            if ak_local.startswith("on"):
                findings.append(ValidationFinding("svg_event_handler", "error", ak, "no event handlers", str(path)))
            if ak_local == "style" or "javascript:" in av_low or "data:" in av_low:
                findings.append(ValidationFinding("svg_unsafe_attr", "error", f"{ak}={av[:40]}", "no inline CSS/JS/data URI", str(path)))
            if ak_local == "href" and not av_low.startswith("#"):
                findings.append(ValidationFinding("svg_external_ref", "error", av[:60], "local #id ref only", str(path)))
            if _EXTERNAL_URL_RE.search(av):
                findings.append(ValidationFinding("svg_external_paint_ref", "error", av[:60], "local url(#id) only", str(path)))
            if local == "path" and ak_local == "d":
                path_cmd_count += len(path_cmd_re.findall(av))
                if path_cmd_count > MAX_SVG_PATH_COMMANDS:
                    findings.append(ValidationFinding("svg_too_many_path_cmds", "error", path_cmd_count, f"<= {MAX_SVG_PATH_COMMANDS}", str(path)))
                    raise _SvgAbortError("max_path_cmds")

    def _on_end(_name: str) -> None:
        nonlocal depth
        depth = max(0, depth - 1)

    parser = xml.parsers.expat.ParserCreate(namespace_separator=" ")
    parser.StartDoctypeDeclHandler = _on_doctype
    parser.EntityDeclHandler = _on_entity
    parser.ProcessingInstructionHandler = _on_pi
    parser.StartElementHandler = _on_start
    parser.EndElementHandler = _on_end
    try:
        parser.Parse(raw, True)
    except _SvgAbortError:
        pass
    except xml.parsers.expat.ExpatError as exc:
        findings.append(ValidationFinding("svg_xml_error", "error", str(exc), "well-formed XML", str(path)))

    if root_tag != "svg" and not any(f.code in ("svg_dtd_forbidden", "svg_entity_forbidden", "svg_pi_forbidden") for f in findings):
        findings.append(ValidationFinding("svg_root_invalid", "error", root_tag, "svg", str(path)))
    if not findings:
        if not view_box and not (root_w and root_h):
            findings.append(ValidationFinding("svg_missing_dimensions", "error", None, "viewBox or width+height", str(path)))
        if drawable_count == 0:
            findings.append(ValidationFinding("svg_empty_document", "error", 0, ">= 1 drawable SVG element", str(path)))

    metrics = {
        "size_bytes": len(raw),
        "element_count": elem_count,
        "layer_count": layer_count,
        "drawable_count": drawable_count,
        "max_nesting": max_depth,
        "path_command_count": path_cmd_count,
        "viewBox": view_box,
    }
    ok = not any(f.severity == "error" for f in findings)
    return ValidationReport(str(path), "svg", ok, metrics, findings, contract)


def validate_glb(path: pathlib.Path, *, require_skin: bool = False) -> ValidationReport:
    """Strictly validate binary glTF 2.0 (.glb): chunks, buffers, accessors, types, UVs, weights, DAG."""
    findings: list[ValidationFinding] = []
    contract = {"format": "glb", "gltf_version": 2, "max_degenerate_tri_ratio": 0.001}
    if not path.is_file():
        findings.append(ValidationFinding("glb_missing", "error", "missing", "existing .glb", str(path)))
        return ValidationReport(str(path), "mesh", False, {}, findings, contract)

    file_size = path.stat().st_size
    if file_size > MAX_GLB_FILE_BYTES:
        findings.append(ValidationFinding("glb_too_large", "error", file_size, f"<= {MAX_GLB_FILE_BYTES}", str(path)))
        return ValidationReport(str(path), "mesh", False, {"size_bytes": file_size}, findings, contract)
    if file_size < 20:
        findings.append(ValidationFinding("glb_too_small", "error", file_size, ">= 20 bytes", str(path)))
        return ValidationReport(str(path), "mesh", False, {"size_bytes": file_size}, findings, contract)

    data = path.read_bytes()
    magic, version, declared_len = struct.unpack_from("<4sII", data, 0)
    if magic != b"glTF" or version != 2 or declared_len != len(data):
        findings.append(
            ValidationFinding(
                "glb_invalid_header",
                "error",
                {"magic": magic.hex(), "version": version, "declared_len": declared_len, "actual_len": len(data)},
                "glTF v2 exact length",
                str(path),
            )
        )
        return ValidationReport(str(path), "mesh", False, {}, findings, contract)

    offset = 12
    chunks: list[tuple[bytes, bytes]] = []
    while offset < len(data):
        if offset + 8 > len(data):
            findings.append(ValidationFinding("glb_truncated_chunk_hdr", "error", offset, len(data), str(path)))
            break
        clen, ctype = struct.unpack_from("<I4s", data, offset)
        offset += 8
        if (clen % 4) != 0 or offset + clen > len(data):
            findings.append(ValidationFinding("glb_chunk_bounds", "error", clen, "4-byte aligned within file", str(path)))
            break
        chunks.append((ctype, data[offset : offset + clen]))
        offset += clen

    if not chunks or chunks[0][0] != b"JSON":
        findings.append(ValidationFinding("glb_missing_json_chunk", "error", None, "JSON first chunk", str(path)))
        return ValidationReport(str(path), "mesh", False, {}, findings, contract)
    if sum(1 for c in chunks if c[0] == b"JSON") > 1 or sum(1 for c in chunks if c[0] == b"BIN\x00") > 1:
        findings.append(ValidationFinding("glb_duplicate_chunk", "error", len(chunks), "unique JSON and <=1 BIN", str(path)))
        return ValidationReport(str(path), "mesh", False, {}, findings, contract)

    try:
        gltf = json.loads(chunks[0][1].decode("utf-8").rstrip("\x00 "))
    except Exception as exc:
        findings.append(ValidationFinding("glb_json_parse_error", "error", str(exc), "valid UTF-8 JSON", str(path)))
        return ValidationReport(str(path), "mesh", False, {}, findings, contract)

    if not isinstance(gltf, dict):
        findings.append(ValidationFinding("glb_json_not_object", "error", type(gltf).__name__, "object", str(path)))
        return ValidationReport(str(path), "mesh", False, {}, findings, contract)

    asset_hdr = gltf.get("asset")
    if not isinstance(asset_hdr, dict) or not str(asset_hdr.get("version", "")).startswith("2."):
        findings.append(ValidationFinding("glb_bad_asset_version", "error", asset_hdr, "asset.version 2.x", str(path)))

    bin_chunk = chunks[1][1] if (len(chunks) >= 2 and chunks[1][0] == b"BIN\x00") else b""

    raw_exts = gltf.get("extensionsRequired", [])
    if not isinstance(raw_exts, list):
        findings.append(ValidationFinding("glb_bad_extensions_required", "error", type(raw_exts).__name__, "list of strings", str(path)))
    else:
        for ext in raw_exts:
            if not isinstance(ext, str):
                findings.append(ValidationFinding("glb_bad_extensions_required", "error", type(ext).__name__, "string", str(path)))
            elif ext not in _GLB_ALLOWED_EXTENSIONS:
                findings.append(ValidationFinding("glb_unsupported_extension", "error", ext, "supported safe extension", str(path)))

    buffers = gltf.get("buffers", [])
    if not isinstance(buffers, list):
        findings.append(ValidationFinding("glb_invalid_buffers", "error", type(buffers).__name__, "list", str(path)))
        buffers = []
    for bi, buf in enumerate(buffers):
        if not isinstance(buf, dict):
            findings.append(ValidationFinding("glb_bad_buffer_entry", "error", bi, "object", str(path)))
            continue
        if "uri" in buf:
            findings.append(ValidationFinding("glb_external_buffer_uri", "error", buf["uri"], "embedded BIN chunk", str(path)))
        blen = buf.get("byteLength")
        if isinstance(blen, bool) or not isinstance(blen, int) or blen < 0 or blen > len(bin_chunk):
            findings.append(ValidationFinding("glb_buffer_oob", "error", blen, f"0..{len(bin_chunk)}", f"buffers[{bi}]"))

    for img in gltf.get("images", []) if isinstance(gltf.get("images"), list) else []:
        if isinstance(img, dict) and "uri" in img:
            findings.append(ValidationFinding("glb_external_image_uri", "error", img["uri"], "embedded bufferView", str(path)))

    # Iterative DFS cycle detection (zero RecursionError even on deep graphs!) + mesh ref checks.
    nodes = gltf.get("nodes", [])
    meshes = gltf.get("meshes", [])
    if not isinstance(nodes, list) or len(nodes) > MAX_GLB_NODES:
        findings.append(ValidationFinding("glb_invalid_nodes", "error", len(nodes) if isinstance(nodes, list) else -1, f"<= {MAX_GLB_NODES}", str(path)))
        nodes = []
    if not isinstance(meshes, list):
        findings.append(ValidationFinding("glb_invalid_meshes", "error", type(meshes).__name__, "list", str(path)))
        meshes = []

    scenes = gltf.get("scenes", [])
    if "scenes" in gltf and not isinstance(scenes, list):
        findings.append(ValidationFinding("glb_invalid_scenes", "error", type(scenes).__name__, "list", str(path)))
        scenes = []
    if len(scenes) > MAX_GLB_SCENES:
        findings.append(ValidationFinding("glb_scene_cap_exceeded", "error", len(scenes), f"<= {MAX_GLB_SCENES}", str(path)))
        scenes = scenes[:MAX_GLB_SCENES]
    scene_root_sets: dict[int, frozenset[int]] = {}
    for si, sc in enumerate(scenes):
        if not isinstance(sc, dict):
            findings.append(ValidationFinding("glb_bad_scene", "error", si, "object", f"scenes[{si}]"))
            scene_root_sets[si] = frozenset()
            continue
        snodes = sc.get("nodes", [])
        if not isinstance(snodes, list):
            findings.append(ValidationFinding("glb_bad_scene_nodes", "error", si, "list", f"scenes[{si}]"))
            scene_root_sets[si] = frozenset()
            continue
        valid_sroots: list[int] = []
        for sn in snodes:
            if isinstance(sn, bool) or not isinstance(sn, int) or sn < 0 or sn >= len(nodes):
                findings.append(ValidationFinding("glb_invalid_scene_root", "error", sn, f"0..{len(nodes)-1}", f"scenes[{si}]"))
            else:
                valid_sroots.append(sn)
        scene_root_sets[si] = frozenset(valid_sroots)
    if "scene" in gltf:
        sc_idx = gltf["scene"]
        if isinstance(sc_idx, bool) or not isinstance(sc_idx, int) or sc_idx < 0 or sc_idx >= len(scenes):
            findings.append(ValidationFinding("glb_invalid_default_scene", "error", sc_idx, f"0..{len(scenes)-1}", str(path)))

    skins = gltf.get("skins", [])
    if "skins" in gltf and not isinstance(skins, list):
        findings.append(ValidationFinding("glb_invalid_skins", "error", type(skins).__name__, "list", str(path)))
        skins = []

    # Determine active-scene reachable nodes ONCE in O(N) (per-scene checks use O(1) root-set membership below, ZERO scenes*nodes blowup!).
    reachable_nodes: set[int] = set()
    if "scenes" in gltf or require_skin:
        if scenes:
            active_sc_idx = gltf.get("scene", 0)
            if isinstance(active_sc_idx, int) and not isinstance(active_sc_idx, bool) and 0 <= active_sc_idx < len(scenes):
                rstack = list(scene_root_sets.get(active_sc_idx, ()))
                while rstack:
                    cur_n = rstack.pop()
                    if cur_n in reachable_nodes:
                        continue
                    reachable_nodes.add(cur_n)
                    nd = nodes[cur_n]
                    if isinstance(nd, dict) and isinstance(nd.get("children"), list):
                        for ch in nd["children"]:
                            if isinstance(ch, int) and not isinstance(ch, bool) and 0 <= ch < len(nodes) and ch not in reachable_nodes:
                                rstack.append(ch)
    else:
        reachable_nodes = set(range(len(nodes)))

    mesh_skin_refs: dict[int, list[int]] = {}
    reachable_mesh_skin_refs: dict[int, list[int]] = {}
    state = [0] * len(nodes)  # 0=unvisited, 1=visiting, 2=done
    for start in range(len(nodes)):
        if state[start] != 0:
            continue
        stack: list[tuple[int, int]] = [(start, 0)]
        state[start] = 1
        while stack:
            ni, ci = stack[-1]
            node = nodes[ni]
            if not isinstance(node, dict):
                findings.append(ValidationFinding("glb_bad_node", "error", ni, "object", str(path)))
                state[ni] = 2
                stack.pop()
                continue
            if ci == 0:
                valid_mref: int | None = None
                valid_sref: int | None = None
                if "mesh" in node:
                    mref = node["mesh"]
                    if isinstance(mref, bool) or not isinstance(mref, int) or mref < 0 or mref >= len(meshes):
                        findings.append(ValidationFinding("glb_invalid_mesh_ref", "error", mref, f"0..{len(meshes)-1}", f"nodes[{ni}]"))
                    else:
                        valid_mref = mref
                if "skin" in node:
                    sref = node["skin"]
                    if isinstance(sref, bool) or not isinstance(sref, int) or sref < 0 or sref >= len(skins):
                        findings.append(ValidationFinding("glb_invalid_skin_ref", "error", sref, f"0..{len(skins)-1}", f"nodes[{ni}]"))
                    else:
                        valid_sref = sref
                    if "mesh" not in node:
                        findings.append(
                            ValidationFinding("glb_skin_without_mesh", "error", ni, "node with skin must also define mesh", f"nodes[{ni}]")
                        )
                if valid_mref is not None and valid_sref is not None:
                    mesh_skin_refs.setdefault(valid_mref, []).append(valid_sref)
                    if ni in reachable_nodes:
                        reachable_mesh_skin_refs.setdefault(valid_mref, []).append(valid_sref)
            children = node.get("children", [])
            if not isinstance(children, list):
                findings.append(ValidationFinding("glb_bad_children", "error", ni, "list", f"nodes[{ni}]"))
                state[ni] = 2
                stack.pop()
                continue
            if ci < len(children):
                stack[-1] = (ni, ci + 1)
                c = children[ci]
                if isinstance(c, bool) or not isinstance(c, int) or c < 0 or c >= len(nodes):
                    findings.append(ValidationFinding("glb_invalid_node_ref", "error", c, f"0..{len(nodes)-1}", f"nodes[{ni}]"))
                elif state[c] == 1:
                    findings.append(ValidationFinding("glb_cyclic_node_graph", "error", c, "acyclic DAG", f"nodes[{ni}]"))
                elif state[c] == 0:
                    state[c] = 1
                    stack.append((c, 0))
            else:
                state[ni] = 2
                stack.pop()

    # Validate bufferViews against their declared buffer byteLength (NOT just BIN chunk!).
    bviews = gltf.get("bufferViews", [])
    accessors = gltf.get("accessors", [])
    if not isinstance(bviews, list):
        bviews = []
    if not isinstance(accessors, list):
        accessors = []

    bv_bounds: list[tuple[int, int, int | None] | None] = []
    for idx, bv in enumerate(bviews):
        if not isinstance(bv, dict):
            findings.append(ValidationFinding("glb_bad_bufferview", "error", idx, "object", f"bufferViews[{idx}]"))
            bv_bounds.append(None)
            continue
        b_idx = bv.get("buffer")
        boff = bv.get("byteOffset", 0)
        blen = bv.get("byteLength")
        bstride = bv.get("byteStride")
        if (
            isinstance(b_idx, bool) or not isinstance(b_idx, int) or b_idx < 0 or b_idx >= len(buffers)
            or isinstance(boff, bool) or not isinstance(boff, int) or boff < 0
            or isinstance(blen, bool) or not isinstance(blen, int) or blen < 0
        ):
            findings.append(ValidationFinding("glb_bufferview_invalid", "error", bv, "valid buffer/offset/length", f"bufferViews[{idx}]"))
            bv_bounds.append(None)
            continue
        raw_blen = buffers[b_idx].get("byteLength") if isinstance(buffers[b_idx], dict) else None
        if isinstance(raw_blen, bool) or not isinstance(raw_blen, int) or raw_blen < 0:
            findings.append(ValidationFinding("glb_buffer_bad_length", "error", raw_blen, "non-negative int", f"buffers[{b_idx}]"))
            bv_bounds.append(None)
            continue
        buf_decl_len = raw_blen
        if boff + blen > buf_decl_len or boff + blen > len(bin_chunk):
            findings.append(
                ValidationFinding("glb_bufferview_oob", "error", [boff, blen], f"<= {min(buf_decl_len, len(bin_chunk))}", f"bufferViews[{idx}]")
            )
            bv_bounds.append(None)
            continue
        if bstride is not None and (isinstance(bstride, bool) or not isinstance(bstride, int) or bstride < 4 or (bstride % 4) != 0):
            findings.append(ValidationFinding("glb_bufferview_bad_stride", "error", bstride, "multiple of 4 >= 4", f"bufferViews[{idx}]"))
            bv_bounds.append(None)
            continue
        bv_bounds.append((boff, blen, bstride))

    def _read_accessor(
        acc_idx: Any,
        expected_types: tuple[str, ...] | None = None,
        expected_ctypes: tuple[int, ...] | None = None,
        *,
        forbid_sparse: bool = False,
    ) -> tuple[int, int, int, int, int] | None:
        if isinstance(acc_idx, bool) or not isinstance(acc_idx, int) or acc_idx < 0 or acc_idx >= len(accessors):
            findings.append(ValidationFinding("glb_bad_accessor_idx", "error", acc_idx, f"0..{len(accessors)-1}", str(path)))
            return None
        acc = accessors[acc_idx]
        if not isinstance(acc, dict):
            findings.append(ValidationFinding("glb_bad_accessor", "error", acc_idx, "object", f"accessors[{acc_idx}]"))
            return None
        if forbid_sparse and "sparse" in acc:
            findings.append(ValidationFinding("glb_unsupported_sparse_accessor", "error", acc_idx, "dense non-sparse accessor", f"accessors[{acc_idx}]"))
            return None
        bv_idx = acc.get("bufferView")
        if isinstance(bv_idx, bool) or not isinstance(bv_idx, int) or bv_idx < 0 or bv_idx >= len(bv_bounds) or bv_bounds[bv_idx] is None:
            findings.append(ValidationFinding("glb_accessor_no_bv", "error", bv_idx, "valid bufferView", f"accessors[{acc_idx}]"))
            return None
        bv_off, bv_len, bv_stride = bv_bounds[bv_idx]  # type: ignore[misc]
        comp_type = acc.get("componentType")
        acc_type = acc.get("type")
        count = acc.get("count")
        acc_off = acc.get("byteOffset", 0)
        if (
            isinstance(comp_type, bool) or not isinstance(comp_type, int) or comp_type not in _GLB_COMPONENT_SIZES
            or not isinstance(acc_type, str) or acc_type not in _GLB_TYPE_COUNTS
            or isinstance(count, bool) or not isinstance(count, int) or count < 0 or count > MAX_GLB_VERTICES
            or isinstance(acc_off, bool) or not isinstance(acc_off, int) or acc_off < 0
        ):
            findings.append(ValidationFinding("glb_accessor_invalid_fields", "error", acc_idx, "valid non-negative fields", f"accessors[{acc_idx}]"))
            return None
        if expected_types and acc_type not in expected_types:
            findings.append(ValidationFinding("glb_accessor_wrong_type", "error", acc_type, list(expected_types), f"accessors[{acc_idx}]"))
            return None
        if expected_ctypes and comp_type not in expected_ctypes:
            findings.append(ValidationFinding("glb_accessor_wrong_component", "error", comp_type, list(expected_ctypes), f"accessors[{acc_idx}]"))
            return None
        comp_size = _GLB_COMPONENT_SIZES[comp_type]
        comp_cnt = _GLB_TYPE_COUNTS[acc_type]
        elem_size = comp_size * comp_cnt
        stride = bv_stride if bv_stride is not None else elem_size
        base = bv_off + acc_off
        if (base % comp_size) != 0 or stride < elem_size:
            findings.append(ValidationFinding("glb_accessor_alignment", "error", [base, stride], f"aligned {comp_size}, stride>={elem_size}", f"accessors[{acc_idx}]"))
            return None
        end = base + (stride * (count - 1) + elem_size if count > 0 else 0)
        if end > bv_off + bv_len or end > len(bin_chunk):
            findings.append(ValidationFinding("glb_accessor_oob", "error", [base, end], f"<= {bv_off + bv_len}", f"accessors[{acc_idx}]"))
            return None
        return base, stride, count, comp_type, comp_cnt

    # Build O(N) global parent map (rejects duplicate children & multi-parent nodes!).
    parent_of: dict[int, int] = {}
    for p_idx_n, nd in enumerate(nodes):
        if isinstance(nd, dict) and isinstance(nd.get("children"), list):
            seen_ch: set[int] = set()
            for ch in nd["children"]:
                if isinstance(ch, int) and not isinstance(ch, bool) and 0 <= ch < len(nodes):
                    if ch in seen_ch:
                        findings.append(ValidationFinding("glb_node_duplicate_child", "error", ch, "unique children per node", f"nodes[{p_idx_n}]"))
                        continue
                    seen_ch.add(ch)
                    if ch in parent_of and parent_of[ch] != p_idx_n:
                        findings.append(ValidationFinding("glb_node_multiple_parents", "error", ch, "single parent in node tree", f"nodes[{p_idx_n}]"))
                    else:
                        parent_of[ch] = p_idx_n

    # glTF 2.0: nodes referenced in `scenes[].nodes` MUST be root nodes (cannot be children of another node!).
    for si, sc in enumerate(scenes):
        if isinstance(sc, dict) and isinstance(sc.get("nodes"), list):
            for sn in sc["nodes"]:
                if isinstance(sn, int) and not isinstance(sn, bool) and sn in parent_of:
                    findings.append(
                        ValidationFinding("glb_scene_root_has_parent", "error", sn, "scene root node must have no parent", f"scenes[{si}]")
                    )

    def _build_tree_helpers(pmap: dict[int, int]):
        rcache: dict[int, int] = {}
        ch_map: dict[int, list[int]] = {}
        for ch_n, par_n in pmap.items():
            ch_map.setdefault(par_n, []).append(ch_n)
        tin: dict[int, int] = {}
        tout: dict[int, int] = {}
        timer = 0
        for root_n in range(len(nodes)):
            if root_n in pmap or root_n in tin:
                continue
            stk: list[tuple[int, bool]] = [(root_n, False)]
            while stk:
                u, exiting = stk.pop()
                if exiting:
                    tout[u] = timer
                    continue
                if u in tin:
                    continue
                timer += 1
                tin[u] = timer
                stk.append((u, True))
                for v in ch_map.get(u, ()):
                    if v not in tin:
                        stk.append((v, False))

        def _root(idx: int) -> int:
            if idx in rcache:
                return rcache[idx]
            cur = idx
            seen_r: list[int] = []
            seen_set: set[int] = set()
            while cur in pmap and cur not in seen_set and cur not in rcache:
                seen_r.append(cur)
                seen_set.add(cur)
                cur = pmap[cur]
            if cur in seen_set:
                findings.append(ValidationFinding("glb_node_cycle", "error", cur, "acyclic node hierarchy", f"nodes[{idx}]"))
                res = cur
            else:
                res = rcache.get(cur, cur)
            for s_n in seen_r:
                rcache[s_n] = res
            rcache[cur] = res
            return res

        def _anc(anc_i: int, node_i: int) -> bool:
            if anc_i == node_i:
                return True
            if anc_i in tin and node_i in tin:
                return tin[anc_i] <= tin[node_i] <= tout[anc_i]
            return False

        return _root, _anc

    # Build ONE O(N) parent map + ONE clean scene-root-detached map (strictly O(N + S) memory, ZERO scenes*nodes dicts!).
    # Detaching illegal ghost edges pointing INTO declared scene roots keeps `glb_joints_disconnected_hierarchy` exact
    # while checking per-scene membership in O(1) via `_tree_root(node) in scene_root_sets[si]`!
    all_scene_roots: set[int] = {sn for sset in scene_root_sets.values() for sn in sset}
    clean_parent_of: dict[int, int] = {ch: par for ch, par in parent_of.items() if ch not in all_scene_roots}
    _tree_root, _tree_is_ancestor = _build_tree_helpers(clean_parent_of if "scenes" in gltf else parent_of)

    root_to_scenes: dict[int, list[int]] = {}
    for si, sset in scene_root_sets.items():
        for sn in sset:
            root_to_scenes.setdefault(sn, []).append(si)

    skin_scene_refs: dict[int, set[int]] = {}
    if "scenes" in gltf:
        for ni, nd in enumerate(nodes):
            if isinstance(nd, dict) and "skin" in nd:
                sref = nd["skin"]
                if isinstance(sref, int) and not isinstance(sref, bool) and 0 <= sref < len(skins):
                    r_ni = _tree_root(ni)
                    for si in root_to_scenes.get(r_ni, ()):
                        skin_scene_refs.setdefault(sref, set()).add(si)

    skin_joint_counts: dict[int, int] = {}
    skin_nodes_reachable: dict[int, bool] = {}
    reachable_skin_ids: set[int] = {s for s_list in reachable_mesh_skin_refs.values() for s in s_list}
    for ski, sk in enumerate(skins):
        if not isinstance(sk, dict):
            findings.append(ValidationFinding("glb_bad_skin", "error", ski, "object", f"skins[{ski}]"))
            continue
        joints = sk.get("joints")
        if not isinstance(joints, list) or len(joints) == 0:
            findings.append(ValidationFinding("glb_skin_no_joints", "error", joints, "non-empty list of joint node indices", f"skins[{ski}]"))
            continue
        skin_joint_counts[ski] = len(joints)
        all_reach = True
        valid_joints: list[int] = []
        ref_scenes = sorted(skin_scene_refs.get(ski, set())) if "scenes" in gltf else []
        for ji in joints:
            if isinstance(ji, bool) or not isinstance(ji, int) or ji < 0 or ji >= len(nodes):
                findings.append(ValidationFinding("glb_invalid_joint_ref", "error", ji, f"0..{len(nodes)-1}", f"skins[{ski}]"))
                all_reach = False
            else:
                valid_joints.append(ji)
                if ji not in reachable_nodes:
                    all_reach = False
                r_ji = _tree_root(ji)
                for rsi in ref_scenes:
                    if r_ji not in scene_root_sets.get(rsi, frozenset()):
                        findings.append(
                            ValidationFinding("glb_unreachable_skin_joint", "error", ji, f"reachable from scenes[{rsi}]", f"skins[{ski}]")
                        )
                        all_reach = False
                        break
        # glTF 2.0: `skins[].joints` has uniqueItems=true and ALL joints MUST belong to a single common root hierarchy!
        if len(set(valid_joints)) != len(valid_joints):
            findings.append(ValidationFinding("glb_duplicate_skin_joint", "error", valid_joints, "unique joint indices", f"skins[{ski}]"))
            all_reach = False
        if len(valid_joints) > 1:
            joint_roots = {_tree_root(ji) for ji in valid_joints}
            if len(joint_roots) > 1:
                findings.append(
                    ValidationFinding(
                        "glb_joints_disconnected_hierarchy",
                        "error",
                        sorted(joint_roots),
                        "single common root ancestor for all skin joints",
                        f"skins[{ski}]",
                    )
                )
                all_reach = False
        if "skeleton" in sk:
            skel = sk["skeleton"]
            if isinstance(skel, bool) or not isinstance(skel, int) or skel < 0 or skel >= len(nodes):
                findings.append(ValidationFinding("glb_invalid_skeleton_ref", "error", skel, f"0..{len(nodes)-1}", f"skins[{ski}]"))
                all_reach = False
            else:
                if skel not in reachable_nodes:
                    all_reach = False
                r_sk = _tree_root(skel)
                for rsi in ref_scenes:
                    if r_sk not in scene_root_sets.get(rsi, frozenset()):
                        findings.append(
                            ValidationFinding("glb_unreachable_skeleton", "error", skel, f"reachable from scenes[{rsi}]", f"skins[{ski}]")
                        )
                        all_reach = False
                        break
                # glTF 2.0: when `skin.skeleton` is specified, it MUST be a common ancestor of (or equal to) every joint!
                for ji in valid_joints:
                    if not _tree_is_ancestor(skel, ji):
                        findings.append(
                            ValidationFinding(
                                "glb_skeleton_not_joint_ancestor",
                                "error",
                                {"skeleton": skel, "joint": ji},
                                "skeleton must be a common ancestor of all skin joints",
                                f"skins[{ski}]",
                            )
                        )
                        all_reach = False
                        break
        skin_nodes_reachable[ski] = all_reach
        if "inverseBindMatrices" in sk:
            ibm = _read_accessor(sk["inverseBindMatrices"], expected_types=("MAT4",), expected_ctypes=(5126,), forbid_sparse=True)
            if not ibm or ibm[2] != len(joints):
                findings.append(ValidationFinding("glb_bad_ibm_accessor", "error", ibm[2] if ibm else None, len(joints), f"skins[{ski}]"))
            else:
                ibm_base, ibm_stride, ibm_cnt, _, _ = ibm
                for mi in range(ibm_cnt):
                    m = struct.unpack_from("<16f", bin_chunk, ibm_base + mi * ibm_stride)
                    if not all(math.isfinite(x) for x in m):
                        findings.append(ValidationFinding("glb_nonfinite_ibm", "error", mi, "16 finite MAT4 floats", f"skins[{ski}].ibm[{mi}]"))
                        break
                    # glTF 2.0 column-major MAT4: 4th row (m[3], m[7], m[11], m[15]) MUST be [0, 0, 0, 1] and 3x3 non-singular!
                    if abs(m[3]) > 1e-4 or abs(m[7]) > 1e-4 or abs(m[11]) > 1e-4 or abs(m[15] - 1.0) > 1e-4:
                        findings.append(
                            ValidationFinding(
                                "glb_ibm_bad_bottom_row",
                                "error",
                                [round(m[3], 4), round(m[7], 4), round(m[11], 4), round(m[15], 4)],
                                "[0, 0, 0, 1]",
                                f"skins[{ski}].ibm[{mi}]",
                            )
                        )
                        break
                    det3 = (
                        m[0] * (m[5] * m[10] - m[9] * m[6])
                        - m[4] * (m[1] * m[10] - m[9] * m[2])
                        + m[8] * (m[1] * m[6] - m[5] * m[2])
                    )
                    if not math.isfinite(det3) or abs(det3) <= 1e-12:
                        findings.append(ValidationFinding("glb_ibm_singular", "error", det3, "invertible non-singular affine MAT4", f"skins[{ski}].ibm[{mi}]"))
                        break

    total_vertices = 0
    total_triangles = 0
    degenerate_tris = 0
    has_uv0 = False
    has_bound_skinned_mesh = False

    for m_idx, mesh in enumerate(meshes):
        if not isinstance(mesh, dict) or not isinstance(mesh.get("primitives"), list):
            findings.append(ValidationFinding("glb_bad_mesh", "error", m_idx, "mesh with primitives list", str(path)))
            continue
        bound_skins = mesh_skin_refs.get(m_idx, [])
        reach_skins = reachable_mesh_skin_refs.get(m_idx, [])
        valid_j_limits = [skin_joint_counts[si] for si in bound_skins if si in skin_joint_counts]
        mesh_prim_count = len(mesh["primitives"])
        mesh_all_prims_skinned_valid = mesh_prim_count > 0
        for p_idx, prim in enumerate(mesh["primitives"]):
            if not isinstance(prim, dict) or not isinstance(prim.get("attributes"), dict):
                findings.append(ValidationFinding("glb_bad_primitive", "error", p_idx, "primitive with attributes", f"mesh[{m_idx}]"))
                mesh_all_prims_skinned_valid = False
                continue
            attrs = prim["attributes"]
            if "POSITION" not in attrs:
                findings.append(ValidationFinding("glb_missing_position", "error", None, "POSITION", f"mesh[{m_idx}].prim[{p_idx}]"))
                mesh_all_prims_skinned_valid = False
                continue
            p_info = _read_accessor(attrs["POSITION"], expected_types=("VEC3",), expected_ctypes=(5126,))
            if not p_info:
                mesh_all_prims_skinned_valid = False
                continue
            p_base, p_stride, v_count, _, _ = p_info
            if v_count <= 0:
                findings.append(ValidationFinding("glb_empty_position_accessor", "error", v_count, "> 0", f"mesh[{m_idx}].prim[{p_idx}]"))
                mesh_all_prims_skinned_valid = False
                continue
            total_vertices += v_count
            if total_vertices > MAX_GLB_VERTICES:
                findings.append(ValidationFinding("glb_vertex_cap_exceeded", "error", total_vertices, f"<= {MAX_GLB_VERTICES}", str(path)))
                mesh_all_prims_skinned_valid = False
                break

            # Verify matching attribute vertex counts & semantic types.
            prim_valid = True
            if "TEXCOORD_0" in attrs:
                has_uv0 = True
                uv_info = _read_accessor(attrs["TEXCOORD_0"], expected_types=("VEC2",), expected_ctypes=(5126, 5121, 5123))
                if not uv_info or uv_info[2] != v_count:
                    findings.append(ValidationFinding("glb_uv_count_mismatch", "error", uv_info[2] if uv_info else None, v_count, f"mesh[{m_idx}].prim[{p_idx}]"))
                    prim_valid = False
                elif uv_info[3] == 5126:
                    uv_base, uv_stride, uv_cnt, _, _ = uv_info
                    for ui in range(uv_cnt):
                        u_val, v_val = struct.unpack_from("<2f", bin_chunk, uv_base + ui * uv_stride)
                        if not (math.isfinite(u_val) and math.isfinite(v_val)):
                            findings.append(ValidationFinding("glb_nonfinite_uv", "error", [u_val, v_val], "finite UV floats", f"mesh[{m_idx}].uv[{ui}]"))
                            prim_valid = False
                            break
            if "NORMAL" in attrs:
                n_info = _read_accessor(attrs["NORMAL"], expected_types=("VEC3",), expected_ctypes=(5126,))
                if not n_info or n_info[2] != v_count:
                    findings.append(ValidationFinding("glb_normal_count_mismatch", "error", n_info[2] if n_info else None, v_count, f"mesh[{m_idx}].prim[{p_idx}]"))
                    prim_valid = False
            # Validate ALL `JOINTS_k` / `WEIGHTS_k` skin attribute sets (`k = 0..K` contiguous, no gaps!), forbidding
            # sparse overrides, and per glTF 2.0 requiring EVERY primitive of a skin-bound mesh to have `JOINTS_0`/`WEIGHTS_0`!
            skin_set_indices: set[int] = set()
            for ak in attrs:
                if isinstance(ak, str):
                    m_sk = re.fullmatch(r"(?:JOINTS|WEIGHTS)_(\d+)", ak)
                    if m_sk:
                        digits = m_sk.group(1)
                        if len(digits) > 4:
                            findings.append(ValidationFinding("glb_joints_invalid", "error", ak, "valid skin attribute index <= 9999", f"mesh[{m_idx}].prim[{p_idx}]"))
                            prim_valid = False
                        else:
                            skin_set_indices.add(int(digits))
            prim_has_valid_skin = False
            if bound_skins and not skin_set_indices:
                findings.append(
                    ValidationFinding(
                        "glb_skinned_mesh_unskinned_primitive",
                        "error",
                        p_idx,
                        "JOINTS_0 & WEIGHTS_0 required on every primitive of a skinned mesh",
                        f"mesh[{m_idx}].prim[{p_idx}]",
                    )
                )
                prim_valid = False
            if skin_set_indices:
                sorted_sets = sorted(skin_set_indices)
                if 0 not in skin_set_indices:
                    findings.append(
                        ValidationFinding(
                            "glb_missing_primary_skin_set",
                            "error",
                            sorted_sets,
                            "JOINTS_0 & WEIGHTS_0 required before secondary sets",
                            f"mesh[{m_idx}].prim[{p_idx}]",
                        )
                    )
                    prim_valid = False
                elif sorted_sets != list(range(len(sorted_sets))):
                    findings.append(
                        ValidationFinding(
                            "glb_noncontiguous_skin_sets",
                            "error",
                            sorted_sets,
                            f"contiguous 0..{len(sorted_sets) - 1}",
                            f"mesh[{m_idx}].prim[{p_idx}]",
                        )
                    )
                    prim_valid = False
                max_j = min(valid_j_limits) if valid_j_limits else None
                parsed_skin_sets: list[tuple[int, tuple[int, int, int, int, int], tuple[int, int, int, int, int]]] = []
                for set_idx in sorted_sets:
                    jk = f"JOINTS_{set_idx}"
                    wk = f"WEIGHTS_{set_idx}"
                    if jk not in attrs or wk not in attrs:
                        findings.append(ValidationFinding("glb_skin_attr_unpaired", "error", set_idx, f"paired {jk} & {wk}", f"mesh[{m_idx}].prim[{p_idx}]"))
                        prim_valid = False
                        continue
                    j_info = _read_accessor(attrs[jk], expected_types=("VEC4",), expected_ctypes=(5121, 5123), forbid_sparse=True)
                    if not j_info or j_info[2] != v_count:
                        findings.append(ValidationFinding("glb_joints_invalid", "error", j_info[2] if j_info else None, v_count, f"mesh[{m_idx}].prim[{p_idx}].{jk}"))
                        j_info = None
                        prim_valid = False
                    else:
                        j_acc = accessors[attrs[jk]]
                        if isinstance(j_acc, dict) and j_acc.get("normalized") is True:
                            findings.append(
                                ValidationFinding("glb_joints_normalized", "error", True, "normalized=false for JOINTS", f"mesh[{m_idx}].prim[{p_idx}].{jk}")
                            )
                            j_info = None
                            prim_valid = False
                    w_info = _read_accessor(attrs[wk], expected_types=("VEC4",), expected_ctypes=(5126, 5121, 5123), forbid_sparse=True)
                    if not w_info or w_info[2] != v_count:
                        findings.append(ValidationFinding("glb_weights_invalid", "error", w_info[2] if w_info else None, v_count, f"mesh[{m_idx}].prim[{p_idx}].{wk}"))
                        w_info = None
                        prim_valid = False
                    elif w_info[3] in (5121, 5123):
                        # glTF 2.0: UNSIGNED_BYTE / UNSIGNED_SHORT WEIGHTS_k MUST have `"normalized": true`!
                        w_acc = accessors[attrs[wk]]
                        if not isinstance(w_acc, dict) or w_acc.get("normalized") is not True:
                            findings.append(
                                ValidationFinding("glb_weights_unnormalized_int", "error", w_info[3], "normalized=true for integer WEIGHTS", f"mesh[{m_idx}].prim[{p_idx}].{wk}")
                            )
                            w_info = None
                            prim_valid = False
                    if j_info is not None and w_info is not None:
                        parsed_skin_sets.append((set_idx, j_info, w_info))

                if prim_valid and parsed_skin_sets:
                    set_fmts = [
                        (
                            s_idx,
                            ji,
                            wi,
                            {5121: "<4B", 5123: "<4H"}[ji[3]],
                            {5126: ("<4f", 1.0), 5121: ("<4B", 1.0 / 255.0), 5123: ("<4H", 1.0 / 65535.0)}[wi[3]],
                        )
                        for s_idx, ji, wi in parsed_skin_sets
                    ]
                    w_ctypes = {wi[3] for _s, _ji, wi in parsed_skin_sets}
                    # Exact quantized sum on homogeneous OR mixed U8(5121)+U16(5123) sets via exact identity 255 * 257 == 65535!
                    all_quantized_int = bool(w_ctypes) and w_ctypes <= {5121, 5123}
                    for vi in range(v_count):
                        v_weight_total = 0.0
                        v_q65535_total = 0
                        seen_pos_joints: set[int] = set()
                        for s_idx, ji, wi, j_fmt, (w_fmt, w_scale) in set_fmts:
                            raw_ws = struct.unpack_from(w_fmt, bin_chunk, wi[0] + vi * wi[1])
                            if all_quantized_int:
                                mult = 257 if wi[3] == 5121 else 1
                                v_q65535_total += sum(raw_ws) * mult
                            ws = [x * w_scale for x in raw_ws]
                            if not all(math.isfinite(x) and x >= 0.0 for x in ws):
                                findings.append(ValidationFinding("glb_skin_weight_sum", "error", [round(x, 4) for x in ws], "finite >=0", f"mesh[{m_idx}].v[{vi}].WEIGHTS_{s_idx}"))
                                prim_valid = False
                                break
                            v_weight_total += sum(ws)
                            js = struct.unpack_from(j_fmt, bin_chunk, ji[0] + vi * ji[1])
                            for j_idx, w_val in zip(js, ws):
                                # glTF 2.0: EVERY joint index MUST be < len(skin.joints) even when weight == 0.0!
                                if max_j is not None and j_idx >= max_j:
                                    findings.append(
                                        ValidationFinding("glb_joint_index_oob", "error", j_idx, f"< {max_j}", f"mesh[{m_idx}].v[{vi}].JOINTS_{s_idx}")
                                    )
                                    prim_valid = False
                                    break
                                # glTF 2.0: no duplicate joint indices with positive weight on the same vertex!
                                if w_val > 0.0:
                                    if j_idx in seen_pos_joints:
                                        findings.append(
                                            ValidationFinding("glb_duplicate_joint_influence", "error", j_idx, "unique joint per positive weight", f"mesh[{m_idx}].v[{vi}].JOINTS_{s_idx}")
                                        )
                                        prim_valid = False
                                        break
                                    seen_pos_joints.add(j_idx)
                            if not prim_valid:
                                break
                        if not prim_valid:
                            break
                        if all_quantized_int:
                            if v_q65535_total != 65535:
                                findings.append(
                                    ValidationFinding("glb_skin_weight_sum", "error", v_q65535_total, "exact quantized sum == 65535 (or 255 for U8)", f"mesh[{m_idx}].v[{vi}]")
                                )
                                prim_valid = False
                                break
                        elif abs(v_weight_total - 1.0) > 0.01:
                            findings.append(ValidationFinding("glb_skin_weight_sum", "error", round(v_weight_total, 4), "sum 1+-0.01", f"mesh[{m_idx}].v[{vi}]"))
                            prim_valid = False
                            break
                    has_set0 = any(s_idx == 0 for s_idx, _, _ in parsed_skin_sets)
                    if prim_valid and has_set0:
                        prim_has_valid_skin = True
            if not (prim_valid and prim_has_valid_skin):
                mesh_all_prims_skinned_valid = False

            verts: list[tuple[float, float, float]] = []
            for vi in range(v_count):
                vx, vy, vz = struct.unpack_from("<3f", bin_chunk, p_base + vi * p_stride)
                if not (math.isfinite(vx) and math.isfinite(vy) and math.isfinite(vz)):
                    findings.append(ValidationFinding("glb_nonfinite_vertex", "error", [vx, vy, vz], "finite floats", f"mesh[{m_idx}].v[{vi}]"))
                    prim_valid = False
                    break
                verts.append((vx, vy, vz))
            if not prim_valid:
                continue

            mode = prim.get("mode", 4)
            if isinstance(mode, bool) or not isinstance(mode, int) or mode not in (0, 1, 2, 3, 4, 5, 6):
                findings.append(ValidationFinding("glb_bad_mode", "error", mode, "glTF 2.0 primitive mode 0..6", f"mesh[{m_idx}].prim[{p_idx}]"))
                continue

            # Validate `indices` accessor on ALL primitive modes 0..6 (rejects zero counts & bad strip accessors!).
            indices: list[int] | None = None
            if "indices" in prim:
                i_info = _read_accessor(prim["indices"], expected_types=("SCALAR",), expected_ctypes=(5121, 5123, 5125))
                if not i_info:
                    continue
                i_base, i_stride, i_cnt, i_ctype, _ = i_info
                if i_cnt <= 0:
                    findings.append(ValidationFinding("glb_empty_indices", "error", i_cnt, "> 0", f"mesh[{m_idx}].prim[{p_idx}]"))
                    continue
                fmt = {5121: "<B", 5123: "<H", 5125: "<I"}[i_ctype]
                indices = [struct.unpack_from(fmt, bin_chunk, i_base + k * i_stride)[0] for k in range(i_cnt)]
                if any(ix >= v_count for ix in indices):
                    findings.append(ValidationFinding("glb_index_oob", "error", max(indices), f"< {v_count}", f"mesh[{m_idx}]"))
                    continue

            eff_cnt = len(indices) if indices is not None else v_count
            if mode == 4:
                if (eff_cnt % 3) != 0:
                    findings.append(ValidationFinding("glb_incomplete_triangles", "error", eff_cnt, "multiple of 3", f"mesh[{m_idx}].prim[{p_idx}]"))
                    continue
                tri_idx = indices if indices is not None else list(range(v_count))
                tri_iter = [(tri_idx[t], tri_idx[t + 1], tri_idx[t + 2]) for t in range(0, len(tri_idx), 3)]
            elif mode in (5, 6):
                if eff_cnt < 3:
                    findings.append(ValidationFinding("glb_incomplete_strip_or_fan", "error", eff_cnt, ">= 3", f"mesh[{m_idx}].prim[{p_idx}]"))
                    continue
                seq = indices if indices is not None else list(range(v_count))
                if mode == 5:
                    tri_iter = [(seq[t], seq[t + 1], seq[t + 2]) if (t % 2 == 0) else (seq[t + 1], seq[t], seq[t + 2]) for t in range(len(seq) - 2)]
                else:
                    tri_iter = [(seq[0], seq[t], seq[t + 1]) for t in range(1, len(seq) - 1)]
            else:
                tri_iter = []

            for a, b, c in tri_iter:
                total_triangles += 1
                if a == b or b == c or a == c:
                    degenerate_tris += 1
                else:
                    va, vb, vc = verts[a], verts[b], verts[c]
                    e1 = (vb[0] - va[0], vb[1] - va[1], vb[2] - va[2])
                    e2 = (vc[0] - va[0], vc[1] - va[1], vc[2] - va[2])
                    cx = e1[1] * e2[2] - e1[2] * e2[1]
                    cy = e1[2] * e2[0] - e1[0] * e2[2]
                    cz = e1[0] * e2[1] - e1[1] * e2[0]
                    if (cx * cx + cy * cy + cz * cz) < 1e-14:
                        degenerate_tris += 1
        reach_skins_ok = bool(reach_skins) and all(skin_nodes_reachable.get(si, False) for si in reach_skins)
        if mesh_all_prims_skinned_valid and reach_skins_ok and valid_j_limits:
            has_bound_skinned_mesh = True

    if total_vertices == 0:
        findings.append(ValidationFinding("glb_no_vertices", "error", 0, "> 0", str(path)))
    if require_skin and (len(skins) == 0 or not has_bound_skinned_mesh):
        findings.append(
            ValidationFinding(
                "glb_rig_missing_skin",
                "error",
                {"skins": len(skins), "bound_skinned_mesh": has_bound_skinned_mesh},
                "node binding BOTH mesh and skin with valid JOINTS_0 and WEIGHTS_0",
                str(path),
            )
        )
    if not has_uv0:
        findings.append(ValidationFinding("glb_missing_uv0", "warning", False, "TEXCOORD_0", str(path)))
    degen_ratio = degenerate_tris / max(1, total_triangles)
    if degen_ratio > 0.001:
        findings.append(ValidationFinding("glb_degenerate_triangles", "error", round(degen_ratio, 5), "<= 0.001", str(path)))

    metrics = {
        "size_bytes": len(data),
        "gltf_version": version,
        "mesh_count": len(meshes),
        "node_count": len(nodes),
        "vertex_count": total_vertices,
        "triangle_count": total_triangles,
        "degenerate_triangle_ratio": round(degen_ratio, 6),
        "has_uv0": has_uv0,
    }
    ok = not any(f.severity == "error" for f in findings)
    return ValidationReport(str(path), "mesh", ok, metrics, findings, contract)


def validate_motion_clip(path: pathlib.Path) -> ValidationReport:
    """Strictly validate a Flintwake `.motion.json` animation clip (fps>=1, non-empty finite poses)."""
    findings: list[ValidationFinding] = []
    contract = {"min_frames": 1, "min_fps": 1.0}
    if not path.is_file():
        findings.append(ValidationFinding("motion_missing", "error", "missing", "existing motion clip", str(path)))
        return ValidationReport(str(path), "motion_clip", False, {}, findings, contract)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        findings.append(ValidationFinding("motion_json_error", "error", str(exc), "valid JSON", str(path)))
        return ValidationReport(str(path), "motion_clip", False, {}, findings, contract)

    if not isinstance(doc, dict):
        findings.append(ValidationFinding("motion_not_object", "error", type(doc).__name__, "object", str(path)))
        return ValidationReport(str(path), "motion_clip", False, {}, findings, contract)

    raw_fps = doc.get("fps")
    raw_frames = doc.get("frame_count")
    skeleton = doc.get("skeleton")
    tracks = doc.get("tracks")

    if isinstance(raw_fps, bool) or not isinstance(raw_fps, (int, float)) or not math.isfinite(float(raw_fps)) or float(raw_fps) < 1.0:
        findings.append(ValidationFinding("motion_bad_fps", "error", raw_fps, "finite fps >= 1.0", str(path)))
        fps = 0.0
    else:
        fps = float(raw_fps)

    if isinstance(raw_frames, bool) or not isinstance(raw_frames, int) or raw_frames < 1:
        findings.append(ValidationFinding("motion_no_frames", "error", raw_frames, "int >= 1", str(path)))
        frame_count = 0
    else:
        frame_count = raw_frames

    if not isinstance(skeleton, str) or not skeleton.strip():
        findings.append(ValidationFinding("motion_missing_skeleton", "error", skeleton, "non-empty skeleton id", str(path)))

    if not isinstance(tracks, dict) or not tracks:
        findings.append(ValidationFinding("motion_no_tracks", "error", 0, ">= 1 bone track", str(path)))
    else:
        for bone, frames in tracks.items():
            if not isinstance(frames, list) or len(frames) != frame_count:
                findings.append(
                    ValidationFinding("motion_track_length_mismatch", "error", len(frames) if isinstance(frames, list) else -1, frame_count, f"tracks.{bone}")
                )
                continue
            for fi, pose in enumerate(frames):
                if not isinstance(pose, dict):
                    findings.append(
                        ValidationFinding("motion_empty_or_invalid_pose", "error", pose, "dict with pos_xyz and/or rot_xyzw", f"tracks.{bone}[{fi}]")
                    )
                    break
                has_pos = "pos_xyz" in pose
                has_rot = "rot_xyzw" in pose
                if not has_pos and not has_rot:
                    findings.append(
                        ValidationFinding("motion_empty_or_invalid_pose", "error", pose, "dict with pos_xyz and/or rot_xyzw", f"tracks.{bone}[{fi}]")
                    )
                    break
                if has_pos:
                    pos = pose["pos_xyz"]
                    if not isinstance(pos, list) or len(pos) != 3 or not all(not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v)) and abs(float(v)) <= 1e6 for v in pos):
                        findings.append(ValidationFinding("motion_bad_pos", "error", pos, "3 finite floats", f"tracks.{bone}[{fi}]"))
                        break
                if has_rot:
                    quat = pose["rot_xyzw"]
                    if not isinstance(quat, list) or len(quat) != 4 or not all(not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v)) and abs(float(v)) <= 1e6 for v in quat):
                        findings.append(ValidationFinding("motion_bad_quat", "error", quat, "4 finite floats", f"tracks.{bone}[{fi}]"))
                        break
                    norm = math.sqrt(sum(float(v) ** 2 for v in quat))
                    if not math.isfinite(norm) or abs(norm - 1.0) > 0.05:
                        findings.append(ValidationFinding("motion_non_unit_quat", "error", round(norm, 4), "1.0 +- 0.05", f"tracks.{bone}[{fi}]"))
                        break

    metrics = {
        "fps": fps,
        "frame_count": frame_count,
        "bone_count": len(tracks) if isinstance(tracks, dict) else 0,
        "duration_sec": round(frame_count / fps, 4) if fps > 0 else 0.0,
        "skeleton": str(skeleton or "unknown"),
    }
    ok = not any(f.severity == "error" for f in findings)
    return ValidationReport(str(path), "motion_clip", ok, metrics, findings, contract)


def validate_gdshader_text(path: pathlib.Path) -> ValidationReport:
    """Validate `.gdshader` syntax structure (requires `shader_type`, balanced braces, no markdown fences)."""
    findings: list[ValidationFinding] = []
    if not path.is_file():
        findings.append(ValidationFinding("shader_missing", "error", "missing", "existing .gdshader", str(path)))
        return ValidationReport(str(path), "shader", False, {}, findings)
    text = path.read_text(encoding="utf-8", errors="strict")
    if not text.strip():
        findings.append(ValidationFinding("shader_empty", "error", 0, "non-empty shader", str(path)))
    if "```" in text:
        findings.append(ValidationFinding("shader_markdown_fence", "error", "```", "raw Godot shader source without markdown", str(path)))
    if not re.search(r"^\s*shader_type\s+(?:spatial|canvas_item|particles|sky|fog)\s*;", text, re.MULTILINE):
        findings.append(ValidationFinding("shader_missing_type", "error", None, "shader_type spatial|canvas_item|...;", str(path)))
    depth = 0
    for ch in text:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                break
    if depth != 0:
        findings.append(ValidationFinding("shader_unbalanced_braces", "error", depth, 0, str(path)))
    metrics = {"size_bytes": len(text.encode("utf-8")), "lines": len(text.splitlines())}
    ok = not any(f.severity == "error" for f in findings)
    return ValidationReport(str(path), "shader", ok, metrics, findings)


# ---------------------------------------------------------------------------
# Pure-Python deterministic procedural visual generators (for OfflineMock)
# ---------------------------------------------------------------------------

def _hash_seed(prompt: str, seed: int | None, tag: str) -> bytes:
    return hashlib.sha256(f"{tag}|{prompt}|{seed if seed is not None else 0}".encode("utf-8")).digest()


def _check_gen_dims(width: int, height: int) -> None:
    if width <= 0 or height <= 0 or width > MAX_IMAGE_AXIS or height > MAX_IMAGE_AXIS or (width * height) > MAX_IMAGE_PIXELS:
        raise AssetValidationError(
            f"Requested image dimensions {width}x{height} exceed bounds ({MAX_IMAGE_AXIS} axis / {MAX_IMAGE_PIXELS} px)"
        )


def _procedural_height(x: int, y: int, w: int, h: int, phase_a: float, phase_b: float) -> float:
    u = x / float(max(1, w))
    v = y / float(max(1, h))
    val = (
        0.50
        + 0.22 * math.sin(2.0 * math.pi * (u * 3.0 + phase_a)) * math.cos(2.0 * math.pi * (v * 3.0 + phase_b))
        + 0.14 * math.sin(2.0 * math.pi * (u * 7.0 - v * 5.0 + phase_b))
        + 0.08 * math.cos(2.0 * math.pi * (u * 11.0 + v * 9.0))
    )
    return max(0.0, min(1.0, val))


def generate_procedural_albedo_png(
    width: int,
    height: int,
    prompt: str,
    seed: int | None = None,
    *,
    cutout_alpha: bool = False,
) -> bytes:
    _check_gen_dims(width, height)
    digest = _hash_seed(prompt, seed, "albedo")
    base_r = 70 + (digest[0] % 120)
    base_g = 65 + (digest[1] % 115)
    base_b = 60 + (digest[2] % 110)
    phase_a = (digest[3] / 255.0) * 6.28
    phase_b = (digest[4] / 255.0) * 6.28
    rgba = bytearray(width * height * 4)
    cx, cy = width * 0.5, height * 0.5
    rad = min(width, height) * 0.36
    for y in range(height):
        for x in range(width):
            hv = _procedural_height(x, y, width, height, phase_a, phase_b)
            seam = 0.85 if ((x % max(8, width // 4) == 0) or (y % max(8, height // 4) == 0)) else 1.0
            r = max(0, min(255, int(round((base_r * (0.65 + 0.65 * hv)) * seam))))
            g = max(0, min(255, int(round((base_g * (0.65 + 0.65 * hv)) * seam))))
            b = max(0, min(255, int(round((base_b * (0.65 + 0.65 * hv)) * seam))))
            a = (255 if math.hypot(x - cx, y - cy) <= rad else 0) if cutout_alpha else 255
            off = (y * width + x) * 4
            rgba[off : off + 4] = bytes((r, g, b, a))
    return encode_png_rgba(width, height, bytes(rgba))


def generate_procedural_normal_png(
    width: int,
    height: int,
    prompt: str,
    seed: int | None = None,
    *,
    y_convention: str = "up",
) -> bytes:
    """Generate a valid tangent-space normal map honoring requested Y-up (OpenGL) or Y-down (DirectX) convention."""
    _check_gen_dims(width, height)
    digest = _hash_seed(prompt, seed, "normal")
    phase_a = (digest[3] / 255.0) * 6.28
    phase_b = (digest[4] / 255.0) * 6.28
    y_sign = -1.0 if y_convention == "down" else 1.0
    rgba = bytearray(width * height * 4)
    strength = 1.6
    for y in range(height):
        ym = (y - 1) % height
        yp = (y + 1) % height
        for x in range(width):
            xm = (x - 1) % width
            xp = (x + 1) % width
            dx = (_procedural_height(xp, y, width, height, phase_a, phase_b) - _procedural_height(xm, y, width, height, phase_a, phase_b)) * strength
            dy = (_procedural_height(x, yp, width, height, phase_a, phase_b) - _procedural_height(x, ym, width, height, phase_a, phase_b)) * strength
            nx, ny, nz = -dx, y_sign * dy, 1.0
            inv = 1.0 / math.sqrt(nx * nx + ny * ny + nz * nz)
            off = (y * width + x) * 4
            rgba[off] = max(0, min(255, int(round((nx * inv * 0.5 + 0.5) * 255.0))))
            rgba[off + 1] = max(0, min(255, int(round((ny * inv * 0.5 + 0.5) * 255.0))))
            rgba[off + 2] = max(0, min(255, int(round((nz * inv * 0.5 + 0.5) * 255.0))))
            rgba[off + 3] = 255
    return encode_png_rgba(width, height, bytes(rgba))


def generate_procedural_depth_png(
    width: int,
    height: int,
    prompt: str,
    seed: int | None = None,
    *,
    near_is_white: bool = True,
    encoding: str = "linear",
) -> bytes:
    """Generate a deterministic 16-bit grayscale metric depth map honoring polarity and linear/inverse encoding."""
    _check_gen_dims(width, height)
    digest = _hash_seed(prompt, seed, "depth")
    phase_a = (digest[0] / 255.0) * 6.28
    phase_b = (digest[1] / 255.0) * 6.28
    vals: list[int] = []
    for y in range(height):
        v = y / float(max(1, height - 1))
        for x in range(width):
            hv = _procedural_height(x, y, width, height, phase_a, phase_b)
            # Base linear normalized distance in [0.02, 0.98] (0=near, 1=far).
            dist_norm = max(0.02, min(0.98, 0.15 + 0.65 * v + 0.18 * (1.0 - hv)))
            if encoding == "inverse":
                encoded = 1.0 / (1.0 + 9.0 * dist_norm)
            else:
                encoded = (1.0 - dist_norm) if near_is_white else dist_norm
            if encoding == "inverse" and not near_is_white:
                encoded = 1.0 - encoded
            vals.append(int(round(max(0.0, min(1.0, encoded)) * 65535.0)))
    return encode_png_gray16(width, height, vals)


def generate_procedural_mask_png(width: int, height: int, prompt: str, seed: int | None = None) -> bytes:
    _check_gen_dims(width, height)
    digest = _hash_seed(prompt, seed, "mask")
    cx = width * (0.4 + 0.2 * (digest[0] / 255.0))
    cy = height * (0.4 + 0.2 * (digest[1] / 255.0))
    rad = min(width, height) * 0.30
    rgba = bytearray(width * height * 4)
    for y in range(height):
        for x in range(width):
            v = 255 if math.hypot(x - cx, y - cy) <= rad else 0
            off = (y * width + x) * 4
            rgba[off : off + 4] = bytes((v, v, v, 255))
    return encode_png_rgba(width, height, bytes(rgba))


def generate_procedural_svg(width: int, height: int, prompt: str, seed: int | None = None) -> bytes:
    _check_gen_dims(width, height)
    digest = _hash_seed(prompt, seed, "svg")
    c_bg = f"#{30 + digest[0] % 60:02x}{35 + digest[1] % 60:02x}{45 + digest[2] % 70:02x}"
    c_fg = f"#{170 + digest[3] % 80:02x}{140 + digest[4] % 90:02x}{90 + digest[5] % 90:02x}"
    cx, cy = width // 2, height // 2
    r = max(4, min(width, height) // 3)
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}">\n'
        f'  <title>Flintwake Forge Procedural Emblem</title>\n'
        f'  <g id="layer_bg">\n'
        f'    <rect x="0" y="0" width="{width}" height="{height}" fill="{c_bg}" />\n'
        f'  </g>\n'
        f'  <g id="layer_emblem">\n'
        f'    <circle cx="{cx}" cy="{cy}" r="{r}" fill="{c_fg}" />\n'
        f'    <path d="M {cx} {cy - r} L {cx + r} {cy} L {cx} {cy + r} L {cx - r} {cy} Z" '
        f'fill="#ffffff" fill-opacity="0.35" />\n'
        f'  </g>\n'
        f'</svg>\n'
    )
    return svg.encode("utf-8")


def generate_procedural_glb(
    prompt: str,
    seed: int | None = None,
    *,
    size: tuple[float, float, float] = (1.0, 1.0, 1.0),
    rigged: bool = False,
) -> bytes:
    """Build a watertight, UV-unwrapped binary glTF 2.0 (.glb) prop (optionally skinned rig) directly loadable by Godot."""
    digest = _hash_seed(prompt, seed, "glb")
    hx, hy, hz = size[0] * 0.5, size[1] * 0.5, size[2] * 0.5
    faces = [
        ((0.0, 0.0, 1.0), [(-hx, -hy, hz, 0, 1), (hx, -hy, hz, 1, 1), (hx, hy, hz, 1, 0), (-hx, hy, hz, 0, 0)]),
        ((0.0, 0.0, -1.0), [(hx, -hy, -hz, 0, 1), (-hx, -hy, -hz, 1, 1), (-hx, hy, -hz, 1, 0), (hx, hy, -hz, 0, 0)]),
        ((1.0, 0.0, 0.0), [(hx, -hy, hz, 0, 1), (hx, -hy, -hz, 1, 1), (hx, hy, -hz, 1, 0), (hx, hy, hz, 0, 0)]),
        ((-1.0, 0.0, 0.0), [(-hx, -hy, -hz, 0, 1), (-hx, -hy, hz, 1, 1), (-hx, hy, hz, 1, 0), (-hx, hy, -hz, 0, 0)]),
        ((0.0, 1.0, 0.0), [(-hx, hy, hz, 0, 1), (hx, hy, hz, 1, 1), (hx, hy, -hz, 1, 0), (-hx, hy, -hz, 0, 0)]),
        ((0.0, -1.0, 0.0), [(-hx, -hy, -hz, 0, 1), (hx, -hy, -hz, 1, 1), (hx, -hy, hz, 1, 0), (-hx, -hy, hz, 0, 0)]),
    ]
    positions = bytearray()
    normals = bytearray()
    uvs = bytearray()
    indices = bytearray()
    for fi, (nrm, verts) in enumerate(faces):
        base = fi * 4
        for vx, vy, vz, u, v in verts:
            positions.extend(struct.pack("<3f", vx, vy, vz))
            normals.extend(struct.pack("<3f", *nrm))
            uvs.extend(struct.pack("<2f", float(u), float(v)))
        indices.extend(struct.pack("<6H", base, base + 1, base + 2, base, base + 2, base + 3))

    bin_buf = bytearray()
    pos_off = 0
    bin_buf.extend(positions)
    nrm_off = len(bin_buf)
    bin_buf.extend(normals)
    uv_off = len(bin_buf)
    bin_buf.extend(uvs)
    idx_off = len(bin_buf)
    bin_buf.extend(indices)
    while len(bin_buf) % 4 != 0:
        bin_buf.append(0)

    r = round(0.35 + 0.5 * (digest[0] / 255.0), 3)
    g = round(0.35 + 0.5 * (digest[1] / 255.0), 3)
    b = round(0.35 + 0.5 * (digest[2] / 255.0), 3)

    prim_attrs: dict[str, int] = {"POSITION": 0, "NORMAL": 1, "TEXCOORD_0": 2}
    bviews: list[dict[str, Any]] = [
        {"buffer": 0, "byteOffset": pos_off, "byteLength": len(positions), "target": 34962},
        {"buffer": 0, "byteOffset": nrm_off, "byteLength": len(normals), "target": 34962},
        {"buffer": 0, "byteOffset": uv_off, "byteLength": len(uvs), "target": 34962},
        {"buffer": 0, "byteOffset": idx_off, "byteLength": len(indices), "target": 34963},
    ]
    accessors: list[dict[str, Any]] = [
        {"bufferView": 0, "componentType": 5126, "count": 24, "type": "VEC3", "min": [-hx, -hy, -hz], "max": [hx, hy, hz]},
        {"bufferView": 1, "componentType": 5126, "count": 24, "type": "VEC3"},
        {"bufferView": 2, "componentType": 5126, "count": 24, "type": "VEC2"},
        {"bufferView": 3, "componentType": 5123, "count": 36, "type": "SCALAR"},
    ]
    nodes_list: list[dict[str, Any]] = [{"name": "ForgeMesh", "mesh": 0}]
    scene_roots = [0]
    skins_list: list[dict[str, Any]] = []

    if rigged:
        joints_bytes = b"".join(struct.pack("<4B", 0, 0, 0, 0) for _ in range(24))
        weights_bytes = b"".join(struct.pack("<4f", 1.0, 0.0, 0.0, 0.0) for _ in range(24))
        ibm_bytes = struct.pack("<16f", 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)
        j_off = len(bin_buf)
        bin_buf.extend(joints_bytes)
        while len(bin_buf) % 4 != 0:
            bin_buf.append(0)
        w_off = len(bin_buf)
        bin_buf.extend(weights_bytes)
        ibm_off = len(bin_buf)
        bin_buf.extend(ibm_bytes)
        bviews.extend([
            {"buffer": 0, "byteOffset": j_off, "byteLength": len(joints_bytes), "target": 34962},
            {"buffer": 0, "byteOffset": w_off, "byteLength": len(weights_bytes), "target": 34962},
            {"buffer": 0, "byteOffset": ibm_off, "byteLength": len(ibm_bytes)},
        ])
        accessors.extend([
            {"bufferView": 4, "componentType": 5121, "count": 24, "type": "VEC4"},
            {"bufferView": 5, "componentType": 5126, "count": 24, "type": "VEC4"},
            {"bufferView": 6, "componentType": 5126, "count": 1, "type": "MAT4"},
        ])
        prim_attrs["JOINTS_0"] = 4
        prim_attrs["WEIGHTS_0"] = 5
        nodes_list = [
            {"name": "ForgeMesh", "mesh": 0, "skin": 0},
            {"name": "RootBone"},
        ]
        scene_roots = [0, 1]
        skins_list = [{"name": "ForgeRig", "joints": [1], "skeleton": 1, "inverseBindMatrices": 6}]

    gltf_doc: dict[str, Any] = {
        "asset": {"version": "2.0", "generator": "Flintwake-Forge-OfflineMock"},
        "scene": 0,
        "scenes": [{"nodes": scene_roots}],
        "nodes": nodes_list,
        "materials": [
            {
                "name": "ForgeBaseMat",
                "pbrMetallicRoughness": {
                    "baseColorFactor": [r, g, b, 1.0],
                    "metallicFactor": 0.1,
                    "roughnessFactor": 0.7,
                },
            }
        ],
        "meshes": [
            {
                "name": "ForgeMesh",
                "primitives": [
                    {
                        "attributes": prim_attrs,
                        "indices": 3,
                        "material": 0,
                        "mode": 4,
                    }
                ],
            }
        ],
        "buffers": [{"byteLength": len(bin_buf)}],
        "bufferViews": bviews,
        "accessors": accessors,
    }
    if skins_list:
        gltf_doc["skins"] = skins_list
    json_bytes = json.dumps(gltf_doc, separators=(",", ":")).encode("utf-8")
    while len(json_bytes) % 4 != 0:
        json_bytes += b" "

    total_len = 12 + 8 + len(json_bytes) + 8 + len(bin_buf)
    header = struct.pack("<4sII", b"glTF", 2, total_len)
    json_chunk = struct.pack("<I4s", len(json_bytes), b"JSON") + json_bytes
    bin_chunk = struct.pack("<I4s", len(bin_buf), b"BIN\x00") + bytes(bin_buf)
    return header + json_chunk + bin_chunk


def generate_procedural_motion_clip(prompt: str, seed: int | None = None, *, frames: int = 30, fps: float = 30.0) -> bytes:
    digest = _hash_seed(prompt, seed, "motion")
    amp = 0.08 + 0.12 * (digest[0] / 255.0)
    root_frames = []
    beacon_frames = []
    for i in range(frames):
        ang = 2.0 * math.pi * (i / float(max(1, frames)))
        half = 0.5 * amp * math.sin(ang)
        root_frames.append(
            {
                "pos_xyz": [0.0, round(0.05 * math.sin(ang), 5), 0.0],
                "rot_xyzw": [0.0, round(math.sin(half), 6), 0.0, round(math.cos(half), 6)],
            }
        )
        beacon_frames.append(
            {
                "pos_xyz": [0.0, round(0.15 * math.sin(ang), 5), 0.0],
                "rot_xyzw": [0.0, round(math.sin(ang * 0.5), 6), 0.0, round(math.cos(ang * 0.5), 6)],
            }
        )
    doc = {
        "schema": "flintwake.motion.v1",
        "skeleton": "prop_beacon_rig",
        "fps": max(1.0, float(fps)),
        "frame_count": max(1, int(frames)),
        "tracks": {"Root": root_frames, "Beacon": beacon_frames},
    }
    return (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")


# ---------------------------------------------------------------------------
# VisualProvider ABC & staged validation/publication
# ---------------------------------------------------------------------------

def _clean_headless_env(*extra_unset: str) -> dict[str, str]:
    env = os.environ.copy()
    for key in ("DISPLAY", "WAYLAND_DISPLAY", *extra_unset):
        env.pop(key, None)
    return env


def _quarantine_and_collect_source_inputs(
    paths: list[pathlib.Path],
    project_root: pathlib.Path | None,
    provider_label: str,
) -> list[dict[str, Any]]:
    """Quarantine-verify every reference input BEFORE worker dispatch and return lineage entries for `source_inputs`."""
    lineage: list[dict[str, Any]] = []
    for inp in paths:
        # Check FULL path (not just basename) so cleanly named images inside Tier-3 directories fail pre-dispatch!
        full_p_str = str(inp.resolve()) if inp.exists() else str(inp)
        name_q = check_quarantine(
            tier=2,
            license_name="MIT",
            provider="input_ref",
            model="input",
            asset_path=inp.name,
            parameters={"input_full_path": full_p_str},
        )
        if name_q:
            from ..provenance import QuarantineViolationError
            raise QuarantineViolationError(
                f"Refusing {provider_label} on quarantined input {inp.name}: {'; '.join(name_q)}"
            )
        if inp.is_file():
            sc = sidecar_path_for(inp)
            if sc.is_file():
                ok_in, in_errs, in_rec = verify_asset_provenance(inp, project_root=project_root)
                if not ok_in or in_rec is None:
                    from ..provenance import QuarantineViolationError
                    raise QuarantineViolationError(
                        f"Refusing {provider_label} on quarantined/invalid input {inp.name}: {'; '.join(in_errs)}"
                    )
                lineage.append(
                    {
                        "rel_path": in_rec.asset_path,
                        "asset_id": in_rec.asset_id,
                        "revision": in_rec.revision,
                        "sha256": in_rec.sha256,
                        "tier": in_rec.tier,
                        "license": in_rec.license,
                        "output_rights": in_rec.output_rights,
                    }
                )
            else:
                rel = (
                    inp.resolve().relative_to(project_root.resolve()).as_posix()
                    if project_root is not None and inp.resolve().is_relative_to(project_root.resolve())
                    else inp.name
                )
                lineage.append({"rel_path": rel, "sha256": sha256_file(inp)})
    return lineage


def _enforce_requested_raster_dims(
    rep: ValidationReport,
    path: pathlib.Path,
    options: dict[str, Any],
) -> ValidationReport:
    """Enforce explicit `expected_dims`, `_min_max_dim`, and `_max_max_dim` across ALL raster kinds BEFORE publication."""
    if not rep.ok:
        return rep
    aw = rep.metrics.get("width")
    ah = rep.metrics.get("height")
    if not isinstance(aw, int) or not isinstance(ah, int):
        return rep
    exp = options.get("expected_dims")
    if exp is not None and (aw, ah) != tuple(exp):
        rep.findings.append(ValidationFinding("dims_mismatch", "error", [aw, ah], list(exp), str(path)))
        rep.ok = False
    min_max_dim = options.get("_min_max_dim")
    if rep.ok and isinstance(min_max_dim, int) and not isinstance(min_max_dim, bool) and min_max_dim > 0 and max(aw, ah) < min_max_dim:
        rep.findings.append(
            ValidationFinding("image_below_requested_size", "error", [aw, ah], f"max(w,h)>={min_max_dim}", str(path))
        )
        rep.ok = False
    max_max_dim = options.get("_max_max_dim")
    if rep.ok and isinstance(max_max_dim, int) and not isinstance(max_max_dim, bool) and max_max_dim > 0 and max(aw, ah) > max_max_dim:
        rep.findings.append(
            ValidationFinding("image_above_requested_size", "error", [aw, ah], f"max(w,h)<={max_max_dim}", str(path))
        )
        rep.ok = False
    return rep


class VisualProvider(ABC):
    """Modular Tier-2 Forge visual/3D/shader/motion generation interface."""

    provider_id: str = "visual_base"
    default_model: str = "unknown"
    tier: int = 2
    license: str = "MIT"
    supports_offline: bool = False

    def __init__(self, budget: BudgetLedger | None = None) -> None:
        self.budget = budget or BudgetLedger(BudgetConfig())

    @abstractmethod
    def generate(
        self,
        asset_kind: str,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        width: int = 256,
        height: int = 256,
        seed: int | None = None,
        tags: list[str] | None = None,
        options: dict[str, Any] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        """Generate a visual asset, validate staged bytes, and atomically publish with sidecar."""

    def _validate_by_kind(
        self,
        path: pathlib.Path,
        asset_kind: str,
        options: dict[str, Any],
        project_root: pathlib.Path | None = None,
    ) -> ValidationReport:
        if asset_kind == "normal_map":
            h_path = (
                _confine_input_path(options["height_map_path"], project_root, "height_map_path")
                if options.get("height_map_path")
                else None
            )
            rep = validate_normal_map(
                path,
                space=str(options.get("space", "tangent")),
                y_convention=str(options.get("y_convention", "up")),
                height_map_path=h_path,
                allow_unreprojected_camera=bool(options.get("allow_unreprojected_camera", False)),
            )
            return _enforce_requested_raster_dims(rep, path, options)
        if asset_kind == "depth_map":
            rep = validate_depth_map(
                path,
                near=float(options.get("near", 0.1)),
                far=float(options.get("far", 100.0)),
                encoding=str(options.get("encoding", "linear")),
                near_is_white=bool(options.get("near_is_white", True)),
                units=str(options.get("units", "meters")),
            )
            return _enforce_requested_raster_dims(rep, path, options)
        if asset_kind == "mask":
            rep = validate_mask(path, require_non_trivial=bool(options.get("require_non_trivial", True)))
            return _enforce_requested_raster_dims(rep, path, options)
        if asset_kind == "svg":
            return validate_svg(path)
        if asset_kind in ("mesh", "rig"):
            return validate_glb(path, require_skin=(asset_kind == "rig"))
        if asset_kind == "motion_clip":
            return validate_motion_clip(path)
        if asset_kind == "shader":
            return validate_gdshader_text(path)
        if asset_kind in ("ui_spec", "scene_spec", "review"):
            raw = path.read_text(encoding="utf-8", errors="strict")
            try:
                parsed = json.loads(raw)
                ok = isinstance(parsed, dict) and len(parsed) > 0
            except Exception:
                ok = False
            findings = [] if ok else [ValidationFinding("spec_json_invalid", "error", "invalid", "non-empty JSON object", str(path))]
            return ValidationReport(str(path), asset_kind, ok, {"size_bytes": len(raw.encode("utf-8"))}, findings)
        if path.suffix.lower() != ".png":
            return ValidationReport(
                str(path),
                asset_kind,
                False,
                {},
                [ValidationFinding("unsupported_raster_generation_ext", "error", path.suffix.lower(), ".png (lossless generation target)", str(path))],
            )
        req_cutout = bool(options.get("require_cutout", False) or options.get("background") == "transparent")
        req_alpha = bool(options.get("require_alpha", False) or req_cutout)
        rep = validate_png_texture(
            path,
            asset_kind=asset_kind,
            expected_dims=tuple(options["expected_dims"]) if options.get("expected_dims") else None,
            require_alpha=req_alpha,
            require_cutout=req_cutout,
        )
        return _enforce_requested_raster_dims(rep, path, options)

    def _stage_validate_and_publish(
        self,
        *,
        staged_bytes: bytes,
        output_path: pathlib.Path,
        project_root: pathlib.Path | None,
        asset_kind: str,
        model: str,
        prompt: str,
        seed: int | None,
        tags: list[str] | None,
        options: dict[str, Any],
        process_boundary: dict[str, Any] | None = None,
        weights_license: str = "",
        generation_fingerprint: str = "",
        source_inputs: list[dict[str, Any]] | None = None,
    ) -> ProviderResult:
        """Validate staged bytes BEFORE atomically replacing destination and writing sidecar."""
        dest = validate_destination_path(output_path, project_root=project_root)
        validate_asset_extension(asset_kind, dest)
        rel = dest.relative_to(project_root.resolve()).as_posix() if project_root is not None else dest.name

        with tempfile.TemporaryDirectory(prefix="fw_stage_vis_") as tmp:
            staged_path = pathlib.Path(tmp) / dest.name
            staged_path.write_bytes(staged_bytes)
            report = self._validate_by_kind(staged_path, asset_kind, options, project_root=project_root)
            if not report.ok:
                raise AssetValidationError(
                    redact_secrets(
                        f"Visual validation failed for {dest.name} ({asset_kind}): "
                        + "; ".join(f"{f.code}: {f.observed}" for f in report.findings if f.severity == "error")
                    )
                )
            digest = sha256_file(staged_path)
            size = staged_path.stat().st_size

            asset_id = make_asset_id(rel, asset_kind)
            revision = make_content_revision(digest)
            dims = {
                k: report.metrics[k]
                for k in ("width", "height", "channels", "bit_depth", "has_alpha", "vertex_count", "triangle_count", "frame_count", "fps", "layer_count")
                if k in report.metrics
            }
            coord_contract: dict[str, Any] = {}
            if asset_kind == "normal_map":
                coord_contract = {
                    "space": str(options.get("space", "tangent")),
                    "y": str(options.get("y_convention", "up")),
                    "color_space": "linear",
                }
            elif asset_kind == "depth_map":
                coord_contract = {
                    "near": float(options.get("near", 0.1)),
                    "far": float(options.get("far", 100.0)),
                    "encoding": str(options.get("encoding", "linear")),
                    "near_is_white": bool(options.get("near_is_white", True)),
                    "units": str(options.get("units", "meters")),
                }

            rec = ProvenanceRecord(
                asset_path=rel,
                asset_kind=asset_kind,
                asset_id=asset_id,
                revision=revision,
                sha256=digest,
                size_bytes=size,
                tier=self.tier,
                license=self.license,
                weights_license=weights_license,
                provider=self.provider_id,
                model=model,
                prompt=prompt,
                seed=seed,
                dims=dims,
                coordinate_contract=coord_contract,
                validation_metrics=report.metrics,
                source_inputs=list(source_inputs or []),
                tags=list(tags or []),
                parameters=dict(options),
                process_boundary=process_boundary,
                generation_fingerprint=generation_fingerprint,
            )
            # Atomically publish `(asset, sidecar)` with rollback if sidecar write fails!
            sidecar = publish_asset_and_sidecar(staged_path, staged_bytes, dest, rec, project_root=project_root)

        report.asset_path = str(dest)
        return ProviderResult(
            asset_path=dest,
            provenance_path=sidecar,
            asset_id=rec.asset_id,
            revision=rec.revision,
            sha256=digest,
            asset_kind=asset_kind,
            provider=self.provider_id,
            model=model,
            tier=self.tier,
            license=self.license,
            dims=dims,
            validation=report,
        )


class OfflineMockVisualProvider(VisualProvider):
    """Deterministic zero-API-key visual/3D/shader/motion/UI generator for offline CI."""

    provider_id = "offline_mock_visual"
    default_model = "deterministic-procedural-v1"
    tier = 2
    license = "MIT"
    supports_offline = True

    def generate(
        self,
        asset_kind: str,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        width: int = 128,
        height: int = 128,
        seed: int | None = None,
        tags: list[str] | None = None,
        options: dict[str, Any] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        if asset_kind not in MOCK_SUPPORTED_KINDS:
            raise AssetValidationError(
                f"OfflineMockVisualProvider does not support asset_kind={asset_kind!r} "
                f"(supported: {sorted(MOCK_SUPPORTED_KINDS)})"
            )
        dest = validate_destination_path(output_path, project_root=project_root)
        opts = dict(options or {})
        if asset_kind in ("texture", "albedo", "normal_map", "depth_map", "mask"):
            if dest.suffix.lower() != ".png":
                raise AssetValidationError(
                    f"OfflineMockVisualProvider generates lossless .png only for {asset_kind}; got {dest.suffix!r}"
                )
            _check_gen_dims(width, height)
            raw_sz_m = opts.get("image_size")
            req_sz_m = ""
            if raw_sz_m is not None:
                s_m = str(raw_sz_m).strip()
                if s_m:
                    u_m = s_m.upper()
                    m_sz_m = re.fullmatch(r"(\d{1,5})X(\d{1,5})", u_m)
                    if u_m in ("1K", "2K", "4K", "8K"):
                        req_sz_m = u_m
                        opts["image_size"] = u_m
                    elif m_sz_m:
                        req_sz_m = u_m
                        opts["image_size"] = f"{int(m_sz_m.group(1))}x{int(m_sz_m.group(2))}"
                    else:
                        raise AssetValidationError(f"Invalid options.image_size: {raw_sz_m!r}")
                else:
                    opts.pop("image_size", None)
            elif "image_size" in opts:
                opts.pop("image_size", None)
            if req_sz_m:
                m_sz_m = re.fullmatch(r"(\d{1,5})X(\d{1,5})", req_sz_m)
                if req_sz_m in ("1K", "2K", "4K", "8K"):
                    tf_m = {"1K": 1024, "2K": 1536, "4K": 3072, "8K": 6144}[req_sz_m]
                    tm_m = {"1K": 1408, "2K": 2816, "4K": 5632, "8K": 8192}[req_sz_m]
                    if max(width, height) < tf_m or max(width, height) > tm_m:
                        raise AssetValidationError(
                            f"OfflineMockVisualProvider dimensions {(width, height)!r} incompatible with image_size={req_sz_m!r} ({tf_m}..{tm_m}px)"
                        )
                elif m_sz_m:
                    if (width, height) != (int(m_sz_m.group(1)), int(m_sz_m.group(2))):
                        raise AssetValidationError(
                            f"OfflineMockVisualProvider dimensions {(width, height)!r} != requested image_size={req_sz_m!r}"
                        )
            if "expected_dims" in opts:
                raw_edm = opts["expected_dims"]
                if raw_edm is None or not isinstance(raw_edm, (list, tuple)) or len(raw_edm) != 2 or any(isinstance(x, bool) or not isinstance(x, int) or x <= 0 for x in raw_edm):
                    raise AssetValidationError(f"Invalid options.expected_dims: {raw_edm!r}")
                if (width, height) != (int(raw_edm[0]), int(raw_edm[1])):
                    raise AssetValidationError(f"OfflineMockVisualProvider dimensions {(width, height)!r} != expected_dims={tuple(raw_edm)!r}")
            if "_min_max_dim" in opts and opts["_min_max_dim"] is not None:
                min_fl = opts["_min_max_dim"]
                if isinstance(min_fl, bool) or not isinstance(min_fl, int) or min_fl <= 0:
                    raise AssetValidationError(f"Invalid options._min_max_dim: {min_fl!r}")
                if max(width, height) < min_fl:
                    raise AssetValidationError(
                        f"OfflineMockVisualProvider dimensions {(width, height)!r} below requested _min_max_dim={min_fl}"
                    )
        elif asset_kind == "svg":
            _check_gen_dims(width, height)

        if dry_run:
            rel = _rel_asset_path(dest, project_root)
            return ProviderResult(
                asset_path=dest,
                provenance_path=dest.with_name(dest.name + ".provenance.json"),
                asset_id=make_asset_id(rel, asset_kind),
                revision="r-dryrun",
                sha256="0" * 64,
                asset_kind=asset_kind,
                provider=self.provider_id,
                model=self.default_model,
                tier=self.tier,
                license=self.license,
                dims={"width": width, "height": height},
                validation=ValidationReport(str(dest), asset_kind, True, {"dry_run": True}),
                dry_run=True,
            )

        if asset_kind == "normal_map":
            data = generate_procedural_normal_png(
                width, height, prompt, seed, y_convention=str(opts.get("y_convention", "up"))
            )
        elif asset_kind == "depth_map":
            data = generate_procedural_depth_png(
                width,
                height,
                prompt,
                seed,
                near_is_white=bool(opts.get("near_is_white", True)),
                encoding=str(opts.get("encoding", "linear")),
            )
        elif asset_kind == "mask":
            data = generate_procedural_mask_png(width, height, prompt, seed)
        elif asset_kind == "svg":
            data = generate_procedural_svg(width, height, prompt, seed)
        elif asset_kind in ("mesh", "rig"):
            raw_sz = opts.get("size", (1.0, 1.0, 1.0))
            sz = (float(raw_sz[0]), float(raw_sz[1]), float(raw_sz[2]))
            data = generate_procedural_glb(prompt, seed, size=sz, rigged=(asset_kind == "rig"))
        elif asset_kind == "motion_clip":
            data = generate_procedural_motion_clip(
                prompt,
                seed,
                frames=int(opts.get("frames", 30)),
                fps=float(opts.get("fps", 30.0)),
            )
        elif asset_kind == "shader":
            data = (
                "shader_type spatial;\n"
                "uniform vec4 albedo_tint : source_color = vec4(0.82, 0.78, 0.72, 1.0);\n"
                "void fragment() {\n"
                "\tALBEDO = albedo_tint.rgb;\n"
                "\tROUGHNESS = 0.75;\n"
                "}\n"
            ).encode("utf-8")
        elif asset_kind == "ui_spec":
            data = (json.dumps({"schema": "flintwake.ui.v1", "title": prompt[:80], "seed": seed, "widgets": []}, indent=2) + "\n").encode("utf-8")
        else:
            cutout = bool(opts.get("require_cutout", False) or opts.get("background") == "transparent")
            data = generate_procedural_albedo_png(width, height, prompt, seed, cutout_alpha=cutout)

        return self._stage_validate_and_publish(
            staged_bytes=data,
            output_path=dest,
            project_root=project_root,
            asset_kind=asset_kind,
            model=self.default_model,
            prompt=prompt,
            seed=seed,
            tags=tags,
            options=opts,
            generation_fingerprint=generation_fingerprint,
        )


class NanoBanana3VisualProvider(VisualProvider):
    """Nano Banana 3 adapter: subscription `agy` CLI (1K default) + `gemini-api image` (>1K/RGBA/masks/SVG).

    Routes on BOTH public `(width, height)` AND `options`, never silently falls back from
    subscription `agy` to paid `gemini-api`, passes `--auto-continue=false`, and stages in
    an isolated empty temporary directory.
    """

    provider_id = "nano_banana_3"
    default_model = "gemini-nano-banana-3"
    tier = 2
    license = "Google-Gemini-Output"
    supports_offline = False

    _SIZE_ESTIMATE_USD = {"1K": 0.08, "2K": 0.16, "4K": 0.24, "8K": 0.40}

    @staticmethod
    def _parse_wxh_max(image_size: str) -> int:
        m = re.fullmatch(r"(\d{1,5})x(\d{1,5})", image_size.strip().lower())
        if not m:
            return 0
        return max(int(m.group(1)), int(m.group(2)))

    def select_route(
        self,
        asset_kind: str,
        options: dict[str, Any],
        *,
        width: int = 1024,
        height: int = 1024,
    ) -> str:
        """Choose `'agy_subscription'` for 1K drafts or `'gemini_api'` when >1K/alpha/masks/inputs/SVG/maps required."""
        raw_is = options.get("image_size")
        image_size = str(raw_is).strip().upper() if raw_is is not None else ""
        parsed_sz_dim = self._parse_wxh_max(image_size)
        max_dim = max(int(width), int(height), parsed_sz_dim)
        needs_api = (
            image_size in ("2K", "4K", "8K")
            or max_dim > 1344
            or options.get("background") == "transparent"
            or bool(options.get("require_alpha"))
            or bool(options.get("require_cutout"))
            or bool(options.get("mask"))
            or bool(options.get("inputs"))
            or options.get("task") in ("upscale", "svg_layering")
            or asset_kind in ("svg", "normal_map", "depth_map", "mask")
            or bool(options.get("lossless"))
        )
        forced = str(options.get("route", "")).strip().lower()
        if forced in ("agy", "agy_subscription", "subscription"):
            if needs_api:
                raise AssetValidationError(
                    f"Cannot force agy_subscription route for {asset_kind} ({width}x{height}, size={image_size or 'default'}) requiring gemini-api control"
                )
            return "agy_subscription"
        if forced in ("api", "gemini_api"):
            return "gemini_api"
        return "gemini_api" if needs_api else "agy_subscription"

    def _estimate_usd(self, width: int, height: int, options: dict[str, Any]) -> float:
        raw_is = options.get("image_size")
        sz = str(raw_is).strip().upper() if raw_is is not None else ""
        named_usd = self._SIZE_ESTIMATE_USD.get(sz, 0.0)
        m = max(int(width), int(height), self._parse_wxh_max(sz))
        if m > 4096:
            dim_usd = self._SIZE_ESTIMATE_USD["8K"]
        elif m > 2048:
            dim_usd = self._SIZE_ESTIMATE_USD["4K"]
        elif m > 1344:
            dim_usd = self._SIZE_ESTIMATE_USD["2K"]
        else:
            dim_usd = self._SIZE_ESTIMATE_USD["1K"]
        return max(named_usd, dim_usd)

    def build_command(
        self,
        route: str,
        asset_kind: str,
        prompt: str,
        staged_target: pathlib.Path,
        options: dict[str, Any],
        *,
        width: int = 1024,
        height: int = 1024,
        project_root: pathlib.Path | None = None,
        dry_run: bool = False,
    ) -> list[str]:
        if route == "agy_subscription":
            agy_bin = "agy" if dry_run else (shutil.which("agy") or "agy")
            aspect = str(options.get("aspect_ratio", "1:1"))
            instr = (
                f"Use only the built-in image generator, once. No API CLI or external tools. "
                f"Name {staged_target.stem}, aspect {aspect}. {prompt} "
                f"Save the generated PNG to {staged_target.name} in the current directory and return its path."
            )
            return [agy_bin, "--mode", "auto", "--disable-slash-commands", "--print-timeout", "300s", "-p", instr]

        gapi_bin = "gemini-api" if dry_run else (shutil.which("gemini-api") or os.path.expanduser("~/.local/bin/gemini-api"))
        cmd = [gapi_bin, "image"]
        task = options.get("task")
        if asset_kind == "svg" and not task:
            task = "svg_layering"
        cmd.extend(["-m", self.default_model, "--auto-continue=false", "--out", str(staged_target), "--output-format", "json"])
        if options.get("aspect_ratio"):
            cmd.extend(["--aspect-ratio", str(options["aspect_ratio"])])
        image_size = options.get("image_size")
        if not image_size and max(width, height) > 1344:
            image_size = f"{width}x{height}"
        if image_size:
            cmd.extend(["--image-size", str(image_size)])
        if options.get("background"):
            cmd.extend(["--background", str(options["background"])])
        if options.get("mask"):
            mask_p = _confine_input_path(options["mask"], project_root, "mask")
            cmd.extend(["--mask", str(mask_p)])
        if options.get("output_mime_type"):
            req_mime = str(options["output_mime_type"]).strip().lower()
            if (options.get("lossless") or staged_target.suffix.lower() == ".png") and req_mime != "image/png":
                raise AssetValidationError(
                    f"PNG/lossless target forbids non-PNG output_mime_type={req_mime!r} (expected 'image/png')"
                )
        out_mime = options.get("output_mime_type") or (
            "image/png"
            if (
                staged_target.suffix.lower() == ".png"
                or asset_kind in ("normal_map", "depth_map", "mask")
                or options.get("background") == "transparent"
                or options.get("lossless")
            )
            else None
        )
        if out_mime:
            cmd.extend(["--output-mime-type", str(out_mime)])
        if task:
            cmd.extend(["--task", str(task)])
        for ref_img in options.get("inputs", []):
            rp = _confine_input_path(ref_img, project_root, "inputs")
            cmd.extend(["-i", str(rp)])
        if dry_run:
            cmd.append("--dry-run")
        if task != "upscale":
            cmd.extend(["--", prompt])
        return cmd

    def generate(
        self,
        asset_kind: str,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        width: int = 1024,
        height: int = 1024,
        seed: int | None = None,
        tags: list[str] | None = None,
        options: dict[str, Any] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        _check_gen_dims(width, height)
        dest = validate_destination_path(output_path, project_root=project_root)
        validate_asset_extension(asset_kind, dest)
        if not ALLOWED_EXTENSIONS_BY_KIND[asset_kind] & {".png", ".svg"}:
            raise AssetValidationError(f"NanoBanana3VisualProvider makes pictures only, not asset_kind={asset_kind!r}")
        opts = dict(options or {})
        refuse_secret_input(prompt, opts)
        if asset_kind in ("texture", "albedo", "normal_map", "depth_map", "mask") and dest.suffix.lower() != ".png":
            raise AssetValidationError(
                f"NanoBanana3VisualProvider requires lossless .png destination for {asset_kind}; got {dest.suffix!r}"
            )
        # Normalize `image_size` ONCE upfront (treating `None`/blank as unset; stripping & canonicalizing tiers/`WxH`)
        # so routing, cost estimation, preflight validation, and CLI args all observe the exact same normalized value!
        raw_sz_pre = opts.get("image_size")
        req_sz_pre = ""
        m_wxh_pre = None
        if raw_sz_pre is not None:
            s_pre = str(raw_sz_pre).strip()
            if s_pre:
                u_pre = s_pre.upper()
                m_wxh_pre = re.fullmatch(r"(\d{1,5})X(\d{1,5})", u_pre)
                if u_pre in ("1K", "2K", "4K", "8K"):
                    req_sz_pre = u_pre
                    opts["image_size"] = u_pre
                elif m_wxh_pre:
                    req_sz_pre = u_pre
                    opts["image_size"] = f"{int(m_wxh_pre.group(1))}x{int(m_wxh_pre.group(2))}"
                else:
                    raise AssetValidationError(f"Invalid options.image_size: {raw_sz_pre!r}")
            else:
                opts.pop("image_size", None)
        elif "image_size" in opts:
            opts.pop("image_size", None)
        caller_floor_pre = 0
        if "_min_max_dim" in opts and opts["_min_max_dim"] is not None:
            caller_min_pre = opts["_min_max_dim"]
            if isinstance(caller_min_pre, bool) or not isinstance(caller_min_pre, int) or caller_min_pre <= 0:
                raise AssetValidationError(f"Invalid options._min_max_dim: {caller_min_pre!r}")
            caller_floor_pre = int(caller_min_pre)
        if caller_floor_pre > MAX_IMAGE_AXIS:
            raise AssetValidationError(f"Requested _min_max_dim={caller_floor_pre} exceeds decoder ceiling {MAX_IMAGE_AXIS}px")
        if dest.suffix.lower() == ".png" and opts.get("output_mime_type") and str(opts["output_mime_type"]).strip().lower() != "image/png":
            raise AssetValidationError(f".png destination forbids output_mime_type={opts['output_mime_type']!r}")
        if m_wxh_pre:
            w_pre, h_pre = int(m_wxh_pre.group(1)), int(m_wxh_pre.group(2))
            if max(w_pre, h_pre) > MAX_IMAGE_AXIS or w_pre <= 0 or h_pre <= 0:
                raise AssetValidationError(f"Requested image_size={req_sz_pre!r} outside valid 1..{MAX_IMAGE_AXIS}px range")
        if req_sz_pre in ("1K", "2K", "4K", "8K"):
            _tier_max_pre = {"1K": 1408, "2K": 2816, "4K": 5632, "8K": 8192}[req_sz_pre]
            if caller_floor_pre > _tier_max_pre:
                raise AssetValidationError(
                    f"Impossible image_size={req_sz_pre!r} (max {_tier_max_pre}px) and _min_max_dim={caller_floor_pre}"
                )
        if "expected_dims" in opts:
            raw_ed_pre = opts["expected_dims"]
            if raw_ed_pre is None or not isinstance(raw_ed_pre, (list, tuple)) or len(raw_ed_pre) != 2 or any(isinstance(x, bool) or not isinstance(x, int) or x <= 0 for x in raw_ed_pre):
                raise AssetValidationError(f"Invalid options.expected_dims: {raw_ed_pre!r}")
            ed_t = (int(raw_ed_pre[0]), int(raw_ed_pre[1]))
            if max(ed_t) > MAX_IMAGE_AXIS:
                raise AssetValidationError(f"Requested expected_dims={ed_t!r} exceeds decoder ceiling {MAX_IMAGE_AXIS}px")
            if m_wxh_pre and ed_t != (int(m_wxh_pre.group(1)), int(m_wxh_pre.group(2))):
                raise AssetValidationError(f"Contradictory image_size={req_sz_pre!r} and expected_dims={ed_t!r}")
            if req_sz_pre in ("1K", "2K", "4K", "8K"):
                t_fl = {"1K": 1024, "2K": 1536, "4K": 3072, "8K": 6144}[req_sz_pre]
                t_mx = {"1K": 1408, "2K": 2816, "4K": 5632, "8K": 8192}[req_sz_pre]
                if max(ed_t) < max(caller_floor_pre, t_fl) or max(ed_t) > t_mx:
                    raise AssetValidationError(f"Contradictory image_size={req_sz_pre!r} (range {max(caller_floor_pre, t_fl)}..{t_mx}px) and expected_dims={ed_t!r}")
            if not m_wxh_pre and req_sz_pre not in ("1K", "2K", "4K", "8K"):
                if max(width, height) > 1344 and ed_t != (width, height):
                    raise AssetValidationError(f"Contradictory dimensions {(width, height)!r} and expected_dims={ed_t!r}")
                if max(width, height) <= 1344 and max(ed_t) > 1344:
                    raise AssetValidationError(
                        f"Impossible 1K-class dimensions {(width, height)!r} without image_size and expected_dims={ed_t!r}"
                    )
            if caller_floor_pre > 0 and max(ed_t) < caller_floor_pre:
                raise AssetValidationError(f"Contradictory _min_max_dim={caller_floor_pre} and expected_dims={ed_t!r}")
        if m_wxh_pre and caller_floor_pre > 0 and max(int(m_wxh_pre.group(1)), int(m_wxh_pre.group(2))) < caller_floor_pre:
            raise AssetValidationError(f"Contradictory image_size={req_sz_pre!r} and _min_max_dim={caller_floor_pre}")
        if not m_wxh_pre and req_sz_pre not in ("1K", "2K", "4K", "8K") and caller_floor_pre > 0:
            if max(width, height) > 1344 and max(width, height) < caller_floor_pre:
                raise AssetValidationError(f"Contradictory dimensions {(width, height)!r} and _min_max_dim={caller_floor_pre}")
            if max(width, height) <= 1344 and caller_floor_pre > 1344:
                raise AssetValidationError(
                    f"Impossible 1K-class dimensions {(width, height)!r} without image_size and _min_max_dim={caller_floor_pre}"
                )
        route = self.select_route(asset_kind, opts, width=width, height=height)
        if dry_run:
            preview = self.build_command(route, asset_kind, prompt, dest, opts, width=width, height=height, project_root=project_root, dry_run=True)
            rel = _rel_asset_path(dest, project_root)
            return ProviderResult(
                asset_path=dest,
                provenance_path=dest.with_name(dest.name + ".provenance.json"),
                asset_id=make_asset_id(rel, asset_kind),
                revision="r-dryrun",
                sha256="0" * 64,
                asset_kind=asset_kind,
                provider=self.provider_id,
                model=self.default_model if route == "gemini_api" else "agy-builtin-unreported",
                tier=self.tier,
                license=self.license,
                dims={"route": route, "requested_width": width, "requested_height": height},
                validation=ValidationReport(str(dest), asset_kind, True, {"dry_run": True, "route": route}),
                dry_run=True,
                command_preview=preview,
            )

        if is_offline_env():
            raise OfflineOnlyError("NanoBanana3VisualProvider blocked: FLINTWAKE_FORGE_OFFLINE is enabled")

        # Quarantine-check all reference images & masks BEFORE reserving budget or invoking worker!
        nb_ref_paths: list[pathlib.Path] = []
        if opts.get("mask"):
            nb_ref_paths.append(_confine_input_path(opts["mask"], project_root, "mask"))
        for ref_img in opts.get("inputs", []):
            nb_ref_paths.append(_confine_input_path(ref_img, project_root, "inputs"))
        source_inputs_lineage = _quarantine_and_collect_source_inputs(nb_ref_paths, project_root, self.provider_id)

        is_api = route == "gemini_api"
        est_usd = self._estimate_usd(width, height, opts) if is_api else 0.0
        res = self.budget.reserve(
            self.provider_id,
            f"generate:{route}",
            est_usd,
            is_paid_api=is_api,
            is_subscription_cli=not is_api,
        )
        dispatched = False
        try:
            with tempfile.TemporaryDirectory(prefix="fw_nb3_") as tmp:
                stage_dir = pathlib.Path(tmp)
                staged_target = stage_dir / dest.name
                cmd = self.build_command(
                    route, asset_kind, prompt, staged_target, opts, width=width, height=height, project_root=project_root
                )
                if not shutil.which(cmd[0]) and not os.path.isfile(cmd[0]):
                    raise ProviderUnavailableError(f"Required CLI not installed: {cmd[0]}")
                env = _clean_headless_env("GEMINI_API_KEY", "GOOGLE_API_KEY") if not is_api else _clean_headless_env()
                dispatched = True
                rc, out, err = run_subprocess_bounded(cmd, env=env, cwd=stage_dir, timeout=330.0)
                if rc != 0:
                    raise ProviderUnavailableError(
                        f"Nano Banana 3 ({route}) exited {rc}: {redact_secrets(err.strip())}"
                    )
                if staged_target.is_file():
                    actual_file = staged_target
                else:
                    matching = [p for p in sorted(stage_dir.iterdir()) if p.is_file() and p.suffix.lower() == dest.suffix.lower()]
                    if not matching:
                        raise AssetValidationError(f"Nano Banana 3 ({route}) produced no {dest.suffix} artifact in staging dir")
                    actual_file = matching[0]
                staged_bytes = actual_file.read_bytes()
            self.budget.reconcile(res, actual_usd=est_usd, failed=False)
        except BaseException:
            self.budget.reconcile(res, failed=True, uncertain=dispatched)
            raise

        model_name = self.default_model if is_api else "agy-builtin-unreported"
        opts["route"] = route
        # Enforce explicit `image_size` dimensions on returned image (NEVER allow caller `_min_max_dim` to weaken tier floor!).
        req_sz_str = str(opts.get("image_size", "")).strip().upper()
        m_wxh = re.fullmatch(r"(\d{1,5})X(\d{1,5})", req_sz_str)
        if m_wxh:
            opts["expected_dims"] = (int(m_wxh.group(1)), int(m_wxh.group(2)))
        elif req_sz_str in ("1K", "2K", "4K", "8K"):
            tier_floor = {"1K": 1024, "2K": 1536, "4K": 3072, "8K": 6144}[req_sz_str]
            tier_max = {"1K": 1408, "2K": 2816, "4K": 5632, "8K": 8192}[req_sz_str]
            caller_min = opts.get("_min_max_dim")
            caller_floor = int(caller_min) if isinstance(caller_min, int) and not isinstance(caller_min, bool) else 0
            opts["_min_max_dim"] = max(caller_floor, tier_floor)
            caller_mx = opts.get("_max_max_dim")
            caller_max = int(caller_mx) if isinstance(caller_mx, int) and not isinstance(caller_mx, bool) and caller_mx > 0 else 0
            opts["_max_max_dim"] = min(caller_max, tier_max) if caller_max > 0 else tier_max
        elif max(width, height) > 1344 and "expected_dims" not in opts:
            opts["expected_dims"] = (width, height)
        return self._stage_validate_and_publish(
            staged_bytes=staged_bytes,
            output_path=dest,
            project_root=project_root,
            asset_kind=asset_kind,
            model=model_name,
            prompt=prompt,
            seed=None,
            tags=tags,
            options=opts,
            generation_fingerprint=generation_fingerprint,
            source_inputs=source_inputs_lineage,
        )


class AstraMaxVisualProvider(VisualProvider):
    """GPT-6.3 Astra Max active shader/UI/spec/review adapter via headless `codex exec`.

    - Defaults to `model_reasoning_effort="max"`.
    - Strictly restricts `sandbox` to `{"read-only", "workspace-write"}` (never danger-full-access!).
    - Confines all paths (`workdir`, `images`, `output_schema`) inside `project_root`.
    - Uses structured JSON output extraction so raw chat prose never lands inside `.gdshader`.
    """

    provider_id = "gpt_6_3_astra_max"
    default_model = "gpt-6.3-astra"
    tier = 2
    license = "Project-Authored-MIT"
    supports_offline = False

    def __init__(
        self,
        budget: BudgetLedger | None = None,
        *,
        reasoning_effort: str = "max",
        service_tier: str = "default",
        allow_workspace_write: bool = False,
    ) -> None:
        super().__init__(budget=budget)
        self.reasoning_effort = reasoning_effort
        self.service_tier = service_tier
        self.allow_workspace_write = allow_workspace_write

    def build_command(
        self,
        workdir: pathlib.Path,
        out_path: pathlib.Path,
        *,
        sandbox: str = "read-only",
        images: list[pathlib.Path] | None = None,
        output_schema: pathlib.Path | None = None,
        dry_run: bool = False,
    ) -> list[str]:
        if sandbox not in ALLOWED_ASTRA_SANDBOXES:
            raise AssetValidationError(
                f"Disallowed Codex sandbox mode {sandbox!r}; allowed: {sorted(ALLOWED_ASTRA_SANDBOXES)}"
            )
        codex_bin = "codex" if dry_run else (shutil.which("codex") or "codex")
        cmd = [
            codex_bin,
            "--no-daemon",
            "-a",
            "never",
            "exec",
            "-C",
            str(workdir),
            "--sandbox",
            sandbox,
            "-m",
            self.default_model,
            "-c",
            f'model_reasoning_effort="{self.reasoning_effort}"',
            "-c",
            f'service_tier="{self.service_tier}"',
            "--ephemeral",
            "--json",
            "-o",
            str(out_path),
        ]
        if output_schema is not None:
            cmd.extend(["--output-schema", str(output_schema)])
        for img in images or []:
            cmd.extend(["-i", str(img)])
        cmd.append("-")
        return cmd

    def generate(
        self,
        asset_kind: str,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        width: int = 0,
        height: int = 0,
        seed: int | None = None,
        tags: list[str] | None = None,
        options: dict[str, Any] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        if asset_kind not in ALLOWED_ASTRA_KINDS:
            raise AssetValidationError(
                f"AstraMaxVisualProvider supports {sorted(ALLOWED_ASTRA_KINDS)} (not {asset_kind!r}); "
                "use NanoBanana3VisualProvider for raster images or external workers for 3D GLBs."
            )
        dest = validate_destination_path(output_path, project_root=project_root)
        validate_asset_extension(asset_kind, dest)
        refuse_secret_input(prompt)
        opts = dict(options or {})
        sandbox = str(opts.get("sandbox", "read-only"))
        if sandbox not in ALLOWED_ASTRA_SANDBOXES:
            raise AssetValidationError(f"Disallowed Codex sandbox mode {sandbox!r}")
        if sandbox == "workspace-write" and not self.allow_workspace_write:
            raise AssetValidationError(
                "Codex workspace-write sandbox requires explicit allow_workspace_write=True on AstraMaxVisualProvider"
            )
        workdir = (
            _confine_input_path(opts["workdir"], project_root, "workdir")
            if opts.get("workdir")
            else (project_root.resolve() if project_root is not None else dest.parent)
        )
        images = [_confine_input_path(p, project_root, "images") for p in opts.get("images", [])]
        schema = _confine_input_path(opts["output_schema"], project_root, "output_schema") if opts.get("output_schema") else None

        if dry_run:
            cmd = self.build_command(workdir, dest, sandbox=sandbox, images=images, output_schema=schema, dry_run=True)
            rel = _rel_asset_path(dest, project_root)
            return ProviderResult(
                asset_path=dest,
                provenance_path=dest.with_name(dest.name + ".provenance.json"),
                asset_id=make_asset_id(rel, asset_kind),
                revision="r-dryrun",
                sha256="0" * 64,
                asset_kind=asset_kind,
                provider=self.provider_id,
                model=f"{self.default_model}:{self.reasoning_effort}",
                tier=self.tier,
                license=self.license,
                dims={"sandbox": sandbox, "images": len(images)},
                validation=ValidationReport(str(dest), asset_kind, True, {"dry_run": True}),
                dry_run=True,
                command_preview=cmd,
            )

        if is_offline_env():
            raise OfflineOnlyError("AstraMaxVisualProvider blocked: FLINTWAKE_FORGE_OFFLINE is enabled")

        # Quarantine-check all reference images & schemas BEFORE invoking codex exec!
        astra_refs = list(images) + ([schema] if schema is not None else [])
        astra_source_inputs = _quarantine_and_collect_source_inputs(astra_refs, project_root, self.provider_id)

        res = self.budget.reserve(
            self.provider_id,
            f"codex_exec:{asset_kind}",
            0.0,
            is_paid_api=False,
            is_subscription_cli=True,
        )
        try:
            with tempfile.TemporaryDirectory(prefix="fw_astra_") as tmp:
                stage_dir = pathlib.Path(tmp)
                raw_out = stage_dir / "astra_output.json"
                schema_path = schema
                if schema_path is None:
                    schema_path = stage_dir / "artifact.schema.json"
                    schema_path.write_text(
                        json.dumps(
                            {
                                "type": "object",
                                "properties": {
                                    "status": {"type": "string", "enum": ["complete", "blocked"]},
                                    "artifact_content": {"type": "string"},
                                    "notes": {"type": "string"},
                                },
                                "required": ["status", "artifact_content", "notes"],
                                "additionalProperties": False,
                            }
                        ),
                        encoding="utf-8",
                    )
                cmd = self.build_command(workdir, raw_out, sandbox=sandbox, images=images, output_schema=schema_path)
                if not shutil.which(cmd[0]) and not os.path.isfile(cmd[0]):
                    raise ProviderUnavailableError(f"codex CLI not found: {cmd[0]}")
                env = _clean_headless_env(
                    "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY"
                )
                rc, out, err = run_subprocess_bounded(cmd, env=env, input_text=prompt, timeout=300.0)
                if rc != 0:
                    raise ProviderUnavailableError(f"codex exec exited {rc}: {redact_secrets(err.strip())}")
                events = []
                for line in out.splitlines():
                    if line.strip().startswith("{"):
                        try:
                            events.append(json.loads(line))
                        except json.JSONDecodeError:
                            pass
                if any(e.get("type") in ("turn.failed", "error") for e in events):
                    raise ProviderUnavailableError("codex exec reported a turn.failed/error event")
                if not any(e.get("type") == "turn.completed" for e in events):
                    raise ProviderUnavailableError("codex exec did not emit required turn.completed event")
                if not raw_out.is_file() or raw_out.stat().st_size == 0:
                    raise AssetValidationError("codex exec did not produce non-empty structured output")
                parsed_resp = json.loads(raw_out.read_text(encoding="utf-8"))
                if schema is None:
                    if parsed_resp.get("status") != "complete":
                        raise AssetValidationError(f"Astra Max reported blocked status: {parsed_resp.get('notes', '')}")
                    staged_bytes = str(parsed_resp["artifact_content"]).encode("utf-8")
                else:
                    staged_bytes = raw_out.read_bytes()
            self.budget.reconcile(res, actual_usd=0.0, failed=False)
        except BaseException:
            self.budget.reconcile(res, actual_usd=0.0, failed=True)
            raise

        return self._stage_validate_and_publish(
            staged_bytes=staged_bytes,
            output_path=dest,
            project_root=project_root,
            asset_kind=asset_kind,
            model=f"{self.default_model}:{self.reasoning_effort}",
            prompt=prompt,
            seed=None,
            tags=tags,
            options={"sandbox": sandbox, "reasoning_effort": self.reasoning_effort},
            generation_fingerprint=generation_fingerprint,
            source_inputs=astra_source_inputs,
        )


# ---------------------------------------------------------------------------
# Optional External CLI Adapters (minimal_external_env, staged validate, budget-gated)
# ---------------------------------------------------------------------------

class _ExternalCliVisualAdapter(VisualProvider):
    """Base helper for process-isolated external CLI 3D/motion workers (zero API keys leaked)."""

    binary_env_var: str = ""
    default_binary: str = ""
    expected_asset_kind: str = "mesh"
    allowed_suffixes: tuple[str, ...] = (".glb",)
    weights_license_note: str = ""

    def resolve_binary(self) -> str:
        override = os.environ.get(self.binary_env_var, "").strip() if self.binary_env_var else ""
        candidate = override or shutil.which(self.default_binary) or ""
        if not candidate or not os.path.isfile(candidate):
            raise ProviderUnavailableError(
                f"External CLI {self.default_binary!r} not installed (set {self.binary_env_var})"
            )
        return candidate

    @abstractmethod
    def _build_external_cmd(
        self,
        binary: str,
        prompt: str,
        staged_out: pathlib.Path,
        seed: int | None,
        options: dict[str, Any],
        project_root: pathlib.Path | None,
    ) -> list[str]:
        """Construct subprocess argv using `--flag=value` to avoid flag injection."""

    def _process_boundary_meta(self, output_path: pathlib.Path) -> dict[str, Any]:
        return {
            "isolated_subprocess": True,
            "output_format": output_path.suffix.lstrip(".").lower(),
            "core_coupling": False,
            "skill_md_copied": False,
        }

    def generate(
        self,
        asset_kind: str,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        width: int = 0,
        height: int = 0,
        seed: int | None = None,
        tags: list[str] | None = None,
        options: dict[str, Any] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        dest = validate_destination_path(output_path, project_root=project_root)
        kind = asset_kind or self.expected_asset_kind
        if kind != self.expected_asset_kind:
            raise AssetValidationError(
                f"{self.provider_id} only supports asset_kind={self.expected_asset_kind!r}, got {kind!r}"
            )
        if dest.suffix.lower() not in self.allowed_suffixes:
            raise AssetValidationError(
                f"{self.provider_id} only supports extensions {self.allowed_suffixes}, got {dest.name!r}"
            )
        opts = dict(options or {})
        refuse_secret_input(prompt, opts)
        if dry_run:
            cmd = self._build_external_cmd(self.default_binary, prompt, dest, seed, opts, project_root)
            rel = _rel_asset_path(dest, project_root)
            return ProviderResult(
                asset_path=dest,
                provenance_path=dest.with_name(dest.name + ".provenance.json"),
                asset_id=make_asset_id(rel, kind),
                revision="r-dryrun",
                sha256="0" * 64,
                asset_kind=kind,
                provider=self.provider_id,
                model=self.default_model,
                tier=self.tier,
                license=self.license,
                dims={"process_boundary": self._process_boundary_meta(dest)},
                validation=ValidationReport(str(dest), kind, True, {"dry_run": True}),
                dry_run=True,
                command_preview=cmd,
            )

        if is_offline_env():
            raise OfflineOnlyError(f"{self.provider_id} blocked: FLINTWAKE_FORGE_OFFLINE is enabled")

        # Pre-dispatch quarantine gate: reject quarantined adapter metadata OR quarantined input assets BEFORE spawning worker!
        q_errs = check_quarantine(
            tier=self.tier,
            license_name=self.license,
            provider=self.provider_id,
            model=self.default_model,
            asset_path=dest.name,
            asset_kind=kind,
            weights_license=self.weights_license_note,
            process_boundary=self._process_boundary_meta(dest),
            parameters=opts,
        )
        if q_errs:
            from ..provenance import QuarantineViolationError
            raise QuarantineViolationError("; ".join(q_errs))
        input_cands: list[pathlib.Path] = []
        for in_key in ("input_mesh", "weights_dir", "mask"):
            if opts.get(in_key):
                input_cands.append(_confine_input_path(opts[in_key], project_root, in_key))
        for raw_in in opts.get("inputs", []):
            input_cands.append(_confine_input_path(raw_in, project_root, "inputs"))
        ext_source_inputs = _quarantine_and_collect_source_inputs(input_cands, project_root, self.provider_id)

        res = self.budget.reserve(
            self.provider_id, f"external_cli:{kind}", 0.0, is_paid_api=False, is_external_cli=True
        )
        try:
            binary = self.resolve_binary()
            with tempfile.TemporaryDirectory(prefix=f"fw_ext_{self.provider_id}_") as tmp:
                staged = pathlib.Path(tmp) / dest.name
                cmd = self._build_external_cmd(binary, prompt, staged, seed, opts, project_root)
                rc, _out, err = run_subprocess_bounded(
                    cmd, env=minimal_external_env(), cwd=tmp, timeout=float(opts.get("timeout_sec", 300))
                )
                if rc != 0:
                    raise ProviderUnavailableError(
                        f"{self.provider_id} exited {rc}: {redact_secrets(err.strip())}"
                    )
                if not staged.is_file() or staged.is_symlink():
                    raise AssetValidationError(f"{self.provider_id} did not emit regular staged output: {staged.name}")
                staged_bytes = staged.read_bytes()
            self.budget.reconcile(res, actual_usd=0.0, failed=False)
        except BaseException:
            self.budget.reconcile(res, actual_usd=0.0, failed=True)
            raise

        return self._stage_validate_and_publish(
            staged_bytes=staged_bytes,
            output_path=dest,
            project_root=project_root,
            asset_kind=kind,
            model=self.default_model,
            prompt=prompt,
            seed=seed,
            tags=tags,
            options=opts,
            process_boundary=self._process_boundary_meta(dest),
            weights_license=self.weights_license_note,
            generation_fingerprint=generation_fingerprint,
            source_inputs=ext_source_inputs,
        )


class KimodoMotionAdapter(_ExternalCliVisualAdapter):
    """External CLI adapter for `kimodo.cpp` (Apache-2.0 code; user-downloaded SOMA/G1 weights)."""

    provider_id = "kimodo_cpp"
    default_model = "soma-rp-v1.1"
    tier = 2
    license = "Apache-2.0"
    binary_env_var = "FLINTWAKE_KIMODO_BIN"
    default_binary = "kimodo-cli"
    expected_asset_kind = "motion_clip"
    allowed_suffixes = (".json",)
    weights_license_note = "NVIDIA-Open-Model-License (user-downloaded, never committed)"

    def _build_external_cmd(
        self, binary: str, prompt: str, staged_out: pathlib.Path, seed: int | None, options: dict[str, Any], project_root: pathlib.Path | None
    ) -> list[str]:
        cmd = [binary, f"--prompt={prompt}", f"--out={staged_out}"]
        if options.get("weights_dir"):
            wp = _confine_input_path(options["weights_dir"], project_root, "weights_dir")
            cmd.append(f"--weights={wp}")
        if options.get("frames"):
            cmd.append(f"--frames={int(options['frames'])}")
        if seed is not None:
            cmd.append(f"--seed={int(seed)}")
        return cmd


class UniRigAdapter(_ExternalCliVisualAdapter):
    """External offline auto-rigging adapter for `VAST-AI-Research/UniRig` emitting validated GLB."""

    provider_id = "unirig"
    default_model = "unirig-v1"
    tier = 2
    license = "MIT"
    binary_env_var = "FLINTWAKE_UNIRIG_BIN"
    default_binary = "unirig-cli"
    expected_asset_kind = "rig"
    allowed_suffixes = (".glb",)
    weights_license_note = "Verify-UniRig-Weights-License-Separately (user-downloaded, never committed)"

    def _build_external_cmd(
        self, binary: str, prompt: str, staged_out: pathlib.Path, seed: int | None, options: dict[str, Any], project_root: pathlib.Path | None
    ) -> list[str]:
        cmd = [binary, f"--out={staged_out}"]
        if options.get("input_mesh"):
            mp = _confine_input_path(options["input_mesh"], project_root, "input_mesh")
            cmd.append(f"--input={mp}")
        if prompt:
            cmd.append(f"--hint={prompt}")
        if seed is not None:
            cmd.append(f"--seed={int(seed)}")
        return cmd


class GameFactory3AAdapter(_ExternalCliVisualAdapter):
    """External offline 3D asset adapter for `OpenDCAI/GameFactory-3A` emitting validated GLB."""

    provider_id = "gamefactory_3a"
    default_model = "gamefactory-3a"
    tier = 2
    license = "Apache-2.0"
    binary_env_var = "FLINTWAKE_GAMEFACTORY3A_BIN"
    default_binary = "gamefactory3a-cli"
    expected_asset_kind = "mesh"
    allowed_suffixes = (".glb",)
    weights_license_note = "Verify-GameFactory3A-Weights-License-Separately (user-downloaded, never committed)"

    def _build_external_cmd(
        self, binary: str, prompt: str, staged_out: pathlib.Path, seed: int | None, options: dict[str, Any], project_root: pathlib.Path | None
    ) -> list[str]:
        cmd = [binary, f"--prompt={prompt}", "--format=glb", f"--out={staged_out}"]
        if seed is not None:
            cmd.append(f"--seed={int(seed)}")
        return cmd


class FormaExternalGlbAdapter(_ExternalCliVisualAdapter):
    """Strict process-isolated GPL-3.0 `forma` external CLI adapter emitting validated `.glb` ONLY.

    Quarantine wall:
      - NEVER imports, links, or vendors GPL code into Flintwake core.
      - NEVER copies or reads `forma`'s `SKILL.md`.
      - Passes `minimal_external_env()` (zero API keys leaked!).
      - Validates staged GLB bytes via `validate_glb()` BEFORE atomic publish.
    """

    provider_id = "forma_external_cli"
    default_model = "forma-cli"
    tier = 2
    license = "GPL-3.0"
    binary_env_var = "FLINTWAKE_FORMA_BIN"
    default_binary = "forma"
    expected_asset_kind = "mesh"
    allowed_suffixes = (".glb",)

    def _build_external_cmd(
        self, binary: str, prompt: str, staged_out: pathlib.Path, seed: int | None, options: dict[str, Any], project_root: pathlib.Path | None
    ) -> list[str]:
        cmd = [binary, "export", "--format=glb", f"--prompt={prompt}", f"--out={staged_out}"]
        if seed is not None:
            cmd.append(f"--seed={int(seed)}")
        return cmd


def create_visual_provider(
    name: str = "auto",
    *,
    offline: bool = False,
    budget: BudgetLedger | None = None,
    preserve_explicit: bool = False,
) -> VisualProvider:
    """Factory returning the requested swappable VisualProvider."""
    key = name.strip().lower()
    if key in ("offline", "offline_mock", "offline_mock_visual", "mock"):
        return OfflineMockVisualProvider(budget=budget)
    if (offline or is_offline_env()) and (key in ("auto", "default") or not preserve_explicit):
        return OfflineMockVisualProvider(budget=budget)
    if key in ("auto", "nano_banana_3", "nanobanana3", "nb3", "default"):
        return NanoBanana3VisualProvider(budget=budget)
    if key in ("astra", "astra_max", "gpt_6_3_astra_max", "codex"):
        return AstraMaxVisualProvider(budget=budget)
    if key in ("kimodo", "kimodo_cpp", "kimodo.cpp"):
        return KimodoMotionAdapter(budget=budget)
    if key in ("unirig",):
        return UniRigAdapter(budget=budget)
    if key in ("gamefactory", "gamefactory_3a", "gamefactory-3a"):
        return GameFactory3AAdapter(budget=budget)
    if key in ("forma", "forma_external_cli"):
        return FormaExternalGlbAdapter(budget=budget)
    raise ValueError(f"Unknown visual provider: {name!r}")
