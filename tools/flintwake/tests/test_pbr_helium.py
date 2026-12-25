"""Comprehensive pytest suite for Flintwake Forge PBR upgrades & repo hygiene.

Zero external dependencies required for core assertions (pure-stdlib OpenEXR
verification runs unconditionally; cross-checks against the C++ OpenEXR binding
when available on the host without skipping any test).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import pathlib
import sqlite3
import struct
import subprocess
import sys
import tarfile
import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import tools.flintwake.check_hygiene as hygiene_mod
from tools.flintwake.forge.provenance import read_provenance, verify_directory_provenance
from tools.flintwake.forge.providers import (
    AssetValidationError,
    BudgetConfig,
    BudgetLedger,
    ProviderUnavailableError,
)
import tools.flintwake.forge.providers.pbr as pbr_mod
from tools.flintwake.forge.providers.pbr import (
    ComfyTatamiPBRProvider,
    MATERIAL_ROUGHNESS_PRESETS,
    OfflineMockPBRProvider,
    PBRBatchItem,
    build_comfy_tatami_workflow,
    compute_border_delta_metrics,
    detrend_basecolor_png,
    detrend_height_16bit_png,
    downsample_png_to_1k,
    encode_exr_gray,
    encode_exr_height_from_png,
    encode_png_gray8,
    encode_png_rgb8,
    remap_roughness_for_material_class,
    validate_height_map_16bit,
    validate_normal_map,
    validate_orm_map,
)
from tools.flintwake.forge.providers.visual import decode_png, encode_png_gray16


def _parse_exr_single_channel(data: bytes) -> dict:
    """Pure-stdlib parser for uncompressed single-channel OpenEXR 2.0 scanline files."""
    assert len(data) >= 8
    magic, version = struct.unpack_from("<II", data, 0)
    assert magic == 20000630, f"bad EXR magic: {magic}"
    assert version == 2, f"unexpected EXR version: {version}"
    pos = 8
    attrs: dict[str, tuple[str, bytes]] = {}
    while True:
        end_name = data.index(b"\x00", pos)
        name = data[pos:end_name].decode("ascii")
        pos = end_name + 1
        if name == "":
            break
        end_type = data.index(b"\x00", pos)
        atype = data[pos:end_type].decode("ascii")
        pos = end_type + 1
        (size,) = struct.unpack_from("<I", data, pos)
        pos += 4
        attrs[name] = (atype, data[pos : pos + size])
        pos += size

    dw = struct.unpack("<iiii", attrs["dataWindow"][1])
    w = dw[2] - dw[0] + 1
    h = dw[3] - dw[1] + 1
    assert attrs["compression"][1] == b"\x00"
    ch_raw = attrs["channels"][1]
    ch_end = ch_raw.index(b"\x00")
    ch_name = ch_raw[:ch_end].decode("ascii")
    ptype, plinear = struct.unpack_from("<iB", ch_raw, ch_end + 1)
    assert ch_raw[-1:] == b"\x00"

    offsets = struct.unpack_from(f"<{h}Q", data, pos)
    fmt_char = "f" if ptype == 2 else "e"
    bpp = 4 if ptype == 2 else 2
    pixels: list[float] = []
    for y_expected, off in enumerate(offsets):
        y, psize = struct.unpack_from("<ii", data, off)
        assert y == y_expected
        assert psize == w * bpp
        pixels.extend(struct.unpack_from(f"<{w}{fmt_char}", data, off + 8))
    return {
        "width": w,
        "height": h,
        "channel": ch_name,
        "pixel_type": ptype,
        "pLinear": plinear,
        "pixels": pixels,
    }


def _make_dome_pair(size: int = 64, *, droop: float = 0.0) -> tuple[bytes, bytes, bytes]:
    """Return (basecolor_png, height_u16_png, gl_normal_png) with optional border droop."""
    bc = bytearray(size * size * 3)
    nrm = bytearray(size * size * 3)
    h_u16 = [0] * (size * size)
    band = max(1, min(12, size // 8))
    for y in range(size):
        v = (y / float(size)) * 2.0 * math.pi
        dy = min(y, size - 1 - y)
        for x in range(size):
            u = (x / float(size)) * 2.0 * math.pi
            dx = min(x, size - 1 - x)
            d = min(dx, dy)
            edge_w = 0.5 * (1.0 + math.cos(math.pi * d / float(band * 1.5))) if d < band * 1.5 else 0.0
            z = 0.55 + 0.25 * math.sin(2.0 * u) * math.cos(2.0 * v) - droop * edge_w
            z = max(0.0, min(1.0, z))
            idx = y * size + x
            h_u16[idx] = int(round(z * 65535.0))
            dh_dx = 0.25 * 2.0 * math.cos(2.0 * u) * math.cos(2.0 * v) * (2.0 * math.pi / size)
            dh_dy = -0.25 * 2.0 * math.sin(2.0 * u) * math.sin(2.0 * v) * (2.0 * math.pi / size)
            nx, ny, nz = -dh_dx * 8.0, dh_dy * 8.0, 1.0
            inv = 1.0 / math.sqrt(nx * nx + ny * ny + nz * nz)
            nrm[idx * 3] = max(0, min(255, int(round((nx * inv * 0.5 + 0.5) * 255.0))))
            nrm[idx * 3 + 1] = max(0, min(255, int(round((ny * inv * 0.5 + 0.5) * 255.0))))
            nrm[idx * 3 + 2] = max(0, min(255, int(round((nz * inv * 0.5 + 0.5) * 255.0))))
            lum = max(0.05, min(0.95, 0.50 + 0.10 * math.sin(2.0 * u) - droop * edge_w))
            s = int(round((lum ** (1.0 / 2.2)) * 255.0))
            bc[idx * 3] = max(0, min(255, s))
            bc[idx * 3 + 1] = max(0, min(255, s - 6))
            bc[idx * 3 + 2] = max(0, min(255, s - 12))
    return encode_png_rgb8(size, size, bytes(bc)), encode_png_gray16(size, size, h_u16), encode_png_rgb8(size, size, bytes(nrm))


def test_exr_lossless_roundtrip_and_godot_r_channel(tmp_path: pathlib.Path) -> None:
    """EXR writer uses channel 'R' (FORMAT_RF), preserves >16k distinct uint16 levels bit-exact, and decodes via OpenEXR."""
    w, h = 192, 96  # 18,432 distinct uint16 values!
    raw_u16 = [(i * 3) + 17 for i in range(w * h)]
    assert max(raw_u16) < 65535 and len(set(raw_u16)) == 18432
    h_png = encode_png_gray16(w, h, raw_u16)

    exr_bytes, meta = encode_exr_height_from_png(h_png, pixel_type="float32")
    assert meta["channel"] == "R"
    assert meta["pixel_type"] == "float32"
    assert meta["distinct_u16_levels"] == 18432

    parsed = _parse_exr_single_channel(exr_bytes)
    assert parsed["width"] == w and parsed["height"] == h
    assert parsed["channel"] == "R" and parsed["pixel_type"] == 2 and parsed["pLinear"] == 1
    roundtrip_u16 = [int(round(v * 65535.0)) for v in parsed["pixels"]]
    assert roundtrip_u16 == raw_u16
    assert len(set(roundtrip_u16)) == 18432

    # Optional OpenEXR C++ library cross-check (without skipping if absent).
    try:
        import OpenEXR  # type: ignore[import-not-found]
        import Imath  # type: ignore[import-not-found]
    except ImportError:
        OpenEXR = None
        Imath = None
    if OpenEXR is not None and Imath is not None:
        exr_file = tmp_path / "height_r32f.exr"
        exr_file.write_bytes(exr_bytes)
        inp = OpenEXR.InputFile(str(exr_file))
        hdr = inp.header()
        assert list(hdr["channels"].keys()) == ["R"]
        assert hdr["channels"]["R"].type == Imath.PixelType(Imath.PixelType.FLOAT)
        raw_r = inp.channel("R", Imath.PixelType(Imath.PixelType.FLOAT))
        vals = struct.unpack(f"<{w * h}f", raw_r)
        assert [int(round(v * 65535.0)) for v in vals] == raw_u16

    # Optional half-float mode reports honest quantized distinct_exr_values (< source u16 levels).
    half_bytes, half_meta = encode_exr_height_from_png(h_png, pixel_type="half")
    assert half_meta["pixel_type"] == "half" and half_meta["lossless"] is False
    assert half_meta["distinct_exr_values"] < half_meta["distinct_u16_levels"]
    hp = _parse_exr_single_channel(half_bytes)
    assert hp["pixel_type"] == 1 and len(hp["pixels"]) == w * h

    # Fail closed on NaN, bool dims, >65504 half overflow, bad dims, or 8-bit PNG input.
    with pytest.raises(AssetValidationError):
        encode_exr_gray(2, 2, [0.1, float("nan"), 0.2, 0.3])
    with pytest.raises(AssetValidationError):
        encode_exr_gray(True, 2, [0.1, 0.2])  # type: ignore[arg-type]
    with pytest.raises(AssetValidationError):
        encode_exr_gray(1, 1, [70000.0], pixel_type="half")
    with pytest.raises(AssetValidationError):
        encode_exr_height_from_png(encode_png_gray8(8, 8, bytes([128] * 64)))


def test_border_detrending_removes_tatami_droop_and_preserves_clean_tile(tmp_path: pathlib.Path) -> None:
    """Annular border detrend removes -0.055 height & basecolor droop while keeping flat tiles untouched."""
    bc_droop, h_droop, _nrm = _make_dome_pair(128, droop=0.055)
    h_before = compute_border_delta_metrics(h_droop)
    bc_before = compute_border_delta_metrics(bc_droop)
    assert h_before["border_12px_delta"] < -0.025
    assert bc_before["border_12px_delta"] < -0.025

    h_fixed, h_info = detrend_height_16bit_png(h_droop)
    bc_fixed, bc_info = detrend_basecolor_png(bc_droop)
    assert h_info["detrended"] is True and bc_info["detrended"] is True
    assert abs(h_info["after"]["border_12px_delta"]) < 0.015
    assert abs(bc_info["after"]["border_12px_delta"]) < 0.015

    # Ensure 16-bit precision survives detrending (using pytest tmp_path, not hardcoded /tmp).
    tmp_h = tmp_path / "detrend_h16.png"
    tmp_h.write_bytes(h_fixed)
    assert validate_height_map_16bit(tmp_h, require_16bit=True).ok

    # Already-clean periodic tile stays byte-exact (detrended=False).
    bc_clean, h_clean, _ = _make_dome_pair(128, droop=0.0)
    h_same, h_clean_info = detrend_height_16bit_png(h_clean)
    bc_same, bc_clean_info = detrend_basecolor_png(bc_clean)
    assert h_clean_info["detrended"] is False and h_same == h_clean
    assert bc_clean_info["detrended"] is False and bc_same == bc_clean

    # Non-tiling ComfyTatamiPBRProvider defaults detrend_edges=False so centered assets stay untouched.
    tatami = ComfyTatamiPBRProvider(endpoint="http://127.0.0.1:8188")
    in_nt = tmp_path / "centered.png"
    in_nt.write_bytes(bc_droop)
    dry_nt = tatami.generate_pbr_set(
        in_nt, tmp_path / "dry_nt", project_root=tmp_path, tile_x=False, tile_y=False, dry_run=True
    )
    assert dry_nt.detrend_edges is False


def test_quality_gate_warn_and_strict_fail_closed(tmp_path: pathlib.Path) -> None:
    """Quality gate warns by default and fails closed with zero written files when strict_quality_gate=True."""
    proj = tmp_path / "proj"
    in_img = proj / "in.png"
    proj.mkdir()
    bc_droop, h_droop, nrm_gl = _make_dome_pair(96, droop=0.060)
    in_img.write_bytes(bc_droop)
    rough = encode_png_gray8(96, 96, bytes([210 + (i % 7) for i in range(96 * 96)]))
    ao = encode_png_gray8(96, 96, bytes([200 + (i % 15) for i in range(96 * 96)]))

    class _DroopyMock(OfflineMockPBRProvider):
        def _infer_raw_maps(self, *_a, **_kw):
            return {"basecolor": bc_droop, "height": h_droop, "normal": nrm_gl, "roughness": rough, "ao": ao}, "droopy_mock"

    prov = _DroopyMock(output_size=96)
    warn_res = prov.generate_pbr_set(
        in_img,
        proj / "warn_out",
        project_root=proj,
        detrend_edges=False,
        strict_quality_gate=False,
        max_border_delta=0.015,
        min_normal_height_corr=0.50,
    )
    warn_codes = {f["code"] for f in warn_res.quality_findings}
    assert "height_border_droop" in warn_codes and "basecolor_border_droop" in warn_codes
    assert all(f["severity"] == "warning" for f in warn_res.quality_findings)
    assert warn_res.height_exr_path is not None and warn_res.height_exr_path.is_file()

    strict_dir = proj / "strict_out"
    # Strict gate MUST fail closed even on a previously cached warn-mode material!
    with pytest.raises(AssetValidationError, match="strict quality gate"):
        prov.generate_pbr_set(
            in_img,
            strict_dir,
            project_root=proj,
            detrend_edges=False,
            strict_quality_gate=True,
            max_border_delta=0.015,
            min_normal_height_corr=0.50,
        )
    assert not strict_dir.exists() or not list(strict_dir.glob("*"))

    # Strict gate MUST also fail closed on a fresh uncached droopy material!
    strict_fresh_dir = proj / "strict_fresh_out"
    with pytest.raises(AssetValidationError, match="border_12px_delta"):
        prov.generate_pbr_set(
            in_img,
            strict_fresh_dir,
            project_root=proj,
            memory_db_path=proj / ".droopy_fresh.sqlite",
            detrend_edges=False,
            strict_quality_gate=True,
            max_border_delta=0.015,
            min_normal_height_corr=0.50,
        )
    assert not strict_fresh_dir.exists() or not list(strict_fresh_dir.glob("*"))

    # Low normal-height correlation (< 0.50) also trips the strict gate!
    flat_nrm = encode_png_rgb8(96, 96, bytes([128, 128, 255] * (96 * 96)))
    bc_clean, h_clean, _ = _make_dome_pair(96, droop=0.0)

    class _FlatNormalMock(OfflineMockPBRProvider):
        def _infer_raw_maps(self, *_a, **_kw):
            return {"basecolor": bc_clean, "height": h_clean, "normal": flat_nrm, "roughness": rough, "ao": ao}, "flat_nrm_mock"

    with pytest.raises(AssetValidationError, match="correlation"):
        _FlatNormalMock(output_size=96).generate_pbr_set(
            in_img,
            proj / "low_corr_out",
            project_root=proj,
            memory_db_path=proj / ".flat_nrm.sqlite",
            detrend_edges=False,
            strict_quality_gate=True,
            min_normal_height_corr=0.50,
        )
    assert not (proj / "low_corr_out").exists() or not list((proj / "low_corr_out").glob("*"))


def test_material_class_roughness_presets_and_orm_propagation(tmp_path: pathlib.Path) -> None:
    """All 7 presets behave correctly: 'raw' is byte-exact, flat Tatami roughness expands into ORM.g, B==0."""
    expected = {"raw", "canvas", "wood", "granite", "moss", "ash", "painted_metal"}
    assert set(MATERIAL_ROUGHNESS_PRESETS.keys()) == expected

    # Flat Tatami-like matte roughness (std ~ 0.010, ceiling ~ 0.85..0.89).
    flat_vals = bytes(216 + (i % 10) for i in range(64 * 64))
    flat_png = encode_png_gray8(64, 64, flat_vals)
    raw_out, raw_meta = remap_roughness_for_material_class(flat_png, "raw")
    assert raw_out == flat_png and raw_meta["remapped"] is False

    for cls_name, bounds in MATERIAL_ROUGHNESS_PRESETS.items():
        if bounds is None:
            continue
        out_png, meta = remap_roughness_for_material_class(flat_png, cls_name)
        assert meta["remapped"] is True and meta["material_class"] == cls_name
        lo, hi, _g = bounds
        assert meta["out"]["std"] > meta["in"]["std"] * 2.0, (cls_name, meta)
        assert lo - 0.01 <= meta["out"]["p02"] and meta["out"]["p98"] <= hi + 0.01, (cls_name, meta)
        assert len(out_png) > 0

    # Truly constant map maps cleanly to midpoint (zero noise amplification!).
    const_png = encode_png_gray8(32, 32, bytes([220] * 1024))
    c_out, c_meta = remap_roughness_for_material_class(const_png, "granite")
    assert c_meta["out"]["std"] == 0.0 and abs(c_meta["out"]["mean"] - 0.60) < 0.01
    assert len(c_out) > 0

    with pytest.raises(AssetValidationError, match="Unknown material_class"):
        remap_roughness_for_material_class(flat_png, "unobtanium")

    # End-to-end ORM.g propagation + cache invalidation when switching raw -> granite!
    proj = tmp_path / "proj"
    proj.mkdir()
    in_img = proj / "stone.png"
    in_img.write_bytes(encode_png_rgb8(32, 32, bytes([150, 145, 140] * 1024)))
    db = proj / ".mem.sqlite"
    prov = OfflineMockPBRProvider(output_size=32)

    r_raw = prov.generate_pbr_set(in_img, proj / "raw_set", project_root=proj, memory_db_path=db, pack_orm=True, material_class="raw")
    r_gran = prov.generate_pbr_set(in_img, proj / "granite_set", project_root=proj, memory_db_path=db, pack_orm=True, material_class="granite")
    assert not r_raw.cache_hit and not r_gran.cache_hit
    assert r_gran.maps["roughness"].sha256 != r_raw.maps["roughness"].sha256
    assert r_gran.maps["orm"].sha256 != r_raw.maps["orm"].sha256
    assert validate_orm_map(r_gran.maps["orm"].asset_path).ok

    orm_dec = decode_png(r_gran.maps["orm"].asset_path)
    rough_dec = decode_png(r_gran.maps["roughness"].asset_path)
    assert orm_dec["pixels"][1] == rough_dec["pixels"][0]
    assert orm_dec["pixels"][2] == 0
    rec_orm = read_provenance(r_gran.maps["orm"].asset_path)
    assert rec_orm.parameters["material_class"] == "granite"


def test_supersample_2k_to_1k_and_workflow_hook(tmp_path: pathlib.Path) -> None:
    """PBR-aware box & lanczos downsampling keep sRGB gamma, unit normals, and 16-bit height precision."""
    # Workflow hook leaves baseline graph byte-exact with DisableNoise, fails closed on non-None seed
    # (img_to_img_velocity discards noise tensors), and preserves aspect ratio for non-square inputs.
    wf_base = build_comfy_tatami_workflow("in.png", "mat", tile_x=True, tile_y=True)
    assert "98" not in wf_base and wf_base["101"]["inputs"]["pixels"] == ["99", 0]
    assert wf_base["57"] == {"class_type": "DisableNoise", "inputs": {}}
    with pytest.raises(AssetValidationError, match="DisableNoise"):
        build_comfy_tatami_workflow("in.png", "mat", tile_x=True, tile_y=True, seed=77)
    with pytest.raises(AssetValidationError, match="seed must be"):
        pbr_mod._validate_seed(pbr_mod.MAX_SEED_UINT64 + 1)
    # JPEG 0xFF fill bytes before SOF0 and compact 25-byte WebP VP8L header sniff cleanly;
    # malformed SOF segment length < 7 returns None.
    jpeg_hdr = b"\xff\xd8\xff\xff\xff\xc0\x00\x11\x08\x02\x00\x04\x00\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    assert pbr_mod._probe_image_size(jpeg_hdr) == (1024, 512)
    assert pbr_mod._probe_image_size(b"\xff\xd8\xff\xc0\x00\x06\x08\x02\x00\x04\x00\x00") is None
    vp8l_bits = ((128 - 1) & 0x3FFF) | (((64 - 1) & 0x3FFF) << 14)
    webp_vp8l = b"RIFF\x11\x00\x00\x00WEBPVP8L\x05\x00\x00\x00\x2f" + struct.pack("<I", vp8l_bits)
    assert len(webp_vp8l) == 25 and pbr_mod._probe_image_size(webp_vp8l) == (128, 64)
    wf_2k = build_comfy_tatami_workflow("in.png", "mat", tile_x=True, tile_y=True, inference_size=2048)
    assert wf_2k["98"]["class_type"] == "ImageScale" and wf_2k["98"]["inputs"]["width"] == 2048
    assert wf_2k["101"]["inputs"]["pixels"] == ["98", 0]
    assert wf_2k["105"]["inputs"]["pixels"] == ["98", 0]
    assert wf_2k["109"]["inputs"]["pixels"] == ["98", 0]
    rect_png = encode_png_rgb8(1024, 512, bytes([100, 120, 140]) * (1024 * 512))
    assert pbr_mod._compute_supersample_dims(rect_png, target_long=2048) == (2048, 1024)
    # Periodic Lanczos tap wraps across tiling seams instead of clamping.
    taps_wrap = pbr_mod._build_resample_taps(64, 32, "lanczos", tile=True)
    assert any(j >= 60 for j, _w in taps_wrap[0])
    # Skewed roughness continuity check across span == 0.03 (1-LSB p98 bump 187 -> 188 has zero cliff jump!).
    skew_vals_a = bytes([180] * 100 + [187] * 924)
    skew_vals_b = bytes([180] * 100 + [188] * 924)
    _, ma = remap_roughness_for_material_class(encode_png_gray8(32, 32, skew_vals_a), "granite")
    _, mb = remap_roughness_for_material_class(encode_png_gray8(32, 32, skew_vals_b), "granite")
    assert abs(mb["out"]["p50"] - ma["out"]["p50"]) < 0.05, (ma, mb)
    assert abs(mb["out"]["std"] - ma["out"]["std"]) < 0.05, (ma, mb)
    # RGBA premultiplied Lanczos overshoot unpremultiplies by raw alpha before clamping alpha.
    rgba_buf = bytearray(32 * 32 * 4)
    for y in range(32):
        for x in range(32):
            i = (y * 32 + x) * 4
            if x >= 8:
                rgba_buf[i : i + 4] = bytes((180, 100, 60, 255))
            else:
                rgba_buf[i : i + 4] = bytes((0, 0, 0, 0))
    rgba_ds, _ = downsample_png_to_1k(
        pbr_mod.encode_png_rgba(32, 32, bytes(rgba_buf)), target_max_axis=16, method="lanczos", is_srgb=True
    )
    rgba_px = pbr_mod._decode_png_bytes(rgba_ds)["pixels"]
    # Interior opaque pixel right past step edge keeps source hue near (180, 100, 60) without alpha-clamp brightening.
    off_edge = (8 * 16 + 5) * 4
    assert rgba_px[off_edge + 3] == 255 and 165 <= rgba_px[off_edge] <= 195, list(rgba_px[off_edge : off_edge + 4])

    # Checkerboard black/white sRGB average in LINEAR light is ~0.5 -> sRGB ~188 (not naive ~128!).
    w = 64
    rgb = bytearray(w * w * 3)
    nrm = bytearray(w * w * 3)
    h16 = [0] * (w * w)
    for y in range(w):
        for x in range(w):
            i = y * w + x
            hi = 255 if ((x + y) & 1) == 0 else 0
            rgb[i * 3 : i * 3 + 3] = bytes((hi, hi, hi))
            nx = 0.6 if (x & 1) == 0 else -0.6
            ny = 0.2
            nz = math.sqrt(max(0.01, 1.0 - nx * nx - ny * ny))
            nrm[i * 3] = int(round((nx * 0.5 + 0.5) * 255.0))
            nrm[i * 3 + 1] = int(round((ny * 0.5 + 0.5) * 255.0))
            nrm[i * 3 + 2] = int(round((nz * 0.5 + 0.5) * 255.0))
            h16[i] = (i * 15 + 3) % 65535

    bc_ds, m_bc = downsample_png_to_1k(encode_png_rgb8(w, w, bytes(rgb)), target_max_axis=32, method="box", is_srgb=True)
    assert m_bc["downsampled"] is True and m_bc["to"] == [32, 32]
    bc_px = pbr_mod._decode_png_bytes(bc_ds)["pixels"]
    assert 184 <= bc_px[0] <= 192, f"Expected linear-averaged sRGB ~188, got {bc_px[0]}"

    nrm_ds, _ = downsample_png_to_1k(encode_png_rgb8(w, w, bytes(nrm)), target_max_axis=32, method="box", is_normal=True)
    nrm_p = tmp_path / "nrm_ds.png"
    nrm_p.write_bytes(nrm_ds)
    assert validate_normal_map(nrm_p, space="tangent", y_convention="up").ok

    h_ds, _ = downsample_png_to_1k(encode_png_gray16(w, w, h16), target_max_axis=32, method="lanczos", is_height_16bit=True)
    h_p = tmp_path / "h_ds.png"
    h_p.write_bytes(h_ds)
    assert validate_height_map_16bit(h_p, require_16bit=True).ok

    # Real 2K -> 1K box check on fast constant/gradient height verifies target_max_axis=1024 default.
    w2k = 2048
    h2k_path = tmp_path / "grad2k.png"
    row_vals = [int(round(x * 65535.0 / (w2k - 1))) for x in range(w2k)]
    # Test 2048x16 (still triggers 2K -> 1K max axis downsampling cleanly and executes in <10ms!).
    h_strip = encode_png_gray16(2048, 16, row_vals * 16)
    h1k_strip, h1k_meta = downsample_png_to_1k(h_strip, method="box", is_height_16bit=True)
    assert h1k_meta["downsampled"] is True and h1k_meta["from"] == [2048, 16] and h1k_meta["to"] == [1024, 8]
    h2k_path.write_bytes(h1k_strip)
    assert validate_height_map_16bit(h2k_path, require_16bit=True).ok


def test_pinned_provenance_seed_workflow_and_warm_colab_batch(tmp_path: pathlib.Path) -> None:
    """Batching 3 uncached + 1 cached material uses 1 Colab cold start, pins seed/workflow_sha256/rev, and stops safely."""
    proj = tmp_path / "proj"
    proj.mkdir()
    imgs = []
    for idx, tint in enumerate(((150, 120, 110), (90, 130, 80), (110, 110, 135))):
        p = proj / f"mat_{idx}.png"
        p.write_bytes(encode_png_rgb8(32, 32, bytes(list(tint) * 1024)))
        imgs.append(p)
    db = proj / ".batch.sqlite"
    synth = OfflineMockPBRProvider(output_size=32)

    # Pre-seed a fake Colab batch CLI that logs every call & leaks-checks env.
    log_path = tmp_path / "colab_calls.jsonl"
    fake_tar_src = tmp_path / "fake_batch_payload"
    fake_tar_src.mkdir()
    fake_colab = tmp_path / "fake_colab.py"
    fake_colab.write_text(
        f"""#!/usr/bin/env python3
