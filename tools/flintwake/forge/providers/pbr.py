"""Tier-2 Offline Forge PBR Material Provider (`Comfy-Org/Comfy-Tatami`).

Pure Python stdlib adapter (zero third-party runtime dependencies, zero engine
build prerequisite) turning a flat top-down albedo/texture image into a 5-map
PBR material set (`basecolor`, `normal`, 16-bit `height`, `roughness`, `ao`)
plus an optional Godot ORM (`R=AO, G=Roughness, B=0`) packed texture and
canonical `*.provenance.json` sidecars cached in Forge's SQLite provenance memory.

Empirical Normal Y-Polarity Proof (Colab L4, ComfyUI 0.49.0, 2026-12-17):
  - `Comfy-Org/Comfy-Tatami` (`comfy_tatami_normal.safetensors` +
    `MarigoldV2PostProcess(prediction="normals")`) outputs **OpenGL `+Y` up**
    tangent-space normals directly:
      1. Synthetic raised dome (`height_center=65535 > bg=8638`): top slope
         `G = 134.5..161.1 > 128`, bottom slope `G = 110.2..78.1 < 128`,
         `corr(G, +dh/dy) = +0.7246`.
      2. Real natural-material textures (`granite`/`silverpine`/`humus`/`schist`):
         `corr(G, +dh/dy) = +0.2686..+0.6806` and positive correlation
         `+0.3304..+0.5017` against existing OpenGL `+Y` baseline normal maps.
      3. Live Flintwake Forward+ albedo-free dome lit strictly from TOP (`+Y`):
         unflipped Tatami normal `top_luma=145.80` vs `bot_luma=55.69` (`+90.12`),
         whereas green-flipped (`255-G`) inverted to `delta=-64.05`.
  - Default `source_y_convention` is therefore `"up"` (identity to Godot/Flintwake
    OpenGL `+Y`), while `convert_normal_map_y_convention()` / `flip_normal_map_green_png()`
    provides exact lossless DirectX (`-Y` / `"down"`) <-> OpenGL (`+Y` / `"up"`)
    conversion whenever an alternate workflow or target convention is requested.

Upstream Attribution & Process Boundary (`Apache-2.0` weights, NEVER committed):
  - Weights: `Comfy-Org/Comfy-Tatami` (Rolland & Comfy Org, 2026, Apache-2.0),
    `Qwen/Qwen-Image-Edit-2509` (Apache-2.0), `huawei-bayerlab/marigold-v2-0`
    (Pavlovic et al., ACM TOG 2026, Apache-2.0).
  - Workflow reference: `Comfy-Org/workflow_templates` (`image_tatami_i2mat.json`, MIT).
  - Execution boundary: ComfyUI runs strictly as an isolated remote/external server
    process (HTTP endpoint or ephemeral private Colab VM), never linked or vendored
    into Flintwake core.
  - Honesty note: Comfy Tatami does NOT predict metalness (`metalness: null`);
    optional ORM packing zeros the blue channel (`B=0`, dielectric default).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import hashlib
import http.client
import ipaddress
import json
import math
import os
import pathlib
import re
import shutil
import struct
import sys
import tarfile
import tempfile
import time
from typing import Any, Sequence
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib

from ..memory import (
    AssetMemoryIndex,
    EmbeddingProvider,
    LocalHashEmbeddingProvider,
    compute_generation_fingerprint,
)
from ..provenance import (
    ProvenanceRecord,
    QuarantineViolationError,
    check_quarantine,
    make_asset_id,
    make_content_revision,
    publish_asset_and_sidecar,
    sha256_bytes,
    sidecar_path_for,
    verify_asset_provenance,
    write_provenance,
)
from . import (
    AssetValidationError,
    BudgetConfig,
    BudgetLedger,
    OfflineOnlyError,
    ProviderResult,
    ProviderUnavailableError,
    ValidationFinding,
    ValidationReport,
    asset_lock,
    fsync_dir,
    is_offline_env,
    minimal_external_env,
    redact_secrets,
    run_subprocess_bounded,
    validate_asset_extension,
    validate_destination_path,
)
from .visual import (
    ALLOWED_Y_CONVENTIONS,
    MAX_IMAGE_AXIS,
    MAX_IMAGE_PIXELS,
    MAX_PNG_FILE_BYTES,
    _confine_input_path,
    _png_chunk,
    _quarantine_and_collect_source_inputs,
    _to_rgba8,
    decode_png,
    encode_png_gray16,
    encode_png_rgba,
    validate_depth_map,
    validate_normal_map,
    validate_png_texture,
)

TATAMI_LICENSE = "Apache-2.0"
TATAMI_MODEL_ID = "Comfy-Org/Comfy-Tatami"
TATAMI_HF_REPO = "Comfy-Org/Comfy-Tatami"
# Mutable default branch; pass an immutable 40-char HF commit SHA via `model_weights_rev`/`hf_revision` for pinned builds.
TATAMI_HF_REVISION = "main"
TATAMI_COMFYUI_MIN_VERSION = "0.49.0"
TATAMI_WORKFLOW_TEMPLATE_REF = "Comfy-Org/workflow_templates:templates/image_tatami_i2mat.json (MIT)"
TATAMI_WEIGHTS_LICENSE = (
    "Apache-2.0 (Comfy-Org/Comfy-Tatami; Qwen/Qwen-Image-Edit-2509; "
    "huawei-bayerlab/marigold-v2-0; user-downloaded, never committed)"
)
TATAMI_ATTRIBUTION = (
    "Comfy-Org/Comfy-Tatami (Rolland & Comfy Org, 2026, Apache-2.0); "
    "Qwen/Qwen-Image-Edit-2509 (Apache-2.0); "
    "Marigold-V2 (Pavlovic et al., ACM TOG 2026, Apache-2.0); "
    "workflow template MIT"
)
TATAMI_METALNESS_NOTE = (
    "Comfy Tatami does not predict metalness (metalness=null); "
    "optional Godot ORM sets B=0 (dielectric default)."
)

# Empirically verified on Colab L4 (ComfyUI 0.49.0) + live Flintwake Forward+:
# MarigoldV2PostProcess(normals) normalizes unit vectors without Y-flip -> OpenGL +Y up.
TATAMI_EMPIRICAL_SOURCE_Y = "up"

TATAMI_UPSTREAM_WEIGHTS: dict[str, Any] = {
    "diffusion_model": "qwen_image_edit_2509_int8_convrot.safetensors",
    "loras": {
        "basecolor": "comfy_tatami_basecolor.safetensors",
        "normal": "comfy_tatami_normal.safetensors",
        "height": "comfy_tatami_height.safetensors",
        "roughness": "comfy_tatami_roughness.safetensors",
        "ao": "comfy_tatami_ao.safetensors",
    },
    "embeddings": {
        "albedo": "marigold_v2_albedo_conditioning.safetensors",
        "depth": "marigold_v2_depth_conditioning.safetensors",
        "normals": "marigold_v2_normals_conditioning.safetensors",
    },
    "vaes": {
        "albedo": "marigold_v2_albedo_vae.safetensors",
        "depth": "marigold_v2_depth_log_stage2_vae.safetensors",
        "normals": "marigold_v2_normals_vae.safetensors",
    },
}

PBR_CORE_MAPS = ("basecolor", "normal", "height", "roughness", "ao")

PBR_POSTPROCESS_VERSION = 2
MAX_SEED_UINT64 = 0xFFFFFFFFFFFFFFFF
DEFAULT_MAX_BORDER_DELTA = 0.015
DEFAULT_MIN_NORMAL_HEIGHT_CORR = 0.50
DEFAULT_BORDER_BAND_PX = 12
EXR_PIXEL_TYPES = frozenset({"float32", "half"})
DOWNSAMPLE_METHODS = frozenset({"box", "lanczos"})

# Physically grounded micro-roughness remap presets: (out_min, out_max, gamma) or None for exact pass-through.
MATERIAL_ROUGHNESS_PRESETS: dict[str, tuple[float, float, float] | None] = {
    "raw": None,
    "canvas": (0.74, 0.96, 1.0),
    "wood": (0.48, 0.88, 1.05),
    "granite": (0.34, 0.86, 1.0),
    "moss": (0.78, 0.98, 0.95),
    "ash": (0.86, 0.99, 1.0),
    "painted_metal": (0.22, 0.68, 1.1),
}


def _srgb_u8_to_linear_lut() -> tuple[float, ...]:
    lut = []
    for i in range(256):
        c = i / 255.0
        lut.append(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4)
    return tuple(lut)


_SRGB_U8_TO_LIN = _srgb_u8_to_linear_lut()


def _linear_to_srgb_u8(val: float) -> int:
    c = 0.0 if val <= 0.0 else (1.0 if val >= 1.0 else val)
    s = c * 12.92 if c <= 0.0031308 else 1.055 * (c ** (1.0 / 2.4)) - 0.055
    return max(0, min(255, int(round(s * 255.0))))
PBR_MAP_TO_KIND: dict[str, str] = {
    "basecolor": "albedo",
    "normal": "normal_map",
    "height": "height_map",
    "roughness": "roughness_map",
    "ao": "ao_map",
    "orm": "orm_map",
}

ALLOWED_INPUT_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
ALLOWED_COLAB_GPUS = frozenset({"L4", "A100", "H100", "T4", "G4"})
# Colab can take over three minutes just to answer that no card is free. Giving up earlier hides that answer, and a machine
# that is granted afterwards runs on unnoticed.
COLAB_NEW_TIMEOUT_SEC = 900.0
MAX_COMFY_JSON_BYTES = 4 * 1024 * 1024
_SAFE_STEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,95}$")
_SAFE_COMFY_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,191}$")
# Strictly forbids `.` / `..` segments or leading/trailing slashes.
_SAFE_COMFY_SUBFOLDER_RE = re.compile(r"^(?:[A-Za-z0-9][A-Za-z0-9._\-]*(?:/[A-Za-z0-9][A-Za-z0-9._\-]*)*)?$")

_COMFY_NODE_OUTPUT_MAP: dict[str, str] = {
    "69": "basecolor",
    "91": "normal",
    "82": "height",
    "66": "roughness",
    "79": "ao",
}

_KNOWN_OFFLINE_NAMES = frozenset({"offline", "offline_mock", "offline_mock_pbr", "mock"})
_KNOWN_AUTO_NAMES = frozenset({"auto", "default"})
_KNOWN_TATAMI_NAMES = frozenset({"tatami", "comfy_tatami", "comfy_tatami_pbr", "comfy-tatami"})


def _canon_lock_key(target: pathlib.Path) -> str:
    return os.path.realpath(os.path.abspath(str(target)))


@contextmanager
def _maybe_asset_lock(
    target: pathlib.Path,
    project_root: pathlib.Path | None,
    held_locks: set[str] | None,
):
    """Acquire ``asset_lock`` unless the canonical path is already exclusively locked in this call stack."""
    key = _canon_lock_key(target)
    if held_locks is not None and key in held_locks:
        yield
        return
    with asset_lock(target, project_root=project_root):
        if held_locks is not None:
            held_locks.add(key)
        try:
            yield
        finally:
            if held_locks is not None:
                held_locks.discard(key)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise ProviderUnavailableError(f"Blocked HTTP {code} redirect on ComfyUI PBR endpoint")


# ---------------------------------------------------------------------------
# Pure-stdlib PNG encoders, normal Y-flip, ORM packing, & seamlessness checks
# ---------------------------------------------------------------------------

def encode_exr_gray(
    width: int,
    height: int,
    values: Sequence[float],
    *,
    pixel_type: str = "float32",
    channel_name: str = "R",
) -> bytes:
    """Encode a single-channel linear OpenEXR 2.0 scanline image (pure stdlib).

    Uses channel name ``"R"`` by default because Godot/Flintwake's ``ImageLoaderTinyEXR``
    maps ``"R"`` to 1-channel ``Image::FORMAT_RF`` / ``FORMAT_RH`` (whereas ``"Y"`` triples
    VRAM to ``FORMAT_RGBF``). ``pixel_type="float32"`` is bit-exact lossless for all 65,536
    ``uint16`` height levels; ``pixel_type="half"`` is compact lossy binary16 (max 65504.0).
    """
    if isinstance(width, bool) or isinstance(height, bool) or not isinstance(width, int) or not isinstance(height, int):
        raise AssetValidationError(f"EXR dimensions must be integers, got {width!r}x{height!r}")
    if width <= 0 or height <= 0 or width > MAX_IMAGE_AXIS or height > MAX_IMAGE_AXIS or width * height > MAX_IMAGE_PIXELS:
        raise AssetValidationError(f"Invalid EXR dimensions: {width}x{height}")
    if len(values) != width * height:
        raise AssetValidationError(f"EXR buffer length mismatch: {len(values)} != {width * height}")
    if pixel_type not in EXR_PIXEL_TYPES:
        raise AssetValidationError(f"Unsupported EXR pixel_type {pixel_type!r}; expected {sorted(EXR_PIXEL_TYPES)}")
    if not channel_name or not channel_name.isascii() or "\x00" in channel_name or len(channel_name) > 31:
        raise AssetValidationError(f"Invalid EXR channel name: {channel_name!r}")

    exr_ptype = 2 if pixel_type == "float32" else 1
    fmt_char = "f" if pixel_type == "float32" else "e"
    bpp = 4 if pixel_type == "float32" else 2
    row_bytes_len = width * bpp

    # Validate finiteness (and binary16 range for half) upfront so corrupt height never slips into EXR.
    clean_vals = [float(v) for v in values]
    for v in clean_vals:
        if not math.isfinite(v):
            raise AssetValidationError(f"Non-finite height value in EXR export: {v!r}")
        if pixel_type == "half" and abs(v) > 65504.0:
            raise AssetValidationError(f"Value {v!r} exceeds binary16 half-float max (65504.0)")

    def _attr(name: str, atype: str, payload: bytes) -> bytes:
        return name.encode("ascii") + b"\x00" + atype.encode("ascii") + b"\x00" + struct.pack("<I", len(payload)) + payload

    ch_bytes = (
        channel_name.encode("ascii")
        + b"\x00"
        + struct.pack("<iB3sii", exr_ptype, 1, b"\x00\x00\x00", 1, 1)
        + b"\x00"
    )
    header = b"".join([
        struct.pack("<II", 20000630, 2),
        _attr("channels", "chlist", ch_bytes),
        _attr("compression", "compression", struct.pack("<B", 0)),
        _attr("dataWindow", "box2i", struct.pack("<iiii", 0, 0, width - 1, height - 1)),
        _attr("displayWindow", "box2i", struct.pack("<iiii", 0, 0, width - 1, height - 1)),
        _attr("lineOrder", "lineOrder", struct.pack("<B", 0)),
        _attr("pixelAspectRatio", "float", struct.pack("<f", 1.0)),
        _attr("screenWindowCenter", "v2f", struct.pack("<ff", 0.0, 0.0)),
        _attr("screenWindowWidth", "float", struct.pack("<f", 1.0)),
        b"\x00",
    ])

    table_size = height * 8
    first_chunk_off = len(header) + table_size
    chunk_stride = 8 + row_bytes_len
    offsets = struct.pack(f"<{height}Q", *(first_chunk_off + y * chunk_stride for y in range(height)))

    row_fmt = f"<{width}{fmt_char}"
    body = bytearray(height * chunk_stride)
    out_off = 0
    try:
        for y in range(height):
            struct.pack_into("<ii", body, out_off, y, row_bytes_len)
            out_off += 8
            row_slice = clean_vals[y * width : (y + 1) * width]
            struct.pack_into(row_fmt, body, out_off, *row_slice)
            out_off += row_bytes_len
    except (OverflowError, struct.error) as exc:
        raise AssetValidationError(f"EXR {pixel_type} packing failed: {exc}") from exc
    return header + offsets + bytes(body)


def encode_exr_height_from_png(
    height_png_bytes: bytes,
    *,
    pixel_type: str = "float32",
    channel_name: str = "R",
) -> tuple[bytes, dict[str, Any]]:
    """Convert a 16-bit grayscale height PNG into a linear OpenEXR 2.0 file.

    ``float32`` is bit-exact lossless; ``half`` is compact lossy binary16 and reports
    actual quantized ``distinct_exr_values`` read back from the encoded pixel buffer.
    """
    dec = _decode_png_bytes(height_png_bytes, label="height_exr_src")
    w, h = int(dec["width"]), int(dec["height"])
    ct, bd = int(dec["color_type"]), int(dec["bit_depth"])
    if ct != 0 or bd != 16:
        raise AssetValidationError(
            f"EXR height export requires 16-bit grayscale PNG, got bit_depth={bd} color_type={ct}"
        )
    u16_vals = struct.unpack(f">{w * h}H", dec["pixels"])
    norm_vals = [v / 65535.0 for v in u16_vals]
    exr_bytes = encode_exr_gray(w, h, norm_vals, pixel_type=pixel_type, channel_name=channel_name)
    distinct_src = len(set(u16_vals))
    if pixel_type == "half":
        distinct_exr = len({struct.unpack("<e", struct.pack("<e", v))[0] for v in norm_vals})
    else:
        distinct_exr = distinct_src
    metrics = {
        "width": w,
        "height": h,
        "channel": channel_name,
        "pixel_type": pixel_type,
        "lossless": pixel_type == "float32",
        "compression": "none",
        "size_bytes": len(exr_bytes),
        "distinct_u16_levels": distinct_src,
        "distinct_exr_values": distinct_exr,
    }
    return exr_bytes, metrics


def _border_band_px(w: int, h: int, band_px: int = DEFAULT_BORDER_BAND_PX) -> int:
    return max(1, min(int(band_px), max(1, min(w, h) // 8)))


def _compute_scalar_border_metrics(field: Sequence[float], w: int, h: int, band_px: int) -> dict[str, float]:
    band = _border_band_px(w, h, band_px)
    b_sum = i_sum = 0.0
    b_cnt = i_cnt = 0
    l_sum = r_sum = t_sum = bt_sum = 0.0
    for y in range(h):
        row = y * w
        is_y_border = (y < band) or (y >= h - band)
        l_sum += field[row]
        r_sum += field[row + w - 1]
        for x in range(w):
            v = field[row + x]
            if is_y_border or x < band or x >= w - band:
                b_sum += v
                b_cnt += 1
            else:
                i_sum += v
                i_cnt += 1
    top_row = 0
    bot_row = (h - 1) * w
    for x in range(w):
        t_sum += field[top_row + x]
        bt_sum += field[bot_row + x]
    b_mean = b_sum / max(1, b_cnt)
    i_mean = i_sum / max(1, i_cnt) if i_cnt > 0 else b_mean
    return {
        "border_band_px": band,
        "border_mean": round(b_mean, 6),
        "interior_mean": round(i_mean, 6),
        "border_12px_delta": round(b_mean - i_mean, 6),
        "left_edge_mean": round(l_sum / max(1, h), 6),
        "right_edge_mean": round(r_sum / max(1, h), 6),
        "top_edge_mean": round(t_sum / max(1, w), 6),
        "bottom_edge_mean": round(bt_sum / max(1, w), 6),
    }


def _extract_luma_field(dec: dict[str, Any]) -> tuple[list[float], int, int]:
    w, h = int(dec["width"]), int(dec["height"])
    ct, bd = int(dec["color_type"]), int(dec["bit_depth"])
    px = dec["pixels"]
    if ct == 0 and bd == 16:
        u16 = struct.unpack(f">{w * h}H", px)
        return [v / 65535.0 for v in u16], w, h
    if ct == 0 and bd == 8:
        return [v / 255.0 for v in px], w, h
    if ct in (2, 6) and bd == 8:
        step = 3 if ct == 2 else 4
        out = [0.0] * (w * h)
        for i in range(w * h):
            off = i * step
            out[i] = (
                0.2126 * _SRGB_U8_TO_LIN[px[off]]
                + 0.7152 * _SRGB_U8_TO_LIN[px[off + 1]]
                + 0.0722 * _SRGB_U8_TO_LIN[px[off + 2]]
            )
        return out, w, h
    raise AssetValidationError(f"Unsupported PNG encoding for border delta metrics: bit_depth={bd} color_type={ct}")


def compute_border_delta_metrics(png_bytes: bytes, *, band_px: int = DEFAULT_BORDER_BAND_PX) -> dict[str, float]:
    """Measure ``border_12px_delta = mean(border_band) - mean(interior)`` in linear [0, 1] space."""
    dec = _decode_png_bytes(png_bytes, label="border_metrics")
    field, w, h = _extract_luma_field(dec)
    return _compute_scalar_border_metrics(field, w, h, band_px)


def _compute_annular_ring_bias(field: Sequence[float], w: int, h: int, *, taper: int, target_mean: float) -> list[float]:
    ring_sum = [0.0] * taper
    ring_cnt = [0] * taper
    for y in range(h):
        dy = y if y < h - 1 - y else h - 1 - y
        row = y * w
        for x in range(w):
            dx = x if x < w - 1 - x else w - 1 - x
            d = dx if dx < dy else dy
            if d < taper:
                ring_sum[d] += field[row + x]
                ring_cnt[d] += 1
    raw = [(ring_sum[d] / ring_cnt[d] - target_mean) if ring_cnt[d] > 0 else 0.0 for d in range(taper)]
    smoothed = [0.0] * taper
    for d in range(taper):
        lo = max(0, d - 1)
        hi = min(taper - 1, d + 1)
        acc = sum(raw[k] for k in range(lo, hi + 1)) / float(hi - lo + 1)
        fade = 0.5 * (1.0 + math.cos(math.pi * (d / float(taper))))
        smoothed[d] = acc * fade
    return smoothed


def detrend_height_16bit_png(
    height_png_bytes: bytes,
    *,
    tile_x: bool = True,
    tile_y: bool = True,
    band_px: int = DEFAULT_BORDER_BAND_PX,
    min_abs_delta: float = 0.005,
    min_skew_delta: float = 0.02,
) -> tuple[bytes, dict[str, Any]]:
    """Remove periodic linear edge ramp and annular border droop from a 16-bit height PNG."""
    dec = _decode_png_bytes(height_png_bytes, label="height_detrend")
    w, h = int(dec["width"]), int(dec["height"])
    ct, bd = int(dec["color_type"]), int(dec["bit_depth"])
    if ct != 0 or bd != 16:
        raise AssetValidationError(f"Height detrend requires 16-bit grayscale PNG, got bit_depth={bd} color_type={ct}")
    if w < 8 or h < 8:
        m = compute_border_delta_metrics(height_png_bytes, band_px=band_px)
        return height_png_bytes, {"detrended": False, "before": m, "after": m, "taper_px": 0}

    u16 = struct.unpack(f">{w * h}H", dec["pixels"])
    field = [v / 65535.0 for v in u16]
    before = _compute_scalar_border_metrics(field, w, h, band_px)
    skew_x = (before["right_edge_mean"] - before["left_edge_mean"]) if tile_x else 0.0
    skew_y = (before["bottom_edge_mean"] - before["top_edge_mean"]) if tile_y else 0.0
    if (
        abs(before["border_12px_delta"]) <= min_abs_delta
        and abs(skew_x) <= min_skew_delta
        and abs(skew_y) <= min_skew_delta
    ):
        return height_png_bytes, {"detrended": False, "before": before, "after": before, "taper_px": 0}

    if abs(skew_x) > min_skew_delta or abs(skew_y) > min_skew_delta:
        inv_wm1 = 1.0 / max(1, w - 1)
        inv_hm1 = 1.0 / max(1, h - 1)
        use_sx = skew_x if abs(skew_x) > min_skew_delta else 0.0
        use_sy = skew_y if abs(skew_y) > min_skew_delta else 0.0
        for y in range(h):
            oy = use_sy * (y * inv_hm1 - 0.5)
            row = y * w
            for x in range(w):
                field[row + x] -= use_sx * (x * inv_wm1 - 0.5) + oy

    mid = _compute_scalar_border_metrics(field, w, h, band_px)
    band = int(mid["border_band_px"])
    taper = max(2, min(band * 2, min(w, h) // 4))
    if abs(mid["border_12px_delta"]) > min_abs_delta:
        ring_bias = _compute_annular_ring_bias(field, w, h, taper=taper, target_mean=mid["interior_mean"])
        for y in range(h):
            dy = y if y < h - 1 - y else h - 1 - y
            row = y * w
            for x in range(w):
                dx = x if x < w - 1 - x else w - 1 - x
                d = dx if dx < dy else dy
                if d < taper:
                    field[row + x] -= ring_bias[d]

    out_u16 = [max(0, min(65535, int(round(v * 65535.0)))) for v in field]
    out_bytes = encode_png_gray16(w, h, out_u16)
    after = _compute_scalar_border_metrics([v / 65535.0 for v in out_u16], w, h, band_px)
    return out_bytes, {
        "detrended": True,
        "before": before,
        "after": after,
        "taper_px": taper,
        "skew_x_removed": round(skew_x if abs(skew_x) > min_skew_delta else 0.0, 6),
        "skew_y_removed": round(skew_y if abs(skew_y) > min_skew_delta else 0.0, 6),
    }


def detrend_basecolor_png(
    basecolor_png_bytes: bytes,
    *,
    tile_x: bool = True,
    tile_y: bool = True,
    band_px: int = DEFAULT_BORDER_BAND_PX,
    min_abs_delta: float = 0.005,
    min_skew_delta: float = 0.02,
) -> tuple[bytes, dict[str, Any]]:
    """Remove periodic linear edge ramp and border vignette from an 8-bit RGB/RGBA sRGB basecolor PNG."""
    dec = _decode_png_bytes(basecolor_png_bytes, label="basecolor_detrend")
    w, h = int(dec["width"]), int(dec["height"])
    ct, bd = int(dec["color_type"]), int(dec["bit_depth"])
    if bd != 8 or ct not in (2, 6):
        m = compute_border_delta_metrics(basecolor_png_bytes, band_px=band_px)
        return basecolor_png_bytes, {"detrended": False, "before": m, "after": m, "taper_px": 0}
    if w < 8 or h < 8:
        m = compute_border_delta_metrics(basecolor_png_bytes, band_px=band_px)
        return basecolor_png_bytes, {"detrended": False, "before": m, "after": m, "taper_px": 0}

    px = dec["pixels"]
    step = 3 if ct == 2 else 4
    luma = [0.0] * (w * h)
    for i in range(w * h):
        off = i * step
        luma[i] = (
            0.2126 * _SRGB_U8_TO_LIN[px[off]]
            + 0.7152 * _SRGB_U8_TO_LIN[px[off + 1]]
            + 0.0722 * _SRGB_U8_TO_LIN[px[off + 2]]
        )
    before = _compute_scalar_border_metrics(luma, w, h, band_px)
    skew_x = (before["right_edge_mean"] - before["left_edge_mean"]) if tile_x else 0.0
    skew_y = (before["bottom_edge_mean"] - before["top_edge_mean"]) if tile_y else 0.0
    if (
        abs(before["border_12px_delta"]) <= min_abs_delta
        and abs(skew_x) <= min_skew_delta
        and abs(skew_y) <= min_skew_delta
    ):
        return basecolor_png_bytes, {"detrended": False, "before": before, "after": before, "taper_px": 0}

    use_sx = skew_x if abs(skew_x) > min_skew_delta else 0.0
    use_sy = skew_y if abs(skew_y) > min_skew_delta else 0.0
    inv_wm1 = 1.0 / max(1, w - 1)
    inv_hm1 = 1.0 / max(1, h - 1)
    corr_luma = list(luma)
    if use_sx or use_sy:
        for y in range(h):
            oy = use_sy * (y * inv_hm1 - 0.5)
            row = y * w
            for x in range(w):
                corr_luma[row + x] -= use_sx * (x * inv_wm1 - 0.5) + oy

    mid = _compute_scalar_border_metrics(corr_luma, w, h, band_px)
    band = int(mid["border_band_px"])
    taper = max(2, min(band * 2, min(w, h) // 4))
    ring_bias = (
        _compute_annular_ring_bias(corr_luma, w, h, taper=taper, target_mean=mid["interior_mean"])
        if abs(mid["border_12px_delta"]) > min_abs_delta
        else None
    )

    out_px = bytearray(len(px))
    new_luma = [0.0] * (w * h)
    for y in range(h):
        dy = y if y < h - 1 - y else h - 1 - y
        oy = use_sy * (y * inv_hm1 - 0.5)
        row = y * w
        for x in range(w):
            dx = x if x < w - 1 - x else w - 1 - x
            d = dx if dx < dy else dy
            idx = row + x
            delta = use_sx * (x * inv_wm1 - 0.5) + oy + (ring_bias[d] if (ring_bias is not None and d < taper) else 0.0)
            off = idx * step
            lr = _SRGB_U8_TO_LIN[px[off]]
            lg = _SRGB_U8_TO_LIN[px[off + 1]]
            lb = _SRGB_U8_TO_LIN[px[off + 2]]
            lum = luma[idx]
            if delta != 0.0:
                add_r, add_g, add_b = lr - delta, lg - delta, lb - delta
                if lum > 0.01:
                    gain = max(0.5, min(2.0, (lum - delta) / lum))
                    mul_r, mul_g, mul_b = lr * gain, lg * gain, lb * gain
                    blend = min(1.0, (lum - 0.01) / 0.03)
                    nr = add_r * (1.0 - blend) + mul_r * blend
                    ng = add_g * (1.0 - blend) + mul_g * blend
                    nb = add_b * (1.0 - blend) + mul_b * blend
                else:
                    nr, ng, nb = add_r, add_g, add_b
            else:
                nr, ng, nb = lr, lg, lb
            or8 = _linear_to_srgb_u8(nr)
            og8 = _linear_to_srgb_u8(ng)
            ob8 = _linear_to_srgb_u8(nb)
            out_px[off] = or8
            out_px[off + 1] = og8
            out_px[off + 2] = ob8
            if step == 4:
                out_px[off + 3] = px[off + 3]
            new_luma[idx] = (
                0.2126 * _SRGB_U8_TO_LIN[or8]
                + 0.7152 * _SRGB_U8_TO_LIN[og8]
                + 0.0722 * _SRGB_U8_TO_LIN[ob8]
            )
    out_bytes = encode_png_rgb8(w, h, bytes(out_px)) if ct == 2 else encode_png_rgba(w, h, bytes(out_px))
    after = _compute_scalar_border_metrics(new_luma, w, h, band_px)
    return out_bytes, {
        "detrended": True,
        "before": before,
        "after": after,
        "taper_px": taper if ring_bias is not None else 0,
        "skew_x_removed": round(use_sx, 6),
        "skew_y_removed": round(use_sy, 6),
    }


def _histogram_stats_u8(vals: bytes) -> dict[str, float]:
    n = len(vals)
    if n == 0:
        return {"mean": 0.0, "std": 0.0, "p02": 0.0, "p50": 0.0, "p98": 0.0, "min": 0.0, "max": 0.0}
    hist = [0] * 256
    for v in vals:
        hist[v] += 1
    mean = sum(idx * cnt for idx, cnt in enumerate(hist)) / float(n) / 255.0
    # Two-pass histogram variance eliminates catastrophic float cancellation.
    var = sum(cnt * ((idx / 255.0 - mean) ** 2) for idx, cnt in enumerate(hist)) / float(n)
    lo_u8 = next(idx for idx, cnt in enumerate(hist) if cnt > 0)
    hi_u8 = next(idx for idx in range(255, -1, -1) if hist[idx] > 0)

    def _pct(q: float) -> float:
        target = q * (n - 1)
        acc = 0
        for idx, cnt in enumerate(hist):
            acc += cnt
            if acc > target:
                return idx / 255.0
        return 1.0

    return {
        "mean": mean,
        "std": math.sqrt(max(0.0, var)),
        "p02": _pct(0.02),
        "p50": _pct(0.50),
        "p98": _pct(0.98),
        "min": lo_u8 / 255.0,
        "max": hi_u8 / 255.0,
    }


def _round_stats_u8(stats: dict[str, float]) -> dict[str, float]:
    return {k: round(v, 5) for k, v in stats.items() if k in ("mean", "std", "p02", "p50", "p98")}


def remap_roughness_for_material_class(
    roughness_png_bytes: bytes,
    material_class: str = "raw",
) -> tuple[bytes, dict[str, Any]]:
    """Expand Comfy Tatami's flat matte roughness contrast using a physical ``material_class`` preset.

    ``"raw"`` returns exact input bytes unchanged. Smoothly expands with ``eff_span = max(span, 0.03)``
    centered at ``0.5 * (p02 + p98)`` (C0-continuous everywhere with capped noise gain), and maps
    strictly constant inputs (``min == max``) cleanly to the preset midpoint.
    """
    key = (material_class or "raw").strip().lower()
    if key not in MATERIAL_ROUGHNESS_PRESETS:
        raise AssetValidationError(
            f"Unknown material_class {material_class!r}; allowed: {sorted(MATERIAL_ROUGHNESS_PRESETS)}"
        )
    dec = _decode_png_bytes(roughness_png_bytes, label="roughness_remap")
    w, h = int(dec["width"]), int(dec["height"])
    vals = _extract_scalar_u8(dec, "roughness")
    in_raw = _histogram_stats_u8(vals)
    in_stats = _round_stats_u8(in_raw)
    preset = MATERIAL_ROUGHNESS_PRESETS[key]
    if preset is None:
        return roughness_png_bytes, {
            "material_class": "raw",
            "remapped": False,
            "in": in_stats,
            "out": in_stats,
        }

    out_min, out_max, gamma = preset
    mid_out = 0.5 * (out_min + out_max)
    span = in_raw["p98"] - in_raw["p02"]
    if in_raw["min"] == in_raw["max"]:
        fill_u8 = max(0, min(255, int(round(mid_out * 255.0))))
        remapped = bytes([fill_u8]) * (w * h)
    else:
        eff_span = max(span, 0.03)
        center = 0.5 * (in_raw["p02"] + in_raw["p98"])
        lut = bytearray(256)
        for i in range(256):
            t = 0.5 + (i / 255.0 - center) / eff_span
            t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
            if gamma != 1.0:
                t = t ** gamma
            lut[i] = max(0, min(255, int(round((out_min + t * (out_max - out_min)) * 255.0))))
        remapped = bytes(lut[v] for v in vals)

    out_stats = _round_stats_u8(_histogram_stats_u8(remapped))
    return encode_png_gray8(w, h, remapped), {
        "material_class": key,
        "remapped": True,
        "preset_range": [out_min, out_max],
        "gamma": gamma,
        "in": in_stats,
        "out": out_stats,
    }


def _lanczos_weight(x: float, a: float = 3.0) -> float:
    ax = abs(x)
    if ax < 1e-12:
        return 1.0
    if ax >= a:
        return 0.0
    px = math.pi * x
    return (math.sin(px) / px) * (math.sin(px / a) / (px / a))


def _build_resample_taps(
    src_len: int,
    dst_len: int,
    method: str,
    *,
    tile: bool = False,
) -> list[list[tuple[int, float]]]:
    scale = src_len / float(dst_len)
    if method == "box":
        taps_all: list[list[tuple[int, float]]] = []
        for i in range(dst_len):
            s0 = i * scale
            s1 = (i + 1) * scale
            j0 = max(0, int(math.floor(s0)))
            j1 = min(src_len, int(math.ceil(s1)))
            entries: list[tuple[int, float]] = []
            w_sum = 0.0
            for j in range(j0, j1):
                ov = min(s1, j + 1.0) - max(s0, float(j))
                if ov > 0.0:
                    entries.append((j, ov))
                    w_sum += ov
            inv = 1.0 / w_sum if w_sum > 0.0 else 1.0
            taps_all.append([(j, wt * inv) for j, wt in entries])
        return taps_all

    # Separable Lanczos-3 downsampling filter with dilated support width = 3 * scale.
    a = 3.0
    support = a * max(1.0, scale)
    inv_scale = 1.0 / max(1.0, scale)
    taps_all = []
    for i in range(dst_len):
        center = (i + 0.5) * scale - 0.5
        if tile:
            j0 = int(math.floor(center - support))
            j1 = int(math.ceil(center + support))
        else:
            j0 = max(0, int(math.floor(center - support)))
            j1 = min(src_len - 1, int(math.ceil(center + support)))
        entries_map: dict[int, float] = {}
        w_sum = 0.0
        for j in range(j0, j1 + 1):
            wt = _lanczos_weight((j - center) * inv_scale, a=a)
            if abs(wt) > 1e-8:
                jj = (j % src_len) if tile else j
                entries_map[jj] = entries_map.get(jj, 0.0) + wt
                w_sum += wt
        inv = 1.0 / w_sum if abs(w_sum) > 1e-12 else 1.0
        taps_all.append([(jj, wt * inv) for jj, wt in entries_map.items()])
    return taps_all


def downsample_png_to_1k(
    png_bytes: bytes,
    *,
    target_max_axis: int = 1024,
    method: str = "box",
    is_normal: bool = False,
    is_height_16bit: bool = False,
    is_srgb: bool = False,
    tile_x: bool = False,
    tile_y: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Pure-stdlib PBR-aware downsampler (exact 2×2 box or separable Lanczos-3).

    - ``is_srgb=True``: gamma-correct sRGB -> linear -> filter -> linear -> sRGB (premultiplied for RGBA!).
    - ``is_normal=True``: unpacks ``[-1, 1]``, filters, and re-normalizes unit vectors.
    - ``is_height_16bit=True``: filters in ``float64`` preserving genuine >8-bit precision.
    - ``tile_x`` / ``tile_y``: wraps Lanczos-3 taps periodically across tiling seams.
    """
    if method not in DOWNSAMPLE_METHODS:
        raise AssetValidationError(f"Unsupported downsample method {method!r}; expected {sorted(DOWNSAMPLE_METHODS)}")
    if target_max_axis < 16 or target_max_axis > MAX_IMAGE_AXIS:
        raise AssetValidationError(f"target_max_axis must be in [16, {MAX_IMAGE_AXIS}], got {target_max_axis}")
    dec = _decode_png_bytes(png_bytes, label="downsample_src")
    sw, sh = int(dec["width"]), int(dec["height"])
    ct, bd = int(dec["color_type"]), int(dec["bit_depth"])
    if max(sw, sh) <= target_max_axis:
        return png_bytes, {"downsampled": False, "method": method, "from": [sw, sh], "to": [sw, sh]}

    if sw >= sh:
        dw = target_max_axis
        dh = max(1, int(round(sh * (target_max_axis / float(sw)))))
    else:
        dh = target_max_axis
        dw = max(1, int(round(sw * (target_max_axis / float(sh)))))

    px = dec["pixels"]
    if is_height_16bit:
        if ct != 0 or bd != 16:
            raise AssetValidationError(f"16-bit height downsample requires gray16 PNG, got bd={bd} ct={ct}")
        src = struct.unpack(f">{sw * sh}H", px)
        if method == "box" and sw == dw * 2 and sh == dh * 2:
            out_u16 = [0] * (dw * dh)
            for y in range(dh):
                r0 = (2 * y) * sw
                r1 = r0 + sw
                orow = y * dw
                for x in range(dw):
                    sx = 2 * x
                    v = (src[r0 + sx] + src[r0 + sx + 1] + src[r1 + sx] + src[r1 + sx + 1]) * 0.25
                    out_u16[orow + x] = max(0, min(65535, int(round(v))))
        else:
            tx = _build_resample_taps(sw, dw, method, tile=tile_x)
            ty = _build_resample_taps(sh, dh, method, tile=tile_y)
            horiz = [0.0] * (dw * sh)
            for y in range(sh):
                sr = y * sw
                hr = y * dw
                for x in range(dw):
                    horiz[hr + x] = sum(src[sr + j] * wt for j, wt in tx[x])
            out_u16 = [0] * (dw * dh)
            for y in range(dh):
                orow = y * dw
                taps_y = ty[y]
                for x in range(dw):
                    v = sum(horiz[j * dw + x] * wt for j, wt in taps_y)
                    out_u16[orow + x] = max(0, min(65535, int(round(v))))
        return encode_png_gray16(dw, dh, out_u16), {"downsampled": True, "method": method, "from": [sw, sh], "to": [dw, dh]}

    if ct == 0 and bd == 8:
        src_g = [_SRGB_U8_TO_LIN[v] for v in px] if is_srgb else [float(v) for v in px]
        if method == "box" and sw == dw * 2 and sh == dh * 2:
            out_g = bytearray(dw * dh)
            for y in range(dh):
                r0 = (2 * y) * sw
                r1 = r0 + sw
                orow = y * dw
                for x in range(dw):
                    sx = 2 * x
                    v = (src_g[r0 + sx] + src_g[r0 + sx + 1] + src_g[r1 + sx] + src_g[r1 + sx + 1]) * 0.25
                    out_g[orow + x] = _linear_to_srgb_u8(v) if is_srgb else max(0, min(255, int(round(v))))
        else:
            tx = _build_resample_taps(sw, dw, method, tile=tile_x)
            ty = _build_resample_taps(sh, dh, method, tile=tile_y)
            horiz = [0.0] * (dw * sh)
            for y in range(sh):
                sr = y * sw
                hr = y * dw
                for x in range(dw):
                    horiz[hr + x] = sum(src_g[sr + j] * wt for j, wt in tx[x])
            out_g = bytearray(dw * dh)
            for y in range(dh):
                orow = y * dw
                taps_y = ty[y]
                for x in range(dw):
                    v = sum(horiz[j * dw + x] * wt for j, wt in taps_y)
                    out_g[orow + x] = _linear_to_srgb_u8(v) if is_srgb else max(0, min(255, int(round(v))))
        return encode_png_gray8(dw, dh, bytes(out_g)), {"downsampled": True, "method": method, "from": [sw, sh], "to": [dw, dh]}

    if bd == 8 and ct in (2, 6):
        ch = 3 if ct == 2 else 4
        use_premult = is_srgb and ch == 4
        if is_normal:
            def _to_f(i: int, c: int) -> float:
                return (px[i * ch + c] / 255.0) * 2.0 - 1.0 if c < 3 else (px[i * ch + c] / 255.0)
        elif use_premult:
            def _to_f(i: int, c: int) -> float:
                a = px[i * 4 + 3] / 255.0
                return (_SRGB_U8_TO_LIN[px[i * 4 + c]] * a) if c < 3 else a
        elif is_srgb:
            def _to_f(i: int, c: int) -> float:
                return _SRGB_U8_TO_LIN[px[i * ch + c]] if c < 3 else (px[i * ch + c] / 255.0)
        else:
            def _to_f(i: int, c: int) -> float:
                return px[i * ch + c] / 255.0

        def _pack_px(out_buf: bytearray, dst_i: int, vals: list[float]) -> None:
            off = dst_i * ch
            if is_normal:
                nx, ny, nz = vals[0], vals[1], vals[2]
                ln = math.sqrt(nx * nx + ny * ny + nz * nz)
                if ln > 1e-8:
                    nx, ny, nz = nx / ln, ny / ln, nz / ln
                else:
                    nx, ny, nz = 0.0, 0.0, 1.0
                out_buf[off] = max(0, min(255, int(round((nx * 0.5 + 0.5) * 255.0))))
                out_buf[off + 1] = max(0, min(255, int(round((ny * 0.5 + 0.5) * 255.0))))
                out_buf[off + 2] = max(0, min(255, int(round((nz * 0.5 + 0.5) * 255.0))))
                if ch == 4:
                    out_buf[off + 3] = max(0, min(255, int(round(vals[3] * 255.0))))
            elif use_premult:
                a_raw = vals[3]
                a_clamped = max(0.0, min(1.0, a_raw))
                if a_raw > 1e-6:
                    out_buf[off] = _linear_to_srgb_u8(vals[0] / a_raw)
                    out_buf[off + 1] = _linear_to_srgb_u8(vals[1] / a_raw)
                    out_buf[off + 2] = _linear_to_srgb_u8(vals[2] / a_raw)
                else:
                    out_buf[off] = out_buf[off + 1] = out_buf[off + 2] = 0
                out_buf[off + 3] = max(0, min(255, int(round(a_clamped * 255.0))))
            elif is_srgb:
                out_buf[off] = _linear_to_srgb_u8(vals[0])
                out_buf[off + 1] = _linear_to_srgb_u8(vals[1])
                out_buf[off + 2] = _linear_to_srgb_u8(vals[2])
                if ch == 4:
                    out_buf[off + 3] = max(0, min(255, int(round(vals[3] * 255.0))))
            else:
                for c in range(ch):
                    out_buf[off + c] = max(0, min(255, int(round(vals[c] * 255.0))))

        out_buf = bytearray(dw * dh * ch)
        if method == "box" and sw == dw * 2 and sh == dh * 2:
            for y in range(dh):
                y0 = 2 * y
                y1 = y0 + 1
                for x in range(dw):
                    x0 = 2 * x
                    i00 = y0 * sw + x0
                    i01 = i00 + 1
                    i10 = y1 * sw + x0
                    i11 = i10 + 1
                    acc = [(_to_f(i00, c) + _to_f(i01, c) + _to_f(i10, c) + _to_f(i11, c)) * 0.25 for c in range(ch)]
                    _pack_px(out_buf, y * dw + x, acc)
        else:
            tx = _build_resample_taps(sw, dw, method, tile=tile_x)
            ty = _build_resample_taps(sh, dh, method, tile=tile_y)
            horiz = [0.0] * (dw * sh * ch)
            for y in range(sh):
                sr = y * sw
                hr = y * dw * ch
                for x in range(dw):
                    taps_x = tx[x]
                    dst = hr + x * ch
                    for c in range(ch):
                        horiz[dst + c] = sum(_to_f(sr + j, c) * wt for j, wt in taps_x)
            for y in range(dh):
                taps_y = ty[y]
                for x in range(dw):
                    acc = [sum(horiz[(j * dw + x) * ch + c] * wt for j, wt in taps_y) for c in range(ch)]
                    _pack_px(out_buf, y * dw + x, acc)
        enc = encode_png_rgb8(dw, dh, bytes(out_buf)) if ct == 2 else encode_png_rgba(dw, dh, bytes(out_buf))
        return enc, {"downsampled": True, "method": method, "from": [sw, sh], "to": [dw, dh]}

    raise AssetValidationError(f"Unsupported PNG format for downsampling: bit_depth={bd} color_type={ct}")


