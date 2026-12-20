"""Closed-loop `MaterialBench` PBR verification harness (offline checks + offscreen Flintwake render).

Generates a minimal self-contained Flintwake Forward+ `MaterialBench` project (UV-safe `PlaneMesh`
tiled slab + flush non-overlapping `PlaneMesh` wet roughness strip + pole-safe cube-sphere
`ArrayMesh`, grazing sun, runtime `Image.load_from_file` binding safe under `--no-write-project`),
runs deterministic per-channel PBR validation (`albedo`, `normal`, `roughness`, `ao`, `height`)
including full OpenEXR 2.0 `"R"` scanline/interval/sampling decoding, optionally launches offscreen
Flintwake with child-only `--isolated-xdg`, and enforces fail-closed QA gating.
"""
from __future__ import annotations

import array
import json
import math
import os
import pathlib
import re
import shutil
import struct
import tempfile
from typing import Any

from .orchestrator import FlintwakeSession, find_editor_binary
from .providers import AssetValidationError, atomic_write_bytes
from .providers.pbr import compute_border_delta_metrics
from .providers.visual import decode_png, validate_normal_map, validate_png_texture
from .qa_gate import HARD_VETO_LINT_CODES, LocalEvidenceBundle, VisualQARouter

REQUIRED_CHANNELS = ("albedo", "normal", "roughness", "ao", "height")
MATERIAL_BENCH_MARKER = ".flintwake_material_bench"
MAX_EXR_FILE_BYTES = 64 * 1024 * 1024
_MANDATORY_EXR_ATTRS = frozenset({
    "channels",
    "compression",
    "dataWindow",
    "displayWindow",
    "lineOrder",
    "pixelAspectRatio",
    "screenWindowCenter",
    "screenWindowWidth",
})
_SAFE_MAT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _is_regular_marker(path: pathlib.Path) -> bool:
    return path.exists() and not path.is_symlink() and path.is_file()


def _validate_material_name(name: str) -> str:
    # Use fullmatch so trailing newline ("stone\n") is strictly rejected!
    if not isinstance(name, str) or not _SAFE_MAT_NAME_RE.fullmatch(name):
        raise AssetValidationError(
            f"Invalid material_name {name!r}; expected ^[A-Za-z0-9][A-Za-z0-9_-]{{0,63}}$"
        )
    return name


def _check_channel_path(raw: str | pathlib.Path, label: str) -> pathlib.Path:
    p = pathlib.Path(raw)
    if p.is_symlink():
        raise AssetValidationError(f"Symlink PBR map rejected for {label}: {p}")
    if not p.is_file():
        raise FileNotFoundError(f"Missing PBR map for {label}: {p}")
    return p.resolve()


def _edge_wrap_luma_diff(png_path: pathlib.Path) -> tuple[float, float]:
    """Compute mean absolute wrap seam delta (left-right, top-bottom) in [0, 1]."""
    dec = decode_png(png_path, decode_pixels=True)
    w, h = int(dec["width"]), int(dec["height"])
    ch, bd = int(dec["channels"]), int(dec["bit_depth"])
    px = dec["pixels"]
    if bd == 16 and ch == 1:
        vals = struct.unpack(f">{w * h}H", px)
        def _px_luma(x: int, y: int) -> float:
            return vals[y * w + x] / 65535.0
    elif bd == 8:
        def _px_luma(x: int, y: int) -> float:
            off = (y * w + x) * ch
            if ch in (1, 2):
                return px[off] / 255.0
            return (0.2126 * px[off] + 0.7152 * px[off + 1] + 0.0722 * px[off + 2]) / 255.0
    else:
        return 0.0, 0.0

    lr = sum(abs(_px_luma(0, y) - _px_luma(w - 1, y)) for y in range(h)) / max(1, h)
    tb = sum(abs(_px_luma(x, 0) - _px_luma(x, h - 1)) for x in range(w)) / max(1, w)
    return round(lr, 6), round(tb, 6)


def _gray_stats(png_path: pathlib.Path) -> dict[str, float]:
    dec = decode_png(png_path, decode_pixels=True)
    w, h = int(dec["width"]), int(dec["height"])
    ch, bd = int(dec["channels"]), int(dec["bit_depth"])
    px = dec["pixels"]
    n = w * h
    if bd == 16 and ch == 1:
        vals = [v / 65535.0 for v in struct.unpack(f">{n}H", px)]
    elif bd == 8 and ch in (1, 2):
        vals = [px[i * ch] / 255.0 for i in range(n)]
    elif bd == 8 and ch in (3, 4):
        vals = [(0.2126 * px[i * ch] + 0.7152 * px[i * ch + 1] + 0.0722 * px[i * ch + 2]) / 255.0 for i in range(n)]
    else:
        raise AssetValidationError(f"Unsupported PNG encoding for channel stats: bd={bd}, ch={ch}")
    mean = sum(vals) / max(1, n)
    var = sum((v - mean) ** 2 for v in vals) / max(1, n)
    return {
        "min": round(min(vals), 5),
        "max": round(max(vals), 5),
        "mean": round(mean, 5),
        "std": round(math.sqrt(max(0.0, var)), 5),
    }