import hashlib, json, os, pathlib, sys, tarfile
args = sys.argv[1:]
# Strip leading --config <path>
if len(args) >= 2 and args[0] == "--config":
    cfg_p = pathlib.Path(args[1])
    cmd_args = args[2:]
else:
    cfg_p = None
    cmd_args = args
rec = {{"cmd": cmd_args, "has_gemini": "GEMINI_API_KEY" in os.environ, "has_openai": "OPENAI_API_KEY" in os.environ}}
with open({str(log_path)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec) + "\\n")
sub = cmd_args[0]
if sub == "new":
    if cfg_p is not None:
        cfg_p.write_text(json.dumps({{"sessions": [cmd_args[2]]}}), encoding="utf-8")
    sys.exit(0)
if sub == "upload":
    sys.exit(0)
if sub == "exec":
    # Create valid batch tar matching job keys extracted from run_remote_batch.py
    script_txt = pathlib.Path(cmd_args[cmd_args.index("-f") + 1]).read_text(encoding="utf-8")
    state_file = pathlib.Path({str(tmp_path / "last_script.txt")!r})
    state_file.write_text(script_txt, encoding="utf-8")
    sys.exit(0)
if sub == "download":
    dst_tar = pathlib.Path(cmd_args[-1])
    script_txt = pathlib.Path({str(tmp_path / "last_script.txt")!r}).read_text(encoding="utf-8")
    import re
    keys = sorted(set(re.findall(r'"key":\\s*"(j\\d{{4}})"', script_txt)))
    src_dir = pathlib.Path({str(fake_tar_src)!r})
    with tarfile.open(dst_tar, "w") as tf:
        for k in keys:
            for role in ("basecolor", "normal", "height", "roughness", "ao"):
                tf.add(src_dir / f"{{role}}.png", arcname=f"{{k}}/{{role}}.png")
    sys.exit(0)