def encode_png_rgb8(width: int, height: int, rgb: bytes) -> bytes:
    """Encode an 8-bit RGB PNG (color_type=2) using pure Python stdlib."""
    if width <= 0 or height <= 0 or width > MAX_IMAGE_AXIS or height > MAX_IMAGE_AXIS or width * height > MAX_IMAGE_PIXELS:
        raise AssetValidationError(f"Invalid PNG dimensions: {width}x{height}")
    if len(rgb) != width * height * 3:
        raise AssetValidationError(f"RGB buffer length mismatch: {len(rgb)} != {width * height * 3}")
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    stride = width * 3
    rows = bytearray((stride + 1) * height)
    for y in range(height):
        rows[y * (stride + 1)] = 0
        rows[y * (stride + 1) + 1 : (y + 1) * (stride + 1)] = rgb[y * stride : (y + 1) * stride]
    idat = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def encode_png_gray8(width: int, height: int, gray: bytes) -> bytes:
    """Encode an 8-bit grayscale PNG (color_type=0) using pure Python stdlib."""
    if width <= 0 or height <= 0 or width > MAX_IMAGE_AXIS or height > MAX_IMAGE_AXIS or width * height > MAX_IMAGE_PIXELS:
        raise AssetValidationError(f"Invalid PNG dimensions: {width}x{height}")
    if len(gray) != width * height:
        raise AssetValidationError(f"Gray8 buffer length mismatch: {len(gray)} != {width * height}")
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    rows = bytearray((width + 1) * height)
    for y in range(height):
        rows[y * (width + 1)] = 0
        rows[y * (width + 1) + 1 : (y + 1) * (width + 1)] = gray[y * width : (y + 1) * width]
    idat = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _decode_png_bytes(data: bytes, label: str = "image.png") -> dict[str, Any]:
    """Decode PNG bytes strictly through `decode_png()` using an isolated temp file."""
    if len(data) > MAX_PNG_FILE_BYTES:
        raise AssetValidationError(f"PNG bytes for {label} ({len(data)} B) exceed limit {MAX_PNG_FILE_BYTES}")
    with tempfile.TemporaryDirectory(prefix="fw_pbr_dec_") as tmp:
        p = pathlib.Path(tmp) / "in.png"
        p.write_bytes(data)
        return decode_png(p)


def flip_normal_map_green_png(png_bytes: bytes) -> bytes:
    """Invert the green channel (`G = 255 - G`) of an 8-bit RGB/RGBA normal-map PNG (DirectX <-> OpenGL Y)."""
    dec = _decode_png_bytes(png_bytes, label="normal_map")
    w, h = int(dec["width"]), int(dec["height"])
    ct, bd = int(dec["color_type"]), int(dec["bit_depth"])
    if bd != 8 or ct not in (2, 6):
        raise AssetValidationError(
            f"Normal map green flip requires 8-bit RGB/RGBA PNG, got bit_depth={bd} color_type={ct}"
        )
    px = bytearray(dec["pixels"])
    step = 3 if ct == 2 else 4
    for off in range(1, len(px), step):
        px[off] = 255 - px[off]
    if ct == 2:
        return encode_png_rgb8(w, h, bytes(px))
    return encode_png_rgba(w, h, bytes(px))


def convert_normal_map_y_convention(
    png_bytes: bytes,
    *,
    source_y: str = TATAMI_EMPIRICAL_SOURCE_Y,
    target_y: str = "up",
) -> tuple[bytes, bool]:
    """Convert tangent-space normal-map PNG between `'up'` (OpenGL/Godot +Y) and `'down'` (DirectX -Y)."""
    if source_y not in ALLOWED_Y_CONVENTIONS:
        raise AssetValidationError(f"Unsupported source_y convention {source_y!r}; expected {sorted(ALLOWED_Y_CONVENTIONS)}")
    if target_y not in ALLOWED_Y_CONVENTIONS:
        raise AssetValidationError(f"Unsupported target_y convention {target_y!r}; expected {sorted(ALLOWED_Y_CONVENTIONS)}")
    if source_y == target_y:
        dec = _decode_png_bytes(png_bytes, label="normal_map")
        if int(dec["bit_depth"]) != 8 or int(dec["color_type"]) not in (2, 6):
            raise AssetValidationError(
                f"Normal map requires 8-bit RGB/RGBA PNG, got bit_depth={dec['bit_depth']} color_type={dec['color_type']}"
            )
        return png_bytes, False
    return flip_normal_map_green_png(png_bytes), True


def _extract_scalar_u8(dec: dict[str, Any], label: str) -> bytes:
    """Extract an 8-bit scalar channel from a grayscale (or neutral monochromatic RGB/RGBA) decoded PNG."""
    w, h = int(dec["width"]), int(dec["height"])
    n_px = w * h
    ct, bd = int(dec["color_type"]), int(dec["bit_depth"])
    px = dec["pixels"]
    if ct == 0 and bd == 8:
        return px
    if ct == 0 and bd == 16:
        return bytes(px[i * 2] for i in range(n_px))
    if ct == 4 and bd == 8:
        return bytes(px[i * 2] for i in range(n_px))
    if ct in (2, 6) and bd == 8:
        step = 3 if ct == 2 else 4
        out = bytearray(n_px)
        chroma_bad = 0
        for i in range(n_px):
            off = i * step
            r, g, b = px[off], px[off + 1], px[off + 2]
            if max(r, g, b) - min(r, g, b) > 8:
                chroma_bad += 1
            out[i] = (54 * r + 183 * g + 19 * b + 128) >> 8
        if chroma_bad * 100 > n_px:
            raise AssetValidationError(
                f"{label} map contains colorful non-grayscale RGB pixels ({chroma_bad}/{n_px} chroma > 8)"
            )
        return bytes(out)
    raise AssetValidationError(f"Unsupported PNG encoding for {label}: bit_depth={bd}, color_type={ct}")


def pack_godot_orm_png(ao_png_bytes: bytes, roughness_png_bytes: bytes) -> tuple[bytes, dict[str, Any]]:
    """Pack AO and Roughness PNGs into a Godot ORM 8-bit RGB PNG (`R=AO, G=Roughness, B=0`)."""
    ao_dec = _decode_png_bytes(ao_png_bytes, label="ao")
    rough_dec = _decode_png_bytes(roughness_png_bytes, label="roughness")
    w, h = int(ao_dec["width"]), int(ao_dec["height"])
    if (w, h) != (int(rough_dec["width"]), int(rough_dec["height"])):
        raise AssetValidationError(
            f"ORM packing dimension mismatch: ao={w}x{h} != roughness={rough_dec['width']}x{rough_dec['height']}"
        )
    ao_u8 = _extract_scalar_u8(ao_dec, "ao")
    rough_u8 = _extract_scalar_u8(rough_dec, "roughness")
    n_px = w * h
    rgb = bytearray(n_px * 3)
    ao_sum = 0
    rough_sum = 0
    for i in range(n_px):
        a = ao_u8[i]
        r = rough_u8[i]
        rgb[i * 3] = a
        rgb[i * 3 + 1] = r
        rgb[i * 3 + 2] = 0
        ao_sum += a
        rough_sum += r
    png_out = encode_png_rgb8(w, h, bytes(rgb))
    metrics = {
        "width": w,
        "height": h,
        "channels": 3,
        "bit_depth": 8,
        "mean_ao": round(ao_sum / max(1, n_px) / 255.0, 4),
        "mean_roughness": round(rough_sum / max(1, n_px) / 255.0, 4),
        "blue_metallic_max": 0,
        "metalness": None,
    }
    return png_out, metrics


