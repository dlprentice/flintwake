"""360-degree "Funny-Rock Hunter" defect triage workflow (`forge hunt-defects`).

Connects to a running Flintwake `--mcp-socket` (calling MCP #22 `orbit_sweep`) OR inspects an
existing `orbit_sweep` output directory containing `contact_sheet.png` + `manifest.json`.
Batches `noul` + `choice` + `score` questions (<= 40 per call!) over ONE shared contact sheet,
crops & zooms ONLY flagged quadrants (pure stdlib PNG), probes flagged pixels via
`render_pixel_probe(step=0, camera_pos=..., camera_look_at=..., camera_fov=...)` when supported
(falling back to legacy camera `global_transform` move/restore + `step=1` otherwise), and emits
compact JSON repair tickets.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import pathlib
import re
import sys
from typing import Any

from .providers import AssetValidationError, atomic_write_bytes
from .providers.visual import decode_png, encode_png_rgba
from .qa_gate import (
    DEFAULT_ACCEPT_MAX_RISK,
    DecisionAdapter,
    GeminiDecision2Adapter,
    MAX_DECISION_QUESTIONS,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
TOOLS_DIR = REPO_ROOT / "tools" / "flintwake"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from agent_cli import FlintwakeMcpClient  # noqa: E402

QUADRANTS = ("TL", "TR", "BL", "BR")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _sanitize_view_name(raw_name: Any, idx: int) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", str(raw_name or "")).strip("_")
    return cleaned[:40] if cleaned else f"view_{idx:02d}"


def _confine_manifest_file(
    raw: Any,
    sweep_root_unres: pathlib.Path,
    *,
    label: str,
    require_bare: bool = False,
) -> pathlib.Path:
    """Confine manifest-supplied file references strictly inside `sweep_root` with zero symlink escape."""
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw or "\\" in raw:
        raise AssetValidationError(f"Invalid manifest path for {label}: {raw!r}")
    if sweep_root_unres.is_symlink():
        raise AssetValidationError(f"Symlink sweep_root rejected: {sweep_root_unres}")
    root_res = sweep_root_unres.resolve()
    cand = pathlib.Path(raw)
    if require_bare:
        if cand.is_absolute() or len(cand.parts) != 1 or cand.name in ("", ".", ".."):
            raise AssetValidationError(f"Manifest path for {label} must be a bare filename, got {raw!r}")
        cand = root_res / cand.name
    elif not cand.is_absolute():
        cand = root_res / cand
    abs_unres = pathlib.Path(os.path.abspath(str(cand)))
    try:
        rel_parts = abs_unres.relative_to(root_res).parts
    except ValueError as exc:
        raise AssetValidationError(f"Manifest path for {label} escapes sweep_root: {raw!r}") from exc
    if not rel_parts:
        raise AssetValidationError(f"Manifest path for {label} points to sweep_root directory itself")
    cur = root_res
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise AssetValidationError(f"Symlink component rejected in manifest {label}: {cur}")
    resolved = abs_unres.resolve()
    try:
        resolved.relative_to(root_res)
    except ValueError as exc:
        raise AssetValidationError(f"Resolved manifest path for {label} escapes sweep_root: {raw!r}") from exc
    if not resolved.is_file():
        raise FileNotFoundError(f"Missing manifest {label} file: {resolved}")
    return resolved


def _quadrant_center_and_box(width: int, height: int, quadrant: str) -> tuple[int, int, tuple[int, int, int, int]]:
    if quadrant not in QUADRANTS:
        return max(0, width // 2), max(0, height // 2), (0, 0, max(1, width), max(1, height))
    hw = max(1, width // 2)
    hh = max(1, height // 2)
    if quadrant == "TL":
        return hw // 2, hh // 2, (0, 0, hw, hh)
    if quadrant == "TR":
        return hw + (width - hw) // 2, hh // 2, (hw, 0, width, hh)
    if quadrant == "BL":
        return hw // 2, hh + (height - hh) // 2, (0, hh, hw, height)
    return hw + (width - hw) // 2, hh + (height - hh) // 2, (hw, hh, width, height)


def _crop_png_region(
    src_png: pathlib.Path,
    box: tuple[int, int, int, int],
    dst_png: pathlib.Path,
    *,
    project_root: pathlib.Path,
) -> pathlib.Path:
    """Pure-stdlib RGBA PNG crop helper reusing canonical `decode_png` + `encode_png_rgba`."""
    dec = decode_png(src_png, decode_pixels=True)
    w, h = int(dec["width"]), int(dec["height"])
    ch, bd = int(dec["channels"]), int(dec["bit_depth"])
    if bd != 8:
        raise ValueError(f"Unsupported PNG bit depth for crop: {bd}")
    x0, y0, x1, y1 = max(0, box[0]), max(0, box[1]), min(w, box[2]), min(h, box[3])
    cw, ch_h = max(1, x1 - x0), max(1, y1 - y0)
    src = dec["pixels"]
    out = bytearray(cw * ch_h * 4)
    dst_i = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            off = (y * w + x) * ch
            if ch == 4:
                out[dst_i : dst_i + 4] = src[off : off + 4]
            elif ch == 3:
                out[dst_i] = src[off]
                out[dst_i + 1] = src[off + 1]
                out[dst_i + 2] = src[off + 2]
                out[dst_i + 3] = 255
            elif ch == 1:
                v = src[off]
                out[dst_i : dst_i + 4] = bytes((v, v, v, 255))
            else:
                v, a = src[off], src[off + 1]
                out[dst_i : dst_i + 4] = bytes((v, v, v, a))
            dst_i += 4
    atomic_write_bytes(dst_png, encode_png_rgba(cw, ch_h, bytes(out)), project_root=project_root)
    return dst_png


def _vec3_sub(a: list[float], b: list[float]) -> tuple[float, float, float]:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vec3_cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _vec3_norm(v: tuple[float, float, float]) -> tuple[float, float, float]:
    mag = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if mag < 1e-8:
        return (0.0, 0.0, -1.0)
    return (v[0] / mag, v[1] / mag, v[2] / mag)


def _look_at_transform(pos: list[float], look_at: list[float]) -> list[float]:
    """Compute Godot 4 `Transform3D` 12-float array `[bx..., by..., bz..., ox, oy, oz]`."""
    fwd = _vec3_norm(_vec3_sub([float(x) for x in look_at], [float(x) for x in pos]))
    bz = (-fwd[0], -fwd[1], -fwd[2])
    # Match Godot Transform3D::looking_at zenith fallback cleanly (agent_orbit_sweep.cpp:308 = 0.999f).
    up_hint = (0.0, 0.0, -1.0) if abs(fwd[1]) > 0.999 else (0.0, 1.0, 0.0)
    bx = _vec3_norm(_vec3_cross(up_hint, bz))
    by = _vec3_cross(bz, bx)
    return [bx[0], bx[1], bx[2], by[0], by[1], by[2], bz[0], bz[1], bz[2], float(pos[0]), float(pos[1]), float(pos[2])]


def _rgba8_pixel_sha256(vmeta: dict[str, Any]) -> str | None:
    """Compute SHA-256 of raw RGBA8 pixel bytes matching `agent_orbit_sweep.cpp:583-585,609-610`."""
    bd = vmeta.get("bit_depth")
    ch = vmeta.get("channels")
    px = vmeta.get("pixels")
    if bd != 8 or not isinstance(px, (bytes, bytearray)):
        return None
    if ch == 4:
        return hashlib.sha256(px).hexdigest()
    if ch == 3:
        n_px = len(px) // 3
        rgba = bytearray(n_px * 4)
        rgba[0::4] = px[0::3]
        rgba[1::4] = px[1::3]
        rgba[2::4] = px[2::3]
        rgba[3::4] = b"\xff" * n_px
        return hashlib.sha256(rgba).hexdigest()
    return None


def _transform_close(a: Any, b: list[float], tol: float = 1e-3) -> bool:
    if not isinstance(a, list) or len(a) != 12:
        return False
    return all(isinstance(x, (int, float)) and not isinstance(x, bool) and abs(float(x) - float(y)) <= tol for x, y in zip(a, b))


def _is_finite_vec3(val: Any) -> bool:
    return (
        isinstance(val, list)
        and len(val) == 3
        and all(not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(float(x)) for x in val)
    )


def _tile_rects_valid(views: list[dict[str, Any]], sheet_w: int, sheet_h: int) -> str | None:
    rects: list[tuple[int, int, int, int]] = []
    for v in views:
        tr = v.get("tile_rect")
        if not isinstance(tr, dict):
            return f"missing_tile_rect:view_{v.get('index')}"
        vals = [tr.get(k) for k in ("x", "y", "w", "h")]
        if any(isinstance(x, bool) or not isinstance(x, int) for x in vals):
            return f"malformed_tile_rect:view_{v.get('index')}"
        x, y, w, h = int(vals[0]), int(vals[1]), int(vals[2]), int(vals[3])
        if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > sheet_w or y + h > sheet_h:
            return f"tile_rect_out_of_bounds:view_{v.get('index')}"
        rects.append((x, y, x + w, y + h))
    for i in range(len(rects)):
        ax0, ay0, ax1, ay1 = rects[i]
        for j in range(i + 1, len(rects)):
            bx0, by0, bx1, by1 = rects[j]
            if ax0 < bx1 and bx0 < ax1 and ay0 < by1 and by0 < ay1:
                return f"tile_rects_overlap:{i},{j}"
    return None


def build_contact_sheet_questions(views: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build 3 compact multi-type questions (`noul` + `choice` + `score`) per contact-sheet tile."""
    qs: list[dict[str, Any]] = []
    for v in views:
        idx = int(v["index"])
        name = _sanitize_view_name(v.get("name"), idx)
        qs.append({
            "id": f"tile_{idx:02d}_defect",
            "type": "noul",
            "polarity": "defect",
            "instructions": (
                f"In tile #{idx} ({name}) of the labeled contact sheet, is there a visible 3D rendering, "
                "floating/clipping rock, bad UV/texture stretch, shader artifact, or lighting defect?"
            ),
            "true_description": "Tile shows a noticeable floating/clipping prop, bad normal/UV seam, broken material, or lighting defect.",
            "false_description": "Tile looks clean, grounded, and coherently lit.",
        })
        qs.append({
            "id": f"tile_{idx:02d}_quadrant",
            "type": "choice",
            "instructions": f"Which quadrant inside tile #{idx} ({name}) shows the strongest visual defect, or 'none'?",
            "criteria": {
                "none": "No clear defect in this tile.",
                "TL": "Top-left quadrant contains the most obvious defect.",
                "TR": "Top-right quadrant contains the most obvious defect.",
                "BL": "Bottom-left quadrant contains the most obvious defect.",
                "BR": "Bottom-right quadrant contains the most obvious defect.",
            },
        })
        qs.append({
            "id": f"tile_{idx:02d}_quality",
            "type": "score",
            "instructions": f"Rate overall visual quality of tile #{idx} ({name}).",
            "criteria": [
                "Broken/severe artifact.",
                "Noticeable floating/clipping/shader/material flaw.",
                "Acceptable with minor issues.",
                "Clean and cohesive.",
            ],
        })
    return qs