def _read_exr_r_height(exr_path: pathlib.Path) -> tuple[dict[str, Any], array.array]:
    """Validate & decode uncompressed scanline OpenEXR 2.0 single-channel `'R'` height file."""
    if exr_path.stat().st_size > MAX_EXR_FILE_BYTES:
        raise AssetValidationError(f"EXR height file exceeds {MAX_EXR_FILE_BYTES} byte cap: {exr_path}")
    data = exr_path.read_bytes()
    if len(data) < 32:
        raise AssetValidationError(f"EXR height file too small: {exr_path}")
    magic, ver_flags = struct.unpack_from("<II", data, 0)
    if magic != 20000630:
        raise AssetValidationError(f"Invalid EXR magic {magic} in {exr_path}")
    # Only version 2 scanline (reject tiled 0x200, deep 0x800, multipart 0x1000).
    if (ver_flags & 0xFF) != 2 or (ver_flags & ~0xFF) != 0:
        raise AssetValidationError(f"Unsupported EXR version/flags {ver_flags:#x} (scanline v2 required)")
    pos = 8
    seen_attrs: set[str] = set()
    channels: list[tuple[str, int, int, int]] = []
    width = height = 0
    y0 = 0
    compression = -1
    saw_end = False
    while pos < len(data):
        if data[pos] == 0:
            pos += 1
            saw_end = True
            break
        try:
            nul = data.index(0, pos)
        except ValueError as exc:
            raise AssetValidationError(f"Unterminated EXR attribute name in {exr_path}") from exc
        raw_name = data[pos:nul]
        if not raw_name or len(raw_name) > 31:
            raise AssetValidationError(f"Invalid EXR attribute name length {len(raw_name)}")
        name = raw_name.decode("ascii", errors="replace")
        pos = nul + 1
        try:
            nul2 = data.index(0, pos)
        except ValueError as exc:
            raise AssetValidationError(f"Unterminated EXR attribute type for {name!r}") from exc
        raw_type = data[pos:nul2]
        if not raw_type or len(raw_type) > 31:
            raise AssetValidationError(f"Invalid EXR attribute type length {len(raw_type)} for {name!r}")
        atype = raw_type.decode("ascii", errors="replace")
        pos = nul2 + 1
        if pos + 4 > len(data):
            raise AssetValidationError(f"Truncated EXR attribute length for {name!r}")
        alen = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        if pos + alen > len(data):
            raise AssetValidationError(f"Truncated EXR attribute payload for {name!r}")
        payload = data[pos : pos + alen]
        pos += alen
        if name in seen_attrs and name in _MANDATORY_EXR_ATTRS:
            raise AssetValidationError(f"Duplicate EXR header attribute {name!r}")
        seen_attrs.add(name)
        if name == "channels":
            if atype != "chlist":
                raise AssetValidationError(f"EXR channels attr must be chlist, got {atype!r}")
            cp = 0
            saw_ch_end = False
            while cp < len(payload):
                if payload[cp] == 0:
                    saw_ch_end = True
                    if cp != len(payload) - 1:
                        raise AssetValidationError("Trailing bytes after EXR chlist terminator")
                    break
                try:
                    cn = payload.index(0, cp)
                except ValueError as exc:
                    raise AssetValidationError("Unterminated EXR channel name in chlist") from exc
                cname = payload[cp:cn].decode("ascii", errors="replace")
                cp = cn + 1
                if cp + 16 > len(payload):
                    raise AssetValidationError("Truncated EXR channel descriptor")
                ptype, plinear, r0, r1, r2, xsamp, ysamp = struct.unpack_from("<iBBBBii", payload, cp)
                if plinear not in (0, 1) or (r0, r1, r2) != (0, 0, 0):
                    raise AssetValidationError(f"Invalid EXR channel flags/reserved bytes for {cname!r}")
                cp += 16
                channels.append((cname, ptype, xsamp, ysamp))
            if not saw_ch_end:
                raise AssetValidationError("EXR channels chlist missing terminating NUL byte")
        elif name == "compression":
            if atype != "compression" or len(payload) != 1:
                raise AssetValidationError("Malformed EXR compression attribute")
            compression = payload[0]
        elif name == "dataWindow":
            if atype != "box2i" or len(payload) != 16:
                raise AssetValidationError("Malformed EXR dataWindow attribute")
            x0, dw_y0, x1, y1 = struct.unpack("<iiii", payload)
            width, height, y0 = x1 - x0 + 1, y1 - dw_y0 + 1, dw_y0
        elif name == "displayWindow":
            if atype != "box2i" or len(payload) != 16:
                raise AssetValidationError("Malformed EXR displayWindow attribute")
            dx0, dy0, dx1, dy1 = struct.unpack("<iiii", payload)
            if dx1 < dx0 or dy1 < dy0:
                raise AssetValidationError("Invalid EXR displayWindow bounds")
        elif name == "lineOrder":
            # Scanline EXR allows INCREASING_Y (0) or DECREASING_Y (1); RANDOM_Y (2) is tiled-only.
            if atype != "lineOrder" or len(payload) != 1 or payload[0] not in (0, 1):
                raise AssetValidationError("Malformed EXR lineOrder attribute (expected 0 or 1 for scanline)")
        elif name == "pixelAspectRatio":
            if atype != "float" or len(payload) != 4:
                raise AssetValidationError("Malformed EXR pixelAspectRatio attribute")
            par = struct.unpack("<f", payload)[0]
            if not math.isfinite(par) or par <= 0.0:
                raise AssetValidationError(f"Invalid EXR pixelAspectRatio {par!r}")
        elif name == "screenWindowCenter":
            if atype != "v2f" or len(payload) != 8:
                raise AssetValidationError("Malformed EXR screenWindowCenter attribute")
            scx, scy = struct.unpack("<ff", payload)
            if not (math.isfinite(scx) and math.isfinite(scy)):
                raise AssetValidationError("Non-finite EXR screenWindowCenter")
        elif name == "screenWindowWidth":
            if atype != "float" or len(payload) != 4:
                raise AssetValidationError("Malformed EXR screenWindowWidth attribute")
            sww = struct.unpack("<f", payload)[0]
            if not math.isfinite(sww) or sww <= 0.0:
                raise AssetValidationError(f"Invalid EXR screenWindowWidth {sww!r}")

    if not saw_end:
        raise AssetValidationError(f"Missing EXR header terminator in {exr_path}")
    missing_attrs = sorted(_MANDATORY_EXR_ATTRS - seen_attrs)
    if missing_attrs:
        raise AssetValidationError(f"Missing mandatory EXR header attributes: {missing_attrs}")

    if width <= 0 or height <= 0 or width * height > 67_108_864:
        raise AssetValidationError(f"Invalid EXR dataWindow dimensions {width}x{height}")
    if compression != 0:
        raise AssetValidationError(f"Unsupported EXR compression {compression} (expected 0=uncompressed)")
    if len(channels) != 1 or channels[0][0] != "R":
        raise AssetValidationError(f"EXR height must expose single channel 'R' (got {[c[0] for c in channels]})")
    _cname, ptype, xsamp, ysamp = channels[0]
    if xsamp != 1 or ysamp != 1:
        raise AssetValidationError(f"Unsupported EXR sampling ({xsamp},{ysamp}); expected (1,1)")
    if ptype not in (1, 2):
        raise AssetValidationError(f"Unsupported EXR 'R' pixel_type {ptype} (expected half=1 or float32=2)")

    bpp = 4 if ptype == 2 else 2
    fmt_char = "f" if ptype == 2 else "e"
    expected_row = width * bpp
    table_bytes = height * 8
    payload_start = pos + table_bytes
    if payload_start > len(data):
        raise AssetValidationError(f"Truncated EXR scanline offset table in {exr_path}")
    offsets = struct.unpack_from(f"<{height}Q", data, pos)

    # Verify non-overlapping, in-bounds scanline chunks strictly past offset table!
    intervals: list[tuple[int, int]] = []
    values = array.array("f", [0.0]) * (width * height)
    row_fmt = f"<{width}{fmt_char}"
    total_sum = 0.0
    v_min = math.inf
    v_max = -math.inf
    for y_idx, off in enumerate(offsets):
        end_off = off + 8 + expected_row
        if off < payload_start or end_off > len(data):
            raise AssetValidationError(f"Invalid/truncated EXR scanline offset at row {y_idx}: {off}")
        intervals.append((off, end_off))
        y_hdr, dsz = struct.unpack_from("<ii", data, off)
        if y_hdr != (y0 + y_idx) or dsz != expected_row:
            raise AssetValidationError(f"Corrupt EXR scanline header at row {y_idx}: y={y_hdr} (exp {y0 + y_idx}), size={dsz}")
        row_vals = struct.unpack_from(row_fmt, data, off + 8)
        base = y_idx * width
        for x_idx, fv in enumerate(row_vals):
            if not math.isfinite(fv):
                raise AssetValidationError(f"Non-finite height value in EXR at ({x_idx},{y_idx})")
            fval = float(fv)
            values[base + x_idx] = fval
            total_sum += fval
            if fval < v_min:
                v_min = fval
            if fval > v_max:
                v_max = fval
    intervals.sort()
    for (s0, e0), (s1, _e1) in zip(intervals, intervals[1:]):
        if s1 < e0:
            raise AssetValidationError("Overlapping EXR scanline chunk intervals detected")

    n = len(values)
    mean = total_sum / n
    var = sum((v - mean) ** 2 for v in values) / n
    meta = {
        "format": "exr",
        "version_flags": ver_flags,
        "width": width,
        "height": height,
        "channels": ["R"],
        "pixel_types": {"R": "float32" if ptype == 2 else "half"},
        "size_bytes": len(data),
        "min": round(v_min, 5),
        "max": round(v_max, 5),
        "mean": round(mean, 5),
        "std": round(math.sqrt(max(0.0, var)), 5),
    }
    return meta, values