def compute_seamless_wrap_metrics(path: pathlib.Path) -> dict[str, float]:
    """Measure opposite-edge wrap MAE vs interior 1-px step MAE on an 8-bit or 16-bit PNG (pure stdlib)."""
    dec = decode_png(path)
    w, h = int(dec["width"]), int(dec["height"])
    if w < 4 or h < 4:
        return {"edge_wrap_mae_x": 0.0, "edge_wrap_mae_y": 0.0, "seam_ratio_x": 1.0, "seam_ratio_y": 1.0}
    ct, bd = int(dec["color_type"]), int(dec["bit_depth"])
    px = dec["pixels"]

    if ct == 0 and bd == 16:
        scale = 65535.0
        vals = struct.unpack(f">{w * h}H", px)
        edge_x = sum(abs(vals[y * w] - vals[y * w + (w - 1)]) for y in range(h)) / (h * scale)
        edge_y = sum(abs(vals[x] - vals[(h - 1) * w + x]) for x in range(w)) / (w * scale)
        r_step = max(1, h // 64)
        c_step = max(1, w // 64)
        ix_sum = ix_cnt = 0
        for y in range(0, h, r_step):
            row = y * w
            for x in range(w - 1):
                ix_sum += abs(vals[row + x + 1] - vals[row + x])
            ix_cnt += w - 1
        iy_sum = iy_cnt = 0
        for y in range(h - 1):
            r0 = y * w
            r1 = (y + 1) * w
            for x in range(0, w, c_step):
                iy_sum += abs(vals[r1 + x] - vals[r0 + x])
                iy_cnt += 1
        int_x = ix_sum / max(1, ix_cnt) / scale
        int_y = iy_sum / max(1, iy_cnt) / scale
    else:
        rgba = _to_rgba8(dec)
        scale = 255.0
        ch = 1 if ct == 0 else 3
        ex_sum = 0
        for y in range(h):
            o0 = (y * w) * 4
            o1 = (y * w + (w - 1)) * 4
            for c in range(ch):
                ex_sum += abs(rgba[o0 + c] - rgba[o1 + c])
        edge_x = ex_sum / (h * ch * scale)
        ey_sum = 0
        for x in range(w):
            o0 = x * 4
            o1 = ((h - 1) * w + x) * 4
            for c in range(ch):
                ey_sum += abs(rgba[o0 + c] - rgba[o1 + c])
        edge_y = ey_sum / (w * ch * scale)
        r_step = max(1, h // 64)
        c_step = max(1, w // 64)
        ix_sum = ix_cnt = 0
        for y in range(0, h, r_step):
            base = y * w * 4
            for x in range(w - 1):
                o0 = base + x * 4
                o1 = o0 + 4
                for c in range(ch):
                    ix_sum += abs(rgba[o1 + c] - rgba[o0 + c])
            ix_cnt += (w - 1) * ch
        iy_sum = iy_cnt = 0
        for y in range(h - 1):
            b0 = y * w * 4
            b1 = (y + 1) * w * 4
            for x in range(0, w, c_step):
                o0 = b0 + x * 4
                o1 = b1 + x * 4
                for c in range(ch):
                    iy_sum += abs(rgba[o1 + c] - rgba[o0 + c])
                iy_cnt += ch
        int_x = ix_sum / max(1, ix_cnt) / scale
        int_y = iy_sum / max(1, iy_cnt) / scale

    return {
        "edge_wrap_mae_x": round(edge_x, 5),
        "edge_wrap_mae_y": round(edge_y, 5),
        "interior_adj_mae_x": round(int_x, 5),
        "interior_adj_mae_y": round(int_y, 5),
        "seam_ratio_x": round(edge_x / max(1e-9, int_x), 3),
        "seam_ratio_y": round(edge_y / max(1e-9, int_y), 3),
    }


def validate_height_map_16bit(path: pathlib.Path, *, require_16bit: bool = True) -> ValidationReport:
    """Validate a true 16-bit grayscale displacement/height PNG (rejects 8-bit and 8->16 promoted PNGs)."""
    rep = validate_depth_map(path, near=0.001, far=1.0, encoding="linear", near_is_white=True, units="normalized")
    rep.asset_kind = "height_map"
    if not rep.ok:
        return rep
    dec = decode_png(path)
    ct, bd = int(dec["color_type"]), int(dec["bit_depth"])
    rep.metrics["color_type"] = ct
    rep.metrics["channels"] = int(dec["channels"])
    if require_16bit:
        if bd != 16 or ct != 0:
            rep.findings.append(
                ValidationFinding(
                    "height_not_16bit_grayscale",
                    "error",
                    {"bit_depth": bd, "color_type": ct},
                    "16-bit grayscale PNG (bit_depth=16, color_type=0)",
                    str(path),
                    "Preserve raw 16-bit grayscale PNG from SaveImageAdvanced without 8-bit quantization.",
                )
            )
            rep.ok = False
            return rep
        # Detect faux 16-bit promotion (every pixel is v*257 or v*256 from an 8-bit source).
        n_px = int(dec["width"]) * int(dec["height"])
        px = dec["pixels"]
        all_dup_byte = True
        all_zero_lsb = True
        for i in range(n_px):
            hi, lo = px[i * 2], px[i * 2 + 1]
            if lo != hi:
                all_dup_byte = False
            if lo != 0:
                all_zero_lsb = False
            if not all_dup_byte and not all_zero_lsb:
                break
        if all_dup_byte or all_zero_lsb:
            rep.findings.append(
                ValidationFinding(
                    "height_8bit_promoted_to_16bit",
                    "error",
                    {"all_dup_byte": all_dup_byte, "all_zero_lsb": all_zero_lsb},
                    "genuine >8-bit precision in low bytes",
                    str(path),
                    "Source height appears to be 8-bit linearly promoted to 16-bit.",
                )
            )
            rep.ok = False
    return rep


def validate_scalar_pbr_map(path: pathlib.Path, *, asset_kind: str) -> ValidationReport:
    """Validate an 8-bit grayscale (or neutral monochrome) roughness or AO PNG."""
    findings: list[ValidationFinding] = []
    contract = {"color_space": "linear", "grayscale_required": True, "asset_kind": asset_kind}
    try:
        dec = decode_png(path)
    except AssetValidationError as exc:
        findings.append(ValidationFinding("png_decode_error", "error", str(exc), "valid PNG", str(path)))
        return ValidationReport(str(path), asset_kind, False, {}, findings, contract)

    w, h = int(dec["width"]), int(dec["height"])
    try:
        vals = _extract_scalar_u8(dec, asset_kind)
    except AssetValidationError as exc:
        findings.append(ValidationFinding("pbr_scalar_non_grayscale", "error", str(exc), "grayscale scalar PNG", str(path)))
        return ValidationReport(str(path), asset_kind, False, {"width": w, "height": h}, findings, contract)

    n_px = max(1, len(vals))
    lo = min(vals)
    hi = max(vals)
    mean = sum(vals) / float(n_px)
    metrics = {
        "width": w,
        "height": h,
        "bit_depth": int(dec["bit_depth"]),
        "channels": int(dec["channels"]),
        "min_u8": lo,
        "max_u8": hi,
        "mean_u8": round(mean, 2),
        "distinct_values": len(set(vals)),
    }
    return ValidationReport(str(path), asset_kind, True, metrics, findings, contract)


def validate_orm_map(path: pathlib.Path) -> ValidationReport:
    """Validate a Godot ORM packed 8-bit RGB PNG (`R=AO, G=Roughness, B=0`)."""
    findings: list[ValidationFinding] = []
    contract = {
        "packing": "godot_orm",
        "r": "ao",
        "g": "roughness",
        "b": "metallic_zero",
        "metalness": None,
        "color_space": "linear",
    }
    try:
        dec = decode_png(path)
    except AssetValidationError as exc:
        findings.append(ValidationFinding("png_decode_error", "error", str(exc), "valid 8-bit RGB PNG", str(path)))
        return ValidationReport(str(path), "orm_map", False, {}, findings, contract)

    w, h = int(dec["width"]), int(dec["height"])
    if int(dec["bit_depth"]) != 8 or int(dec["channels"]) < 3:
        findings.append(ValidationFinding("orm_bad_format", "error", [dec["bit_depth"], dec["channels"]], "8-bit RGB/RGBA", str(path)))
        return ValidationReport(str(path), "orm_map", False, {"width": w, "height": h}, findings, contract)

    rgba = _to_rgba8(dec)
    n_px = w * h
    r_sum = g_sum = b_max = 0
    for off in range(0, n_px * 4, 4):
        r_sum += rgba[off]
        g_sum += rgba[off + 1]
        if rgba[off + 2] > b_max:
            b_max = rgba[off + 2]
    if b_max != 0:
        findings.append(
            ValidationFinding(
                "orm_nonzero_metalness_channel",
                "error",
                b_max,
                "B=0 (Comfy Tatami does not predict metalness)",
                str(path),
            )
        )
    metrics = {
        "width": w,
        "height": h,
        "bit_depth": int(dec["bit_depth"]),
        "channels": int(dec["channels"]),
        "mean_ao": round(r_sum / max(1, n_px) / 255.0, 4),
        "mean_roughness": round(g_sum / max(1, n_px) / 255.0, 4),
        "blue_metallic_max": b_max,
    }
    ok = not any(f.severity == "error" for f in findings)
    return ValidationReport(str(path), "orm_map", ok, metrics, findings, contract)


# ---------------------------------------------------------------------------
# Official Comfy-Tatami Image-to-Material ComfyUI API Workflow Builder
# ---------------------------------------------------------------------------

def _probe_image_size(data: bytes) -> tuple[int, int] | None:
    """Pure-stdlib image dimension sniff for PNG/JPEG/WebP (returns ``(w, h)`` or ``None``)."""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack_from(">II", data, 16)
        return (int(w), int(h)) if (w > 0 and h > 0) else None
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 1 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                if marker == 0xD9:
                    break
                continue
            if marker == 0xDA:  # Start of Scan (entropy-coded data follows).
                break
            if i + 2 > n:
                break
            seg_len = struct.unpack_from(">H", data, i)[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if seg_len < 7 or i + 7 > n:
                    break
                h, w = struct.unpack_from(">HH", data, i + 3)
                return (int(w), int(h)) if (w > 0 and h > 0) else None
            i += seg_len
        return None
    if len(data) >= 25 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return (w, h) if (w > 0 and h > 0) else None
        if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack_from("<HH", data, 26)
            return (int(w & 0x3FFF), int(h & 0x3FFF))
        if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = struct.unpack_from("<I", data, 21)[0]
            w = 1 + (bits & 0x3FFF)
            h = 1 + ((bits >> 14) & 0x3FFF)
            return (w, h)
    return None


def _compute_supersample_dims(
    input_bytes: bytes | None,
    *,
    target_long: int = 2048,
    align: int = 8,
) -> tuple[int, int]:
    """Compute aspect-preserving ``(width, height)`` with long axis = ``target_long`` (aligned for VAEs)."""
    dims = _probe_image_size(input_bytes) if input_bytes else None
    if dims is None or dims[0] <= 0 or dims[1] <= 0:
        return (target_long, target_long)
    sw, sh = dims
    if sw >= sh:
        dw = target_long
        dh = int(round((sh * target_long / float(sw)) / align)) * align
    else:
        dh = target_long
        dw = int(round((sw * target_long / float(sh)) / align)) * align
    return (max(64, min(MAX_IMAGE_AXIS, dw)), max(64, min(MAX_IMAGE_AXIS, dh)))


def _validate_seed(seed: int | None) -> int | None:
    if seed is None:
        return None
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0 or seed > MAX_SEED_UINT64:
        raise AssetValidationError(f"seed must be an integer in [0, {MAX_SEED_UINT64}] or None, got {seed!r}")
    return int(seed)


def build_comfy_tatami_workflow(
    uploaded_image_name: str,
    prefix: str,
    *,
    tile_x: bool = True,
    tile_y: bool = True,
    inference_size: int | tuple[int, int] | None = None,
    seed: int | None = None,
) -> dict[str, Any]:
    """Build exact ComfyUI `/prompt` graph matching `Comfy-Org/workflow_templates` `image_tatami_i2mat.json` (MIT).

    Uses ONLY the 12 Apache-2.0 Image-to-Material weights (`27.74 GiB`: `qwen_image_edit_2509_int8_convrot.safetensors`,
    5 Tatami LoRAs, 3 Marigold-V2 VAEs, 3 Marigold-V2 embeddings — NO Flux, NO Qwen text encoder).
    Note on `SaveImageAdvanced`: verified against live ComfyUI 0.49.0 `/object_info` that for
    `format="png"`, `format.input_color_space="sRGB"` is the sole allowed schema option and writes
    raw 0..1 tensor values linearly to 8-bit/16-bit PNG without re-applying gamma (unlike EXR/AVIF).
    When ``inference_size`` is set (``int`` or ``(w, h)`` for aspect-preserving 2K -> 1K supersampling),
    inserts an upstream ComfyUI ``ImageScale`` node before the 3 VAE encoders; ``None`` preserves the
    exact baseline graph. Node ``"57"`` stays ``DisableNoise`` because ComfyUI's
    ``ModelSamplingAuraFlow(sampling="img_to_img_velocity")`` discards the noise tensor in
    ``noise_scaling``; non-``None`` ``seed`` fails closed instead of silently busting cache with a placebo.
    """
    eff_seed = _validate_seed(seed)
    if eff_seed is not None:
        raise AssetValidationError(
            "Comfy-Tatami uses ModelSamplingAuraFlow(img_to_img_velocity) with DisableNoise "
            "(noise tensor is discarded in noise_scaling); seed must be None for ComfyTatamiPBRProvider "
            "(use OfflineMockPBRProvider for deterministic seeded mocks)"
        )
    inf_wh: tuple[int, int] | None = None
    if inference_size is not None:
        if isinstance(inference_size, tuple) and len(inference_size) == 2:
            iw, ih = int(inference_size[0]), int(inference_size[1])
        else:
            iw = ih = int(inference_size)
        if iw < 64 or ih < 64 or iw > MAX_IMAGE_AXIS or ih > MAX_IMAGE_AXIS:
            raise AssetValidationError(f"inference_size must be in [64, {MAX_IMAGE_AXIS}], got {inference_size!r}")
        inf_wh = (iw, ih)

    def _save_png(prefix_name: str, img_link: list[Any], bit_depth: str, channels: str) -> dict[str, Any]:
        return {
            "class_type": "SaveImageAdvanced",
            "inputs": {
                "images": img_link,
                "filename_prefix": prefix_name,
                "format": "png",
                "format.bit_depth": bit_depth,
                "format.input_color_space": "sRGB",
                "format.channels": channels,
            },
        }

    w = TATAMI_UPSTREAM_WEIGHTS
    tx, ty = bool(tile_x), bool(tile_y)
    src_link: list[Any] = ["98", 0] if inf_wh is not None else ["99", 0]
    noise_node: dict[str, Any] = {"class_type": "DisableNoise", "inputs": {}}
    wf: dict[str, Any] = {
        "99": {"class_type": "LoadImage", "inputs": {"image": uploaded_image_name}},
        "52": {"class_type": "UNETLoader", "inputs": {"unet_name": w["diffusion_model"], "weight_dtype": "default"}},
        "54": {"class_type": "SeamlessTiling", "inputs": {"model": ["52", 0], "tile_x": tx, "tile_y": ty}},
        "53": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["54", 0], "shift": 1.73, "sampling": "img_to_img_velocity"}},
        "57": noise_node,
        "58": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "60": {"class_type": "ManualSigmas", "inputs": {"sigmas": "0.5, 0"}},
        # Albedo VAE + Conditioning (Basecolor + Roughness)
        "50": {"class_type": "ConditioningLoader", "inputs": {"conditioning_name": w["embeddings"]["albedo"]}},
        "51": {"class_type": "VAELoader", "inputs": {"vae_name": w["vaes"]["albedo"]}},
        "100": {"class_type": "SeamlessTilingVAE", "inputs": {"vae": ["51", 0], "tile_x": tx, "tile_y": ty}},
        "101": {"class_type": "VAEEncode", "inputs": {"pixels": list(src_link), "vae": ["100", 0]}},
        # Basecolor
        "49": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["53", 0], "lora_name": w["loras"]["basecolor"], "strength_model": 1.0}},
        "59": {"class_type": "BasicGuider", "inputs": {"model": ["49", 0], "conditioning": ["50", 0]}},
        "63": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["57", 0], "guider": ["59", 0], "sampler": ["58", 0], "sigmas": ["60", 0], "latent_image": ["101", 0]}},
        "102": {"class_type": "VAEDecode", "inputs": {"samples": ["63", 0], "vae": ["100", 0]}},
        "67": {"class_type": "MarigoldV2PostProcess", "inputs": {"image": ["102", 0], "prediction": "albedo"}},
        "69": _save_png(f"{prefix}_basecolor", ["67", 0], "8-bit", "auto"),
        # Roughness
        "55": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["53", 0], "lora_name": w["loras"]["roughness"], "strength_model": 1.0}},
        "56": {"class_type": "BasicGuider", "inputs": {"model": ["55", 0], "conditioning": ["50", 0]}},
        "62": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["57", 0], "guider": ["56", 0], "sampler": ["58", 0], "sigmas": ["60", 0], "latent_image": ["101", 0]}},
        "103": {"class_type": "VAEDecode", "inputs": {"samples": ["62", 0], "vae": ["100", 0]}},
        "66": _save_png(f"{prefix}_roughness", ["103", 0], "8-bit", "grayscale (1 channel)"),
        # Depth VAE + Conditioning (16-bit Height + AO)
        "71": {"class_type": "ConditioningLoader", "inputs": {"conditioning_name": w["embeddings"]["depth"]}},
        "72": {"class_type": "VAELoader", "inputs": {"vae_name": w["vaes"]["depth"]}},
        "104": {"class_type": "SeamlessTilingVAE", "inputs": {"vae": ["72", 0], "tile_x": tx, "tile_y": ty}},
        "105": {"class_type": "VAEEncode", "inputs": {"pixels": list(src_link), "vae": ["104", 0]}},
        # 16-bit Height
        "70": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["53", 0], "lora_name": w["loras"]["height"], "strength_model": 1.0}},
        "75": {"class_type": "BasicGuider", "inputs": {"model": ["70", 0], "conditioning": ["71", 0]}},
        "78": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["57", 0], "guider": ["75", 0], "sampler": ["58", 0], "sigmas": ["60", 0], "latent_image": ["105", 0]}},
        "106": {"class_type": "VAEDecode", "inputs": {"samples": ["78", 0], "vae": ["104", 0]}},
        "81": {"class_type": "MarigoldV2PostProcess", "inputs": {"image": ["106", 0], "prediction": "depth"}},
        "82": _save_png(f"{prefix}_height", ["81", 0], "16-bit", "grayscale (1 channel)"),
        # AO
        "68": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["53", 0], "lora_name": w["loras"]["ao"], "strength_model": 1.0}},
        "73": {"class_type": "BasicGuider", "inputs": {"model": ["68", 0], "conditioning": ["71", 0]}},
        "74": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["57", 0], "guider": ["73", 0], "sampler": ["58", 0], "sigmas": ["60", 0], "latent_image": ["105", 0]}},
        "107": {"class_type": "VAEDecode", "inputs": {"samples": ["74", 0], "vae": ["104", 0]}},
        "79": _save_png(f"{prefix}_ao", ["107", 0], "8-bit", "grayscale (1 channel)"),
        # Normals VAE + Conditioning
        "84": {"class_type": "ConditioningLoader", "inputs": {"conditioning_name": w["embeddings"]["normals"]}},
        "85": {"class_type": "VAELoader", "inputs": {"vae_name": w["vaes"]["normals"]}},
        "108": {"class_type": "SeamlessTilingVAE", "inputs": {"vae": ["85", 0], "tile_x": tx, "tile_y": ty}},
        "109": {"class_type": "VAEEncode", "inputs": {"pixels": list(src_link), "vae": ["108", 0]}},
        "83": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["53", 0], "lora_name": w["loras"]["normal"], "strength_model": 1.0}},
        "86": {"class_type": "BasicGuider", "inputs": {"model": ["83", 0], "conditioning": ["84", 0]}},
        "88": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["57", 0], "guider": ["86", 0], "sampler": ["58", 0], "sigmas": ["60", 0], "latent_image": ["109", 0]}},
        "110": {"class_type": "VAEDecode", "inputs": {"samples": ["88", 0], "vae": ["108", 0]}},
        "90": {"class_type": "MarigoldV2PostProcess", "inputs": {"image": ["110", 0], "prediction": "normals"}},
        "91": _save_png(f"{prefix}_normal", ["90", 0], "8-bit", "auto"),
    }
    if inf_wh is not None:
        wf["98"] = {
            "class_type": "ImageScale",
            "inputs": {
                "image": ["99", 0],
                "upscale_method": "lanczos",
                "width": inf_wh[0],
                "height": inf_wh[1],
                "crop": "disabled",
            },
        }
    return wf