def _chunk_questions_by_view(views: list[dict[str, Any]], *, per_view: int = 3) -> list[list[dict[str, Any]]]:
    max_views_per_call = max(1, MAX_DECISION_QUESTIONS // per_view)
    batches: list[list[dict[str, Any]]] = []
    for i in range(0, len(views), max_views_per_call):
        batches.append(build_contact_sheet_questions(views[i : i + max_views_per_call]))
    return batches


def hunt_defects(
    *,
    sweep_dir: pathlib.Path | None = None,
    socket_path: str | None = None,
    orbit_args: dict[str, Any] | None = None,
    out_dir: pathlib.Path | None = None,
    adapter: DecisionAdapter | None = None,
    flag_risk_threshold: float = DEFAULT_ACCEPT_MAX_RISK,
    flag_score_max: float = 2.0,
    image_resolution: str = "ultra_high",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run the 360-degree contact-sheet defect hunter and emit compact JSON repair tickets."""
    if sweep_dir is None and not socket_path:
        raise ValueError("Either sweep_dir or socket_path is required for hunt_defects")
    if out_dir is not None and out_dir.is_symlink():
        raise AssetValidationError(f"Symlink out_dir rejected: {out_dir}")

    if dry_run and sweep_dir is None:
        return {
            "ok": True,
            "dry_run": True,
            "socket_path": socket_path,
            "orbit_args": dict(orbit_args or {}),
            "views_inspected": 0,
            "views_flagged": 0,
            "promotion_blocked": False,
            "incremental_cost_usd": 0.0,
            "historical_cached_cost_usd": 0.0,
            "total_cost_usd": 0.0,
            "tickets": [],
            "note": "dry-run preview: live orbit_sweep and filesystem writes skipped",
        }

    client: FlintwakeMcpClient | None = None
    owns_adapter = adapter is None
    active_adapter: DecisionAdapter | None = None
    orig_cam_path: str | None = None
    orig_cam_props: dict[str, Any] | None = None
    orig_cam_global_xf: list[float] | None = None
    cam_mutated = False
    restore_error: str | None = None
    try:
        if socket_path and not dry_run:
            client = FlintwakeMcpClient(socket_path, timeout=30.0)
            client.connect()

        if sweep_dir is None:
            assert client is not None
            payload, is_err, _ = client.call_tool("orbit_sweep", orbit_args or {})
            if is_err:
                raise RuntimeError(f"orbit_sweep failed: {payload}")
            manifest = payload
            sweep_root_unres = pathlib.Path(str(payload["dir"]))
        else:
            sweep_root_unres = sweep_dir
            manifest_path = _confine_manifest_file("manifest.json", sweep_root_unres, label="manifest", require_bare=True)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        if sweep_root_unres.is_symlink():
            raise AssetValidationError(f"Symlink sweep_dir rejected: {sweep_root_unres}")
        sweep_root = sweep_root_unres.resolve()

        if not isinstance(manifest, dict):
            raise AssetValidationError("orbit_sweep manifest must be a JSON object")

        manifest_errors: list[str] = []
        # Strict presence checks: fail closed on missing render_valid, shader_error_count, or view_count!
        if manifest.get("render_valid") is not True:
            manifest_errors.append(f"orbit_sweep_render_invalid:{manifest.get('render_valid')!r}")
        if "shader_error_count" not in manifest:
            manifest_errors.append("orbit_sweep_missing_shader_error_count")
        else:
            sh_errs = manifest["shader_error_count"]
            if isinstance(sh_errs, bool) or not isinstance(sh_errs, int) or sh_errs != 0:
                manifest_errors.append(f"orbit_sweep_shader_errors:{sh_errs!r}")
        views_raw = manifest.get("views")
        if not isinstance(views_raw, list) or not views_raw:
            manifest_errors.append("orbit_sweep_empty_views")
            views = []
        else:
            views = list(views_raw)
        if "view_count" not in manifest:
            manifest_errors.append("orbit_sweep_missing_view_count")
        else:
            decl_cnt = manifest["view_count"]
            if isinstance(decl_cnt, bool) or not isinstance(decl_cnt, int) or decl_cnt != len(views):
                manifest_errors.append(f"orbit_sweep_view_count_mismatch:{decl_cnt!r}!={len(views)}")
        seen_idx: set[int] = set()
        for v in views:
            if not isinstance(v, dict) or isinstance(v.get("index"), bool) or not isinstance(v.get("index"), int):
                manifest_errors.append("orbit_sweep_malformed_view_index")
                break
            if int(v["index"]) in seen_idx:
                manifest_errors.append(f"orbit_sweep_duplicate_view_index:{v['index']}")
                break
            seen_idx.add(int(v["index"]))

        cs_raw = str(manifest.get("contact_sheet") or "contact_sheet.png")
        contact_sheet = _confine_manifest_file(cs_raw, sweep_root_unres, label="contact_sheet")
        cs_meta = decode_png(contact_sheet, decode_pixels=False)
        cs_w, cs_h = int(cs_meta["width"]), int(cs_meta["height"])

        # Return early on structural view errors BEFORE _tile_rects_valid / per-view decoding!
        structural_errors = [
            e for e in manifest_errors
            if e in ("orbit_sweep_empty_views", "orbit_sweep_malformed_view_index")
            or e.startswith("orbit_sweep_duplicate_view_index:")
        ]
        if structural_errors:
            return {
                "ok": False,
                "dry_run": dry_run,
                "promotion_blocked": True,
                "sweep_dir": str(sweep_root),
                "contact_sheet": str(contact_sheet),
                "errors": manifest_errors,
                "views_inspected": len(views),
                "views_flagged": 0,
                "incremental_cost_usd": 0.0,
                "historical_cached_cost_usd": 0.0,
                "total_cost_usd": 0.0,
                "tickets": [],
            }

        if views:
            tr_err = _tile_rects_valid(views, cs_w, cs_h)
            if tr_err is not None:
                manifest_errors.append(tr_err)

        # Validate every view PNG strictly (bare filename, confinement, dimensions, real pixel_sha256) BEFORE dispatch!
        view_files: dict[int, pathlib.Path] = {}
        view_metas: dict[int, dict[str, Any]] = {}
        for v in views:
            idx = int(v["index"])
            vf_raw = str(v.get("file") or f"view_{idx:02d}.png")
            vf_path = _confine_manifest_file(vf_raw, sweep_root_unres, label=f"view[{idx}]", require_bare=True)
            vmeta = decode_png(vf_path, decode_pixels=True)
            view_files[idx] = vf_path
            # Drop raw pixel buffer immediately after verifying pixel_sha256 (avoids retaining ~2 GiB on 4K sweeps!).
            vmeta_slim = {k: val for k, val in vmeta.items() if k != "pixels"}
            view_metas[idx] = vmeta_slim
            if "width" not in v:
                manifest_errors.append(f"view_{idx}_missing_width")
            else:
                vw_decl = v["width"]
                if isinstance(vw_decl, bool) or not isinstance(vw_decl, int) or vw_decl != int(vmeta["width"]):
                    manifest_errors.append(f"view_{idx}_width_mismatch:{vw_decl!r}!={vmeta['width']}")
            if "height" not in v:
                manifest_errors.append(f"view_{idx}_missing_height")
            else:
                vh_decl = v["height"]
                if isinstance(vh_decl, bool) or not isinstance(vh_decl, int) or vh_decl != int(vmeta["height"]):
                    manifest_errors.append(f"view_{idx}_height_mismatch:{vh_decl!r}!={vmeta['height']}")
            raw_sha = v.get("pixel_sha256")
            if not isinstance(raw_sha, str) or not _HEX64_RE.fullmatch(raw_sha):
                manifest_errors.append(f"view_{idx}_bad_pixel_sha256")
            else:
                actual_sha = _rgba8_pixel_sha256(vmeta)
                if actual_sha is None or actual_sha != raw_sha:
                    manifest_errors.append(f"view_{idx}_pixel_sha256_mismatch")

        if manifest_errors:
            return {
                "ok": False,
                "dry_run": dry_run,
                "promotion_blocked": True,
                "sweep_dir": str(sweep_root),
                "contact_sheet": str(contact_sheet),
                "errors": manifest_errors,
                "views_inspected": len(views),
                "views_flagged": 0,
                "incremental_cost_usd": 0.0,
                "historical_cached_cost_usd": 0.0,
                "total_cost_usd": 0.0,
                "tickets": [],
            }

        raw_tickets_dir = out_dir if out_dir is not None else (sweep_root_unres / "defect_tickets")
        if raw_tickets_dir.is_symlink():
            raise AssetValidationError(f"Symlink tickets_dir rejected: {raw_tickets_dir}")
        tickets_dir = raw_tickets_dir.resolve()
        raw_crops_dir = tickets_dir / "crops"
        if raw_crops_dir.is_symlink():
            raise AssetValidationError(f"Symlink crops_dir rejected: {raw_crops_dir}")
        crops_dir = raw_crops_dir

        active_adapter = adapter if adapter is not None else GeminiDecision2Adapter()
        merged_noul: dict[str, dict[str, Any]] = {}
        merged_choice: dict[str, dict[str, Any]] = {}
        merged_score: dict[str, dict[str, Any]] = {}
        incremental_cost_usd = 0.0
        cached_cost_usd = 0.0
        batches = _chunk_questions_by_view(views)

        for b_qs in batches:
            resp = active_adapter.evaluate(
                text_input=(
                    f"360-degree Flintwake orbit_sweep contact sheet ({len(views)} labeled tiles, "
                    f"{manifest.get('cols', '?')}x{manifest.get('rows', '?')} grid)."
                ),
                image_paths=[contact_sheet],
                questions=b_qs,
                image_resolution=image_resolution,
                dry_run=dry_run,
            )
            call_cost = float(resp.get("cost_usd", 0.0))
            if resp.get("cache_hit") is True:
                cached_cost_usd += call_cost
            else:
                incremental_cost_usd += call_cost
            for s in resp.get("scores", []):
                merged_noul[str(s["question_id"])] = s
            for c in resp.get("choices", []):
                merged_choice[str(c["question_id"])] = c
            for sc in resp.get("score_answers", []):
                merged_score[str(sc["question_id"])] = sc

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "promotion_blocked": False,
                "sweep_dir": str(sweep_root),
                "contact_sheet": str(contact_sheet),
                "adapter_model": getattr(active_adapter, "model", "unknown"),
                "batches": len(batches),
                "views_inspected": len(views),
                "views_flagged": 0,
                "incremental_cost_usd": 0.0,
                "historical_cached_cost_usd": round(cached_cost_usd, 6),
                "total_cost_usd": 0.0,
                "tickets": [],
            }

        missing_answers: list[str] = []
        for v in views:
            idx = int(v["index"])
            if f"tile_{idx:02d}_defect" not in merged_noul:
                missing_answers.append(f"tile_{idx:02d}_defect")
            if f"tile_{idx:02d}_quadrant" not in merged_choice:
                missing_answers.append(f"tile_{idx:02d}_quadrant")
            if f"tile_{idx:02d}_quality" not in merged_score:
                missing_answers.append(f"tile_{idx:02d}_quality")
        if missing_answers:
            return {
                "ok": False,
                "dry_run": False,
                "promotion_blocked": True,
                "sweep_dir": str(sweep_root),
                "contact_sheet": str(contact_sheet),
                "errors": [f"missing_decision_answers:{','.join(missing_answers[:12])}"],
                "adapter_model": getattr(active_adapter, "model", "unknown"),
                "batches": len(batches),
                "views_inspected": len(views),
                "views_flagged": 0,
                "incremental_cost_usd": round(incremental_cost_usd, 6),
                "historical_cached_cost_usd": round(cached_cost_usd, 6),
                "total_cost_usd": round(incremental_cost_usd, 6),
                "tickets": [],
            }

        orig_cam_fov: float | None = None
        probe_viewport: dict[str, str] = {}
        probe_supports_cam_override = False
        probe_supports_cam_fov = False
        if client is not None:
            try:
                tlist = client.request("tools/list", {})
            except RuntimeError as exc:
                if not str(exc).startswith("RPC error "):
                    raise
                tlist = None
            if isinstance(tlist, dict) and isinstance(tlist.get("tools"), list):
                for tool_def in tlist["tools"]:
                    if isinstance(tool_def, dict) and tool_def.get("name") == "render_pixel_probe":
                        in_schema = tool_def.get("inputSchema")
                        t_props = in_schema.get("properties") if isinstance(in_schema, dict) else None
                        if isinstance(t_props, dict) and "camera_pos" in t_props and "camera_look_at" in t_props:
                            probe_supports_cam_override = True
                            probe_supports_cam_fov = "camera_fov" in t_props
                        break

            dv = manifest.get("diag_viewports")
            if not isinstance(dv, dict) or not dv.get("viewports"):
                dv_resp, dv_err, _ = client.call_tool("diag_viewports", {})
                dv = dv_resp if not dv_err else {}
            vp_list = dv.get("viewports", []) if isinstance(dv, dict) else []
            # A sweep of a SubViewport is probed there, with its own camera: only the root viewport takes a camera for one probe.
            swept = str(manifest.get("viewport") or "/root")
            probe_viewport = {} if swept == "/root" else {"viewport": swept}
            probe_supports_cam_override = probe_supports_cam_override and not probe_viewport
            entry = next((v for v in vp_list if isinstance(v, dict) and v.get("path", "/root") == swept), None)
            if entry is not None:
                cand_cam = entry.get("active_camera_3d")
                if isinstance(cand_cam, str) and cand_cam.strip():
                    orig_cam_path = cand_cam.strip()
                    insp, i_err, _ = client.call_tool("node_inspect", {"path": orig_cam_path, "include_defaults": True})
                    if not i_err and isinstance(insp, dict):
                        props = insp.get("properties", {}) if isinstance(insp.get("properties"), dict) else insp
                        proj = props.get("projection")
                        if (
                            not isinstance(proj, bool)
                            and proj == 0
                            and isinstance(props.get("fov"), (int, float))
                            and not isinstance(props.get("fov"), bool)
                            and math.isfinite(float(props["fov"]))
                        ):
                            orig_cam_fov = float(props["fov"])
                        if "global_transform" in props and isinstance(props["global_transform"], list) and len(props["global_transform"]) == 12:
                            # Strictly require standard perspective camera (projection==0, non-bool, no custom proj/offsets/keep_aspect override).
                            h_off = props.get("h_offset", 0.0)
                            v_off = props.get("v_offset", 0.0)
                            custom_proj = props.get("metadata/flintwake_custom_projection") or props.get("flintwake_custom_projection")
                            keep_aspect = props.get("keep_aspect", 1)
                            persp_ok = (
                                not isinstance(proj, bool)
                                and proj == 0
                                and not custom_proj
                                and (isinstance(h_off, (int, float)) and not isinstance(h_off, bool) and float(h_off) == 0.0)
                                and (isinstance(v_off, (int, float)) and not isinstance(v_off, bool) and float(v_off) == 0.0)
                                and (not isinstance(keep_aspect, bool) and keep_aspect in (1, None))
                            )
                            if not persp_ok:
                                orig_cam_props = None
                            else:
                                captured: dict[str, Any] = {}
                                if isinstance(props.get("transform"), list) and len(props["transform"]) == 12:
                                    captured["transform"] = props["transform"]
                                else:
                                    captured["global_transform"] = props["global_transform"]
                                if "fov" in props:
                                    captured["fov"] = props["fov"]
                                orig_cam_props = captured
                                orig_cam_global_xf = list(props["global_transform"])

        def _restore_and_verify_camera() -> str | None:
            assert client is not None and orig_cam_path is not None and orig_cam_props is not None
            _, r_err, _ = client.call_tool("node_set", {"path": orig_cam_path, "set": orig_cam_props})
            if r_err:
                return "camera_restore_failed"
            # Flush restored camera pose into framebuffer FIRST, then read back pose+FOV after redraw!
            cf, f_err, _ = client.call_tool("capture_frame", {"step": 1, "save_png": False})
            if f_err or not isinstance(cf, dict) or cf.get("render_valid") is not True:
                return "camera_restore_redraw_failed"
            rb, rb_err, _ = client.call_tool("node_inspect", {"path": orig_cam_path, "include_defaults": True})
            rb_props = rb.get("properties", {}) if (not rb_err and isinstance(rb, dict) and isinstance(rb.get("properties"), dict)) else {}
            rb_pose_ok = orig_cam_global_xf is not None and _transform_close(rb_props.get("global_transform"), orig_cam_global_xf)
            rb_fov_ok = "fov" not in orig_cam_props or (
                isinstance(rb_props.get("fov"), (int, float))
                and not isinstance(rb_props.get("fov"), bool)
                and abs(float(rb_props["fov"]) - float(orig_cam_props["fov"])) <= 1e-2
            )
            if not (rb_pose_ok and rb_fov_ok):
                return "camera_restore_readback_mismatch"
            return None

        crops_dir.mkdir(parents=True, exist_ok=True)
        tickets: list[dict[str, Any]] = []
        for v in views:
            idx = int(v["index"])
            name = _sanitize_view_name(v.get("name"), idx)
            noul_a = merged_noul[f"tile_{idx:02d}_defect"]
            choice_a = merged_choice[f"tile_{idx:02d}_quadrant"]
            score_a = merged_score[f"tile_{idx:02d}_quality"]

            risk = float(noul_a["risk"])
            quad = str(choice_a["choice"])
            qscore = float(score_a["score"])

            reasons: list[str] = []
            if risk >= flag_risk_threshold:
                reasons.append(f"risk={risk:.3f}>={flag_risk_threshold:.3f}")
            if quad in QUADRANTS:
                reasons.append(f"quadrant={quad}")
            if qscore <= flag_score_max:
                reasons.append(f"score={qscore:.2f}<={flag_score_max:.2f}")
            if not reasons:
                continue

            target_quad = quad if quad in QUADRANTS else "none"
            view_file = view_files[idx]
            vw = int(view_metas[idx]["width"])
            vh = int(view_metas[idx]["height"])
            px, py, box = _quadrant_center_and_box(max(1, vw), max(1, vh), target_quad)

            out_crop = crops_dir / f"tile_{idx:02d}_{name}_{target_quad}.png"
            _crop_png_region(view_file, box, out_crop, project_root=crops_dir)

            world_pos = None
            node_path = None
            material_path = None
            flintwake_source = None
            probe_camera_matched = False

            if client is not None:
                v_pos = v.get("pos")
                v_look = v.get("look_at")
                want_fov = v.get("fov")
                want_fov_valid = want_fov is None or (
                    not isinstance(want_fov, bool)
                    and isinstance(want_fov, (int, float))
                    and math.isfinite(float(want_fov))
                    and 1.0 <= float(want_fov) <= 179.0
                )
                non_degen = (
                    _is_finite_vec3(v_pos)
                    and _is_finite_vec3(v_look)
                    and sum((float(a) - float(b)) ** 2 for a, b in zip(v_pos, v_look)) >= 1e-12
                )
                if probe_supports_cam_override and (want_fov is None or probe_supports_cam_fov):
                    if non_degen and want_fov_valid:
                        gt = _look_at_transform(v_pos, v_look)
                        probe_req: dict[str, Any] = {
                            "x": px,
                            "y": py,
                            "radius": 2,
                            "step": 0,
                            "camera_pos": [float(c) for c in v_pos],
                            "camera_look_at": [float(c) for c in v_look],
                        }
                        if want_fov is not None:
                            probe_req["camera_fov"] = float(want_fov)
                        probe, p_err, _ = client.call_tool("render_pixel_probe", probe_req)
                        if not p_err and isinstance(probe, dict) and probe.get("render_valid") is True:
                            vp_sz = probe.get("viewport_size")
                            vp_ok = vp_sz is None or (
                                isinstance(vp_sz, list)
                                and len(vp_sz) == 2
                                and not any(isinstance(d, bool) or not isinstance(d, int) for d in vp_sz)
                                and [vp_sz[0], vp_sz[1]] == [vw, vh]
                            )
                            cam_meta = probe.get("camera")
                            exp_fwd = (-gt[6], -gt[7], -gt[8])
                            exp_fov = float(want_fov) if want_fov is not None else (orig_cam_fov if orig_cam_fov is not None else 75.0)
                            meta_ok = vp_ok and isinstance(cam_meta, dict)
                            if meta_ok:
                                c_path = cam_meta.get("path")
                                c_orig = cam_meta.get("origin")
                                c_fwd = cam_meta.get("forward")
                                c_fov = cam_meta.get("fov")
                                fov_ok_meta = (
                                    isinstance(c_fov, (int, float))
                                    and not isinstance(c_fov, bool)
                                    and math.isfinite(float(c_fov))
                                    and abs(float(c_fov) - exp_fov) <= 1e-2
                                )
                                meta_ok = (
                                    cam_meta.get("override") is True
                                    and cam_meta.get("has_custom_projection") is False
                                    and cam_meta.get("is_orthogonal") is False
                                    and isinstance(c_path, str)
                                    and bool(c_path)
                                    and _is_finite_vec3(c_orig)
                                    and all(abs(float(a) - float(b)) <= 1e-2 for a, b in zip(c_orig, v_pos))
                                    and fov_ok_meta
                                    and _is_finite_vec3(c_fwd)
                                    and all(abs(float(a) - float(b)) <= 1e-2 for a, b in zip(c_fwd, exp_fwd))
                                )
                            if meta_ok:
                                probe_camera_matched = True
                                hits = [] if probe.get("truncated") else probe.get("hits") or []  # Truncated: a nearer mesh may be missing.
                                if hits:
                                    top = hits[0]
                                    world_pos = top.get("world_pos") or top.get("position")
                                    node_path = top.get("node_path")
                                    material_path = top.get("material_path") or top.get("material")
                                    flintwake_source = top.get("flintwake_source")
                elif orig_cam_path and orig_cam_props is not None:
                    can_set_fov = want_fov is None or ("fov" in orig_cam_props)
                    if non_degen and want_fov_valid and can_set_fov:
                        gt = _look_at_transform(v_pos, v_look)
                        set_props: dict[str, Any] = {"global_transform": gt}
                        if want_fov is not None:
                            set_props["fov"] = float(want_fov)
                        # Arm restore BEFORE calling node_set in case reply is lost after camera mutated!
                        cam_mutated = True
                        _, s_err, _ = client.call_tool("node_set", {"path": orig_cam_path, "set": set_props})
                        if not s_err:
                            # Read-back verifies camera actually reached target world pose (+ fov) before attributing hits!
                            rb, rb_err, _ = client.call_tool("node_inspect", {"path": orig_cam_path, "include_defaults": True})
                            rb_props = rb.get("properties", {}) if (not rb_err and isinstance(rb, dict) and isinstance(rb.get("properties"), dict)) else {}
                            pose_ok = _transform_close(rb_props.get("global_transform"), gt)
                            fov_ok = want_fov is None or (
                                isinstance(rb_props.get("fov"), (int, float))
                                and not isinstance(rb_props.get("fov"), bool)
                                and abs(float(rb_props["fov"]) - float(want_fov)) <= 1e-2
                            )
                            if pose_ok and fov_ok:
                                probe, p_err, _ = client.call_tool(
                                    "render_pixel_probe", {"x": px, "y": py, "radius": 2, "step": 1, **probe_viewport}
                                )
                                if not p_err and isinstance(probe, dict) and probe.get("render_valid") is True:
                                    vp_sz = probe.get("viewport_size")
                                    vp_ok = vp_sz is None or (
                                        isinstance(vp_sz, list)
                                        and len(vp_sz) == 2
                                        and not any(isinstance(d, bool) or not isinstance(d, int) for d in vp_sz)
                                        and [vp_sz[0], vp_sz[1]] == [vw, vh]
                                    )
                                    # Match nested `probe["camera"]` schema verbatim from agent_render_probe.cpp:1264-1285.
                                    cam_meta = probe.get("camera")
                                    exp_fwd = (-gt[6], -gt[7], -gt[8])
                                    meta_ok = vp_ok and isinstance(cam_meta, dict)
                                    if meta_ok:
                                        c_path = cam_meta.get("path")
                                        c_orig = cam_meta.get("origin")
                                        c_fwd = cam_meta.get("forward")
                                        c_fov = cam_meta.get("fov")
                                        exp_fov = want_fov if want_fov is not None else orig_cam_props.get("fov")
                                        fov_ok_meta = (
                                            exp_fov is not None
                                            and isinstance(c_fov, (int, float))
                                            and not isinstance(c_fov, bool)
                                            and math.isfinite(float(c_fov))
                                            and abs(float(c_fov) - float(exp_fov)) <= 1e-2
                                        )
                                        meta_ok = (
                                            cam_meta.get("has_custom_projection") is False
                                            and cam_meta.get("is_orthogonal") is False
                                            and isinstance(c_path, str)
                                            and c_path == orig_cam_path
                                            and _is_finite_vec3(c_orig)
                                            and all(abs(float(a) - float(b)) <= 1e-2 for a, b in zip(c_orig, v_pos))
                                            and fov_ok_meta
                                            and _is_finite_vec3(c_fwd)
                                            and all(abs(float(a) - float(b)) <= 1e-2 for a, b in zip(c_fwd, exp_fwd))
                                        )
                                    if meta_ok:
                                        probe_camera_matched = True
                                        hits = [] if probe.get("truncated") else probe.get("hits") or []  # Truncated: a nearer mesh may be missing.
                                        if hits:
                                            top = hits[0]
                                            world_pos = top.get("world_pos") or top.get("position")
                                            node_path = top.get("node_path")
                                            material_path = top.get("material_path") or top.get("material")
                                            flintwake_source = top.get("flintwake_source")

            tickets.append({
                "tile": idx,
                "view_name": name,
                "quadrant": target_quad,
                "flagged_reasons": reasons,
                "scores": {
                    "defect_risk": round(risk, 6),
                    "quality_score": round(qscore, 6),
                    "quadrant_confidence": round(float(choice_a.get("confidence", 0.0)), 6),
                    "quadrant_probs": choice_a.get("probabilities", {}),
                },
                "camera_pos": v.get("pos"),
                "camera_look_at": v.get("look_at"),
                "camera_fov": v.get("fov"),
                "probe_camera_matched": probe_camera_matched,
                "world_pos": world_pos,
                "node_path": node_path,
                "material": material_path,
                "material_path": material_path,
                "flintwake_source": flintwake_source,
                "probe_pixel": [px, py],
                "crop_png": str(out_crop),
            })

        # Restore camera pose BEFORE assembling/writing report so restore failures flip ok=False!
        if cam_mutated and client is not None and orig_cam_path and orig_cam_props:
            try:
                restore_error = _restore_and_verify_camera()
            except Exception as exc:
                restore_error = str(exc)
            finally:
                cam_mutated = False

        report_errors: list[str] = []
        if restore_error is not None:
            report_errors.append(restore_error)
        report = {
            "ok": restore_error is None,
            "dry_run": False,
            "promotion_blocked": len(tickets) > 0 or restore_error is not None,
            "sweep_dir": str(sweep_root),
            "contact_sheet": str(contact_sheet),
            "adapter_model": getattr(active_adapter, "model", "unknown"),
            "batches": len(batches),
            "views_inspected": len(views),
            "views_flagged": len(tickets),
            "incremental_cost_usd": round(incremental_cost_usd, 6),
            "historical_cached_cost_usd": round(cached_cost_usd, 6),
            "total_cost_usd": round(incremental_cost_usd, 6),
            "errors": report_errors,
            "tickets": tickets,
        }
        report_path = tickets_dir / "repair_tickets.json"
        atomic_write_bytes(report_path, (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8"), project_root=tickets_dir)
        report["report_path"] = str(report_path)
        return report
    except BaseException as primary_exc:
        if cam_mutated and client is not None and orig_cam_path and orig_cam_props:
            try:
                r_err = _restore_and_verify_camera()
                if r_err is not None:
                    primary_exc.add_note(f"camera_restore_error={r_err}")
            except BaseException as r_exc:
                primary_exc.add_note(f"camera_restore_error={type(r_exc).__name__}: {r_exc}")
            finally:
                cam_mutated = False
        if owns_adapter and active_adapter is not None and hasattr(active_adapter, "close"):
            try:
                active_adapter.close()  # type: ignore[attr-defined]
            except BaseException as a_exc:
                primary_exc.add_note(f"adapter_close_error={type(a_exc).__name__}: {a_exc}")
            finally:
                owns_adapter = False
        if client is not None:
            try:
                client.close()
            except BaseException as c_exc:
                primary_exc.add_note(f"client_close_error={type(c_exc).__name__}: {c_exc}")
            finally:
                client = None
        raise
    finally:
        if owns_adapter and active_adapter is not None and hasattr(active_adapter, "close"):
            try:
                active_adapter.close()  # type: ignore[attr-defined]
            except Exception:
                pass
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