def _normal_height_green_corr(
    normal_path: pathlib.Path,
    height_path: pathlib.Path,
    exr_height: tuple[int, int, array.array] | None = None,
) -> float | None:
    """Measure Pearson correlation between normal green channel (+Y) and finite-diff +dh/dy_img."""
    nd = decode_png(normal_path, decode_pixels=True)
    nw, nh = int(nd["width"]), int(nd["height"])
    npx = nd["pixels"]
    nch = int(nd["channels"])
    if nw < 4 or nh < 4 or nch < 3:
        return None
    if exr_height is not None:
        hw, hh, hvals = exr_height
    elif height_path.suffix.lower() == ".png":
        hd = decode_png(height_path, decode_pixels=True)
        hw, hh = int(hd["width"]), int(hd["height"])
        if hd["channels"] != 1 or hd["bit_depth"] != 16:
            return None
        hvals = array.array("f", (v / 65535.0 for v in struct.unpack(f">{hw * hh}H", hd["pixels"])))
    else:
        return None
    if (nw, nh) != (hw, hh):
        return None

    step = max(1, max(nw, nh) // 128)
    xs: list[float] = []
    ys: list[float] = []
    for y in range(1, nh - 1, step):
        for x in range(1, nw - 1, step):
            dh_dy_img = hvals[(y + 1) * hw + x] - hvals[(y - 1) * hw + x]
            g_val = float(npx[(y * nw + x) * nch + 1]) - 127.5
            xs.append(dh_dy_img)
            ys.append(g_val)
    if len(xs) < 16:
        return None
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    num = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
    dx = math.sqrt(sum((a - mx) ** 2 for a in xs))
    dy = math.sqrt(sum((b - my) ** 2 for b in ys))
    if dx < 1e-6 or dy < 1e-6:
        return None
    return round(num / (dx * dy), 4)


def check_pbr_maps_deterministic(
    pbr_maps: dict[str, str | pathlib.Path],
    *,
    tile_x: bool = True,
    tile_y: bool = True,
    expected_normal_y: str = "up",
    max_seam_delta: float = 0.08,
    max_border_delta: float = 0.06,
    min_roughness_std: float = 0.015,
    min_normal_height_corr: float = 0.15,
) -> dict[str, dict[str, Any]]:
    """Run deterministic per-channel PBR validation across `albedo`, `normal`, `roughness`, `ao`, `height`."""
    results: dict[str, dict[str, Any]] = {}
    resolved_paths: dict[str, pathlib.Path] = {}
    exr_height_buf: tuple[int, int, array.array] | None = None

    for ch in REQUIRED_CHANNELS:
        raw = pbr_maps.get(ch)
        if raw is None:
            results[ch] = {"ok": False, "path": None, "metrics": {}, "findings": [f"missing_channel:{ch}"]}
            continue
        try:
            p = _check_channel_path(raw, ch)
            resolved_paths[ch] = p
        except Exception as exc:
            results[ch] = {"ok": False, "path": str(raw), "metrics": {}, "findings": [str(exc)]}
            continue

        findings: list[str] = []
        metrics: dict[str, Any] = {}
        try:
            if ch == "albedo":
                rep = validate_png_texture(p)
                metrics.update(rep.metrics)
                if not rep.ok:
                    findings.extend(f.code for f in rep.findings if f.severity == "error")
                lr, tb = _edge_wrap_luma_diff(p)
                metrics["seam_lr_delta"] = lr
                metrics["seam_tb_delta"] = tb
                bd = compute_border_delta_metrics(p.read_bytes())
                metrics["border_12px_delta"] = bd["border_12px_delta"]
                if tile_x and lr > max_seam_delta:
                    findings.append(f"seam_x_exceeded:{lr:.4f}>{max_seam_delta:.4f}")
                if tile_y and tb > max_seam_delta:
                    findings.append(f"seam_y_exceeded:{tb:.4f}>{max_seam_delta:.4f}")
                if (tile_x or tile_y) and abs(bd["border_12px_delta"]) > max_border_delta:
                    findings.append(f"border_delta_exceeded:{bd['border_12px_delta']:.4f}")
            elif ch == "normal":
                rep = validate_normal_map(p, y_convention=expected_normal_y)
                metrics.update(rep.metrics)
                if not rep.ok:
                    findings.extend(f"{f.code}:{f.observed}" for f in rep.findings if f.severity == "error")
            elif ch == "roughness":
                rep = validate_png_texture(p)
                if not rep.ok:
                    findings.extend(f.code for f in rep.findings if f.severity == "error")
                st = _gray_stats(p)
                metrics.update(st)
                if st["std"] < min_roughness_std:
                    findings.append(f"roughness_flat:{st['std']:.5f}<{min_roughness_std:.5f}")
            elif ch == "ao":
                rep = validate_png_texture(p)
                if not rep.ok:
                    findings.extend(f.code for f in rep.findings if f.severity == "error")
                st = _gray_stats(p)
                metrics.update(st)
                if st["max"] < 0.05:
                    findings.append(f"ao_too_dark:{st['max']:.4f}")
            elif ch == "height":
                if p.suffix.lower() == ".exr":
                    meta, vals = _read_exr_r_height(p)
                    metrics.update(meta)
                    exr_height_buf = (int(meta["width"]), int(meta["height"]), vals)
                elif p.suffix.lower() == ".png":
                    dec = decode_png(p, decode_pixels=False)
                    metrics.update({
                        "format": "png",
                        "width": dec["width"],
                        "height": dec["height"],
                        "bit_depth": dec["bit_depth"],
                        "color_type": dec["color_type"],
                    })
                    if dec["bit_depth"] != 16 or dec["color_type"] != 0:
                        findings.append(f"height_requires_16bit_gray:bd={dec['bit_depth']},ct={dec['color_type']}")
                    else:
                        metrics.update(_gray_stats(p))
                else:
                    findings.append(f"unsupported_height_ext:{p.suffix}")
        except Exception as exc:
            findings.append(f"validation_exception:{type(exc).__name__}:{exc}")

        results[ch] = {"ok": len(findings) == 0, "path": str(p), "metrics": metrics, "findings": findings}

    if results["normal"]["ok"] and results["height"]["ok"] and "normal" in resolved_paths and "height" in resolved_paths:
        corr = _normal_height_green_corr(resolved_paths["normal"], resolved_paths["height"], exr_height=exr_height_buf)
        if corr is None:
            # Fail closed when height-normal polarity correlation cannot be computed!
            results["normal"]["ok"] = False
            results["normal"]["metrics"]["height_green_corr"] = None
            results["normal"]["findings"].append("normal_height_corr_unavailable")
        else:
            results["normal"]["metrics"]["height_green_corr"] = corr
            sign_target = min_normal_height_corr if expected_normal_y == "up" else -min_normal_height_corr
            if (expected_normal_y == "up" and corr < sign_target) or (expected_normal_y == "down" and corr > sign_target):
                results["normal"]["ok"] = False
                results["normal"]["findings"].append(
                    f"normal_y_polarity_mismatch:corr={corr:.4f},expected_{expected_normal_y}"
                )
    return results


def build_material_bench_project(
    project_dir: pathlib.Path,
    pbr_maps: dict[str, str | pathlib.Path],
    *,
    material_name: str = "bench_mat",
    tile_repeat: float = 2.0,
    overwrite: bool = False,
) -> pathlib.Path:
    """Emit a self-contained Flintwake Forward+ `MaterialBench` project in `project_dir`."""
    safe_name = _validate_material_name(material_name)
    if project_dir.is_symlink():
        raise AssetValidationError(f"Symlink MaterialBench project_dir rejected: {project_dir}")
    dest = project_dir.resolve()
    if dest.exists() and any(dest.iterdir()):
        if not overwrite or not _is_regular_marker(dest / MATERIAL_BENCH_MARKER):
            raise FileExistsError(
                f"Refusing to overwrite non-empty directory without regular {MATERIAL_BENCH_MARKER}: {dest}"
            )

    dest.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = pathlib.Path(tempfile.mkdtemp(prefix=".tmp_matbench_", dir=str(dest.parent)))
    backup_dir: pathlib.Path | None = None
    try:
        tex_dir = stage_dir / "textures"
        tex_dir.mkdir(parents=True, exist_ok=True)
        (stage_dir / "local-data").mkdir(parents=True, exist_ok=True)
        (stage_dir / "local-data" / ".gdignore").write_text("", encoding="utf-8")
        (stage_dir / MATERIAL_BENCH_MARKER).write_text(f"{safe_name}\n", encoding="utf-8")

        copied: dict[str, str] = {}
        for ch in REQUIRED_CHANNELS:
            raw = pbr_maps.get(ch)
            if raw is None:
                continue
            src = _check_channel_path(raw, ch)
            dst = tex_dir / f"{safe_name}_{ch}{src.suffix.lower()}"
            shutil.copy2(src, dst)
            copied[ch] = f"res://textures/{dst.name}"

        project_godot = f"""config_version=5

[application]
config/name="Flintwake MaterialBench ({safe_name})"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.8", "Forward Plus")

[display]
window/size/viewport_width=640
window/size/viewport_height=360

[rendering]
renderer/rendering_method="forward_plus"
textures/default_filters/anisotropic_filtering_level=4
"""
        atomic_write_bytes(stage_dir / "project.godot", project_godot.encode("utf-8"), project_root=stage_dir)

        # Runtime Image.load_from_file + pole-safe cube-sphere ArrayMesh (zero .import needed & uv_stretch <= 1.5!).
        tex_cfg_json = json.dumps(copied, sort_keys=True)
        bench_gd = f"""extends Node3D

const TEX_MAP_JSON := {json.dumps(tex_cfg_json)}
const TILE_REPEAT := {float(tile_repeat):.4f}

func _load_tex(res_path: String) -> Texture2D:
	var abs_path := ProjectSettings.globalize_path(res_path)
	var img := Image.load_from_file(abs_path)
	if img == null or img.is_empty():
		push_error("MaterialBench failed loading texture: " + res_path)
		return null
	return ImageTexture.create_from_image(img)

func _build_cube_sphere(radius: float, subdiv: int) -> ArrayMesh:
	var st := SurfaceTool.new()
	st.begin(Mesh.PRIMITIVE_TRIANGLES)
	var faces := [
		[Vector3.RIGHT, Vector3.UP, Vector3.FORWARD],
		[Vector3.LEFT, Vector3.UP, Vector3.BACK],
		[Vector3.UP, Vector3.FORWARD, Vector3.RIGHT],
		[Vector3.DOWN, Vector3.BACK, Vector3.RIGHT],
		[Vector3.BACK, Vector3.UP, Vector3.RIGHT],
		[Vector3.FORWARD, Vector3.UP, Vector3.LEFT],
	]
	for basis in faces:
		var n: Vector3 = basis[0]
		var u_ax: Vector3 = basis[1]
		var v_ax: Vector3 = basis[2]
		for j in range(subdiv):
			var v0 := float(j) / float(subdiv)
			var v1 := float(j + 1) / float(subdiv)
			for i in range(subdiv):
				var u0 := float(i) / float(subdiv)
				var u1 := float(i + 1) / float(subdiv)
				var p00 := (n + u_ax * (u0 * 2.0 - 1.0) + v_ax * (v0 * 2.0 - 1.0)).normalized()
				var p10 := (n + u_ax * (u1 * 2.0 - 1.0) + v_ax * (v0 * 2.0 - 1.0)).normalized()
				var p11 := (n + u_ax * (u1 * 2.0 - 1.0) + v_ax * (v1 * 2.0 - 1.0)).normalized()
				var p01 := (n + u_ax * (u0 * 2.0 - 1.0) + v_ax * (v1 * 2.0 - 1.0)).normalized()
				for tri in [[p00, Vector2(u0, v0)], [p10, Vector2(u1, v0)], [p11, Vector2(u1, v1)], [p00, Vector2(u0, v0)], [p11, Vector2(u1, v1)], [p01, Vector2(u0, v1)]]:
					st.set_normal(tri[0])
					st.set_uv(tri[1])
					st.add_vertex(tri[0] * radius)
	st.generate_tangents()
	return st.commit()

func _ready() -> void:
	var cfg: Dictionary = JSON.parse_string(TEX_MAP_JSON)
	var mat_dry := StandardMaterial3D.new()
	mat_dry.uv1_scale = Vector3(TILE_REPEAT, TILE_REPEAT, 1.0)
	var mat_wet := StandardMaterial3D.new()
	mat_wet.uv1_scale = Vector3(TILE_REPEAT, TILE_REPEAT, 1.0)
	mat_wet.albedo_color = Color(0.62, 0.62, 0.65, 1.0)
	mat_wet.roughness = 0.14

	if cfg.has("albedo"):
		var t := _load_tex(cfg["albedo"])
		if t != null:
			mat_dry.albedo_texture = t
			mat_wet.albedo_texture = t
	if cfg.has("normal"):
		var t := _load_tex(cfg["normal"])
		if t != null:
			mat_dry.normal_enabled = true
			mat_dry.normal_texture = t
			mat_wet.normal_enabled = true
			mat_wet.normal_texture = t
	if cfg.has("roughness"):
		var t := _load_tex(cfg["roughness"])
		if t != null:
			mat_dry.roughness_texture = t
	if cfg.has("ao"):
		var t := _load_tex(cfg["ao"])
		if t != null:
			mat_dry.ao_enabled = true
			mat_dry.ao_texture = t
	if cfg.has("height"):
		var t := _load_tex(cfg["height"])
		if t != null:
			mat_dry.heightmap_enabled = true
			mat_dry.heightmap_texture = t
			mat_dry.heightmap_scale = 0.04

	($TiledSlab as MeshInstance3D).material_override = mat_dry
	var hero := ($HeroSphere as MeshInstance3D)
	hero.mesh = _build_cube_sphere(0.65, 10)
	hero.material_override = mat_dry
	($WetRoughnessStrip as MeshInstance3D).material_override = mat_wet
"""
        atomic_write_bytes(stage_dir / "bench.gd", bench_gd.encode("utf-8"), project_root=stage_dir)

        # PlaneMesh geometry has zero narrow side faces (aspect <= 2.0 < 3.0) and zero overlap!
        main_tscn = """[gd_scene load_steps=6 format=3]

[ext_resource type="Script" path="res://bench.gd" id="1_bench"]

[sub_resource type="PlaneMesh" id="mesh_slab"]
size = Vector2(4, 4)

[sub_resource type="PlaneMesh" id="mesh_wet_strip"]
size = Vector2(1.8, 3.6)

[sub_resource type="ProceduralSkyMaterial" id="sky_mat"]
sky_top_color = Color(0.32, 0.44, 0.62, 1)
sky_horizon_color = Color(0.68, 0.72, 0.78, 1)

[sub_resource type="Sky" id="sky"]
sky_material = SubResource("sky_mat")

[sub_resource type="Environment" id="env"]
background_mode = 2
sky = SubResource("sky")
tonemap_mode = 3

[node name="MaterialBench" type="Node3D"]
script = ExtResource("1_bench")

[node name="WorldEnvironment" type="WorldEnvironment" parent="."]
environment = SubResource("env")

[node name="GrazingSun" type="DirectionalLight3D" parent="."]
transform = Transform3D(0.866, -0.155, 0.475, 0, 0.951, 0.309, -0.5, -0.268, 0.824, 0, 4, 0)
light_energy = 2.6
shadow_enabled = true

[node name="TiledSlab" type="MeshInstance3D" parent="."]
mesh = SubResource("mesh_slab")

[node name="WetRoughnessStrip" type="MeshInstance3D" parent="."]
transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, -1.0, 0.005, 0)
mesh = SubResource("mesh_wet_strip")

[node name="HeroSphere" type="MeshInstance3D" parent="."]
transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 0.85, 0.655, -0.2)

[node name="Camera3D" type="Camera3D" parent="."]
transform = Transform3D(0.95, -0.11, 0.29, 0, 0.935, 0.355, -0.31, -0.337, 0.888, 1.0, 1.75, 3.6)
current = true
fov = 48.0
"""
        atomic_write_bytes(stage_dir / "main.tscn", main_tscn.encode("utf-8"), project_root=stage_dir)

        cameras = {
            "rig": "material_bench_v1",
            "poses": [
                {"name": "grazing_slab", "pos": [1.0, 1.75, 3.6], "look_at": [0.2, 0.35, -0.1], "fov": 48.0},
                {"name": "sphere_closeup", "pos": [0.85, 0.95, 1.65], "look_at": [0.85, 0.65, -0.2], "fov": 40.0},
                {"name": "tile_seam_top", "pos": [0.0, 3.8, 0.01], "look_at": [0.0, 0.0, 0.0], "fov": 52.0},
                {"name": "wet_dry_split", "pos": [0.0, 1.35, 2.8], "look_at": [0.0, 0.05, -0.4], "fov": 46.0},
            ],
        }
        atomic_write_bytes(stage_dir / "cameras.json", (json.dumps(cameras, indent=2) + "\n").encode("utf-8"), project_root=stage_dir)

        # Atomic recoverable swap: preserve previous directory until os.replace succeeds!
        # Pre-existing empty `dest` is allowed without a marker; non-empty requires overwrite + regular marker.
        if project_dir.is_symlink() or dest.is_symlink():
            raise AssetValidationError(f"Destination became symlink before swap: {dest}")
        if dest.exists():
            if any(dest.iterdir()) and (not overwrite or not _is_regular_marker(dest / MATERIAL_BENCH_MARKER)):
                raise FileExistsError(f"Destination marker vanished, became symlink, or is unauthorized before swap: {dest}")
            backup_dir = dest.parent / f".bak_matbench_{os.getpid()}_{os.urandom(4).hex()}"
            os.replace(dest, backup_dir)
        os.replace(stage_dir, dest)
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        return dest
    except BaseException:
        if backup_dir is not None and backup_dir.exists() and not dest.exists():
            os.replace(backup_dir, dest)
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise


def _scene_lint_has_errors(lint: dict[str, Any]) -> bool:
    if not isinstance(lint, dict):
        return True
    if lint.get("error") or lint.get("provider_error"):
        return True
    if lint.get("geometry_lint_enabled") is not True:
        return True
    if lint.get("budget_truncated") is True or lint.get("truncated") is True:
        return True
    inv_tri = lint.get("invalid_triangles", 0)
    if isinstance(inv_tri, bool) or not isinstance(inv_tri, int) or inv_tri > 0:
        return True
    findings = lint.get("findings")
    if not isinstance(findings, list):
        return True
    for f in findings:
        if not isinstance(f, dict):
            return True
        code = str(f.get("code", "")).strip().lower()
        sev = str(f.get("severity", "")).strip().lower()
        if code in HARD_VETO_LINT_CODES or sev in ("error", "provider_error"):
            return True
    return False


def run_material_bench(
    pbr_maps: dict[str, str | pathlib.Path],
    out_dir: pathlib.Path,
    *,
    material_name: str = "bench_mat",
    tile_x: bool = True,
    tile_y: bool = True,
    expected_normal_y: str = "up",
    tile_repeat: float = 2.0,
    live_render: bool = False,
    editor_bin: pathlib.Path | None = None,
    qa_router: VisualQARouter | None = None,
    gpu: str = "nvidia",
    overwrite: bool = False,
) -> dict[str, Any]:
    """Build MaterialBench, run deterministic PBR checks, and optionally render offscreen + QA triage."""
    safe_name = _validate_material_name(material_name)
    if out_dir.is_symlink():
        raise AssetValidationError(f"Symlink out_dir rejected: {out_dir}")
    out_abs = out_dir.resolve()
    out_abs.mkdir(parents=True, exist_ok=True)
    channels = check_pbr_maps_deterministic(
        pbr_maps, tile_x=tile_x, tile_y=tile_y, expected_normal_y=expected_normal_y
    )
    all_channels_ok = all(entry["ok"] for entry in channels.values())

    project_dir: pathlib.Path | None = None
    if all_channels_ok:
        project_dir = build_material_bench_project(
            out_abs / "project",
            pbr_maps,
            material_name=safe_name,
            tile_repeat=tile_repeat,
            overwrite=overwrite,
        )

    live_report: dict[str, Any] | None = None
    qa_verdict: dict[str, Any] | None = None
    capture_path: pathlib.Path | None = None

    if live_render and all_channels_ok and project_dir is not None:
        bin_path = editor_bin or find_editor_binary()
        xdg_dir = out_abs / "xdg"
        if xdg_dir.is_symlink():
            raise AssetValidationError(f"Symlink xdg_dir rejected: {xdg_dir}")
        with FlintwakeSession(
            project_dir,
            editor_bin=bin_path,
            run_dir=out_abs / "session",
            gpu=gpu,
            isolated_xdg_dir=xdg_dir,
        ) as sess:
            cap = sess.capture_frame(step=3, name="material_bench.png", save_png=True)
            lint = sess.scene_lint()
            tail = sess.errors_tail(max_records=64)
            raw_cap = cap.get("path")
            if isinstance(raw_cap, str) and raw_cap:
                capture_path = pathlib.Path(raw_cap)
        err_sum = sess.error_fd_summary()
        live_report = {
            "exit_code": sess.exit_code,
            "capture_path": str(capture_path) if capture_path else None,
            "capture_render_valid": cap.get("render_valid") is True,
            "sync_validation_enabled": bool(getattr(sess, "gpu_sync_validation", False)),
            "error_fd_summary": err_sum,
            "scene_lint": lint,
            "xdg_dir": str(xdg_dir),
        }
        active_router = qa_router if qa_router is not None else VisualQARouter(mode="offline")
        ev = LocalEvidenceBundle(
            capture_path=capture_path,
            scene_lint=lint,
            error_fd_summary=err_sum,
            errors_tail=tail,
            process_exit_code=sess.exit_code,
            require_flip=False,
            require_provenance=False,
        )
        qa_verdict = active_router.evaluate(ev, brief=f"MaterialBench {safe_name} grazing light & wet/dry check.")

    ok = all_channels_ok
    if live_report is not None:
        es = live_report["error_fd_summary"]
        def _is_zero_int(val: Any) -> bool:
            return not isinstance(val, bool) and isinstance(val, int) and val == 0

        live_clean = (
            live_report["exit_code"] == 0
            and es.get("type") == "run_summary"
            and not isinstance(es.get("summary_count"), bool)
            and es.get("summary_count") == 1
            and es.get("clean_shutdown") is True
            and live_report.get("capture_render_valid") is True
            and ("render_valid" not in es or es["render_valid"] is True)
            and _is_zero_int(es.get("errors"))
            and _is_zero_int(es.get("shader_errors"))
            and _is_zero_int(es.get("dropped_errors"))
            and _is_zero_int(es.get("dropped_telemetry"))
            and _is_zero_int(es.get("trailing_errors"))
            and _is_zero_int(es.get("vk_sync_hazards"))
            and not _scene_lint_has_errors(live_report["scene_lint"])
            and capture_path is not None
            and capture_path.is_file()
        )
        ok = ok and live_clean
    if qa_verdict is not None:
        ok = ok and (qa_verdict.get("promotion_blocked") is False) and (qa_verdict.get("route") == "AUTO_ACCEPT")

    report = {
        "ok": ok,
        "material_name": safe_name,
        "project_dir": str(project_dir) if project_dir is not None else None,
        "channels_ok": all_channels_ok,
        "channels": channels,
        "live_render": live_report,
        "qa_verdict": qa_verdict,
    }
    atomic_write_bytes(
        out_abs / "material_bench_report.json",
        (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        project_root=out_abs,
    )
    return report