def _workflow_template_digest(
    *,
    tile_x: bool,
    tile_y: bool,
    inference_size: int | tuple[int, int] | None = None,
    seed: int | None = None,
) -> str:
    """Stable SHA-256 of normalized Tatami workflow parameters (shift, sigmas, sampler, LoRAs, VAEs, embeddings, seed)."""
    wf = build_comfy_tatami_workflow(
        "<input>", "<prefix>", tile_x=tile_x, tile_y=tile_y, inference_size=inference_size, seed=seed
    )
    raw = json.dumps(wf, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _is_loopback_host(host: str) -> bool:
    h = host.lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _validate_comfy_endpoint(endpoint: str, *, allow_insecure_http: bool = False) -> tuple[str, bool]:
    """Validate ComfyUI HTTP(S) endpoint URL (loopback HTTP or HTTPS only; zero userinfo/query/fragment)."""
    parsed = urllib.parse.urlparse(endpoint.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ProviderUnavailableError(f"Invalid ComfyUI endpoint URL: {redact_secrets(endpoint)!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ProviderUnavailableError("ComfyUI endpoint URL must not embed credentials/userinfo")
    if parsed.query or parsed.fragment or parsed.params:
        raise ProviderUnavailableError("ComfyUI endpoint URL must not contain query, params, or fragment")
    is_loopback = _is_loopback_host(parsed.hostname)
    if parsed.scheme == "http" and not is_loopback and not allow_insecure_http:
        raise ProviderUnavailableError(
            f"Non-loopback plain HTTP ComfyUI endpoint rejected ({parsed.hostname!r}); use HTTPS or localhost"
        )
    return endpoint.strip().rstrip("/"), is_loopback


def _read_bounded_response(resp: Any, max_bytes: int, label: str) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise AssetValidationError(f"ComfyUI {label} response exceeded cap ({max_bytes} B)")
        chunks.append(chunk)
    return b"".join(chunks)


def _atomic_replace_raw(path: pathlib.Path, data: bytes) -> None:
    """Atomically replace any file (asset PNG or `.provenance.json` sidecar) with fsync + dir sync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_fw_rb_", dir=str(path.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
        tmp_path = None
        fsync_dir(path.parent)
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Structured Result & Abstract Base PBR Provider
# ---------------------------------------------------------------------------

@dataclass
class PBRBatchItem:
    """One material entry queued inside ``PBRProvider.generate_pbr_batch()``."""

    input_image: pathlib.Path
    output_dir: pathlib.Path
    stem: str | None = None
    project_root: pathlib.Path | None = None
    memory_db_path: pathlib.Path | None = None
    tile_x: bool = True
    tile_y: bool = True
    pack_orm: bool = False
    normal_source_y: str = TATAMI_EMPIRICAL_SOURCE_Y
    normal_target_y: str = "up"
    material_class: str = "raw"
    detrend_edges: bool | None = None
    supersample_to_1k: bool = False
    downsample_method: str = "box"
    export_height_exr: bool = True
    exr_pixel_type: str = "float32"
    seed: int | None = None
    strict_quality_gate: bool = False
    max_border_delta: float = DEFAULT_MAX_BORDER_DELTA
    min_normal_height_corr: float = DEFAULT_MIN_NORMAL_HEIGHT_CORR
    tags: list[str] | None = None
    timeout_sec: float = 900.0


@dataclass
class PBRMaterialResult:
    """Structured result emitted by `ComfyTatamiPBRProvider` / `OfflineMockPBRProvider`."""

    stem: str
    input_path: pathlib.Path
    input_sha256: str
    output_dir: pathlib.Path
    provider: str
    model: str
    license: str
    tier: int
    tile_x: bool
    tile_y: bool
    normal_source_y: str
    normal_target_y: str
    normal_green_flipped: bool
    pack_orm: bool
    metalness: None = None
    metalness_note: str = TATAMI_METALNESS_NOTE
    cache_hit: bool = False
    dry_run: bool = False
    backend: str = ""
    maps: dict[str, ProviderResult] = field(default_factory=dict)
    seamless_metrics: dict[str, dict[str, float]] = field(default_factory=dict)
    command_preview: list[str] | None = None
    workflow_preview: dict[str, Any] | None = None
    material_class: str = "raw"
    detrend_edges: bool = False
    supersample_to_1k: bool = False
    seed: int | None = None
    workflow_sha256: str | None = None
    model_weights_rev: str | None = None
    height_exr_path: pathlib.Path | None = None
    height_exr_sha256: str | None = None
    quality_findings: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stem": self.stem,
            "input_path": str(self.input_path),
            "input_sha256": self.input_sha256,
            "output_dir": str(self.output_dir),
            "provider": self.provider,
            "model": self.model,
            "license": self.license,
            "tier": self.tier,
            "tile_x": self.tile_x,
            "tile_y": self.tile_y,
            "normal_source_y": self.normal_source_y,
            "normal_target_y": self.normal_target_y,
            "normal_green_flipped": self.normal_green_flipped,
            "pack_orm": self.pack_orm,
            "metalness": self.metalness,
            "metalness_note": self.metalness_note,
            "cache_hit": self.cache_hit,
            "dry_run": self.dry_run,
            "backend": self.backend,
            "maps": {k: v.to_dict() for k, v in self.maps.items()},
            "seamless_metrics": dict(self.seamless_metrics),
            "command_preview": list(self.command_preview) if self.command_preview is not None else None,
            "workflow_preview": self.workflow_preview,
            "material_class": self.material_class,
            "detrend_edges": self.detrend_edges,
            "supersample_to_1k": self.supersample_to_1k,
            "seed": self.seed,
            "workflow_sha256": self.workflow_sha256,
            "model_weights_rev": self.model_weights_rev,
            "height_exr_path": str(self.height_exr_path) if self.height_exr_path is not None else None,
            "height_exr_sha256": self.height_exr_sha256,
            "quality_findings": list(self.quality_findings),
        }


class PBRProvider(ABC):
    """Abstract Tier-2 offline image-to-PBR material provider."""

    provider_id: str = "pbr_base"
    default_model: str = TATAMI_MODEL_ID
    tier: int = 2
    license: str = TATAMI_LICENSE
    weights_license: str = TATAMI_WEIGHTS_LICENSE
    attribution: str = TATAMI_ATTRIBUTION
    prompt_prefix: str = "comfy_tatami_i2mat"
    default_tags: tuple[str, ...] = ("pbr", "comfy_tatami")
    supports_offline: bool = False
    default_detrend_edges: bool = False
    machine_left_running: str | None = None  # Set if a rented machine couldn't be stopped. The maps are still kept.

    def __init__(
        self,
        *,
        budget: BudgetLedger | None = None,
        embedder: EmbeddingProvider | None = None,
        force_offline: bool = False,
    ) -> None:
        self.budget = budget or BudgetLedger(BudgetConfig())
        self.embedder = embedder or LocalHashEmbeddingProvider()
        self.force_offline = bool(force_offline)

    @abstractmethod
    def _infer_raw_maps(
        self,
        input_path: pathlib.Path,
        input_bytes: bytes,
        input_sha256: str,
        stem: str,
        *,
        tile_x: bool,
        tile_y: bool,
        timeout_sec: float,
        supersample_to_1k: bool = False,
        seed: int | None = None,
    ) -> tuple[dict[str, bytes], str]:
        """Return `(raw_png_bytes_by_map, backend_name)` for the 5 core PBR maps using snapshotted `input_bytes`."""

    def _fingerprint_extra_options(
        self,
        *,
        tile_x: bool,
        tile_y: bool,
        supersample_to_1k: bool = False,
        inference_wh: tuple[int, int] | None = None,
        seed: int | None = None,
    ) -> dict[str, Any]:
        return {}

    def _workflow_sha256_for(
        self,
        *,
        tile_x: bool,
        tile_y: bool,
        supersample_to_1k: bool = False,
        inference_wh: tuple[int, int] | None = None,
        seed: int | None = None,
    ) -> str | None:
        return None

    def _validate_request_seed(self, seed: int | None) -> int | None:
        return _validate_seed(seed)

    def _model_weights_rev(self) -> str | None:
        return None

    def _provider_parameters(self) -> dict[str, Any]:
        return {}

    def _preview_dispatch(
        self,
        input_path: pathlib.Path,
        stem: str,
        *,
        tile_x: bool,
        tile_y: bool,
        supersample_to_1k: bool = False,
        inference_wh: tuple[int, int] | None = None,
        seed: int | None = None,
    ) -> tuple[str, list[str] | None, dict[str, Any] | None]:
        return "offline_mock", None, None

    def _map_prompt(self, map_role: str) -> str:
        return f"{self.prompt_prefix}:{map_role}"

    def _map_coordinate_contract(
        self,
        map_role: str,
        *,
        tile_x: bool,
        tile_y: bool,
        normal_source_y: str,
        normal_target_y: str,
        normal_green_flipped: bool,
    ) -> dict[str, Any]:
        base = {"tile_x": bool(tile_x), "tile_y": bool(tile_y)}
        if map_role == "basecolor":
            return {**base, "color_space": "sRGB", "delighted": True}
        if map_role == "normal":
            return {
                **base,
                "space": "tangent",
                "y": normal_target_y,
                "source_y": normal_source_y,
                "green_flipped": bool(normal_green_flipped),
                "color_space": "linear",
            }
        if map_role == "height":
            return {
                **base,
                "bit_depth": 16,
                "encoding": "linear",
                "near_is_white": True,
                "units": "normalized",
                "color_space": "linear",
            }
        if map_role == "roughness":
            return {**base, "color_space": "linear", "channels": 1}
        if map_role == "ao":
            return {**base, "color_space": "linear", "channels": 1}
        if map_role == "orm":
            return {
                **base,
                "packing": "godot_orm",
                "r": "ao",
                "g": "roughness",
                "b": "metallic_zero",
                "metalness": None,
                "color_space": "linear",
            }
        raise AssetValidationError(f"Unknown PBR map role: {map_role!r}")

    def compute_map_fingerprint(
        self,
        *,
        map_role: str,
        input_sha256: str,
        tile_x: bool,
        tile_y: bool,
        normal_source_y: str,
        normal_target_y: str,
        pack_orm: bool = False,
        orm_ao_sha256: str | None = None,
        orm_roughness_sha256: str | None = None,
        material_class: str = "raw",
        detrend_edges: bool = False,
        supersample_to_1k: bool = False,
        downsample_method: str = "box",
        inference_wh: tuple[int, int] | None = None,
        seed: int | None = None,
    ) -> str:
        flipped = normal_source_y != normal_target_y
        contract = self._map_coordinate_contract(
            map_role,
            tile_x=tile_x,
            tile_y=tile_y,
            normal_source_y=normal_source_y,
            normal_target_y=normal_target_y,
            normal_green_flipped=flipped,
        )
        opts: dict[str, Any] = {
            "map_role": map_role,
            "tile_x": bool(tile_x),
            "tile_y": bool(tile_y),
            "postprocess_version": PBR_POSTPROCESS_VERSION,
            **self._fingerprint_extra_options(
                tile_x=tile_x,
                tile_y=tile_y,
                supersample_to_1k=supersample_to_1k,
                inference_wh=inference_wh,
                seed=seed,
            ),
        }
        mat_key = (material_class or "raw").strip().lower()
        if detrend_edges:
            opts["detrend_edges"] = True
        if supersample_to_1k:
            opts["supersample_to_1k"] = True
            opts["downsample_method"] = downsample_method
        if mat_key != "raw" and map_role in ("roughness", "orm"):
            opts["material_class"] = mat_key
        in_hashes = [f"source_image:{input_sha256}"]
        if map_role == "normal":
            opts["normal_source_y"] = normal_source_y
            opts["normal_target_y"] = normal_target_y
        elif map_role == "height":
            opts["height_bit_depth"] = 16
        elif map_role == "orm":
            opts["pack_orm"] = True
            if orm_ao_sha256 is not None:
                opts["ao_sha256"] = orm_ao_sha256
                in_hashes.append(f"ao:{orm_ao_sha256}")
            if orm_roughness_sha256 is not None:
                opts["roughness_sha256"] = orm_roughness_sha256
                in_hashes.append(f"roughness:{orm_roughness_sha256}")
        return compute_generation_fingerprint(
            asset_kind=PBR_MAP_TO_KIND[map_role],
            provider=self.provider_id,
            model=self.default_model,
            prompt=self._map_prompt(map_role),
            seed=seed,
            output_ext=".png",
            input_hashes=in_hashes,
            options=opts,
            coordinate_contract=contract,
        )

    def _publish_map_set_transactional(
        self,
        *,
        items: list[tuple[str, pathlib.Path, bytes, pathlib.Path, ProvenanceRecord, ValidationReport]],
        eff_root: pathlib.Path,
        db_path: pathlib.Path,
        mem: AssetMemoryIndex | None = None,
        extra_files: list[tuple[pathlib.Path, bytes]] | None = None,
        same_path_updates: list[tuple[pathlib.Path, ProvenanceRecord]] | None = None,
        held_locks: set[str] | None = None,
    ) -> dict[str, ProviderResult]:
        """Publish staged maps + sidecars + companion files (e.g. EXR) + same-path sidecar updates + SQLite rows with rollback."""
        extras = list(extra_files or [])
        sp_updates = list(same_path_updates or [])
        # Reject pre-existing asset, sidecar, or extra-file symlinks BEFORE snapshotting backups or mutating anything!
        for _role, _staged, _raw, dst_path, _rec, _rep in items:
            sc_path = sidecar_path_for(dst_path)
            if dst_path.is_symlink() or sc_path.is_symlink():
                raise AssetValidationError(f"Refusing symlink publish destination or sidecar: {dst_path}")
        for ep, _eb in extras:
            if ep.is_symlink():
                raise AssetValidationError(f"Refusing symlink companion output path: {ep}")
        for sp_dst, _sp_rec in sp_updates:
            sc_path = sidecar_path_for(sp_dst)
            if sp_dst.is_symlink() or sc_path.is_symlink():
                raise AssetValidationError(f"Refusing symlink same-path update target or sidecar: {sp_dst}")

        # Hold sorted canonical asset locks for same-path sidecar updates (write_provenance does not call publish_asset_and_sidecar).
        sp_lock_targets: dict[str, pathlib.Path] = {}
        for sp_dst, _sp_rec in sp_updates:
            sp_lock_targets[_canon_lock_key(sp_dst)] = sp_dst

        with ExitStack() as sp_stack:
            for lk in sorted(sp_lock_targets):
                sp_stack.enter_context(_maybe_asset_lock(sp_lock_targets[lk], eff_root, held_locks))

            backups: list[tuple[pathlib.Path, bytes | None, pathlib.Path, bytes | None]] = []
            extra_backups: list[tuple[pathlib.Path, bytes | None]] = []
            sp_backups: list[tuple[pathlib.Path, pathlib.Path, bytes | None]] = []
            attempted: list[tuple[pathlib.Path, bytes | None, pathlib.Path, bytes | None]] = []
            attempted_extras: list[tuple[pathlib.Path, bytes | None]] = []
            attempted_sp: list[tuple[pathlib.Path, pathlib.Path, bytes | None]] = []
            published: dict[str, ProviderResult] = {}
            indexed_items: list[tuple[pathlib.Path, ProvenanceRecord, pathlib.Path]] = []

            for _role, _staged, _raw, dst_path, _rec, _rep in items:
                sc_path = sidecar_path_for(dst_path)
                old_asset = dst_path.read_bytes() if (dst_path.is_file() and not dst_path.is_symlink()) else None
                old_sc = sc_path.read_bytes() if (sc_path.is_file() and not sc_path.is_symlink()) else None
                backups.append((dst_path, old_asset, sc_path, old_sc))
            for ep, _eb in extras:
                old_ex = ep.read_bytes() if (ep.is_file() and not ep.is_symlink()) else None
                extra_backups.append((ep, old_ex))
            for sp_dst, _sp_rec in sp_updates:
                sc_path = sidecar_path_for(sp_dst)
                old_sc = sc_path.read_bytes() if (sc_path.is_file() and not sc_path.is_symlink()) else None
                sp_backups.append((sp_dst, sc_path, old_sc))

            # Snapshot pre-existing SQLite asset+embedding rows so rollback restores exact prior DB state
            # with ZERO external embedder calls (even when an embedder raises BudgetExceededError mid-set!).
            root_str = str(eff_root)
            snapshot_recs: list[ProvenanceRecord] = [rec for _r, _s, _rb, _d, rec, _rp in items] + [rec for _p, rec in sp_updates]
            db_snapshots: list[tuple[str, str, list[tuple[str, ...]], list[tuple[Any, ...]], list[tuple[str, ...]], list[tuple[Any, ...]]]] = []

            def _capture_db_snapshots(conn: Any) -> None:
                for rec in snapshot_recs:
                    a_cur = conn.execute(
                        "SELECT * FROM assets WHERE project_root = ? AND (rel_path = ? OR asset_id = ?)",
                        (root_str, rec.asset_path, rec.asset_id),
                    )
                    a_cols = tuple(d[0] for d in (a_cur.description or ()))
                    a_rows = [tuple(r) for r in a_cur.fetchall()]
                    ek_idx = a_cols.index("entry_key") if "entry_key" in a_cols else 0
                    e_cols: tuple[str, ...] = ()
                    e_rows: list[tuple[Any, ...]] = []
                    for row in a_rows:
                        ek = row[ek_idx]
                        e_cur = conn.execute("SELECT * FROM embeddings WHERE entry_key = ?", (ek,))
                        if not e_cols and e_cur.description:
                            e_cols = tuple(d[0] for d in e_cur.description)
                        e_rows.extend(tuple(er) for er in e_cur.fetchall())
                    db_snapshots.append((rec.asset_path, rec.asset_id, list(a_cols), a_rows, list(e_cols), e_rows))

            def _restore_db_snapshots(conn: Any) -> None:
                if getattr(conn, "in_transaction", False):
                    conn.rollback()
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for rel_p, aid, a_cols, a_rows, e_cols, e_rows in db_snapshots:
                        cur_eks = [
                            r[0]
                            for r in conn.execute(
                                "SELECT entry_key FROM assets WHERE project_root = ? AND (rel_path = ? OR asset_id = ?)",
                                (root_str, rel_p, aid),
                            ).fetchall()
                        ]
                        for ek in cur_eks:
                            conn.execute("DELETE FROM embeddings WHERE entry_key = ?", (ek,))
                            conn.execute("DELETE FROM assets WHERE entry_key = ?", (ek,))
                        if a_cols and a_rows:
                            placeholders = ",".join("?" for _ in a_cols)
                            col_sql = ",".join(a_cols)
                            conn.executemany(f"INSERT OR REPLACE INTO assets ({col_sql}) VALUES ({placeholders})", a_rows)
                        if e_cols and e_rows:
                            e_placeholders = ",".join("?" for _ in e_cols)
                            e_col_sql = ",".join(e_cols)
                            conn.executemany(
                                f"INSERT OR REPLACE INTO embeddings ({e_col_sql}) VALUES ({e_placeholders})", e_rows
                            )
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

            if mem is not None:
                _capture_db_snapshots(mem._conn)
            elif db_path.is_file():
                with AssetMemoryIndex(db_path, embedder=LocalHashEmbeddingProvider()) as smem:
                    _capture_db_snapshots(smem._conn)
            else:
                for rec in snapshot_recs:
                    db_snapshots.append((rec.asset_path, rec.asset_id, [], [], [], []))

            try:
                for idx, (role, staged_path, raw_bytes, dst_path, rec, rep) in enumerate(items):
                    attempted.append(backups[idx])
                    dst_path.parent.mkdir(parents=True, exist_ok=True)
                    sc = publish_asset_and_sidecar(staged_path, raw_bytes, dst_path, rec, project_root=eff_root)
                    indexed_items.append((dst_path, rec, sc))
                    published[role] = ProviderResult(
                        asset_path=dst_path,
                        provenance_path=sc,
                        asset_id=rec.asset_id,
                        revision=rec.revision,
                        sha256=rec.sha256,
                        asset_kind=rec.asset_kind,
                        provider=rec.provider,
                        model=rec.model,
                        tier=rec.tier,
                        license=rec.license,
                        dims=dict(rec.dims),
                        validation=rep,
                    )
                for idx_e, (ep, ebytes) in enumerate(extras):
                    attempted_extras.append(extra_backups[idx_e])
                    _atomic_replace_raw(ep, ebytes)
                for idx_s, (sp_dst, sp_rec) in enumerate(sp_updates):
                    attempted_sp.append(sp_backups[idx_s])
                    sc = write_provenance(sp_dst, sp_rec, project_root=eff_root)
                    indexed_items.append((sp_dst, sp_rec, sc))
                if indexed_items:
                    if mem is not None:
                        for dp, rec, sc in indexed_items:
                            mem.index_asset(dp, rec, provenance_path=sc, project_root=eff_root)
                    else:
                        with AssetMemoryIndex(db_path, embedder=self.embedder) as wmem:
                            for dp, rec, sc in indexed_items:
                                wmem.index_asset(dp, rec, provenance_path=sc, project_root=eff_root)
                return published
            except BaseException:
                # Restore ONLY attempted targets; use raw atomic replace so `.provenance.json` sidecars never hit asset-ext checks!
                def _warn_rollback(msg: str) -> None:
                    try:
                        sys.stderr.write(f"ROLLBACK_WARNING: {redact_secrets(msg)}\n")
                        sys.stderr.flush()
                    except Exception:
                        pass

                for _sp_dst, sc_path, old_sc in reversed(attempted_sp):
                    try:
                        if old_sc is not None:
                            _atomic_replace_raw(sc_path, old_sc)
                        elif sc_path.exists() and not sc_path.is_symlink():
                            sc_path.unlink(missing_ok=True)
                    except Exception as rb_exc:
                        _warn_rollback(f"same-path sidecar rollback failed for {sc_path}: {rb_exc}")
                for ep, old_ex in reversed(attempted_extras):
                    try:
                        if old_ex is not None:
                            _atomic_replace_raw(ep, old_ex)
                        elif ep.exists() and not ep.is_symlink():
                            ep.unlink(missing_ok=True)
                    except Exception as rb_exc:
                        _warn_rollback(f"companion file rollback failed for {ep}: {rb_exc}")
                for dst_path, old_asset, sc_path, old_sc in reversed(attempted):
                    try:
                        if old_asset is not None:
                            _atomic_replace_raw(dst_path, old_asset)
                        elif dst_path.exists() and not dst_path.is_symlink():
                            dst_path.unlink(missing_ok=True)
                    except Exception as rb_exc:
                        _warn_rollback(f"asset rollback failed for {dst_path}: {rb_exc}")
                    try:
                        if old_sc is not None:
                            _atomic_replace_raw(sc_path, old_sc)
                        elif sc_path.exists() and not sc_path.is_symlink():
                            sc_path.unlink(missing_ok=True)
                    except Exception as rb_exc:
                        _warn_rollback(f"sidecar rollback failed for {sc_path}: {rb_exc}")
                # Atomically restore snapshotted SQLite rows (ZERO embedder calls!) so DB matches rolled-back disk!
                if db_path.is_file():
                    try:
                        if mem is not None:
                            _restore_db_snapshots(mem._conn)
                        else:
                            with AssetMemoryIndex(db_path, embedder=LocalHashEmbeddingProvider()) as rmem:
                                _restore_db_snapshots(rmem._conn)
                    except Exception as rb_exc:
                        _warn_rollback(f"SQLite rollback failed for {db_path}: {rb_exc}")
                raise

    def _try_memory_cache(
        self,
        *,
        mem: AssetMemoryIndex,
        required_roles: tuple[str, ...],
        dest_paths: dict[str, pathlib.Path],
        fingerprints: dict[str, str],
        contracts: dict[str, dict[str, Any]],
        eff_root: pathlib.Path,
        tags: list[str],
        source_lineage: list[dict[str, Any]],
        input_sha: str,
        tile_x: bool,
        tile_y: bool,
        normal_source_y: str,
        normal_target_y: str,
        pack_orm: bool,
        db_path: pathlib.Path,
        material_class: str = "raw",
        detrend_edges: bool = False,
        supersample_to_1k: bool = False,
        downsample_method: str = "box",
        export_height_exr: bool = True,
        exr_pixel_type: str = "float32",
        inference_wh: tuple[int, int] | None = None,
        seed: int | None = None,
        strict_quality_gate: bool = False,
        max_border_delta: float = DEFAULT_MAX_BORDER_DELTA,
        min_normal_height_corr: float = DEFAULT_MIN_NORMAL_HEIGHT_CORR,
        held_locks: set[str] | None = None,
    ) -> tuple[dict[str, ProviderResult], dict[str, dict[str, float]], str, pathlib.Path | None, str | None, list[dict[str, Any]]] | None:
        """Return ``(results, seamless_metrics, backend, exr_path, exr_sha, quality_findings)`` iff all core maps hit verified SQLite provenance.

        Binds ORM lookup/fingerprint strictly to the resolved `ao` and `roughness` SHAs so stale ORMs
        can never pair with regenerated core maps; stages and validates locally packed ORM before publishing.
        """
        def _lookup_role(role: str, fp: str) -> tuple[Any, pathlib.Path] | None:
            kind = PBR_MAP_TO_KIND[role]
            prompt = self._map_prompt(role)
            hit = mem.find_dedup_hit(
                prompt,
                kind,
                generation_fingerprint=fp,
                provider=self.provider_id,
                model=self.default_model,
                project_root=eff_root,
                allow_semantic_reuse=False,
                verify_on_disk=True,
                expected_ext=".png",
                expected_coordinate_contract=contracts[role],
                expected_prompt_sha256=sha256_bytes(prompt.encode("utf-8")),
            )
            if hit is None:
                return None
            src_path = validate_destination_path(eff_root / hit.rel_path, project_root=eff_root).resolve()
            return hit, src_path

        core_hits: dict[str, tuple[Any, pathlib.Path]] = {}
        for role in PBR_CORE_MAPS:
            found = _lookup_role(role, fingerprints[role])
            if found is None:
                return None
            core_hits[role] = found

        # Verify & read all 5 core maps FIRST so we know exact verified AO & roughness SHAs before checking ORM!
        verified_items: list[tuple[str, pathlib.Path, ProvenanceRecord, bytes, str]] = []
        core_recs: dict[str, ProvenanceRecord] = {}
        cached_core_bytes: dict[str, bytes] = {}
        for role in PBR_CORE_MAPS:
            hit, src_path = core_hits[role]
            with _maybe_asset_lock(src_path, eff_root, held_locks):
                ok_src, _errs, src_rec = verify_asset_provenance(src_path, project_root=eff_root)
                if (
                    not ok_src
                    or src_rec is None
                    or src_rec.sha256 != hit.sha256
                    or src_rec.generation_fingerprint != fingerprints[role]
                ):
                    return None
                if role == "normal":
                    corr = src_rec.validation_metrics.get("green_height_correlation")
                    if normal_target_y == "up" and isinstance(corr, (int, float)) and corr < -0.35:
                        return None
                    if normal_target_y == "down" and isinstance(corr, (int, float)) and corr > 0.35:
                        return None
                raw_bytes = src_path.read_bytes()
            core_recs[role] = src_rec
            if role in ("ao", "roughness", "height", "basecolor", "normal"):
                cached_core_bytes[role] = raw_bytes
            verified_items.append((role, src_path, src_rec, raw_bytes, fingerprints[role]))

        orm_fp: str | None = None
        need_local_orm = False
        if pack_orm:
            orm_fp = self.compute_map_fingerprint(
                map_role="orm",
                input_sha256=input_sha,
                tile_x=tile_x,
                tile_y=tile_y,
                normal_source_y=normal_source_y,
                normal_target_y=normal_target_y,
                pack_orm=True,
                orm_ao_sha256=core_recs["ao"].sha256,
                orm_roughness_sha256=core_recs["roughness"].sha256,
                material_class=material_class,
                detrend_edges=detrend_edges,
                supersample_to_1k=supersample_to_1k,
                downsample_method=downsample_method,
                inference_wh=inference_wh,
                seed=seed,
            )
            orm_found = _lookup_role("orm", orm_fp)
            if orm_found is not None:
                orm_hit, orm_src = orm_found
                with _maybe_asset_lock(orm_src, eff_root, held_locks):
                    ok_orm, _oerrs, orm_rec = verify_asset_provenance(orm_src, project_root=eff_root)
                    if (
                        ok_orm
                        and orm_rec is not None
                        and orm_rec.sha256 == orm_hit.sha256
                        and orm_rec.generation_fingerprint == orm_fp
                    ):
                        verified_items.append(("orm", orm_src, orm_rec, orm_src.read_bytes(), orm_fp))
                    else:
                        need_local_orm = True
            else:
                need_local_orm = True

        resolved_results: dict[str, ProviderResult] = {}
        seamless_out: dict[str, dict[str, float]] = {}
        pending_pub: list[tuple[str, bytes, pathlib.Path, ProvenanceRecord, ValidationReport]] = []

        # Recompute border delta / normal-height correlation from cached PNG bytes when legacy records omit them!
        raw_h_delta = core_recs["height"].validation_metrics.get("border_12px_delta")
        if isinstance(raw_h_delta, (int, float)):
            eff_h_delta = float(raw_h_delta)
        else:
            eff_h_delta = float(compute_border_delta_metrics(cached_core_bytes["height"])["border_12px_delta"])
        raw_bc_delta = core_recs["basecolor"].validation_metrics.get("border_12px_delta")
        if isinstance(raw_bc_delta, (int, float)):
            eff_bc_delta = float(raw_bc_delta)
        else:
            eff_bc_delta = float(compute_border_delta_metrics(cached_core_bytes["basecolor"])["border_12px_delta"])
        raw_nrm_corr = core_recs["normal"].validation_metrics.get("green_height_correlation")
        eff_nrm_corr: float | None = float(raw_nrm_corr) if isinstance(raw_nrm_corr, (int, float)) else None
        if eff_nrm_corr is None and strict_quality_gate:
            with tempfile.TemporaryDirectory(prefix="fw_pbr_qchk_") as qtmp:
                q_h = pathlib.Path(qtmp) / "h.png"
                q_n = pathlib.Path(qtmp) / "n.png"
                q_h.write_bytes(cached_core_bytes["height"])
                q_n.write_bytes(cached_core_bytes["normal"])
                q_nrep = validate_normal_map(q_n, space="tangent", y_convention=normal_target_y, height_map_path=q_h)
                qc = q_nrep.metrics.get("green_height_correlation")
                if isinstance(qc, (int, float)):
                    eff_nrm_corr = float(qc)

        cached_findings = self._evaluate_quality_gate(
            height_border_delta=eff_h_delta,
            basecolor_border_delta=eff_bc_delta,
            normal_corr=eff_nrm_corr,
            normal_target_y=normal_target_y,
            max_border_delta=float(max_border_delta),
            min_normal_height_corr=float(min_normal_height_corr),
            strict_quality_gate=bool(strict_quality_gate),
        )
        if strict_quality_gate and any(f["severity"] == "error" for f in cached_findings):
            msgs = "; ".join(f["message"] for f in cached_findings if f["severity"] == "error")
            raise AssetValidationError(f"PBR strict quality gate failed (cached material): {msgs}")

        exr_dst_path: pathlib.Path | None = None
        exr_sha_out: str | None = None
        exr_metrics_out: dict[str, Any] | None = None
        exr_rel_out: str | None = None
        extra_exr_write: list[tuple[pathlib.Path, bytes]] = []
        if export_height_exr:
            exr_dst_path = dest_paths["height"].with_suffix(".exr")
            if exr_dst_path.is_symlink():
                raise AssetValidationError(f"Refusing symlink EXR output path: {exr_dst_path}")
            exr_bytes, exr_metrics_out = encode_exr_height_from_png(cached_core_bytes["height"], pixel_type=exr_pixel_type)
            exr_sha_out = sha256_bytes(exr_bytes)
            exr_rel_out = exr_dst_path.relative_to(eff_root).as_posix()
            if not exr_dst_path.is_file() or sha256_bytes(exr_dst_path.read_bytes()) != exr_sha_out:
                extra_exr_write.append((exr_dst_path, exr_bytes))

        same_path_height_update: tuple[pathlib.Path, ProvenanceRecord] | None = None
        for role, src_path, src_rec, raw_bytes, role_fp in verified_items:
            dst_path = dest_paths[role].resolve()
            seam = src_rec.validation_metrics.get("seamless")
            if isinstance(seam, dict):
                seamless_out[role] = dict(seam)

            rep = ValidationReport(
                str(dst_path),
                src_rec.asset_kind,
                True,
                dict(src_rec.validation_metrics),
                contract=dict(src_rec.coordinate_contract),
            )
            if dst_path == src_path:
                if role == "height":
                    sp = src_rec.parameters
                    stale_keys = ("height_exr_path", "height_exr_sha256", "exr_pixel_type")
                    upd_params: dict[str, Any] | None = None
                    upd_metrics: dict[str, Any] | None = None
                    if export_height_exr and exr_rel_out is not None and exr_sha_out is not None:
                        if (
                            sp.get("height_exr_path") != exr_rel_out
                            or sp.get("height_exr_sha256") != exr_sha_out
                            or sp.get("exr_pixel_type") != exr_pixel_type
                            or (exr_metrics_out is not None and src_rec.validation_metrics.get("height_exr") != exr_metrics_out)
                        ):
                            upd_params = dict(sp)
                            upd_params["height_exr_path"] = exr_rel_out
                            upd_params["height_exr_sha256"] = exr_sha_out
                            upd_params["exr_pixel_type"] = exr_pixel_type
                            upd_metrics = dict(src_rec.validation_metrics)
                            if exr_metrics_out is not None:
                                upd_metrics["height_exr"] = exr_metrics_out
                    elif any(k in sp for k in stale_keys) or "height_exr" in src_rec.validation_metrics:
                        upd_params = dict(sp)
                        for stale_k in stale_keys:
                            upd_params.pop(stale_k, None)
                        upd_metrics = dict(src_rec.validation_metrics)
                        upd_metrics.pop("height_exr", None)

                    if upd_params is not None and upd_metrics is not None:
                        upd_rec = ProvenanceRecord(
                            asset_path=src_rec.asset_path,
                            asset_kind=src_rec.asset_kind,
                            asset_id=src_rec.asset_id,
                            revision=src_rec.revision,
                            sha256=src_rec.sha256,
                            size_bytes=src_rec.size_bytes,
                            tier=src_rec.tier,
                            license=src_rec.license,
                            output_rights=src_rec.output_rights,
                            attribution=src_rec.attribution,
                            weights_license=src_rec.weights_license,
                            provider=src_rec.provider,
                            model=src_rec.model,
                            prompt=src_rec.prompt,
                            prompt_redacted=src_rec.prompt_redacted,
                            prompt_sha256=src_rec.prompt_sha256,
                            seed=src_rec.seed,
                            dims=dict(src_rec.dims),
                            coordinate_contract=dict(src_rec.coordinate_contract),
                            validation_metrics=upd_metrics,
                            source_inputs=list(src_rec.source_inputs),
                            tags=list(src_rec.tags),
                            parameters=upd_params,
                            process_boundary=dict(src_rec.process_boundary) if src_rec.process_boundary is not None else None,
                            generation_fingerprint=src_rec.generation_fingerprint,
                        )
                        same_path_height_update = (src_path, upd_rec)
                        rep = ValidationReport(
                            str(dst_path),
                            src_rec.asset_kind,
                            True,
                            dict(upd_metrics),
                            contract=dict(src_rec.coordinate_contract),
                        )
                resolved_results[role] = ProviderResult(
                    asset_path=src_path,
                    provenance_path=sidecar_path_for(src_path),
                    asset_id=src_rec.asset_id,
                    revision=src_rec.revision,
                    sha256=src_rec.sha256,
                    asset_kind=src_rec.asset_kind,
                    provider=src_rec.provider,
                    model=src_rec.model,
                    tier=src_rec.tier,
                    license=src_rec.license,
                    dims=dict(src_rec.dims),
                    validation=rep,
                )
            else:
                new_rel = dst_path.relative_to(eff_root).as_posix()
                new_sha = sha256_bytes(raw_bytes)
                cloned_params = dict(src_rec.parameters)
                cloned_metrics = dict(src_rec.validation_metrics)
                if role == "height":
                    if export_height_exr and exr_rel_out is not None and exr_sha_out is not None:
                        cloned_params["height_exr_path"] = exr_rel_out
                        cloned_params["height_exr_sha256"] = exr_sha_out
                        cloned_params["exr_pixel_type"] = exr_pixel_type
                        if exr_metrics_out is not None:
                            cloned_metrics["height_exr"] = exr_metrics_out
                    else:
                        for stale_k in ("height_exr_path", "height_exr_sha256", "exr_pixel_type"):
                            cloned_params.pop(stale_k, None)
                        cloned_metrics.pop("height_exr", None)
                cloned = ProvenanceRecord(
                    asset_path=new_rel,
                    asset_kind=src_rec.asset_kind,
                    asset_id=make_asset_id(new_rel, src_rec.asset_kind),
                    revision=make_content_revision(new_sha),
                    sha256=new_sha,
                    size_bytes=len(raw_bytes),
                    tier=src_rec.tier,
                    license=src_rec.license,
                    output_rights=src_rec.output_rights,
                    attribution=src_rec.attribution,
                    weights_license=src_rec.weights_license,
                    provider=src_rec.provider,
                    model=src_rec.model,
                    prompt=src_rec.prompt,
                    prompt_redacted=src_rec.prompt_redacted,
                    prompt_sha256=src_rec.prompt_sha256,
                    seed=src_rec.seed,
                    dims=dict(src_rec.dims),
                    coordinate_contract=dict(src_rec.coordinate_contract),
                    validation_metrics=cloned_metrics,
                    source_inputs=list(src_rec.source_inputs) + [
                        {
                            "rel_path": src_rec.asset_path,
                            "asset_id": src_rec.asset_id,
                            "revision": src_rec.revision,
                            "sha256": src_rec.sha256,
                            "reuse_match_type": "exact_fingerprint",
                        }
                    ],
                    tags=sorted(set(src_rec.tags) | set(tags)),
                    parameters=cloned_params,
                    process_boundary=dict(src_rec.process_boundary) if src_rec.process_boundary is not None else None,
                    generation_fingerprint=role_fp,
                )
                cloned_rep = ValidationReport(
                    str(dst_path),
                    src_rec.asset_kind,
                    True,
                    dict(cloned_metrics),
                    contract=dict(src_rec.coordinate_contract),
                )
                pending_pub.append((role, raw_bytes, dst_path, cloned, cloned_rep))

        # Validate locally synthesized ORM BEFORE publishing ANY clones or ORM!
        with tempfile.TemporaryDirectory(prefix="fw_pbr_cache_stage_") as ctmp:
            ctmp_dir = pathlib.Path(ctmp)
            staged_pub: list[tuple[str, pathlib.Path, bytes, pathlib.Path, ProvenanceRecord, ValidationReport]] = []
            for role, raw_bytes, dst_path, rec, rep in pending_pub:
                sp = ctmp_dir / dst_path.name
                sp.write_bytes(raw_bytes)
                staged_pub.append((role, sp, raw_bytes, dst_path, rec, rep))

            if need_local_orm:
                assert orm_fp is not None
                orm_bytes, _ = pack_godot_orm_png(cached_core_bytes["ao"], cached_core_bytes["roughness"])
                orm_dst = dest_paths["orm"].resolve()
                osp = ctmp_dir / orm_dst.name
                osp.write_bytes(orm_bytes)
                orep = validate_orm_map(osp)
                if not orep.ok:
                    raise AssetValidationError(f"Cached ORM pack validation failed: {orep.to_dict()}")
                oseam = compute_seamless_wrap_metrics(osp)
                seamless_out["orm"] = oseam
                odigest = sha256_bytes(orm_bytes)
                orel = orm_dst.relative_to(eff_root).as_posix()
                orm_sources = list(source_lineage) + [
                    {
                        "role": "ao",
                        "rel_path": core_recs["ao"].asset_path,
                        "asset_id": core_recs["ao"].asset_id,
                        "revision": core_recs["ao"].revision,
                        "sha256": core_recs["ao"].sha256,
                    },
                    {
                        "role": "roughness",
                        "rel_path": core_recs["roughness"].asset_path,
                        "asset_id": core_recs["roughness"].asset_id,
                        "revision": core_recs["roughness"].revision,
                        "sha256": core_recs["roughness"].sha256,
                    },
                ]
                rough_remap_cached = core_recs["roughness"].validation_metrics.get("roughness_remap")
                orm_val_metrics: dict[str, Any] = {**orep.metrics, "seamless": oseam}
                if isinstance(rough_remap_cached, dict):
                    orm_val_metrics["roughness_remap"] = dict(rough_remap_cached)
                cached_wf_sha = core_recs["height"].parameters.get("workflow_sha256")
                cached_wrev = core_recs["height"].parameters.get("model_weights_rev") or self._model_weights_rev()
                orec = ProvenanceRecord(
                    asset_path=orel,
                    asset_kind="orm_map",
                    asset_id=make_asset_id(orel, "orm_map"),
                    revision=make_content_revision(odigest),
                    sha256=odigest,
                    size_bytes=len(orm_bytes),
                    tier=self.tier,
                    license=self.license,
                    output_rights="project-owned",
                    attribution=self.attribution,
                    weights_license=self.weights_license,
                    provider=self.provider_id,
                    model=self.default_model,
                    prompt=self._map_prompt("orm"),
                    seed=seed,
                    dims={"width": orep.metrics["width"], "height": orep.metrics["height"], "bit_depth": 8, "channels": 3},
                    coordinate_contract=contracts["orm"],
                    validation_metrics=orm_val_metrics,
                    source_inputs=orm_sources,
                    tags=tags,
                    parameters={
                        "backend": "sqlite_cache_orm_pack",
                        "map_role": "orm",
                        "tile_x": bool(tile_x),
                        "tile_y": bool(tile_y),
                        "pack_orm": True,
                        "source_image_sha256": input_sha,
                        "ao_sha256": core_recs["ao"].sha256,
                        "roughness_sha256": core_recs["roughness"].sha256,
                        "material_class": (material_class or "raw").strip().lower(),
                        "detrend_edges": bool(detrend_edges),
                        "supersample_to_1k": bool(supersample_to_1k),
                        "downsample_method": downsample_method if supersample_to_1k else None,
                        "seed": seed,
                        "workflow_sha256": cached_wf_sha,
                        "model_weights_rev": cached_wrev,
                        "metalness": None,
                        "metalness_note": TATAMI_METALNESS_NOTE,
                        **self._provider_parameters(),
                    },
                    process_boundary={
                        "isolated_subprocess": False,
                        "remote_http": False,
                        "output_format": "png",
                        "core_coupling": False,
                        "weights_committed": False,
                    },
                    generation_fingerprint=orm_fp,
                )
                staged_pub.append(("orm", osp, orm_bytes, orm_dst, orec, orep))

            if staged_pub or extra_exr_write or same_path_height_update is not None:
                pub_map = self._publish_map_set_transactional(
                    items=staged_pub,
                    eff_root=eff_root,
                    db_path=db_path,
                    mem=mem,
                    extra_files=extra_exr_write,
                    same_path_updates=[same_path_height_update] if same_path_height_update is not None else None,
                    held_locks=held_locks,
                )
                resolved_results.update(pub_map)

        backend_lbl = "sqlite_cache_orm_pack" if need_local_orm else "sqlite_cache"
        return resolved_results, seamless_out, backend_lbl, exr_dst_path, exr_sha_out, cached_findings

    @staticmethod
    def _evaluate_quality_gate(
        *,
        height_border_delta: float,
        basecolor_border_delta: float,
        normal_corr: float | None,
        normal_target_y: str,
        max_border_delta: float,
        min_normal_height_corr: float,
        strict_quality_gate: bool,
    ) -> list[dict[str, Any]]:
        severity = "error" if strict_quality_gate else "warning"
        findings: list[dict[str, Any]] = []
        if abs(height_border_delta) > max_border_delta:
            findings.append({
                "code": "height_border_droop",
                "severity": severity,
                "actual": round(height_border_delta, 6),
                "threshold": round(max_border_delta, 6),
                "message": (
                    f"Height |border_12px_delta|={abs(height_border_delta):.4f} exceeds "
                    f"threshold {max_border_delta:.4f}"
                ),
            })
        if abs(basecolor_border_delta) > max_border_delta:
            findings.append({
                "code": "basecolor_border_droop",
                "severity": severity,
                "actual": round(basecolor_border_delta, 6),
                "threshold": round(max_border_delta, 6),
                "message": (
                    f"Basecolor |border_12px_delta|={abs(basecolor_border_delta):.4f} exceeds "
                    f"threshold {max_border_delta:.4f}"
                ),
            })
        if isinstance(normal_corr, (int, float)):
            signed_corr = float(normal_corr) if normal_target_y == "up" else -float(normal_corr)
            if signed_corr < min_normal_height_corr:
                findings.append({
                    "code": "normal_height_corr_low",
                    "severity": severity,
                    "actual": round(signed_corr, 4),
                    "threshold": round(min_normal_height_corr, 4),
                    "message": (
                        f"Signed normal-height correlation {signed_corr:.4f} below "
                        f"threshold {min_normal_height_corr:.4f} (target_y={normal_target_y})"
                    ),
                })
        elif strict_quality_gate:
            findings.append({
                "code": "normal_height_corr_missing",
                "severity": "error",
                "actual": None,
                "threshold": round(float(min_normal_height_corr), 4),
                "message": "Normal map lacks computable green-height correlation under strict_quality_gate",
            })
        return findings

    def _prepare_pbr_request(self, item: PBRBatchItem) -> dict[str, Any]:
        """Validate paths, snapshot input bytes, check quarantine, and compute contracts/fingerprints."""
        if item.normal_source_y not in ALLOWED_Y_CONVENTIONS:
            raise AssetValidationError(f"Invalid normal_source_y={item.normal_source_y!r}")
        if item.normal_target_y not in ALLOWED_Y_CONVENTIONS:
            raise AssetValidationError(f"Invalid normal_target_y={item.normal_target_y!r}")
        mat_key = (item.material_class or "raw").strip().lower()
        if mat_key not in MATERIAL_ROUGHNESS_PRESETS:
            raise AssetValidationError(
                f"Unknown material_class {item.material_class!r}; allowed: {sorted(MATERIAL_ROUGHNESS_PRESETS)}"
            )
        if item.exr_pixel_type not in EXR_PIXEL_TYPES:
            raise AssetValidationError(f"Unsupported exr_pixel_type {item.exr_pixel_type!r}")
        if item.downsample_method not in DOWNSAMPLE_METHODS:
            raise AssetValidationError(f"Unsupported downsample_method {item.downsample_method!r}")
        eff_seed = self._validate_request_seed(item.seed)
        if item.detrend_edges is None:
            # Never apply annular tiling detrend on non-tiling centered assets by default!
            eff_detrend = bool(self.default_detrend_edges and (item.tile_x or item.tile_y))
        else:
            eff_detrend = bool(item.detrend_edges)

        in_path = _confine_input_path(item.input_image, item.project_root, "input_image")
        if not in_path.is_file():
            raise AssetValidationError(f"Input image not found: {in_path}")
        if in_path.suffix.lower() not in ALLOWED_INPUT_IMAGE_EXTS:
            raise AssetValidationError(
                f"Unsupported input image extension {in_path.suffix!r} (allowed: {sorted(ALLOWED_INPUT_IMAGE_EXTS)})"
            )

        # Single atomic read snapshot (eliminates TOCTOU between SHA-256 hashing and remote upload!).
        with in_path.open("rb") as fh:
            input_bytes = fh.read(MAX_PNG_FILE_BYTES + 1)
        if not input_bytes or len(input_bytes) > MAX_PNG_FILE_BYTES:
            raise AssetValidationError(f"Input image size {len(input_bytes)} B outside valid bounds (1..{MAX_PNG_FILE_BYTES})")
        input_sha = sha256_bytes(input_bytes)

        eff_stem = (item.stem or in_path.stem).strip()
        if not _SAFE_STEM_RE.fullmatch(eff_stem):
            raise AssetValidationError(f"Unsafe material stem {eff_stem!r}")

        if item.output_dir.is_symlink():
            raise AssetValidationError(f"Refusing symlink output_dir: {item.output_dir}")
        if item.output_dir.exists() and not item.output_dir.is_dir():
            raise AssetValidationError(f"output_dir exists and is not a directory: {item.output_dir}")
        if item.memory_db_path is not None and item.memory_db_path.is_symlink():
            raise AssetValidationError(f"Refusing symlink memory_db_path: {item.memory_db_path}")
        if item.project_root is not None:
            if item.project_root.is_symlink():
                raise AssetValidationError(f"Refusing symlink project_root: {item.project_root}")
            eff_root = item.project_root.resolve()
            out_res = item.output_dir.resolve()
            if not out_res.is_relative_to(eff_root):
                raise AssetValidationError(f"output_dir {item.output_dir} escapes project_root {item.project_root}")
        else:
            out_res = item.output_dir.resolve()
            eff_root = out_res

        required_roles: tuple[str, ...] = (*PBR_CORE_MAPS, "orm") if item.pack_orm else PBR_CORE_MAPS
        dest_paths: dict[str, pathlib.Path] = {}
        for role in required_roles:
            dp = validate_destination_path(item.output_dir / f"{eff_stem}_{role}.png", project_root=item.project_root).resolve()
            validate_asset_extension(PBR_MAP_TO_KIND[role], dp)
            dest_paths[role] = dp
        in_resolved = in_path.resolve()
        if in_resolved in dest_paths.values():
            raise AssetValidationError(f"Input image {in_resolved} collides with a PBR output destination path")

        exr_dst_path = dest_paths["height"].with_suffix(".exr") if item.export_height_exr else None
        if exr_dst_path is not None and exr_dst_path.is_symlink():
            raise AssetValidationError(f"Refusing symlink EXR output path: {exr_dst_path}")
        if exr_dst_path is not None and in_resolved == exr_dst_path.resolve():
            raise AssetValidationError(f"Input image {in_resolved} collides with EXR output destination path")

        source_lineage = _quarantine_and_collect_source_inputs([in_path], item.project_root, self.provider_id)
        if not source_lineage or not any(entry.get("sha256") == input_sha for entry in source_lineage):
            raise AssetValidationError(
                f"Input image vanished or failed quarantine lineage check (TOCTOU): {in_path}"
            )
        for entry in source_lineage:
            if "sha256" in entry and entry["sha256"] != input_sha:
                raise AssetValidationError(
                    f"Input image changed on disk between snapshot and quarantine verification (TOCTOU): {in_path}"
                )
        for role in required_roles:
            q_errs = check_quarantine(
                tier=self.tier,
                license_name=self.license,
                provider=self.provider_id,
                model=self.default_model,
                asset_path=dest_paths[role].name,
                asset_kind=PBR_MAP_TO_KIND[role],
                weights_license=self.weights_license,
                source_inputs=source_lineage,
                parameters={"tile_x": item.tile_x, "tile_y": item.tile_y, "map_role": role},
            )
            if q_errs:
                raise QuarantineViolationError("; ".join(q_errs))

        will_flip = item.normal_source_y != item.normal_target_y
        contracts = {
            role: self._map_coordinate_contract(
                role,
                tile_x=item.tile_x,
                tile_y=item.tile_y,
                normal_source_y=item.normal_source_y,
                normal_target_y=item.normal_target_y,
                normal_green_flipped=will_flip,
            )
            for role in required_roles
        }
        inference_wh = _compute_supersample_dims(input_bytes, target_long=2048) if item.supersample_to_1k else None
        fingerprints = {
            role: self.compute_map_fingerprint(
                map_role=role,
                input_sha256=input_sha,
                tile_x=item.tile_x,
                tile_y=item.tile_y,
                normal_source_y=item.normal_source_y,
                normal_target_y=item.normal_target_y,
                pack_orm=item.pack_orm,
                material_class=mat_key,
                detrend_edges=eff_detrend,
                supersample_to_1k=item.supersample_to_1k,
                downsample_method=item.downsample_method,
                inference_wh=inference_wh,
                seed=eff_seed,
            )
            for role in required_roles
        }
        eff_tags = sorted(set((item.tags or []) + list(self.default_tags) + [eff_stem]))
        db_path = (item.memory_db_path.resolve() if item.memory_db_path is not None else (eff_root / ".forge_memory.sqlite"))
        return {
            "item": item,
            "in_path": in_path,
            "input_bytes": input_bytes,
            "input_sha": input_sha,
            "eff_stem": eff_stem,
            "eff_root": eff_root,
            "out_res": out_res,
            "db_path": db_path,
            "required_roles": required_roles,
            "dest_paths": dest_paths,
            "exr_dst_path": exr_dst_path,
            "source_lineage": source_lineage,
            "will_flip": will_flip,
            "contracts": contracts,
            "fingerprints": fingerprints,
            "eff_tags": eff_tags,
            "mat_key": mat_key,
            "eff_detrend": eff_detrend,
            "eff_seed": eff_seed,
            "inference_wh": inference_wh,
            "wf_sha": self._workflow_sha256_for(
                tile_x=item.tile_x,
                tile_y=item.tile_y,
                supersample_to_1k=item.supersample_to_1k,
                inference_wh=inference_wh,
                seed=eff_seed,
            ),
            "weights_rev": self._model_weights_rev(),
        }

    def _build_dry_run_result(self, prep: dict[str, Any]) -> PBRMaterialResult:
        item: PBRBatchItem = prep["item"]
        backend_name, cmd_preview, wf_preview = self._preview_dispatch(
            prep["in_path"],
            prep["eff_stem"],
            tile_x=item.tile_x,
            tile_y=item.tile_y,
            supersample_to_1k=item.supersample_to_1k,
            inference_wh=prep["inference_wh"],
            seed=prep["eff_seed"],
        )
        dry_maps: dict[str, ProviderResult] = {}
        for role in prep["required_roles"]:
            dp = prep["dest_paths"][role]
            rel = dp.relative_to(prep["eff_root"]).as_posix()
            kind = PBR_MAP_TO_KIND[role]
            dry_maps[role] = ProviderResult(
                asset_path=dp,
                provenance_path=sidecar_path_for(dp),
                asset_id=make_asset_id(rel, kind),
                revision="r-dryrun",
                sha256="0" * 64,
                asset_kind=kind,
                provider=self.provider_id,
                model=self.default_model,
                tier=self.tier,
                license=self.license,
                dims={"tile_x": item.tile_x, "tile_y": item.tile_y, "metalness": None},
                validation=ValidationReport(str(dp), kind, True, {"dry_run": True}, contract=prep["contracts"][role]),
                dry_run=True,
                command_preview=cmd_preview,
            )
        return PBRMaterialResult(
            stem=prep["eff_stem"],
            input_path=prep["in_path"],
            input_sha256=prep["input_sha"],
            output_dir=prep["out_res"],
            provider=self.provider_id,
            model=self.default_model,
            license=self.license,
            tier=self.tier,
            tile_x=bool(item.tile_x),
            tile_y=bool(item.tile_y),
            normal_source_y=item.normal_source_y,
            normal_target_y=item.normal_target_y,
            normal_green_flipped=bool(prep["will_flip"]),
            pack_orm=bool(item.pack_orm),
            cache_hit=False,
            dry_run=True,
            backend=backend_name,
            maps=dry_maps,
            command_preview=cmd_preview,
            workflow_preview=wf_preview,
            material_class=prep["mat_key"],
            detrend_edges=prep["eff_detrend"],
            supersample_to_1k=bool(item.supersample_to_1k),
            seed=item.seed,
            workflow_sha256=prep["wf_sha"],
            model_weights_rev=prep["weights_rev"],
            height_exr_path=prep["exr_dst_path"],
        )

    def _finalize_and_publish_pbr_set(
        self,
        prep: dict[str, Any],
        raw_maps: dict[str, bytes],
        backend_name: str,
    ) -> PBRMaterialResult:
        """Post-process, validate, gate, pack ORM/EXR, and transactionally publish a raw 5-map set."""
        item: PBRBatchItem = prep["item"]
        eff_stem: str = prep["eff_stem"]
        eff_root: pathlib.Path = prep["eff_root"]
        db_path: pathlib.Path = prep["db_path"]
        required_roles: tuple[str, ...] = prep["required_roles"]
        dest_paths: dict[str, pathlib.Path] = prep["dest_paths"]
        contracts: dict[str, dict[str, Any]] = prep["contracts"]
        fingerprints: dict[str, str] = dict(prep["fingerprints"])
        mat_key: str = prep["mat_key"]
        eff_detrend: bool = prep["eff_detrend"]

        missing_roles = [r for r in PBR_CORE_MAPS if r not in raw_maps or not raw_maps[r]]
        if missing_roles:
            raise AssetValidationError(f"{self.provider_id} missing PBR output maps: {missing_roles}")

        # Validate RAW 16-bit height BEFORE downsampling/detrending so synthetic interpolation cannot mask faux 8->16 sources!
        with tempfile.TemporaryDirectory(prefix="fw_pbr_rawh_") as rtmp:
            raw_h_path = pathlib.Path(rtmp) / f"{eff_stem}_raw_height.png"
            raw_h_path.write_bytes(raw_maps["height"])
            raw_h_rep = validate_height_map_16bit(raw_h_path, require_16bit=True)
            if not raw_h_rep.ok:
                raise AssetValidationError(f"Raw 16-bit height validation failed before post-processing: {raw_h_rep.to_dict()}")

        work_maps: dict[str, bytes] = {role: raw_maps[role] for role in PBR_CORE_MAPS}
        downsample_metrics: dict[str, dict[str, Any]] = {}
        if item.supersample_to_1k:
            for role in PBR_CORE_MAPS:
                ds_bytes, ds_m = downsample_png_to_1k(
                    work_maps[role],
                    target_max_axis=1024,
                    method=item.downsample_method,
                    is_normal=(role == "normal"),
                    is_height_16bit=(role == "height"),
                    is_srgb=(role == "basecolor"),
                    tile_x=item.tile_x,
                    tile_y=item.tile_y,
                )
                work_maps[role] = ds_bytes
                downsample_metrics[role] = ds_m

        detrend_metrics: dict[str, dict[str, Any]] = {}
        if eff_detrend:
            h_dt, h_dt_m = detrend_height_16bit_png(work_maps["height"], tile_x=item.tile_x, tile_y=item.tile_y)
            bc_dt, bc_dt_m = detrend_basecolor_png(work_maps["basecolor"], tile_x=item.tile_x, tile_y=item.tile_y)
            work_maps["height"] = h_dt
            work_maps["basecolor"] = bc_dt
            detrend_metrics["height"] = h_dt_m
            detrend_metrics["basecolor"] = bc_dt_m

        height_border_m = compute_border_delta_metrics(work_maps["height"])
        basecolor_border_m = compute_border_delta_metrics(work_maps["basecolor"])

        converted_normal, did_flip = convert_normal_map_y_convention(
            work_maps["normal"], source_y=item.normal_source_y, target_y=item.normal_target_y
        )
        remapped_rough, rough_remap_m = remap_roughness_for_material_class(
            work_maps["roughness"], material_class=mat_key
        )
        final_bytes: dict[str, bytes] = {
            "basecolor": work_maps["basecolor"],
            "normal": converted_normal,
            "height": work_maps["height"],
            "roughness": remapped_rough,
            "ao": work_maps["ao"],
        }
        if item.pack_orm:
            orm_bytes, _orm_m = pack_godot_orm_png(final_bytes["ao"], final_bytes["roughness"])
            final_bytes["orm"] = orm_bytes

        extra_files: list[tuple[pathlib.Path, bytes]] = []
        exr_dst_path: pathlib.Path | None = prep["exr_dst_path"]
        exr_sha: str | None = None
        exr_metrics: dict[str, Any] | None = None
        if item.export_height_exr and exr_dst_path is not None:
            exr_bytes, exr_metrics = encode_exr_height_from_png(
                final_bytes["height"], pixel_type=item.exr_pixel_type
            )
            exr_sha = sha256_bytes(exr_bytes)
            extra_files.append((exr_dst_path, exr_bytes))

        validated_reports: dict[str, ValidationReport] = {}
        seamless_metrics: dict[str, dict[str, float]] = {}
        with tempfile.TemporaryDirectory(prefix="fw_pbr_stage_") as tmp:
            tmp_dir = pathlib.Path(tmp)
            staged_files: dict[str, pathlib.Path] = {}
            for role in required_roles:
                sp = tmp_dir / f"{eff_stem}_{role}.png"
                sp.write_bytes(final_bytes[role])
                staged_files[role] = sp

            h_rep = validate_height_map_16bit(staged_files["height"], require_16bit=True)
            if not h_rep.ok:
                raise AssetValidationError(f"16-bit height validation failed: {h_rep.to_dict()}")
            validated_reports["height"] = h_rep

            bc_rep = validate_png_texture(staged_files["basecolor"], asset_kind="albedo", check_fake_checkerboard=False)
            if not bc_rep.ok:
                raise AssetValidationError(f"basecolor validation failed: {bc_rep.to_dict()}")
            validated_reports["basecolor"] = bc_rep

            n_rep = validate_normal_map(
                staged_files["normal"],
                space="tangent",
                y_convention=item.normal_target_y,
                height_map_path=staged_files["height"],
            )
            if not n_rep.ok:
                raise AssetValidationError(f"normal validation failed: {n_rep.to_dict()}")
            # Fail closed on inverted-Y normal polarity mismatch against paired 16-bit height (BOTH +Y and -Y targets)!
            corr = n_rep.metrics.get("green_height_correlation")
            inverted_up = item.normal_target_y == "up" and (
                any(f.code == "normal_green_inverted_dx" for f in n_rep.findings)
                or (isinstance(corr, (int, float)) and corr < -0.35)
            )
            inverted_down = item.normal_target_y == "down" and isinstance(corr, (int, float)) and corr > 0.35
            if inverted_up or inverted_down:
                raise AssetValidationError(
                    f"Normal Y-polarity inverted against 16-bit height (corr={corr}); "
                    f"check normal_source_y={item.normal_source_y!r} vs normal_target_y={item.normal_target_y!r}"
                )
            validated_reports["normal"] = n_rep

            r_rep = validate_scalar_pbr_map(staged_files["roughness"], asset_kind="roughness_map")
            if not r_rep.ok:
                raise AssetValidationError(f"roughness validation failed: {r_rep.to_dict()}")
            validated_reports["roughness"] = r_rep

            ao_rep = validate_scalar_pbr_map(staged_files["ao"], asset_kind="ao_map")
            if not ao_rep.ok:
                raise AssetValidationError(f"ao validation failed: {ao_rep.to_dict()}")
            validated_reports["ao"] = ao_rep

            if item.pack_orm:
                orm_rep = validate_orm_map(staged_files["orm"])
                if not orm_rep.ok:
                    raise AssetValidationError(f"orm validation failed: {orm_rep.to_dict()}")
                validated_reports["orm"] = orm_rep

            quality_findings = self._evaluate_quality_gate(
                height_border_delta=float(height_border_m["border_12px_delta"]),
                basecolor_border_delta=float(basecolor_border_m["border_12px_delta"]),
                normal_corr=float(corr) if isinstance(corr, (int, float)) else None,
                normal_target_y=item.normal_target_y,
                max_border_delta=float(item.max_border_delta),
                min_normal_height_corr=float(item.min_normal_height_corr),
                strict_quality_gate=bool(item.strict_quality_gate),
            )
            if item.strict_quality_gate and any(f["severity"] == "error" for f in quality_findings):
                msgs = "; ".join(f["message"] for f in quality_findings if f["severity"] == "error")
                raise AssetValidationError(f"PBR strict quality gate failed: {msgs}")

            ref_dims = (bc_rep.metrics["width"], bc_rep.metrics["height"])
            for role in required_roles:
                rm = validated_reports[role].metrics
                if (rm.get("width"), rm.get("height")) != ref_dims:
                    raise AssetValidationError(
                        f"PBR map dimension mismatch: {role}={(rm.get('width'), rm.get('height'))} != basecolor={ref_dims}"
                    )
                seamless_metrics[role] = compute_seamless_wrap_metrics(staged_files[role])

            pub_items: list[tuple[str, pathlib.Path, bytes, pathlib.Path, ProvenanceRecord, ValidationReport]] = []
            extra_params = self._provider_parameters()
            ao_sha = sha256_bytes(final_bytes["ao"])
            rough_sha = sha256_bytes(final_bytes["roughness"])
            if item.pack_orm:
                fingerprints["orm"] = self.compute_map_fingerprint(
                    map_role="orm",
                    input_sha256=prep["input_sha"],
                    tile_x=item.tile_x,
                    tile_y=item.tile_y,
                    normal_source_y=item.normal_source_y,
                    normal_target_y=item.normal_target_y,
                    pack_orm=True,
                    orm_ao_sha256=ao_sha,
                    orm_roughness_sha256=rough_sha,
                    material_class=mat_key,
                    detrend_edges=eff_detrend,
                    supersample_to_1k=item.supersample_to_1k,
                    downsample_method=item.downsample_method,
                    inference_wh=prep["inference_wh"],
                    seed=prep["eff_seed"],
                )
            ao_rel = dest_paths["ao"].relative_to(eff_root).as_posix()
            rough_rel = dest_paths["roughness"].relative_to(eff_root).as_posix()
            exr_rel = exr_dst_path.relative_to(eff_root).as_posix() if exr_dst_path is not None else None
            wf_sha = prep["wf_sha"]
            weights_rev = prep["weights_rev"]
            for role in required_roles:
                dp = dest_paths[role]
                kind = PBR_MAP_TO_KIND[role]
                raw = final_bytes[role]
                digest = sha256_bytes(raw)
                rel = dp.relative_to(eff_root).as_posix()
                rep = validated_reports[role]
                dims_dict = {
                    "width": rep.metrics["width"],
                    "height": rep.metrics["height"],
                    "bit_depth": rep.metrics.get("bit_depth", 8),
                    "channels": rep.metrics.get("channels", 3),
                }
                role_sources = list(prep["source_lineage"])
                role_params: dict[str, Any] = {
                    "backend": backend_name,
                    "map_role": role,
                    "tile_x": bool(item.tile_x),
                    "tile_y": bool(item.tile_y),
                    "pack_orm": bool(item.pack_orm),
                    "source_image_sha256": prep["input_sha"],
                    "normal_source_y_convention": item.normal_source_y,
                    "normal_target_y_convention": item.normal_target_y,
                    "normal_green_flipped": bool(did_flip),
                    "material_class": mat_key,
                    "detrend_edges": eff_detrend,
                    "supersample_to_1k": bool(item.supersample_to_1k),
                    "downsample_method": item.downsample_method if item.supersample_to_1k else None,
                    "seed": item.seed,
                    "workflow_sha256": wf_sha,
                    "model_weights_rev": weights_rev,
                    "metalness": None,
                    "metalness_note": TATAMI_METALNESS_NOTE,
                    **extra_params,
                }
                val_metrics: dict[str, Any] = {**rep.metrics, "seamless": seamless_metrics[role]}
                if role == "height":
                    val_metrics["border_12px_delta"] = height_border_m["border_12px_delta"]
                    val_metrics["border_metrics"] = height_border_m
                    val_metrics["quality_gate"] = quality_findings
                    if role in detrend_metrics:
                        val_metrics["detrend"] = detrend_metrics[role]
                    if exr_rel is not None and exr_sha is not None and exr_metrics is not None:
                        role_params["height_exr_path"] = exr_rel
                        role_params["height_exr_sha256"] = exr_sha
                        role_params["exr_pixel_type"] = item.exr_pixel_type
                        val_metrics["height_exr"] = exr_metrics
                elif role == "basecolor":
                    val_metrics["border_12px_delta"] = basecolor_border_m["border_12px_delta"]
                    val_metrics["border_metrics"] = basecolor_border_m
                    if role in detrend_metrics:
                        val_metrics["detrend"] = detrend_metrics[role]
                elif role == "roughness":
                    val_metrics["roughness_remap"] = rough_remap_m
                elif role == "orm":
                    val_metrics["roughness_remap"] = rough_remap_m
                    role_sources.extend([
                        {
                            "role": "ao",
                            "rel_path": ao_rel,
                            "asset_id": make_asset_id(ao_rel, "ao_map"),
                            "revision": make_content_revision(ao_sha),
                            "sha256": ao_sha,
                        },
                        {
                            "role": "roughness",
                            "rel_path": rough_rel,
                            "asset_id": make_asset_id(rough_rel, "roughness_map"),
                            "revision": make_content_revision(rough_sha),
                            "sha256": rough_sha,
                        },
                    ])
                    role_params["ao_sha256"] = ao_sha
                    role_params["roughness_sha256"] = rough_sha
                if role in downsample_metrics:
                    val_metrics["supersample"] = downsample_metrics[role]
                rec = ProvenanceRecord(
                    asset_path=rel,
                    asset_kind=kind,
                    asset_id=make_asset_id(rel, kind),
                    revision=make_content_revision(digest),
                    sha256=digest,
                    size_bytes=len(raw),
                    tier=self.tier,
                    license=self.license,
                    output_rights="project-owned",
                    attribution=self.attribution,
                    weights_license=self.weights_license,
                    provider=self.provider_id,
                    model=self.default_model,
                    prompt=self._map_prompt(role),
                    seed=item.seed,
                    dims=dims_dict,
                    coordinate_contract=contracts[role],
                    validation_metrics=val_metrics,
                    source_inputs=role_sources,
                    tags=prep["eff_tags"],
                    parameters=role_params,
                    process_boundary={
                        "isolated_subprocess": backend_name == "colab_cli",
                        "remote_http": backend_name == "comfyui_http",
                        "external_server_boundary": "ComfyUI external process only (never linked or vendored)" if backend_name in ("comfyui_http", "colab_cli") else "in-process stdlib mock",
                        "output_format": "png",
                        "core_coupling": False,
                        "weights_committed": False,
                    },
                    generation_fingerprint=fingerprints[role],
                )
                pub_items.append((role, staged_files[role], raw, dp, rec, rep))

            published = self._publish_map_set_transactional(
                items=pub_items,
                eff_root=eff_root,
                db_path=db_path,
                extra_files=extra_files,
            )

        return PBRMaterialResult(
            stem=eff_stem,
            input_path=prep["in_path"],
            input_sha256=prep["input_sha"],
            output_dir=prep["out_res"],
            provider=self.provider_id,
            model=self.default_model,
            license=self.license,
            tier=self.tier,
            tile_x=bool(item.tile_x),
            tile_y=bool(item.tile_y),
            normal_source_y=item.normal_source_y,
            normal_target_y=item.normal_target_y,
            normal_green_flipped=bool(did_flip),
            pack_orm=bool(item.pack_orm),
            cache_hit=False,
            dry_run=False,
            backend=backend_name,
            maps=published,
            seamless_metrics=seamless_metrics,
            material_class=mat_key,
            detrend_edges=eff_detrend,
            supersample_to_1k=bool(item.supersample_to_1k),
            seed=item.seed,
            workflow_sha256=prep["wf_sha"],
            model_weights_rev=prep["weights_rev"],
            height_exr_path=exr_dst_path,
            height_exr_sha256=exr_sha,
            quality_findings=quality_findings,
        )

    def _try_resolve_cached_result(
        self,
        prep: dict[str, Any],
        *,
        held_locks: set[str] | None = None,
    ) -> PBRMaterialResult | None:
        item: PBRBatchItem = prep["item"]
        db_path: pathlib.Path = prep["db_path"]
        if not db_path.is_file():
            return None
        with AssetMemoryIndex(db_path, embedder=self.embedder) as mem:
            cache_res = self._try_memory_cache(
                mem=mem,
                required_roles=prep["required_roles"],
                dest_paths=prep["dest_paths"],
                fingerprints=prep["fingerprints"],
                contracts=prep["contracts"],
                eff_root=prep["eff_root"],
                tags=prep["eff_tags"],
                source_lineage=prep["source_lineage"],
                input_sha=prep["input_sha"],
                tile_x=item.tile_x,
                tile_y=item.tile_y,
                normal_source_y=item.normal_source_y,
                normal_target_y=item.normal_target_y,
                pack_orm=item.pack_orm,
                db_path=db_path,
                material_class=prep["mat_key"],
                detrend_edges=prep["eff_detrend"],
                supersample_to_1k=item.supersample_to_1k,
                downsample_method=item.downsample_method,
                export_height_exr=item.export_height_exr,
                exr_pixel_type=item.exr_pixel_type,
                inference_wh=prep["inference_wh"],
                seed=prep["eff_seed"],
                strict_quality_gate=item.strict_quality_gate,
                max_border_delta=item.max_border_delta,
                min_normal_height_corr=item.min_normal_height_corr,
                held_locks=held_locks,
            )
        if cache_res is None:
            return None
        cached_maps, cached_seams, cache_backend, exr_path, exr_sha, cached_findings = cache_res
        return PBRMaterialResult(
            stem=prep["eff_stem"],
            input_path=prep["in_path"],
            input_sha256=prep["input_sha"],
            output_dir=prep["out_res"],
            provider=self.provider_id,
            model=self.default_model,
            license=self.license,
            tier=self.tier,
            tile_x=bool(item.tile_x),
            tile_y=bool(item.tile_y),
            normal_source_y=item.normal_source_y,
            normal_target_y=item.normal_target_y,
            normal_green_flipped=bool(prep["will_flip"]),
            pack_orm=bool(item.pack_orm),
            cache_hit=True,
            dry_run=False,
            backend=cache_backend,
            maps=cached_maps,
            seamless_metrics=cached_seams,
            material_class=prep["mat_key"],
            detrend_edges=prep["eff_detrend"],
            supersample_to_1k=bool(item.supersample_to_1k),
            seed=item.seed,
            workflow_sha256=prep["wf_sha"],
            model_weights_rev=prep["weights_rev"],
            height_exr_path=exr_path,
            height_exr_sha256=exr_sha,
            quality_findings=cached_findings,
        )

    @staticmethod
    def _preflight_batch_collisions(preps: Sequence[dict[str, Any]]) -> None:
        """Reject duplicate destinations, input/DB collisions, and file/dir prefix conflicts across a batch."""
        all_inputs = {p["in_path"].resolve() for p in preps}
        all_dbs: set[pathlib.Path] = set()
        all_out_dirs: set[pathlib.Path] = set()
        for prep in preps:
            dbp = prep["db_path"].resolve()
            all_dbs.add(dbp)
            all_dbs.add(dbp.with_name(f"{dbp.name}-wal"))
            all_dbs.add(dbp.with_name(f"{dbp.name}-shm"))
            all_out_dirs.add(prep["out_res"].resolve())

        per_prep_dsts: list[list[pathlib.Path]] = []
        dir_and_ancestors: set[pathlib.Path] = set()
        for od in all_out_dirs:
            dir_and_ancestors.add(od)
            dir_and_ancestors.update(od.parents)
        for pf in all_inputs | all_dbs:
            dir_and_ancestors.update(pf.parents)
        for prep in preps:
            dsts = [dp.resolve() for dp in prep["dest_paths"].values()]
            if prep["exr_dst_path"] is not None:
                dsts.append(prep["exr_dst_path"].resolve())
            dsts.extend(sidecar_path_for(dp).resolve() for dp in list(dsts))
            per_prep_dsts.append(dsts)
            for dp in dsts:
                dir_and_ancestors.update(dp.parents)

        seen_dsts: set[pathlib.Path] = set()
        for dsts in per_prep_dsts:
            for dp in dsts:
                if dp in all_inputs:
                    raise AssetValidationError(f"Batch input/output collision detected on {dp}")
                if dp in all_dbs:
                    raise AssetValidationError(f"Batch memory_db_path collision detected on {dp}")
                if dp in dir_and_ancestors:
                    raise AssetValidationError(f"Batch file/directory prefix collision detected on {dp}")
                if dp in seen_dsts:
                    raise AssetValidationError(f"Duplicate batch destination path detected: {dp}")
                seen_dsts.add(dp)

    @staticmethod
    def _collect_sorted_lock_targets(preps: Sequence[dict[str, Any]]) -> list[tuple[str, pathlib.Path, pathlib.Path]]:
        """Reject symlink lock keys and deduplicate by canonical realpath before sorting."""
        lock_targets: dict[str, tuple[pathlib.Path, pathlib.Path]] = {}
        for prep in preps:
            lkey = prep["out_res"] / f".pbr_set_{prep['eff_stem']}"
            if lkey.is_symlink():
                raise AssetValidationError(f"Refusing symlink lock key: {lkey}")
            lock_targets[_canon_lock_key(lkey)] = (lkey, prep["eff_root"])
            if prep["exr_dst_path"] is not None:
                ep = prep["exr_dst_path"]
                if ep.is_symlink():
                    raise AssetValidationError(f"Refusing symlink EXR output path: {ep}")
                lock_targets[_canon_lock_key(ep)] = (ep.resolve(), prep["eff_root"])
        return [(k, lock_targets[k][0], lock_targets[k][1]) for k in sorted(lock_targets)]

    def generate_pbr_set(
        self,
        input_image: pathlib.Path,
        output_dir: pathlib.Path,
        *,
        stem: str | None = None,
        project_root: pathlib.Path | None = None,
        memory_db_path: pathlib.Path | None = None,
        tile_x: bool = True,
        tile_y: bool = True,
        pack_orm: bool = False,
        normal_source_y: str = TATAMI_EMPIRICAL_SOURCE_Y,
        normal_target_y: str = "up",
        material_class: str = "raw",
        detrend_edges: bool | None = None,
        supersample_to_1k: bool = False,
        downsample_method: str = "box",
        export_height_exr: bool = True,
        exr_pixel_type: str = "float32",
        seed: int | None = None,
        strict_quality_gate: bool = False,
        max_border_delta: float = DEFAULT_MAX_BORDER_DELTA,
        min_normal_height_corr: float = DEFAULT_MIN_NORMAL_HEIGHT_CORR,
        tags: list[str] | None = None,
        timeout_sec: float = 900.0,
        dry_run: bool = False,
    ) -> PBRMaterialResult:
        """Generate (or retrieve from SQLite cache) 5 PBR maps (+ optional ORM, EXR height) and verified sidecars."""
        item = PBRBatchItem(
            input_image=input_image,
            output_dir=output_dir,
            stem=stem,
            project_root=project_root,
            memory_db_path=memory_db_path,
            tile_x=tile_x,
            tile_y=tile_y,
            pack_orm=pack_orm,
            normal_source_y=normal_source_y,
            normal_target_y=normal_target_y,
            material_class=material_class,
            detrend_edges=detrend_edges,
            supersample_to_1k=supersample_to_1k,
            downsample_method=downsample_method,
            export_height_exr=export_height_exr,
            exr_pixel_type=exr_pixel_type,
            seed=seed,
            strict_quality_gate=strict_quality_gate,
            max_border_delta=max_border_delta,
            min_normal_height_corr=min_normal_height_corr,
            tags=tags,
            timeout_sec=timeout_sec,
        )
        prep = self._prepare_pbr_request(item)
        if dry_run:
            return self._build_dry_run_result(prep)

        offline_active = self.force_offline or self.budget.config.offline_only or is_offline_env()
        if offline_active and not getattr(self.embedder, "supports_offline", False):
            raise OfflineOnlyError(
                f"{self.provider_id} embedder {getattr(self.embedder, 'provider_id', type(self.embedder).__name__)} "
                f"blocked: offline_only / FLINTWAKE_FORGE_OFFLINE is enabled"
            )

        held_locks: set[str] = set()
        lock_entries = self._collect_sorted_lock_targets([prep])
        with ExitStack() as stack:
            for lk, lp, lr in lock_entries:
                stack.enter_context(asset_lock(lp, project_root=lr))
                held_locks.add(lk)
            cached = self._try_resolve_cached_result(prep, held_locks=held_locks)
            if cached is not None:
                return cached
            if not self.supports_offline and offline_active:
                raise OfflineOnlyError(f"{self.provider_id} blocked: offline_only / FLINTWAKE_FORGE_OFFLINE is enabled")
            raw_maps, backend_name = self._infer_raw_maps(
                prep["in_path"],
                prep["input_bytes"],
                prep["input_sha"],
                prep["eff_stem"],
                tile_x=item.tile_x,
                tile_y=item.tile_y,
                timeout_sec=item.timeout_sec,
                supersample_to_1k=item.supersample_to_1k,
                seed=prep["eff_seed"],
            )
            return self._finalize_and_publish_pbr_set(prep, raw_maps, backend_name)

    def generate_pbr_batch(
        self,
        items: Sequence[PBRBatchItem],
        *,
        dry_run: bool = False,
    ) -> list[PBRMaterialResult]:
        """Validate batch collisions upfront and process materials sequentially (overridden for 1-session Colab)."""
        if not items:
            return []
        preps = [self._prepare_pbr_request(it) for it in items]
        self._preflight_batch_collisions(preps)
        if dry_run:
            return [self._build_dry_run_result(prep) for prep in preps]
        return [
            self.generate_pbr_set(
                it.input_image,
                it.output_dir,
                stem=it.stem,
                project_root=it.project_root,
                memory_db_path=it.memory_db_path,
                tile_x=it.tile_x,
                tile_y=it.tile_y,
                pack_orm=it.pack_orm,
                normal_source_y=it.normal_source_y,
                normal_target_y=it.normal_target_y,
                material_class=it.material_class,
                detrend_edges=it.detrend_edges,
                supersample_to_1k=it.supersample_to_1k,
                downsample_method=it.downsample_method,
                export_height_exr=it.export_height_exr,
                exr_pixel_type=it.exr_pixel_type,
                seed=it.seed,
                strict_quality_gate=it.strict_quality_gate,
                max_border_delta=it.max_border_delta,
                min_normal_height_corr=it.min_normal_height_corr,
                tags=it.tags,
                timeout_sec=it.timeout_sec,
                dry_run=False,
            )
            for it in items
        ]


# ---------------------------------------------------------------------------
# Live ComfyTatamiPBRProvider (ComfyUI HTTP --endpoint OR Colab CLI)
# ---------------------------------------------------------------------------

class ComfyTatamiPBRProvider(PBRProvider):
    """Tier-2 Offline Forge adapter for `Comfy-Org/Comfy-Tatami` (Apache-2.0).

    Dispatches either to:
      1. A local/remote ComfyUI HTTP API endpoint (`endpoint="http://127.0.0.1:8188"`), OR
      2. Private Google Colab GPU via the `colab` CLI (`backend="colab"`,
         always calling `colab stop` in `finally` with retry and config preservation on error).
    """

    provider_id = "comfy_tatami_pbr"
    default_model = TATAMI_MODEL_ID
    tier = 2
    license = TATAMI_LICENSE
    weights_license = TATAMI_WEIGHTS_LICENSE
    attribution = TATAMI_ATTRIBUTION
    prompt_prefix = "comfy_tatami_i2mat"
    default_tags = ("pbr", "comfy_tatami")
    supports_offline = False
    default_detrend_edges = True

    def __init__(
        self,
        *,
        endpoint: str | None = None,
        backend: str = "auto",  # "auto" | "http" | "colab"
        colab_bin: str = "colab",
        colab_gpu: str = "L4",
        colab_config: pathlib.Path | None = None,
        hf_revision: str = TATAMI_HF_REVISION,
        model_weights_rev: str | None = None,
        allow_insecure_http: bool = False,
        poll_interval_sec: float = 1.0,
        budget: BudgetLedger | None = None,
        embedder: EmbeddingProvider | None = None,
        force_offline: bool = False,
    ) -> None:
        super().__init__(budget=budget, embedder=embedder, force_offline=force_offline)
        if backend not in ("auto", "http", "colab"):
            raise ValueError(f"Unsupported backend {backend!r}; expected 'auto', 'http', or 'colab'")
        gpu_u = colab_gpu.strip().upper()
        if gpu_u not in ALLOWED_COLAB_GPUS:
            raise ValueError(f"Unsupported colab_gpu {colab_gpu!r}; allowed: {sorted(ALLOWED_COLAB_GPUS)}")
        env_ep = os.environ.get("FLINTWAKE_COMFYUI_ENDPOINT", "").strip()
        raw_ep = (endpoint or env_ep or "").strip()
        if raw_ep:
            self.endpoint: str | None
            self.endpoint, self._endpoint_is_loopback = _validate_comfy_endpoint(
                raw_ep, allow_insecure_http=allow_insecure_http
            )
        else:
            self.endpoint = None
            self._endpoint_is_loopback = False
        if backend == "http" and not self.endpoint:
            raise ProviderUnavailableError("ComfyUI HTTP backend requested without --endpoint or FLINTWAKE_COMFYUI_ENDPOINT")
        self.backend = backend
        self.colab_bin = colab_bin
        self.colab_gpu = gpu_u
        if colab_config is not None and colab_config.is_symlink():
            raise AssetValidationError(f"Refusing symlink colab_config: {colab_config}")
        self.colab_config = colab_config.resolve() if colab_config is not None else None
        eff_rev = (model_weights_rev if model_weights_rev is not None else hf_revision).strip() or TATAMI_HF_REVISION
        self.hf_revision = eff_rev
        self.poll_interval_sec = max(0.05, float(poll_interval_sec))

    def _workflow_sha256_for(
        self,
        *,
        tile_x: bool,
        tile_y: bool,
        supersample_to_1k: bool = False,
        inference_wh: tuple[int, int] | None = None,
        seed: int | None = None,
    ) -> str:
        inf_sz: int | tuple[int, int] | None = inference_wh if inference_wh is not None else (2048 if supersample_to_1k else None)
        return _workflow_template_digest(tile_x=tile_x, tile_y=tile_y, inference_size=inf_sz, seed=seed)

    def _validate_request_seed(self, seed: int | None) -> int | None:
        eff_seed = _validate_seed(seed)
        if eff_seed is not None:
            raise AssetValidationError(
                "Comfy-Tatami uses ModelSamplingAuraFlow(img_to_img_velocity) with DisableNoise "
                "(noise tensor is discarded in noise_scaling); seed must be None for ComfyTatamiPBRProvider"
            )
        return None

    def _model_weights_rev(self) -> str:
        return self.hf_revision

    def _fingerprint_extra_options(
        self,
        *,
        tile_x: bool,
        tile_y: bool,
        supersample_to_1k: bool = False,
        inference_wh: tuple[int, int] | None = None,
        seed: int | None = None,
    ) -> dict[str, Any]:
        return {
            "workflow_sha256": self._workflow_sha256_for(
                tile_x=tile_x,
                tile_y=tile_y,
                supersample_to_1k=supersample_to_1k,
                inference_wh=inference_wh,
                seed=seed,
            ),
            "weights_manifest": TATAMI_UPSTREAM_WEIGHTS,
            "hf_repo": TATAMI_HF_REPO,
            "hf_revision": self.hf_revision,
            "comfyui_min_version": TATAMI_COMFYUI_MIN_VERSION,
        }

    def _provider_parameters(self) -> dict[str, Any]:
        return {
            "hf_repo": TATAMI_HF_REPO,
            "hf_revision": self.hf_revision,
            "model_weights_rev": self.hf_revision,
            "comfyui_min_version": TATAMI_COMFYUI_MIN_VERSION,
            "workflow_template": TATAMI_WORKFLOW_TEMPLATE_REF,
            "upstream_citations": {
                "tatami": "Comfy-Org/Comfy-Tatami (Apache-2.0)",
                "backbone": "Qwen/Qwen-Image-Edit-2509 (Apache-2.0)",
                "marigold": "huawei-bayerlab/marigold-v2-0 (Apache-2.0)",
                "workflow_template": TATAMI_WORKFLOW_TEMPLATE_REF,
            },
            "upstream_weights": TATAMI_UPSTREAM_WEIGHTS,
        }

    def _effective_backend(self) -> str:
        if self.backend == "http":
            return "comfyui_http"
        if self.backend == "colab":
            return "colab_cli"
        return "comfyui_http" if self.endpoint else "colab_cli"

    def _preview_dispatch(
        self,
        input_path: pathlib.Path,
        stem: str,
        *,
        tile_x: bool,
        tile_y: bool,
        supersample_to_1k: bool = False,
        inference_wh: tuple[int, int] | None = None,
        seed: int | None = None,
    ) -> tuple[str, list[str] | None, dict[str, Any] | None]:
        eff = self._effective_backend()
        inf_sz: int | tuple[int, int] | None = inference_wh if inference_wh is not None else (2048 if supersample_to_1k else None)
        wf = build_comfy_tatami_workflow(
            input_path.name, stem, tile_x=tile_x, tile_y=tile_y, inference_size=inf_sz, seed=seed
        )
        if eff == "comfyui_http":
            return eff, [f"POST {self.endpoint}/upload/image", f"POST {self.endpoint}/prompt"], wf
        cmd = [self.colab_bin, "new", "-s", f"tatami-{stem[:12]}", "--gpu", self.colab_gpu]
        return eff, cmd, wf

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: list[Any] = [_NoRedirectHandler()]
        if self._endpoint_is_loopback:
            handlers.append(urllib.request.ProxyHandler({}))
        return urllib.request.build_opener(*handlers)

    @staticmethod
    def _remaining_timeout(deadline: float, cap: float, label: str) -> float:
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            raise ProviderUnavailableError(f"ComfyUI PBR request timed out before {label}")
        return min(cap, rem)

    def _http_json(self, path: str, payload: dict[str, Any] | None, *, deadline: float, cap: float = 60.0) -> dict[str, Any]:
        assert self.endpoint is not None
        timeout = self._remaining_timeout(deadline, cap, path)
        url = f"{self.endpoint}{path}"
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json"})
        else:
            req = urllib.request.Request(url, method="GET")
        opener = self._build_opener()
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = _read_bounded_response(resp, MAX_COMFY_JSON_BYTES, path)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ProviderUnavailableError(f"ComfyUI {path} returned non-object JSON")
            return parsed
        except urllib.error.HTTPError as exc:
            raise ProviderUnavailableError(f"ComfyUI HTTP {exc.code} on {path}") from None
        except urllib.error.URLError as exc:
            raise ProviderUnavailableError(f"ComfyUI endpoint unreachable ({redact_secrets(str(exc.reason))})") from None
        except (TimeoutError, OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ProviderUnavailableError(f"ComfyUI {path} I/O or JSON error ({type(exc).__name__})") from None

    def _http_upload_image(
        self,
        input_bytes: bytes,
        input_sha256: str,
        input_ext: str,
        *,
        deadline: float,
    ) -> str:
        """Upload snapshotted bytes with a unique content-addressed filename and `overwrite=false`."""
        assert self.endpoint is not None
        timeout = self._remaining_timeout(deadline, 60.0, "/upload/image")
        unique_name = f"fw_{input_sha256[:16]}_{uuid.uuid4().hex[:8]}{input_ext.lower()}"
        boundary = f"----FlintwakeTatami{uuid.uuid4().hex[:16]}"
        ctype = "image/png" if input_ext.lower() == ".png" else (
            "image/webp" if input_ext.lower() == ".webp" else "image/jpeg"
        )
        body = b"".join([
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{unique_name}\"\r\nContent-Type: {ctype}\r\n\r\n".encode("utf-8"),
            input_bytes,
            f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\nfalse\r\n--{boundary}--\r\n".encode("utf-8"),
        ])
        req = urllib.request.Request(
            f"{self.endpoint}/upload/image",
            data=body,
            method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        opener = self._build_opener()
        try:
            with opener.open(req, timeout=timeout) as resp:
                parsed = json.loads(_read_bounded_response(resp, MAX_COMFY_JSON_BYTES, "/upload/image").decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise ProviderUnavailableError(f"ComfyUI /upload/image HTTP {exc.code}") from None
        except urllib.error.URLError as exc:
            raise ProviderUnavailableError(f"ComfyUI /upload/image failed ({redact_secrets(str(exc.reason))})") from None
        except (TimeoutError, OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ProviderUnavailableError(f"ComfyUI /upload/image error ({type(exc).__name__})") from None
        if not isinstance(parsed, dict):
            raise ProviderUnavailableError("ComfyUI /upload/image returned non-object JSON")
        name = str(parsed.get("name") or "")
        if not name or not _SAFE_COMFY_FILENAME_RE.fullmatch(name):
            raise ProviderUnavailableError(f"ComfyUI /upload/image returned unsafe filename: {name!r}")
        return name

    def _http_download_view(self, file_info: dict[str, Any], *, deadline: float) -> bytes:
        assert self.endpoint is not None
        timeout = self._remaining_timeout(deadline, 120.0, "/view")
        fname = str(file_info.get("filename") or "")
        subfolder = str(file_info.get("subfolder") or "")
        ftype = str(file_info.get("type") or "output")
        if not _SAFE_COMFY_FILENAME_RE.fullmatch(fname):
            raise AssetValidationError(f"Unsafe ComfyUI output filename rejected: {fname!r}")
        if not _SAFE_COMFY_SUBFOLDER_RE.fullmatch(subfolder) or ".." in subfolder.split("/"):
            raise AssetValidationError(f"Unsafe ComfyUI output subfolder rejected: {subfolder!r}")
        if ftype not in ("output", "temp"):
            raise AssetValidationError(f"Unexpected ComfyUI view type: {ftype!r}")
        qs = urllib.parse.urlencode({"filename": fname, "subfolder": subfolder, "type": ftype})
        req = urllib.request.Request(f"{self.endpoint}/view?{qs}", method="GET")
        opener = self._build_opener()
        try:
            with opener.open(req, timeout=timeout) as resp:
                return _read_bounded_response(resp, MAX_PNG_FILE_BYTES, f"/view/{fname}")
        except urllib.error.HTTPError as exc:
            raise ProviderUnavailableError(f"ComfyUI /view HTTP {exc.code} for {fname}") from None
        except urllib.error.URLError as exc:
            raise ProviderUnavailableError(f"ComfyUI /view failed ({redact_secrets(str(exc.reason))})") from None
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            raise ProviderUnavailableError(f"ComfyUI /view I/O error ({type(exc).__name__})") from None

    def _infer_via_http(
        self,
        input_path: pathlib.Path,
        input_bytes: bytes,
        input_sha256: str,
        stem: str,
        *,
        tile_x: bool,
        tile_y: bool,
        timeout_sec: float,
        supersample_to_1k: bool = False,
        seed: int | None = None,
    ) -> dict[str, bytes]:
        deadline = time.monotonic() + max(10.0, float(timeout_sec))
        uploaded = self._http_upload_image(input_bytes, input_sha256, input_path.suffix, deadline=deadline)
        unique_prefix = f"{stem}_{input_sha256[:8]}_{uuid.uuid4().hex[:6]}"
        inf_sz = _compute_supersample_dims(input_bytes, target_long=2048) if supersample_to_1k else None
        workflow = build_comfy_tatami_workflow(
            uploaded, unique_prefix, tile_x=tile_x, tile_y=tile_y, inference_size=inf_sz, seed=seed
        )
        queued = self._http_json("/prompt", {"prompt": workflow, "client_id": "flintwake-forge-pbr"}, deadline=deadline)
        pid = str(queued.get("prompt_id") or "")
        if not pid or not re.fullmatch(r"[A-Za-z0-9._\-]{1,128}", pid):
            raise ProviderUnavailableError(f"ComfyUI /prompt returned invalid prompt_id: {pid!r}")

        hist_entry: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            hist = self._http_json(f"/history/{urllib.parse.quote(pid, safe='')}", None, deadline=deadline, cap=30.0)
            entry = hist.get(pid)
            if isinstance(entry, dict):
                status = entry.get("status") if isinstance(entry.get("status"), dict) else {}
                if status.get("status_str") == "error":
                    raise ProviderUnavailableError(f"ComfyUI execution error on prompt {pid}")
                if status.get("completed") or entry.get("outputs"):
                    hist_entry = entry
                    break
            sleep_for = min(self.poll_interval_sec, max(0.0, deadline - time.monotonic()))
            if sleep_for > 0:
                time.sleep(sleep_for)

        if hist_entry is None:
            raise ProviderUnavailableError(f"Timed out waiting for ComfyUI prompt {pid} after {timeout_sec:.0f}s")

        outputs = hist_entry.get("outputs") if isinstance(hist_entry.get("outputs"), dict) else {}
        out_bytes: dict[str, bytes] = {}
        for nid, role in _COMFY_NODE_OUTPUT_MAP.items():
            node_out = outputs.get(nid)
            imgs = node_out.get("images") if isinstance(node_out, dict) else None
            if not isinstance(imgs, list) or not imgs or not isinstance(imgs[0], dict):
                raise AssetValidationError(f"ComfyUI prompt {pid} missing output image for node {nid} ({role})")
            out_bytes[role] = self._http_download_view(imgs[0], deadline=deadline)
        return out_bytes

    def _colab_env(self) -> dict[str, str]:
        """Minimal environment for `colab` CLI (preserves Linux keyring/DBus needed for OAuth2, strips all paid API keys)."""
        extra: dict[str, str] = {}
        for key in ("DBUS_SESSION_BUS_ADDRESS", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "PYTHON_KEYRING_BACKEND"):
            val = os.environ.get(key)
            if val is not None:
                extra[key] = val
        return minimal_external_env(extra)

    def _build_remote_colab_script(
        self,
        workflow: dict[str, Any],
        remote_input_name: str,
        timeout_sec: float,
    ) -> str:
        """Build self-contained remote Python runner with process-exit guards and bounded polling."""
        wf_json_lit = json.dumps(workflow)
        weights_lit = json.dumps(TATAMI_UPSTREAM_WEIGHTS)
        remote_name_lit = json.dumps(remote_input_name)
        hf_rev_lit = json.dumps(self.hf_revision)
        node_map_lit = json.dumps(_COMFY_NODE_OUTPUT_MAP)
        poll_budget = max(60, int(timeout_sec))
        return f"""import json, os, pathlib, re, shutil, subprocess, sys, tarfile, time, urllib.parse, urllib.request
os.environ["HF_XET_HIGH_PERFORMANCE"] = "1"
comfy = pathlib.Path("/content/ComfyUI")
if not comfy.exists():
    subprocess.run(["git", "clone", "--depth", "1", "https://github.com/comfyanonymous/ComfyUI.git", str(comfy)], check=True)
reqs = [l.strip() for l in (comfy / "requirements.txt").read_text().splitlines() if l.strip() and not l.strip().startswith("#") and re.split(r"[=<>!~ ;\\[]", l.strip(), maxsplit=1)[0].lower() not in ("torch", "torchvision", "torchaudio")]
subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-input", "huggingface_hub", "torchsde", "trampoline", *reqs], check=True)
from huggingface_hub import hf_hub_download
w = json.loads({wf_json_lit!r})
meta = json.loads({weights_lit!r})
hf_rev = json.loads({hf_rev_lit!r})
files = [("diffusion_models/" + meta["diffusion_model"], "diffusion_models")]
for v in meta["embeddings"].values(): files.append(("embeddings/" + v, "embeddings"))
for v in meta["loras"].values(): files.append(("loras/" + v, "loras"))
for v in meta["vaes"].values(): files.append(("vae/" + v, "vae"))
for rel, _sub in files:
    hf_hub_download(repo_id="Comfy-Org/Comfy-Tatami", revision=hf_rev, filename=rel, local_dir=str(comfy / "models"))
proc = subprocess.Popen([sys.executable, str(comfy / "main.py"), "--listen", "127.0.0.1", "--port", "8188", "--disable-auto-launch"], cwd=str(comfy))
try:
    ready = False
    for _ in range(180):
        if proc.poll() is not None:
            raise RuntimeError(f"ComfyUI exited early rc={{proc.returncode}}")
        try:
            with urllib.request.urlopen("http://127.0.0.1:8188/system_stats", timeout=2) as r:
                if r.status == 200:
                    ready = True
                    break
        except Exception:
            pass
        time.sleep(1)
    if not ready:
        raise TimeoutError("ComfyUI failed to become ready in 180s")
    inp = pathlib.Path("/content") / json.loads({remote_name_lit!r})
    b = "----FWTatami"
    body = b"".join([f"--{{b}}\\r\\nContent-Disposition: form-data; name=\\"image\\"; filename=\\"{{inp.name}}\\"\\r\\nContent-Type: application/octet-stream\\r\\n\\r\\n".encode(), inp.read_bytes(), f"\\r\\n--{{b}}\\r\\nContent-Disposition: form-data; name=\\"overwrite\\"\\r\\n\\r\\nfalse\\r\\n--{{b}}--\\r\\n".encode()])
    req = urllib.request.Request("http://127.0.0.1:8188/upload/image", data=body, method="POST", headers={{"Content-Type": f"multipart/form-data; boundary={{b}}"}})
    up = json.loads(urllib.request.urlopen(req, timeout=60).read().decode())
    w["99"]["inputs"]["image"] = up["name"]
    q = json.loads(urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8188/prompt", data=json.dumps({{"prompt": w}}).encode(), method="POST", headers={{"Content-Type": "application/json"}}), timeout=60).read().decode())
    pid = q["prompt_id"]
    deadline = time.monotonic() + {poll_budget}
    outs = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"ComfyUI died during inference rc={{proc.returncode}}")
        h = json.loads(urllib.request.urlopen(f"http://127.0.0.1:8188/history/{{pid}}", timeout=30).read().decode())
        if pid in h:
            st = h[pid].get("status", {{}})
            if st.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI error: {{st}}")
            if st.get("completed") or h[pid].get("outputs"):
                outs = h[pid]["outputs"]
                break
        print("waiting...", flush=True)
        time.sleep(5)
    if outs is None:
        raise TimeoutError(f"ComfyUI inference timed out after {poll_budget}s")
    out_dir = pathlib.Path("/content/fw_pbr_out")
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    pathlib.Path("/content/fw_pbr_out.tar").unlink(missing_ok=True)
    for nid, role in json.loads({node_map_lit!r}).items():
        fi = outs[nid]["images"][0]
        qs = urllib.parse.urlencode({{"filename": fi["filename"], "subfolder": fi.get("subfolder", ""), "type": fi.get("type", "output")}})
        (out_dir / f"{{role}}.png").write_bytes(urllib.request.urlopen(f"http://127.0.0.1:8188/view?{{qs}}", timeout=120).read())
    with tarfile.open("/content/fw_pbr_out.tar", "w") as tf:
        for p in sorted(out_dir.glob("*.png")):
            tf.add(p, arcname=p.name)
finally:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
"""

    def _build_remote_colab_batch_script(
        self,
        jobs: list[dict[str, Any]],
        timeout_sec: float,
    ) -> str:
        """Build ONE warm Colab ComfyUI script executing ``len(jobs)`` materials without cold restarts."""
        jobs_lit = json.dumps(jobs)
        weights_lit = json.dumps(TATAMI_UPSTREAM_WEIGHTS)
        hf_rev_lit = json.dumps(self.hf_revision)
        node_map_lit = json.dumps(_COMFY_NODE_OUTPUT_MAP)
        poll_budget = max(60, int(timeout_sec))
        return f"""import json, os, pathlib, re, shutil, subprocess, sys, tarfile, time, urllib.parse, urllib.request
os.environ["HF_XET_HIGH_PERFORMANCE"] = "1"
comfy = pathlib.Path("/content/ComfyUI")
if not comfy.exists():
    subprocess.run(["git", "clone", "--depth", "1", "https://github.com/comfyanonymous/ComfyUI.git", str(comfy)], check=True)
reqs = [l.strip() for l in (comfy / "requirements.txt").read_text().splitlines() if l.strip() and not l.strip().startswith("#") and re.split(r"[=<>!~ ;\\[]", l.strip(), maxsplit=1)[0].lower() not in ("torch", "torchvision", "torchaudio")]
subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-input", "huggingface_hub", "torchsde", "trampoline", *reqs], check=True)
from huggingface_hub import hf_hub_download
jobs = json.loads({jobs_lit!r})
meta = json.loads({weights_lit!r})
hf_rev = json.loads({hf_rev_lit!r})
node_map = json.loads({node_map_lit!r})
files = [("diffusion_models/" + meta["diffusion_model"], "diffusion_models")]
for v in meta["embeddings"].values(): files.append(("embeddings/" + v, "embeddings"))
for v in meta["loras"].values(): files.append(("loras/" + v, "loras"))
for v in meta["vaes"].values(): files.append(("vae/" + v, "vae"))
for rel, _sub in files:
    hf_hub_download(repo_id="Comfy-Org/Comfy-Tatami", revision=hf_rev, filename=rel, local_dir=str(comfy / "models"))
proc = subprocess.Popen([sys.executable, str(comfy / "main.py"), "--listen", "127.0.0.1", "--port", "8188", "--disable-auto-launch"], cwd=str(comfy))
try:
    ready = False
    for _ in range(180):
        if proc.poll() is not None:
            raise RuntimeError(f"ComfyUI exited early rc={{proc.returncode}}")
        try:
            with urllib.request.urlopen("http://127.0.0.1:8188/system_stats", timeout=2) as r:
                if r.status == 200:
                    ready = True
                    break
        except Exception:
            pass
        time.sleep(1)
    if not ready:
        raise TimeoutError("ComfyUI failed to become ready in 180s")
    out_root = pathlib.Path("/content/fw_pbr_batch_out")
    shutil.rmtree(out_root, ignore_errors=True)
    out_root.mkdir(parents=True, exist_ok=True)
    batch_tar = pathlib.Path("/content/fw_pbr_batch_out.tar")
    batch_tar.unlink(missing_ok=True)
    for job in jobs:
        jkey = job["key"]
        w = job["workflow"]
        inp = pathlib.Path("/content") / job["remote_input_name"]
        b = "----FWTatami"
        body = b"".join([f"--{{b}}\\r\\nContent-Disposition: form-data; name=\\"image\\"; filename=\\"{{inp.name}}\\"\\r\\nContent-Type: application/octet-stream\\r\\n\\r\\n".encode(), inp.read_bytes(), f"\\r\\n--{{b}}\\r\\nContent-Disposition: form-data; name=\\"overwrite\\"\\r\\n\\r\\nfalse\\r\\n--{{b}}--\\r\\n".encode()])
        req = urllib.request.Request("http://127.0.0.1:8188/upload/image", data=body, method="POST", headers={{"Content-Type": f"multipart/form-data; boundary={{b}}"}})
        up = json.loads(urllib.request.urlopen(req, timeout=60).read().decode())
        w["99"]["inputs"]["image"] = up["name"]
        q = json.loads(urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8188/prompt", data=json.dumps({{"prompt": w}}).encode(), method="POST", headers={{"Content-Type": "application/json"}}), timeout=60).read().decode())
        pid = q["prompt_id"]
        deadline = time.monotonic() + {poll_budget}
        outs = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"ComfyUI died during inference rc={{proc.returncode}}")
            h = json.loads(urllib.request.urlopen(f"http://127.0.0.1:8188/history/{{pid}}", timeout=30).read().decode())
            if pid in h:
                st = h[pid].get("status", {{}})
                if st.get("status_str") == "error":
                    raise RuntimeError(f"ComfyUI error on job {{jkey}}: {{st}}")
                if st.get("completed") or h[pid].get("outputs"):
                    outs = h[pid]["outputs"]
                    break
            print(f"waiting {{jkey}}...", flush=True)
            time.sleep(5)
        if outs is None:
            raise TimeoutError(f"ComfyUI inference timed out on job {{jkey}} after {poll_budget}s")
        job_dir = out_root / jkey
        job_dir.mkdir(exist_ok=True)
        for nid, role in node_map.items():
            fi = outs[nid]["images"][0]
            qs = urllib.parse.urlencode({{"filename": fi["filename"], "subfolder": fi.get("subfolder", ""), "type": fi.get("type", "output")}})
            (job_dir / f"{{role}}.png").write_bytes(urllib.request.urlopen(f"http://127.0.0.1:8188/view?{{qs}}", timeout=120).read())
    with tarfile.open("/content/fw_pbr_batch_out.tar", "w") as tf:
        for p in sorted(out_root.rglob("*.png")):
            tf.add(p, arcname=p.relative_to(out_root).as_posix())
finally:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
"""

    def _infer_via_colab(
        self,
        input_path: pathlib.Path,
        input_bytes: bytes,
        input_sha256: str,
        stem: str,
        *,
        tile_x: bool,
        tile_y: bool,
        timeout_sec: float,
        supersample_to_1k: bool = False,
        seed: int | None = None,
    ) -> dict[str, bytes]:
        colab_exe = shutil.which(self.colab_bin) if not os.path.isabs(self.colab_bin) else self.colab_bin
        if not colab_exe or not os.path.isfile(colab_exe):
            raise ProviderUnavailableError(f"Colab CLI binary not found: {self.colab_bin!r}")

        env = self._colab_env()
        session_name = f"fw-tatami-{uuid.uuid4().hex[:8]}"
        remote_input_name = f"fw_{input_sha256[:16]}_{uuid.uuid4().hex[:6]}{input_path.suffix.lower()}"
        inf_sz = _compute_supersample_dims(input_bytes, target_long=2048) if supersample_to_1k else None
        workflow = build_comfy_tatami_workflow(
            remote_input_name, f"{stem}_{input_sha256[:8]}", tile_x=tile_x, tile_y=tile_y, inference_size=inf_sz, seed=seed
        )

        with tempfile.TemporaryDirectory(prefix="fw_tatami_colab_") as tmp:
            tmp_dir = pathlib.Path(tmp)
            cfg_path = self.colab_config if self.colab_config is not None else (tmp_dir / "sessions.json")
            staged_input = tmp_dir / remote_input_name
            staged_input.write_bytes(input_bytes)
            base_cmd = [colab_exe, "--config", str(cfg_path)]

            def _run_colab(args: list[str], *, t_sec: float) -> tuple[int, str, str]:
                return run_subprocess_bounded([*base_cmd, *args], env=env, cwd=tmp_dir, timeout=t_sec)

            remote_script = tmp_dir / "run_remote.py"
            remote_script.write_text(
                self._build_remote_colab_script(workflow, remote_input_name, timeout_sec),
                encoding="utf-8",
            )

            stop_needed = False
            stop_err: str | None = None
            primary_err: BaseException | None = None
            local_tar = tmp_dir / "fw_pbr_out.tar"
            try:
                # Mark stop_needed BEFORE invoking `colab new` so timeout/SIGINT mid-provision still cleans up!
                stop_needed = True
                rc, _out, err = _run_colab(["new", "-s", session_name, "--gpu", self.colab_gpu], t_sec=COLAB_NEW_TIMEOUT_SEC)
                if rc != 0:
                    raise ProviderUnavailableError(f"colab new failed (rc={rc}): {redact_secrets(err.strip())}")
                rc, _out, err = _run_colab(["upload", "-s", session_name, str(staged_input), f"/content/{remote_input_name}"], t_sec=120.0)
                if rc != 0:
                    raise ProviderUnavailableError(f"colab upload failed (rc={rc}): {redact_secrets(err.strip())}")
                rc, _out, err = _run_colab(["exec", "-s", session_name, "--timeout", str(int(timeout_sec)), "-f", str(remote_script)], t_sec=timeout_sec + 60.0)
                if rc != 0:
                    raise ProviderUnavailableError(f"colab exec failed (rc={rc}): {redact_secrets(err.strip())}")
                rc, _out, err = _run_colab(["download", "-s", session_name, "/content/fw_pbr_out.tar", str(local_tar)], t_sec=180.0)
                if rc != 0 or not local_tar.is_file():
                    raise ProviderUnavailableError(f"colab download failed (rc={rc}): {redact_secrets(err.strip())}")
            except BaseException as exc:
                primary_err = exc
                raise
            finally:
                if stop_needed:
                    stopped = False
                    last_stop_msg = ""
                    for _attempt in range(2):
                        try:
                            s_rc, _so, s_err = _run_colab(["stop", "-s", session_name], t_sec=60.0)
                            if s_rc == 0:
                                stopped = True
                                break
                            last_stop_msg = f"rc={s_rc}: {redact_secrets(s_err.strip())}"
                        except BaseException as s_exc:
                            last_stop_msg = redact_secrets(str(s_exc))
                    if not stopped:
                        # Preserve ephemeral config into an unpredictable 0700 dir without ever masking primary_err!
                        preserved_cfg: pathlib.Path | None = None
                        if self.colab_config is not None:
                            preserved_cfg = self.colab_config
                        elif cfg_path.is_file():
                            try:
                                recovery_dir = pathlib.Path(tempfile.mkdtemp(prefix="fw-tatami-orphan-"))
                                os.chmod(recovery_dir, 0o700)
                                cand_cfg = recovery_dir / f"{session_name}.sessions.json"
                                shutil.copy2(cfg_path, cand_cfg)
                                os.chmod(cand_cfg, 0o600)
                                preserved_cfg = cand_cfg
                            except Exception:
                                preserved_cfg = None
                        if preserved_cfg is not None:
                            stop_err = (
                                f"Failed to stop Colab session {session_name!r} ({last_stop_msg}); "
                                f"cleanup manually with: {colab_exe} --config {preserved_cfg} stop -s {session_name}"
                            )
                        else:
                            stop_err = (
                                f"Failed to stop Colab session {session_name!r} ({last_stop_msg}); "
                                f"no local sessions.json preserved — verify via `{colab_exe} sessions` and stop manually"
                            )
                        try:
                            sys.stderr.write(f"CLEANUP_WARNING: {stop_err}\n")
                            sys.stderr.flush()
                        except Exception:
                            pass
                        self.machine_left_running = stop_err
                        # Attach cleanup warning onto ANY BaseException (incl. KeyboardInterrupt / TimeoutError / OSError)!
                        if hasattr(primary_err, "add_note"):
                            primary_err.add_note(f"CLEANUP_WARNING: {stop_err}")
                        if isinstance(primary_err, ProviderUnavailableError) and primary_err.args:
                            primary_err.args = (f"{primary_err.args[0]} | CLEANUP_WARNING: {stop_err}",)

            out_bytes: dict[str, bytes] = {}
            allowed_names = {f"{role}.png" for role in PBR_CORE_MAPS}
            seen_names: set[str] = set()
            try:
                with tarfile.open(local_tar, "r:") as tf:
                    members = tf.getmembers()
                    for m in members:
                        if m.issym() or m.islnk() or not m.isfile():
                            raise AssetValidationError(f"Hostile non-regular Colab archive member rejected: {m.name!r}")
                        if m.name.startswith("/") or ".." in pathlib.PurePosixPath(m.name).parts or m.name not in allowed_names:
                            raise AssetValidationError(f"Unexpected or unsafe Colab archive member rejected: {m.name!r}")
                        if m.name in seen_names:
                            raise AssetValidationError(f"Duplicate Colab archive member rejected: {m.name!r}")
                        seen_names.add(m.name)
                    if seen_names != allowed_names or len(members) != len(allowed_names):
                        raise AssetValidationError(f"Colab output archive member mismatch: got {sorted(seen_names)}")
                    for role in PBR_CORE_MAPS:
                        member = tf.getmember(f"{role}.png")
                        if not member.isfile() or member.size > MAX_PNG_FILE_BYTES:
                            raise AssetValidationError(f"Invalid Colab archive member {role}.png (size={member.size})")
                        fh = tf.extractfile(member)
                        if fh is None:
                            raise AssetValidationError(f"Failed reading {role}.png from Colab archive")
                        data = fh.read(MAX_PNG_FILE_BYTES + 1)
                        if len(data) > MAX_PNG_FILE_BYTES:
                            raise AssetValidationError(f"Colab archive member {role}.png exceeded size cap")
                        out_bytes[role] = data
            except (tarfile.TarError, EOFError, OSError) as exc:
                raise AssetValidationError(f"Invalid uncompressed Colab archive: {exc}") from exc
            return out_bytes

    def _infer_batch_via_colab(
        self,
        preps: list[dict[str, Any]],
        *,
        timeout_sec: float,
    ) -> list[dict[str, bytes]]:
        """Run multiple materials sequentially in ONE warm Colab GPU session (1 cold start total)."""
        colab_exe = shutil.which(self.colab_bin) if not os.path.isabs(self.colab_bin) else self.colab_bin
        if not colab_exe or not os.path.isfile(colab_exe):
            raise ProviderUnavailableError(f"Colab CLI binary not found: {self.colab_bin!r}")

        env = self._colab_env()
        session_name = f"fw-tatami-batch-{uuid.uuid4().hex[:8]}"
        job_specs: list[dict[str, Any]] = []
        staged_payloads: list[tuple[str, bytes]] = []
        for idx, prep in enumerate(preps):
            item: PBRBatchItem = prep["item"]
            jkey = f"j{idx:04d}"
            remote_input_name = f"fw_{jkey}_{prep['input_sha'][:16]}_{uuid.uuid4().hex[:6]}{prep['in_path'].suffix.lower()}"
            wf = build_comfy_tatami_workflow(
                remote_input_name,
                f"{prep['eff_stem']}_{prep['input_sha'][:8]}",
                tile_x=item.tile_x,
                tile_y=item.tile_y,
                inference_size=prep["inference_wh"],
                seed=prep["eff_seed"],
            )
            job_specs.append({"key": jkey, "remote_input_name": remote_input_name, "workflow": wf})
            staged_payloads.append((remote_input_name, prep["input_bytes"]))

        # Include generous cold-start allowance (pip + 27.74 GiB HF download + 180s server boot) plus per-job budget.
        total_exec_timeout = max(300.0 + 60.0 * len(preps), max(60.0, float(timeout_sec)) * max(1, len(preps)))
        with tempfile.TemporaryDirectory(prefix="fw_tatami_colab_batch_") as tmp:
            tmp_dir = pathlib.Path(tmp)
            cfg_path = self.colab_config if self.colab_config is not None else (tmp_dir / "sessions.json")
            base_cmd = [colab_exe, "--config", str(cfg_path)]

            def _run_colab(args: list[str], *, t_sec: float) -> tuple[int, str, str]:
                return run_subprocess_bounded([*base_cmd, *args], env=env, cwd=tmp_dir, timeout=t_sec)

            remote_script = tmp_dir / "run_remote_batch.py"
            remote_script.write_text(
                self._build_remote_colab_batch_script(job_specs, timeout_sec),
                encoding="utf-8",
            )
            for rname, rbytes in staged_payloads:
                (tmp_dir / rname).write_bytes(rbytes)

            stop_needed = False
            stop_err: str | None = None
            primary_err: BaseException | None = None
            local_tar = tmp_dir / "fw_pbr_batch_out.tar"
            try:
                stop_needed = True
                rc, _out, err = _run_colab(["new", "-s", session_name, "--gpu", self.colab_gpu], t_sec=COLAB_NEW_TIMEOUT_SEC)
                if rc != 0:
                    raise ProviderUnavailableError(f"colab new failed (rc={rc}): {redact_secrets(err.strip())}")
                for rname, _rbytes in staged_payloads:
                    rc, _out, err = _run_colab(
                        ["upload", "-s", session_name, str(tmp_dir / rname), f"/content/{rname}"], t_sec=120.0
                    )
                    if rc != 0:
                        raise ProviderUnavailableError(f"colab upload failed (rc={rc}): {redact_secrets(err.strip())}")
                rc, _out, err = _run_colab(
                    ["exec", "-s", session_name, "--timeout", str(int(total_exec_timeout)), "-f", str(remote_script)],
                    t_sec=total_exec_timeout + 120.0,
                )
                if rc != 0:
                    raise ProviderUnavailableError(f"colab exec failed (rc={rc}): {redact_secrets(err.strip())}")
                rc, _out, err = _run_colab(
                    ["download", "-s", session_name, "/content/fw_pbr_batch_out.tar", str(local_tar)],
                    t_sec=max(180.0, 60.0 * len(preps)),
                )
                if rc != 0 or not local_tar.is_file():
                    raise ProviderUnavailableError(f"colab download failed (rc={rc}): {redact_secrets(err.strip())}")
            except BaseException as exc:
                primary_err = exc
                raise
            finally:
                if stop_needed:
                    stopped = False
                    last_stop_msg = ""
                    for _attempt in range(2):
                        try:
                            s_rc, _so, s_err = _run_colab(["stop", "-s", session_name], t_sec=60.0)
                            if s_rc == 0:
                                stopped = True
                                break
                            last_stop_msg = f"rc={s_rc}: {redact_secrets(s_err.strip())}"
                        except BaseException as s_exc:
                            last_stop_msg = redact_secrets(str(s_exc))
                    if not stopped:
                        preserved_cfg: pathlib.Path | None = None
                        if self.colab_config is not None:
                            preserved_cfg = self.colab_config
                        elif cfg_path.is_file():
                            try:
                                recovery_dir = pathlib.Path(tempfile.mkdtemp(prefix="fw-tatami-orphan-"))
                                os.chmod(recovery_dir, 0o700)
                                cand_cfg = recovery_dir / f"{session_name}.sessions.json"
                                shutil.copy2(cfg_path, cand_cfg)
                                os.chmod(cand_cfg, 0o600)
                                preserved_cfg = cand_cfg
                            except Exception:
                                preserved_cfg = None
                        if preserved_cfg is not None:
                            stop_err = (
                                f"Failed to stop Colab session {session_name!r} ({last_stop_msg}); "
                                f"cleanup manually with: {colab_exe} --config {preserved_cfg} stop -s {session_name}"
                            )
                        else:
                            stop_err = (
                                f"Failed to stop Colab session {session_name!r} ({last_stop_msg}); "
                                f"no local sessions.json preserved — verify via `{colab_exe} sessions` and stop manually"
                            )
                        try:
                            sys.stderr.write(f"CLEANUP_WARNING: {stop_err}\n")
                            sys.stderr.flush()
                        except Exception:
                            pass
                        self.machine_left_running = stop_err
                        if hasattr(primary_err, "add_note"):
                            primary_err.add_note(f"CLEANUP_WARNING: {stop_err}")
                        if isinstance(primary_err, ProviderUnavailableError) and primary_err.args:
                            primary_err.args = (f"{primary_err.args[0]} | CLEANUP_WARNING: {stop_err}",)

            allowed_names = {f"{js['key']}/{role}.png" for js in job_specs for role in PBR_CORE_MAPS}
            seen_names: set[str] = set()
            per_job: list[dict[str, bytes]] = []
            try:
                with tarfile.open(local_tar, "r:") as tf:
                    members = tf.getmembers()
                    for m in members:
                        if m.issym() or m.islnk() or not m.isfile():
                            raise AssetValidationError(f"Hostile non-regular Colab batch member rejected: {m.name!r}")
                        if m.name.startswith("/") or ".." in pathlib.PurePosixPath(m.name).parts or m.name not in allowed_names:
                            raise AssetValidationError(f"Unexpected or unsafe Colab batch member rejected: {m.name!r}")
                        if m.name in seen_names:
                            raise AssetValidationError(f"Duplicate Colab batch archive member rejected: {m.name!r}")
                        seen_names.add(m.name)
                    if seen_names != allowed_names or len(members) != len(allowed_names):
                        raise AssetValidationError(f"Colab batch archive member mismatch: got {len(seen_names)}/{len(allowed_names)}")
                    for js in job_specs:
                        jkey = js["key"]
                        out_bytes: dict[str, bytes] = {}
                        for role in PBR_CORE_MAPS:
                            mname = f"{jkey}/{role}.png"
                            member = tf.getmember(mname)
                            if not member.isfile() or member.size > MAX_PNG_FILE_BYTES:
                                raise AssetValidationError(f"Invalid Colab batch member {mname} (size={member.size})")
                            fh = tf.extractfile(member)
                            if fh is None:
                                raise AssetValidationError(f"Failed reading {mname} from Colab batch archive")
                            data = fh.read(MAX_PNG_FILE_BYTES + 1)
                            if len(data) > MAX_PNG_FILE_BYTES:
                                raise AssetValidationError(f"Colab batch member {mname} exceeded size cap")
                            out_bytes[role] = data
                        per_job.append(out_bytes)
            except (tarfile.TarError, EOFError, OSError) as exc:
                raise AssetValidationError(f"Invalid uncompressed Colab batch archive: {exc}") from exc
            return per_job

    def generate_pbr_batch(
        self,
        items: Sequence[PBRBatchItem],
        *,
        dry_run: bool = False,
    ) -> list[PBRMaterialResult]:
        """Resolve cached materials first, then run ALL unique uncached materials in ONE warm Colab session."""
        if not items:
            return []
        eff = self._effective_backend()
        if eff != "colab_cli" or dry_run:
            return super().generate_pbr_batch(items, dry_run=dry_run)

        offline_active = self.force_offline or self.budget.config.offline_only or is_offline_env()
        if offline_active and not getattr(self.embedder, "supports_offline", False):
            raise OfflineOnlyError(
                f"{self.provider_id} embedder {getattr(self.embedder, 'provider_id', type(self.embedder).__name__)} "
                f"blocked: offline_only / FLINTWAKE_FORGE_OFFLINE is enabled"
            )

        preps = [self._prepare_pbr_request(it) for it in items]
        self._preflight_batch_collisions(preps)

        results: list[PBRMaterialResult | None] = [None] * len(preps)
        uncached_idxs: list[int] = []
        uncached_preps: list[dict[str, Any]] = []
        # Acquire ALL batch set-level & companion EXR locks in canonical sorted order (deduped by realpath,
        # rejecting symlink lock keys) to prevent deadlocks and rollback clobbers (do NOT pre-lock per-PNG
        # `dest_paths`, because `publish_asset_and_sidecar()` acquires non-reentrant `asset_lock(dest)` internally!).
        lock_entries = self._collect_sorted_lock_targets(preps)

        held_locks: set[str] = set()
        with ExitStack() as stack:
            for lk, lp, lr in lock_entries:
                stack.enter_context(asset_lock(lp, project_root=lr))
                held_locks.add(lk)

            for idx, prep in enumerate(preps):
                cached = self._try_resolve_cached_result(prep, held_locks=held_locks)
                if cached is not None:
                    results[idx] = cached
                else:
                    uncached_idxs.append(idx)
                    uncached_preps.append(prep)

            if uncached_preps:
                if offline_active:
                    raise OfflineOnlyError(f"{self.provider_id} blocked: offline_only / FLINTWAKE_FORGE_OFFLINE is enabled")
                # Intra-batch dedup: upload & infer identical uncached jobs ONCE in the warm Colab session.
                unique_preps: list[dict[str, Any]] = []
                key_to_uidx: dict[tuple[Any, ...], int] = {}
                prep_to_uidx: list[int] = []
                for prep in uncached_preps:
                    it: PBRBatchItem = prep["item"]
                    ikey = (prep["input_sha"], bool(it.tile_x), bool(it.tile_y), prep["inference_wh"], prep["eff_seed"])
                    if ikey not in key_to_uidx:
                        key_to_uidx[ikey] = len(unique_preps)
                        unique_preps.append(prep)
                    prep_to_uidx.append(key_to_uidx[ikey])

                batch_timeout = max(float(p["item"].timeout_sec) for p in unique_preps)
                res = self.budget.reserve(
                    self.provider_id,
                    f"pbr:colab_cli_batch:{len(unique_preps)}",
                    0.0,
                    is_paid_api=False,
                    is_external_cli=True,
                )
                try:
                    raw_unique = self._infer_batch_via_colab(unique_preps, timeout_sec=batch_timeout)
                    self.budget.reconcile(res, actual_usd=0.0, failed=False)
                except BaseException:
                    self.budget.reconcile(res, actual_usd=0.0, failed=True)
                    raise
                for idx, prep, uidx in zip(uncached_idxs, uncached_preps, prep_to_uidx):
                    results[idx] = self._finalize_and_publish_pbr_set(prep, raw_unique[uidx], "colab_cli")

        return [r for r in results if r is not None]

    def _infer_raw_maps(
        self,
        input_path: pathlib.Path,
        input_bytes: bytes,
        input_sha256: str,
        stem: str,
        *,
        tile_x: bool,
        tile_y: bool,
        timeout_sec: float,
        supersample_to_1k: bool = False,
        seed: int | None = None,
    ) -> tuple[dict[str, bytes], str]:
        eff = self._effective_backend()
        res = self.budget.reserve(
            self.provider_id,
            f"pbr:{eff}",
            0.0,
            is_paid_api=False,
            is_external_cli=True,
        )
        try:
            if eff == "comfyui_http":
                maps = self._infer_via_http(
                    input_path,
                    input_bytes,
                    input_sha256,
                    stem,
                    tile_x=tile_x,
                    tile_y=tile_y,
                    timeout_sec=timeout_sec,
                    supersample_to_1k=supersample_to_1k,
                    seed=seed,
                )
            else:
                maps = self._infer_via_colab(
                    input_path,
                    input_bytes,
                    input_sha256,
                    stem,
                    tile_x=tile_x,
                    tile_y=tile_y,
                    timeout_sec=timeout_sec,
                    supersample_to_1k=supersample_to_1k,
                    seed=seed,
                )
            self.budget.reconcile(res, actual_usd=0.0, failed=False)
            return maps, eff
        except BaseException:
            self.budget.reconcile(res, actual_usd=0.0, failed=True)
            raise


# ---------------------------------------------------------------------------
# Deterministic Zero-Network OfflineMockPBRProvider (CI & offline verification)
# ---------------------------------------------------------------------------

class OfflineMockPBRProvider(PBRProvider):
    """Pure-stdlib deterministic PBR map synthesizer for zero-network/zero-key CI."""

    provider_id = "offline_mock_pbr"
    default_model = "deterministic-pbr-v1"
    tier = 2
    license = "MIT"
    weights_license = "none (deterministic procedural stdlib synthesizer)"
    attribution = "Flintwake Forge OfflineMockPBRProvider (deterministic stdlib synthesizer, MIT)"
    prompt_prefix = "offline_mock_pbr"
    default_tags = ("pbr", "offline_mock")
    supports_offline = True

    def __init__(
        self,
        *,
        output_size: int = 64,
        simulate_source_y: str = TATAMI_EMPIRICAL_SOURCE_Y,
        budget: BudgetLedger | None = None,
        embedder: EmbeddingProvider | None = None,
        force_offline: bool = False,
    ) -> None:
        super().__init__(budget=budget, embedder=embedder, force_offline=force_offline)
        if output_size < 16 or output_size > 512:
            raise ValueError("OfflineMockPBRProvider output_size must be in [16, 512]")
        if simulate_source_y not in ALLOWED_Y_CONVENTIONS:
            raise ValueError(f"Invalid simulate_source_y={simulate_source_y!r}")
        self.output_size = int(output_size)
        self.simulate_source_y = simulate_source_y

    def _fingerprint_extra_options(
        self,
        *,
        tile_x: bool,
        tile_y: bool,
        supersample_to_1k: bool = False,
        inference_wh: tuple[int, int] | None = None,
        seed: int | None = None,
    ) -> dict[str, Any]:
        return {
            "output_size": self.output_size,
            "simulate_source_y": self.simulate_source_y,
        }

    def _provider_parameters(self) -> dict[str, Any]:
        return {
            "synthetic_mock": True,
            "output_size": self.output_size,
            "simulate_source_y": self.simulate_source_y,
        }

    def _infer_raw_maps(
        self,
        input_path: pathlib.Path,
        input_bytes: bytes,
        input_sha256: str,
        stem: str,
        *,
        tile_x: bool,
        tile_y: bool,
        timeout_sec: float,
        supersample_to_1k: bool = False,
        seed: int | None = None,
    ) -> tuple[dict[str, bytes], str]:
        eff_seed = _validate_seed(seed)
        if eff_seed is not None:
            digest = hashlib.sha256(f"{input_sha256}:seed={eff_seed}".encode("ascii")).digest()
        else:
            digest = bytes.fromhex(input_sha256)
        w = h = self.output_size
        phase_x = (digest[0] / 255.0) * 2.0 * math.pi
        phase_y = (digest[1] / 255.0) * 2.0 * math.pi
        freq_x = 2.0 if tile_x else 2.35
        freq_y = 2.0 if tile_y else 2.45
        base_r = 90 + (digest[2] % 70)
        base_g = 85 + (digest[3] % 70)
        base_b = 80 + (digest[4] % 70)

        hf: list[float] = [0.0] * (w * h)
        for y in range(h):
            v = (y / float(h)) * 2.0 * math.pi
            for x in range(w):
                u = (x / float(w)) * 2.0 * math.pi
                z = (
                    0.50
                    + 0.28 * math.sin(freq_x * u + phase_x) * math.cos(freq_y * v + phase_y)
                    + 0.14 * math.cos((freq_x + 1.0) * u - freq_y * v)
                    + 0.06 * math.sin(2.0 * freq_x * u + 2.0 * freq_y * v)
                )
                hf[y * w + x] = max(0.0, min(1.0, z))

        height_u16 = [int(round(v * 65535.0)) for v in hf]
        bc_rgb = bytearray(w * h * 3)
        nrm_rgb = bytearray(w * h * 3)
        rough_g = bytearray(w * h)
        ao_g = bytearray(w * h)

        y_sign = 1.0 if self.simulate_source_y == "up" else -1.0
        for y in range(h):
            ym = (y - 1) % h if tile_y else max(0, y - 1)
            yp = (y + 1) % h if tile_y else min(h - 1, y + 1)
            for x in range(w):
                xm = (x - 1) % w if tile_x else max(0, x - 1)
                xp = (x + 1) % w if tile_x else min(w - 1, x + 1)
                idx = y * w + x
                hv = hf[idx]
                dh_dx = (hf[y * w + xp] - hf[y * w + xm]) * 0.5
                dh_dy = (hf[yp * w + x] - hf[ym * w + x]) * 0.5
                nx = -dh_dx * 6.0
                ny = y_sign * dh_dy * 6.0
                nz = 1.0
                inv = 1.0 / math.sqrt(nx * nx + ny * ny + nz * nz)
                nrm_rgb[idx * 3] = max(0, min(255, int(round((nx * inv * 0.5 + 0.5) * 255.0))))
                nrm_rgb[idx * 3 + 1] = max(0, min(255, int(round((ny * inv * 0.5 + 0.5) * 255.0))))
                nrm_rgb[idx * 3 + 2] = max(0, min(255, int(round((nz * inv * 0.5 + 0.5) * 255.0))))

                delta = int(round((hv - 0.5) * 40.0))
                bc_rgb[idx * 3] = max(0, min(255, base_r + delta))
                bc_rgb[idx * 3 + 1] = max(0, min(255, base_g + delta))
                bc_rgb[idx * 3 + 2] = max(0, min(255, base_b + delta))

                rough_g[idx] = max(140, min(240, int(round(190.0 + (0.5 - hv) * 44.0))))
                ao_g[idx] = max(120, min(255, int(round(165.0 + hv * 85.0))))

        return (
            {
                "basecolor": encode_png_rgb8(w, h, bytes(bc_rgb)),
                "normal": encode_png_rgb8(w, h, bytes(nrm_rgb)),
                "height": encode_png_gray16(w, h, height_u16),
                "roughness": encode_png_gray8(w, h, bytes(rough_g)),
                "ao": encode_png_gray8(w, h, bytes(ao_g)),
            },
            "offline_mock",
        )


def create_pbr_provider(
    name: str = "auto",
    *,
    offline: bool = False,
    endpoint: str | None = None,
    backend: str = "auto",
    colab_bin: str = "colab",
    colab_gpu: str = "L4",
    colab_config: pathlib.Path | None = None,
    hf_revision: str = TATAMI_HF_REVISION,
    model_weights_rev: str | None = None,
    allow_insecure_http: bool = False,
    budget: BudgetLedger | None = None,
    embedder: EmbeddingProvider | None = None,
    preserve_explicit: bool = False,
) -> PBRProvider:
    """Factory returning the requested swappable PBRProvider (never silently downgrades explicit providers)."""
    key = name.strip().lower()
    eff_rev = (model_weights_rev if model_weights_rev is not None else hf_revision)
    if key in _KNOWN_OFFLINE_NAMES:
        return OfflineMockPBRProvider(
            budget=budget,
            embedder=embedder,
            force_offline=bool(offline) or (key == "offline"),
        )
    if key in _KNOWN_AUTO_NAMES:
        if offline or is_offline_env():
            return OfflineMockPBRProvider(budget=budget, embedder=embedder, force_offline=True)
        return ComfyTatamiPBRProvider(
            endpoint=endpoint,
            backend=backend,
            colab_bin=colab_bin,
            colab_gpu=colab_gpu,
            colab_config=colab_config,
            hf_revision=eff_rev,
            allow_insecure_http=allow_insecure_http,
            budget=budget,
            embedder=embedder,
        )
    if key in _KNOWN_TATAMI_NAMES:
        return ComfyTatamiPBRProvider(
            endpoint=endpoint,
            backend=backend,
            colab_bin=colab_bin,
            colab_gpu=colab_gpu,
            colab_config=colab_config,
            hf_revision=eff_rev,
            allow_insecure_http=allow_insecure_http,
            budget=budget,
            embedder=embedder,
            force_offline=bool(offline),
        )
    raise ValueError(f"Unknown PBR provider: {name!r}")