if sub == "stop":
    sys.exit(0)
sys.exit(1)
""",
        encoding="utf-8",
    )
    fake_colab.chmod(0o755)
    raw_maps, _ = synth._infer_raw_maps(imgs[0], imgs[0].read_bytes(), hashlib.sha256(imgs[0].read_bytes()).hexdigest(), "m", tile_x=True, tile_y=True, timeout_sec=30.0)
    for role, data in raw_maps.items():
        (fake_tar_src / f"{role}.png").write_bytes(data)

    prev_off = os.environ.get("FLINTWAKE_FORGE_OFFLINE")
    prev_gem = os.environ.get("GEMINI_API_KEY")
    os.environ["FLINTWAKE_FORGE_OFFLINE"] = "0"
    os.environ["GEMINI_API_KEY"] = "SENTINEL_NEVER_LEAK"
    try:
        budget = BudgetLedger(BudgetConfig(offline_only=False, allow_external_cli=True, max_requests=10))
        prov = ComfyTatamiPBRProvider(
            backend="colab",
            colab_bin=str(fake_colab),
            model_weights_rev="pinned-sha-abc123",
            budget=budget,
        )
        items = [
            PBRBatchItem(
                input_image=imgs[i],
                output_dir=proj / f"out_{i}",
                stem=f"mat_{i}",
                project_root=proj,
                memory_db_path=db,
                pack_orm=True,
                material_class="granite" if i == 1 else "raw",
                detrend_edges=False,
                seed=None,
            )
            for i in range(3)
        ]
        # ComfyTatamiPBRProvider fails closed on non-None seed before cache/dispatch (DisableNoise graph).
        with pytest.raises(AssetValidationError, match="DisableNoise"):
            prov.generate_pbr_batch([PBRBatchItem(**{**items[0].__dict__, "seed": 123})])
        results = prov.generate_pbr_batch(items)
        assert len(results) == 3
        assert all(not r.cache_hit and r.backend == "colab_cli" for r in results)
        for i, r in enumerate(results):
            assert r.seed is None
            assert r.model_weights_rev == "pinned-sha-abc123"
            assert r.workflow_sha256 and len(r.workflow_sha256) == 64
            assert r.height_exr_path is not None and r.height_exr_path.is_file()
            rec = read_provenance(r.maps["height"].asset_path)
            assert rec.seed is None
            assert rec.parameters["model_weights_rev"] == "pinned-sha-abc123"
            assert rec.parameters["workflow_sha256"] == r.workflow_sha256
            assert rec.parameters["height_exr_sha256"] == r.height_exr_sha256
        assert verify_directory_provenance(proj / "out_0", project_root=proj, strict_missing=True)["ok"] is True

        calls = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines()]
        cmds = [c["cmd"][0] for c in calls]
        assert cmds.count("new") == 1
        assert cmds.count("upload") == 3
        assert cmds.count("exec") == 1
        assert cmds.count("download") == 1
        assert cmds.count("stop") == 1
        assert all((not c["has_gemini"]) and (not c["has_openai"]) for c in calls)

        # Re-running same 3 items hits SQLite cache for ALL 3 -> ZERO new Colab calls!
        log_path.write_text("", encoding="utf-8")
        res2 = prov.generate_pbr_batch(items)
        assert all(r.cache_hit for r in res2)
        assert log_path.read_text(encoding="utf-8") == ""

        # Changing ONLY tile_x invalidates cache for item 0 -> runs 1 Colab session with 1 job!
        changed = [PBRBatchItem(**{**items[0].__dict__, "tile_x": False, "detrend_edges": False}), items[1], items[2]]
        res3 = prov.generate_pbr_batch(changed)
        assert not res3[0].cache_hit and res3[1].cache_hit and res3[2].cache_hit
        calls3 = [json.loads(ln)["cmd"][0] for ln in log_path.read_text(encoding="utf-8").splitlines()]
        assert calls3.count("new") == 1 and calls3.count("upload") == 1 and calls3.count("stop") == 1

        # Failed `colab exec` in batch mode STILL calls `colab stop`!
        fail_log = tmp_path / "colab_fail.jsonl"
        fake_fail = tmp_path / "fake_colab_fail.py"
        fake_fail.write_text(
            f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
cmd = args[2:] if len(args) >= 2 and args[0] == "--config" else args
with open({str(fail_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(cmd[0]) + "\\n")
sys.exit(2 if cmd[0] == "exec" else 0)
""",
            encoding="utf-8",
        )
        fake_fail.chmod(0o755)
        prov_fail = ComfyTatamiPBRProvider(backend="colab", colab_bin=str(fake_fail), budget=budget)
        with pytest.raises(ProviderUnavailableError, match="colab exec failed"):
            prov_fail.generate_pbr_batch([PBRBatchItem(**{**items[0].__dict__, "tile_y": False, "detrend_edges": False})])
        fail_cmds = [json.loads(ln) for ln in fail_log.read_text(encoding="utf-8").splitlines()]
        assert "new" in fail_cmds and "exec" in fail_cmds and "stop" in fail_cmds
    finally:
        if prev_off is None:
            os.environ.pop("FLINTWAKE_FORGE_OFFLINE", None)
        else:
            os.environ["FLINTWAKE_FORGE_OFFLINE"] = prev_off
        if prev_gem is None:
            os.environ.pop("GEMINI_API_KEY", None)
        else:
            os.environ["GEMINI_API_KEY"] = prev_gem


@pytest.mark.parametrize("batch", [False, True])
def test_a_slow_refusal_from_colab_is_reported(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, batch: bool) -> None:
    """Colab needed 192 s to answer that no L4 was free. Wait for that answer and pass it on."""
    image = tmp_path / "mat.png"
    image.write_bytes(encode_png_rgb8(32, 32, bytes([90, 130, 80] * 1024)))

    def slow_colab(cmd: list[str], *, timeout: float = 120.0, **_kwargs: object) -> tuple[int, str, str]:
        if "new" not in cmd:
            return 1, "", "Session not found."
        if timeout < 192.0:
            raise ProviderUnavailableError(f"Subprocess timed out after {timeout:.0f}s: colab")
        return 1, "", "Backend returned HTTP 503 while allocating L4."

    monkeypatch.setattr(pbr_mod, "run_subprocess_bounded", slow_colab)
    monkeypatch.setenv("FLINTWAKE_FORGE_OFFLINE", "0")
    budget = BudgetLedger(BudgetConfig(offline_only=False, allow_external_cli=True, max_requests=10))
    prov = ComfyTatamiPBRProvider(backend="colab", colab_bin=sys.executable, budget=budget)
    with pytest.raises(ProviderUnavailableError, match="503 while allocating L4"):
        if batch:
            prov.generate_pbr_batch([PBRBatchItem(input_image=image, output_dir=tmp_path / "out", project_root=tmp_path)])
        else:
            prov.generate_pbr_set(image, tmp_path / "out", project_root=tmp_path)


def test_exr_companion_rollback_on_publish_failure(tmp_path: pathlib.Path) -> None:
    """Mid-set publish failure rolls back companion height.exr alongside PNGs and sidecars."""
    proj = tmp_path / "proj"
    proj.mkdir()
    in_img = proj / "rb.png"
    in_img.write_bytes(encode_png_rgb8(32, 32, bytes([120, 120, 120] * 1024)))
    prov = OfflineMockPBRProvider(output_size=32)
    out_dir = proj / "rb_out"
    db = proj / ".rb.sqlite"

    orig_index = pbr_mod.AssetMemoryIndex.index_asset

    def _boom(*_a, **_kw):
        raise RuntimeError("simulated mid-index failure")

    pbr_mod.AssetMemoryIndex.index_asset = _boom
    try:
        with pytest.raises(RuntimeError, match="simulated mid-index failure"):
            prov.generate_pbr_set(in_img, out_dir, project_root=proj, memory_db_path=db, export_height_exr=True)
    finally:
        pbr_mod.AssetMemoryIndex.index_asset = orig_index
    assert not list(out_dir.glob("*"))


def test_council_p1_regressions_pbr(tmp_path: pathlib.Path) -> None:
    """Covers raw-height validation pre-downsample, cache EXR/ORM metadata, legacy strict gate, tar & batch collisions."""
    proj = tmp_path / "proj"
    proj.mkdir()
    in_img = proj / "src.png"
    bc, h_ok, nrm_gl = _make_dome_pair(64, droop=0.0)
    in_img.write_bytes(bc)
    rough = encode_png_gray8(64, 64, bytes([210 + (i % 9) for i in range(64 * 64)]))
    ao = encode_png_gray8(64, 64, bytes([200 + (i % 15) for i in range(64 * 64)]))

    # 1. Raw faux-16bit height (v * 257) MUST fail BEFORE downsampling/detrending even with supersample_to_1k=True!
    faux_h = encode_png_gray16(64, 64, [((v // 257) * 257) for v in struct.unpack(">4096H", pbr_mod._decode_png_bytes(h_ok)["pixels"])])

    class _FauxHeightMock(OfflineMockPBRProvider):
        def _infer_raw_maps(self, *_a, **_kw):
            return {"basecolor": bc, "height": faux_h, "normal": nrm_gl, "roughness": rough, "ao": ao}, "faux"

    with pytest.raises(AssetValidationError, match="Raw 16-bit height validation failed"):
        _FauxHeightMock(output_size=64).generate_pbr_set(
            in_img, proj / "faux_out", project_root=proj, supersample_to_1k=True, detrend_edges=True
        )

    # 2. Cache-hit precision switch (float32 -> half) updates same-dir provenance; cross-dir clone rewrites height_exr_path;
    #    sqlite_cache_orm_pack preserves seed, material_class, roughness_remap!
    db = proj / ".cache_meta.sqlite"
    mock = OfflineMockPBRProvider(output_size=64)
    r1 = mock.generate_pbr_set(
        in_img, proj / "d1", project_root=proj, memory_db_path=db, pack_orm=False, material_class="granite", seed=42, exr_pixel_type="float32"
    )
    assert r1.maps["height"].asset_path.with_suffix(".exr").is_file()
    r1_half = mock.generate_pbr_set(
        in_img, proj / "d1", project_root=proj, memory_db_path=db, pack_orm=False, material_class="granite", seed=42, exr_pixel_type="half"
    )
    assert r1_half.cache_hit is True
    assert r1_half.maps["height"].validation.metrics["height_exr"]["pixel_type"] == "half"
    rec_h1 = read_provenance(r1_half.maps["height"].asset_path)
    assert rec_h1.parameters["exr_pixel_type"] == "half"
    assert rec_h1.parameters["height_exr_sha256"] == r1_half.height_exr_sha256

    # Same-dir cache EXR switch rolls back EXR bytes + sidecar + DB on index failure!
    exr_p = r1_half.maps["height"].asset_path.with_suffix(".exr")
    half_exr_bytes = exr_p.read_bytes()
    orig_write_prov = pbr_mod.write_provenance

    def _boom_sc(*_a, **_kw):
        raise RuntimeError("simulated sidecar write failure")

    pbr_mod.write_provenance = _boom_sc
    try:
        with pytest.raises(RuntimeError, match="simulated sidecar write failure"):
            mock.generate_pbr_set(
                in_img, proj / "d1", project_root=proj, memory_db_path=db, pack_orm=False, material_class="granite", seed=42, exr_pixel_type="float32"
            )
    finally:
        pbr_mod.write_provenance = orig_write_prov
    assert exr_p.read_bytes() == half_exr_bytes
    assert read_provenance(r1_half.maps["height"].asset_path).parameters["exr_pixel_type"] == "half"

    # Same-dir cache hit with export_height_exr=False strips stale height_exr_* provenance & metrics keys!
    r1_noexr = mock.generate_pbr_set(
        in_img, proj / "d1", project_root=proj, memory_db_path=db, pack_orm=False, material_class="granite", seed=42, export_height_exr=False
    )
    assert r1_noexr.cache_hit is True
    assert "height_exr" not in r1_noexr.maps["height"].validation.metrics
    rec_noexr = read_provenance(r1_noexr.maps["height"].asset_path)
    for stale_k in ("height_exr_path", "height_exr_sha256", "exr_pixel_type"):
        assert stale_k not in rec_noexr.parameters
    assert "height_exr" not in rec_noexr.validation_metrics

    # Postprocess version is baked into generation fingerprint (invalidates pre-v2 cached records).
    assert pbr_mod.PBR_POSTPROCESS_VERSION >= 2
    fp_v = mock.compute_map_fingerprint(
        map_role="height", input_sha256="a" * 64, tile_x=True, tile_y=True, normal_source_y="up", normal_target_y="up"
    )
    orig_ver = pbr_mod.PBR_POSTPROCESS_VERSION
    try:
        pbr_mod.PBR_POSTPROCESS_VERSION = orig_ver + 1
        fp_v_next = mock.compute_map_fingerprint(
            map_role="height", input_sha256="a" * 64, tile_x=True, tile_y=True, normal_source_y="up", normal_target_y="up"
        )
    finally:
        pbr_mod.PBR_POSTPROCESS_VERSION = orig_ver
    assert fp_v != fp_v_next

    # Fresh & cached strict_quality_gate share normal_height_corr_missing check identically.
    missing_findings = mock._evaluate_quality_gate(
        height_border_delta=0.0,
        basecolor_border_delta=0.0,
        normal_corr=None,
        normal_target_y="up",
        max_border_delta=0.015,
        min_normal_height_corr=0.50,
        strict_quality_gate=True,
    )
    assert any(f["code"] == "normal_height_corr_missing" and f["severity"] == "error" for f in missing_findings)

    r_clone = mock.generate_pbr_set(
        in_img, proj / "d2", project_root=proj, memory_db_path=db, pack_orm=True, material_class="granite", seed=42, exr_pixel_type="float32"
    )
    assert r_clone.cache_hit is True and r_clone.backend == "sqlite_cache_orm_pack"
    assert r_clone.maps["height"].validation.metrics["height_exr"]["pixel_type"] == "float32"
    rec_hc = read_provenance(r_clone.maps["height"].asset_path)
    assert rec_hc.parameters["height_exr_path"].startswith("d2/")
    rec_orm = read_provenance(r_clone.maps["orm"].asset_path)
    assert rec_orm.seed == 42 and rec_orm.parameters["material_class"] == "granite"
    assert "roughness_remap" in rec_orm.validation_metrics

    # 3. Legacy cache record missing border_12px_delta still fails strict_quality_gate!
    bc_d, h_d, _ = _make_dome_pair(64, droop=0.060)
    d_in = proj / "droop_legacy.png"
    d_in.write_bytes(bc_d)
    leg_db = proj / ".legacy.sqlite"

    class _DroopMock(OfflineMockPBRProvider):
        def _infer_raw_maps(self, *_a, **_kw):
            return {"basecolor": bc_d, "height": h_d, "normal": nrm_gl, "roughness": rough, "ao": ao}, "droop"

    rl = _DroopMock(output_size=64).generate_pbr_set(d_in, proj / "leg", project_root=proj, memory_db_path=leg_db, detrend_edges=False)
    for role in ("height", "basecolor"):
        p_map = rl.maps[role].asset_path
        rec = read_provenance(p_map)
        rec.validation_metrics.pop("border_12px_delta", None)
        pbr_mod.write_provenance(p_map, rec, project_root=proj)
    with pbr_mod.AssetMemoryIndex(leg_db) as m:
        m.sync_from_provenance(proj / "leg", verify_hashes=True)
    with pytest.raises(AssetValidationError, match="cached material"):
        _DroopMock(output_size=64).generate_pbr_set(
            d_in, proj / "leg_strict", project_root=proj, memory_db_path=leg_db, detrend_edges=False, strict_quality_gate=True
        )

    # 4. Batch cross-item destination collision rejected pre-dispatch on BOTH Colab & non-Colab/mock/dry_run,
    #    symlink lock keys rejected, canonical lock dedup works, single+batch remote scripts clear out_dir/tar,
    #    and seed still varies OfflineMockPBRProvider output.
    prov_b = ComfyTatamiPBRProvider(backend="colab", budget=BudgetLedger(BudgetConfig(offline_only=False, allow_external_cli=True)))
    dup_items = [
        PBRBatchItem(input_image=in_img, output_dir=proj / "same", stem="dup", project_root=proj, memory_db_path=db),
        PBRBatchItem(input_image=d_in, output_dir=proj / "same", stem="dup", project_root=proj, memory_db_path=db),
    ]
    with pytest.raises(AssetValidationError, match="Duplicate batch destination"):
        mock.generate_pbr_batch(dup_items)
    with pytest.raises(AssetValidationError, match="Duplicate batch destination"):
        mock.generate_pbr_batch(dup_items, dry_run=True)
    with pytest.raises(AssetValidationError, match="Duplicate batch destination"):
        ComfyTatamiPBRProvider(endpoint="http://127.0.0.1:8188").generate_pbr_batch(dup_items, dry_run=True)
    # memory_db_path (and file/directory prefix) collisions rejected pre-dispatch!
    db_col_items = [
        PBRBatchItem(input_image=in_img, output_dir=proj / "dbcol", stem="x", project_root=proj, memory_db_path=proj / "dbcol" / "x_height.png"),
    ]
    with pytest.raises(AssetValidationError, match="memory_db_path collision"):
        mock.generate_pbr_batch(db_col_items, dry_run=True)
    dir_col_items = [
        PBRBatchItem(input_image=in_img, output_dir=proj / "pfx", stem="a", project_root=proj, memory_db_path=db),
        PBRBatchItem(input_image=d_in, output_dir=proj / "pfx" / "a_height.png", stem="b", project_root=proj, memory_db_path=db),
    ]
    with pytest.raises(AssetValidationError, match="prefix collision"):
        mock.generate_pbr_batch(dir_col_items, dry_run=True)
    prev_off = os.environ.get("FLINTWAKE_FORGE_OFFLINE")
    os.environ["FLINTWAKE_FORGE_OFFLINE"] = "0"
    try:
        with pytest.raises(AssetValidationError, match="Duplicate batch destination"):
            prov_b.generate_pbr_batch(dup_items)
    finally:
        if prev_off is None:
            os.environ.pop("FLINTWAKE_FORGE_OFFLINE", None)
        else:
            os.environ["FLINTWAKE_FORGE_OFFLINE"] = prev_off
    # Symlink lock key rejected!
    sym_dir = proj / "sym_lock"
    sym_dir.mkdir()
    (sym_dir / ".pbr_set_bad").symlink_to(proj / "d1" / "src_height.png")
    with pytest.raises(AssetValidationError, match="symlink lock key"):
        mock.generate_pbr_set(in_img, sym_dir, stem="bad", project_root=proj, memory_db_path=db)
    batch_script = prov_b._build_remote_colab_batch_script([], 60.0)
    assert "shutil.rmtree(out_root, ignore_errors=True)" in batch_script
    single_script = prov_b._build_remote_colab_script({}, "in.png", 60.0)
    assert "shutil.rmtree(out_dir, ignore_errors=True)" in single_script
    assert "fw_pbr_out.tar" in single_script and "unlink(missing_ok=True)" in single_script

    m_s1, _ = mock._infer_raw_maps(in_img, in_img.read_bytes(), hashlib.sha256(in_img.read_bytes()).hexdigest(), "s", tile_x=True, tile_y=True, timeout_sec=10.0, seed=1)
    m_s2, _ = mock._infer_raw_maps(in_img, in_img.read_bytes(), hashlib.sha256(in_img.read_bytes()).hexdigest(), "s", tile_x=True, tile_y=True, timeout_sec=10.0, seed=2)
    assert m_s1["height"] != m_s2["height"]

    # 5. A compressed archive, and one that holds a name twice, are rejected.
    gz_tar = tmp_path / "bad.tar.gz"
    src_f = tmp_path / "basecolor.png"
    src_f.write_bytes(bc)
    with tarfile.open(gz_tar, "w:gz") as tf:
        tf.add(src_f, arcname="j0000/basecolor.png")
    fake_gz = tmp_path / "fake_gz.py"
    fake_gz.write_text(
        f"#!/usr/bin/env python3\nimport shutil, sys\nif 'download' in sys.argv: shutil.copy2({str(gz_tar)!r}, sys.argv[-1])\nsys.exit(0)\n",
        encoding="utf-8",
    )
    fake_gz.chmod(0o755)
    prov_gz = ComfyTatamiPBRProvider(backend="colab", colab_bin=str(fake_gz), budget=BudgetLedger(BudgetConfig(offline_only=False, allow_external_cli=True)))
    os.environ["FLINTWAKE_FORGE_OFFLINE"] = "0"
    try:
        with pytest.raises(AssetValidationError, match="uncompressed"):
            prov_gz.generate_pbr_batch([PBRBatchItem(input_image=in_img, output_dir=proj / "gz_out", project_root=proj, memory_db_path=proj / ".gz.sqlite", tile_x=False, detrend_edges=False)])
        with tarfile.open(gz_tar, "w:") as tf:
            for role in ("basecolor", "normal", "height", "roughness", "ao", "basecolor"):
                tf.add(src_f, arcname=f"j0000/{role}.png")
        with pytest.raises(AssetValidationError, match="Duplicate Colab batch archive member rejected: 'j0000/basecolor.png'"):
            prov_gz.generate_pbr_batch([PBRBatchItem(input_image=in_img, output_dir=proj / "twice_out", project_root=proj, memory_db_path=proj / ".twice.sqlite", tile_x=False, detrend_edges=False)])
    finally:
        if prev_off is None:
            os.environ.pop("FLINTWAKE_FORGE_OFFLINE", None)
        else:
            os.environ["FLINTWAKE_FORGE_OFFLINE"] = prev_off


def test_check_hygiene_copyleft_a_and_m_and_steam_audio_notices(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """check_hygiene catches copyleft in A/C/T/M/R (incl. Latin-1, wrapped, compound SPDX), handles R renames & full notices."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    gpl_phrase = "GNU " + "General Public " + "License"
    agpl_standalone = "GNU " + "Affero " + "License"
    spdx_compound = "SPDX-License-" + "Identifier: (MIT OR " + "GP" + "L-3.0-only)"
    (repo / "existing.txt").write_text(f"Header mentioning {gpl_phrase} legacy note\n", encoding="utf-8")
    (repo / "clean.txt").write_text("MIT clean file\n", encoding="utf-8")
    (repo / "bare_cr.txt").write_text("clean base\n", encoding="utf-8")
    (repo / "plus_line.txt").write_text("clean base\n", encoding="utf-8")
    (repo / "legacy_rename.txt").write_text(f"Pre-existing {gpl_phrase} reference\n", encoding="utf-8")
    (repo / "COPYRIGHT.txt").write_text("Files: thirdparty/libpng/*\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "tag", "base-tag"], cwd=repo, check=True)

    monkeypatch.setattr(hygiene_mod, "ROOT", repo)

    # Benign edit + rename of file containing legacy phrase must PASS (no false positive on R!).
    (repo / "existing.txt").write_text(
        f"Header mentioning {gpl_phrase} legacy note\nAdded benign MIT line\n", encoding="utf-8"
    )
    subprocess.run(["git", "mv", "legacy_rename.txt", "renamed_legacy.txt"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "benign edit and rename"], cwd=repo, check=True, capture_output=True)
    errs: list[str] = []
    hygiene_mod.check_cleanroom_diff(errs, base_ref="base-tag")
    assert errs == [], errs

    # Adding compound SPDX in M file, CR-split SPDX in M file, `+++` added line in M file,
    # standalone Affero + Latin-1 byte in A file, wrapped GPL in A file, non-.md file in docs/flintwake/,
    # AND symlink LICENSE in thirdparty/lib (must NOT pass ls-tree or substring-match thirdparty/libpng!).
    spdx_plain = "SPDX-License-" + "Identifier: " + "GP" + "L-3.0-only"
    (repo / "clean.txt").write_text(f"MIT clean file\n// {spdx_compound}\n", encoding="utf-8")
    (repo / "existing.txt").write_bytes(
        f"Header mentioning {gpl_phrase} legacy note\nAdded benign MIT line\n".encode("utf-8")
        + b"x\r" + spdx_plain.encode("ascii") + b"\n"
    )
    (repo / "bare_cr.txt").write_bytes(b"clean base\n// MIT\r// " + ("GP" + "L v3").encode("ascii") + b"\n")
    (repo / "plus_line.txt").write_bytes(b"clean base\n++x; " + spdx_plain.encode("ascii") + b"\n")
    (repo / "new_latin1.cpp").write_bytes(b"/* \xa9 2026 " + agpl_standalone.encode("ascii") + b" */\n")
    (repo / "wrapped.cpp").write_text("// " + "GNU Gen" + "eral\n// Pub" + "lic Lic" + "ense v3\n", encoding="utf-8")
    t3_marker = "OpenDLSS-" + "NR"
    (repo / "docs" / "flintwake").mkdir(parents=True)
    (repo / "docs" / "flintwake" / "note.md").write_text(f"Tier-3 doc mentioning {t3_marker} only\n", encoding="utf-8")
    (repo / "docs" / "flintwake" / "leak.py").write_text(f"x = {t3_marker!r}\n", encoding="utf-8")
    (repo / "docs" / "flintwake" / "copyleft.md").write_text(f"Licensed under {gpl_phrase}\n", encoding="utf-8")
    (repo / "thirdparty" / "lib").mkdir(parents=True)
    (repo / "thirdparty" / "lib" / "foo.c").write_text("int x;\n", encoding="utf-8")
    (repo / "thirdparty" / "lib" / "LICENSE").symlink_to("../libpng/LICENSE")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "bad copyleft"], cwd=repo, check=True, capture_output=True)
    errs2: list[str] = []
    hygiene_mod.check_cleanroom_diff(errs2, base_ref="base-tag")
    joined = "\n".join(errs2)
    assert "modified file: clean.txt" in joined, errs2
    assert "modified file: existing.txt" in joined, errs2
    assert "modified file: bare_cr.txt" in joined, errs2
    assert "modified file: plus_line.txt" in joined, errs2
    assert "newly added file: new_latin1.cpp" in joined, errs2
    assert "newly added file: wrapped.cpp" in joined, errs2
    assert "docs/flintwake/leak.py" in joined, errs2
    assert "docs/flintwake/note.md" not in joined, errs2
    assert "newly added file: docs/flintwake/copyleft.md" in joined, errs2
    assert "thirdparty/lib missing non-empty" in joined, errs2
    assert "thirdparty/lib missing attribution entry in COPYRIGHT.txt" in joined, errs2

    # Empty committed 0-byte HEAD:COPYRIGHT.txt MUST still fail attribution checks!
    (repo / "COPYRIGHT.txt").write_bytes(b"")
    subprocess.run(["git", "add", "COPYRIGHT.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "empty copyright"], cwd=repo, check=True, capture_output=True)
    errs_empty_cp: list[str] = []
    hygiene_mod.check_cleanroom_diff(errs_empty_cp, base_ref="base-tag")
    assert any("thirdparty/lib missing attribution entry in COPYRIGHT.txt" in e for e in errs_empty_cp), errs_empty_cp

    # Missing HEAD:COPYRIGHT.txt MUST fail closed even if working tree has COPYRIGHT.txt!
    subprocess.run(["git", "rm", "COPYRIGHT.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "drop copyright"], cwd=repo, check=True, capture_output=True)
    (repo / "COPYRIGHT.txt").write_text("Files: thirdparty/lib/*\n", encoding="utf-8")
    errs_cp: list[str] = []
    hygiene_mod.check_cleanroom_diff(errs_cp, base_ref="base-tag")
    assert any("HEAD:COPYRIGHT.txt" in e for e in errs_cp), errs_cp

    # Non-existent base_ref MUST fail closed (never silently return None!).
    errs_bad_ref: list[str] = []
    hygiene_mod.check_cleanroom_diff(errs_bad_ref, base_ref="nonexistent-ref-xyz")
    assert errs_bad_ref and "failed" in errs_bad_ref[0].lower(), errs_bad_ref

    # Steam Audio notice gate enforces all 10 required files + full NOTICE terms (incl. libmysofa kdtree & speex_resampler).
    addon = tmp_path / "godot-steam-audio"
    addon.mkdir()
    (addon / "LICENSE.steam-audio").write_text("Apache License 2.0\n", encoding="utf-8")
    (addon / "LICENSE.godot-steam-audio").write_text("MIT License\n", encoding="utf-8")
    sa_errs: list[str] = []
    hygiene_mod.check_third_party_notices(sa_errs, steam_audio_dir=addon)
    assert sa_errs and "LICENSE.godot-cpp" in sa_errs[0] and "LICENSE.libmysofa-kdtree" in sa_errs[0] and "LICENSE.libmysofa-speex-resampler" in sa_errs[0]

    for fn in (
        "LICENSE.godot-cpp",
        "LICENSE.libmysofa",
        "LICENSE.libmysofa-kdtree",
        "LICENSE.libmysofa-speex-resampler",
        "LICENSE.pffft",
        "LICENSE.flatbuffers",
        "THIRDPARTY.steam-audio.md",
    ):
        (addon / fn).write_text("License notice body\n", encoding="utf-8")
    (addon / "NOTICE").write_text("incomplete\n", encoding="utf-8")
    sa_inc_errs: list[str] = []
    hygiene_mod.check_third_party_notices(sa_inc_errs, steam_audio_dir=addon)
    assert sa_inc_errs and "CIPIC" in "\n".join(sa_inc_errs) and "kdtree.c" in "\n".join(sa_inc_errs), sa_inc_errs

    (addon / "NOTICE").write_text(
        "ValveSoftware/steam-audio godot-steam-audio godot-cpp libmysofa "
        "kdtree.c John Tsiombikas speex_resampler.c Jean-Marc Valin "
        "PFFFT FFTPACK flatbuffers CIPIC Spherical Harmonics array_math.cpp IPL_SCENETYPE_DEFAULT\n",
        encoding="utf-8",
    )
    sa_ok_errs: list[str] = []
    hygiene_mod.check_third_party_notices(sa_ok_errs, steam_audio_dir=addon)
    assert sa_ok_errs == [], sa_ok_errs
