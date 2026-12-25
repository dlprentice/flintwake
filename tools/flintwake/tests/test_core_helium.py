#!/usr/bin/env python3
"""Live RTX 4060 & Zero-AI-Amnesia verification suite for Flintwake Helium core upgrades.

Proves all 4 upgrades independently with Vulkan syncval (`--gpu-validation=sync`):
  1. Per-viewport directional shadow opt-out (`flintwake_directional_shadow_mode = "off"`)
     across Forward+ and Forward Mobile without mutating global directional_shadow_count
     or main viewport shadow transforms, while keeping positional shadows intact.
  2. Extended `diag_viewports` MCP tool (#18) cost/waste telemetry (`render_size`,
     `scaling_3d_mode`, `use_taa`, `directional_shadow_mode`, `directional_shadow_passes`,
     `positional_shadow_atlas_size`) staying at 23/23 tools and <= 3,000 tokens.
  3. Additive spatial shader `render_mode fog_blend;` across Forward+ (depth + volumetric,
     depth-only, volumetric-only, legacy fog blending) and Forward Mobile (depth fog),
     preserving `FOG_DISABLED`, unwritten-branch identity, and stock `CUSTOM_FOG_USED`.
  4. Opt-in 16-bit PNG import preservation (`png/preserve_16bit`, default false):
     >10,000 distinct uint16 levels preserved in `Image::FORMAT_R16` and live RTX 4060
     `VK_FORMAT_R16_UNORM` GPU shader sampling, while default `false` stays stock 8-bit.
"""
from __future__ import annotations

import json
import math
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import zlib

from gpu_queue import exclusive_card
from test_api_compatibility import EXPECTED_CORE_HASH, EXPECTED_EDITOR_HASH

from phase1b_verify import (
    FlintwakeMcpClient,
    GPU_LOCK,
    ROOT,
    clean_env,
    find_editor_bin,
    stop_engine,
    wait_for_socket,
)
from phase2c_verify import (
    assert_clean_syncval_log,
    call_ok,
    layers_env,
    read_png_rgba8,
)

QA_DIR = pathlib.Path("/var/tmp/flintwake-qa-helium")


def isolated_env(extra_vk: bool = False) -> dict[str, str]:
    env = clean_env()
    xdg = QA_DIR / "xdg"
    for sub in ("config", "data", "cache"):
        (xdg / sub).mkdir(parents=True, exist_ok=True)
    env["XDG_CONFIG_HOME"] = str(xdg / "config")
    env["XDG_DATA_HOME"] = str(xdg / "data")
    env["XDG_CACHE_HOME"] = str(xdg / "cache")
    if extra_vk:
        env = layers_env(env)
    return env


def write_png_raw(
    path: pathlib.Path,
    width: int,
    height: int,
    bit_depth: int,
    color_type: int,
    rows: list[bytes],
    *,
    trns: bytes | None = None,
    interlace: int = 0,
    raw_override: bytes | None = None,
) -> None:
    """Write an uncompressed/zlib PNG with zero external dependencies."""
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    raw = raw_override if raw_override is not None else b"".join(b"\x00" + r for r in rows)
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, interlace)
    parts = [b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", ihdr)]
    if trns is not None:
        parts.append(chunk(b"tRNS", trns))
    parts.append(chunk(b"IDAT", zlib.compress(raw, 6)))
    parts.append(chunk(b"IEND", b""))
    path.write_bytes(b"".join(parts))


def encode_adam7_raw(width: int, height: int, bpp: int, rows: list[bytes]) -> bytes:
    """Encode uncompressed scanlines into Adam7 interlaced PNG raw bytes."""
    passes = (
        (0, 0, 8, 8),
        (4, 0, 8, 8),
        (0, 4, 4, 8),
        (2, 0, 4, 4),
        (0, 2, 2, 4),
        (1, 0, 2, 2),
        (0, 1, 1, 2),
    )
    out = bytearray()
    for x0, y0, dx, dy in passes:
        for y in range(y0, height, dy):
            row_xs = list(range(x0, width, dx))
            if not row_xs:
                continue
            out.append(0)
            src = rows[y]
            for x in row_xs:
                out.extend(src[x * bpp : (x + 1) * bpp])
    return bytes(out)


def write_project(proj: pathlib.Path, width: int, height: int, main_scene: str, method: str = "forward_plus", extra_config: str = "") -> None:
    proj.mkdir(parents=True, exist_ok=True)
    feature = "Forward Plus" if method == "forward_plus" else "Mobile"
    (proj / "project.godot").write_text(
        "config_version=5\n\n"
        "[application]\n"
        "config/name=\"FlintwakeHeliumVerify\"\n"
        f"run/main_scene=\"{main_scene}\"\n"
        f"config/features=PackedStringArray(\"4.8\", \"{feature}\")\n\n"
        "[display]\n"
        f"window/size/viewport_width={width}\n"
        f"window/size/viewport_height={height}\n"
        "window/stretch/mode=\"disabled\"\n\n"
        "[rendering]\n"
        f"renderer/rendering_method=\"{method}\"\n"
        "environment/defaults/default_clear_color=Color(0.0, 0.0, 0.0, 1.0)\n"
        f"{extra_config}"
    )


def start_mcp_engine(editor: pathlib.Path, proj: pathlib.Path, work: pathlib.Path, method: str = "forward_plus", extra_args: list[str] | None = None) -> tuple[subprocess.Popen[str], pathlib.Path, pathlib.Path, int]:
    sock_dir = work / "sock"
    sock_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(sock_dir, 0o700)
    sock_path = sock_dir / "mcp.sock"
    if sock_path.exists():
        sock_path.unlink()
    journal_dir = work / "journal"
    ev_path = work / "events.jsonl"
    ev_fd = os.open(ev_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    cmd = [
        str(editor),
        "--path", str(proj),
        "--display-driver", "offscreen",
        "--audio-driver", "Dummy",
        "--rendering-method", method,
        "--gpu-validation=sync",
        "--sim-clock",
        "--mcp-paused",
        f"--mcp-socket={sock_path}",
        f"--mcp-journal={journal_dir}",
        f"--error-fd={ev_fd}",
    ]
    if extra_args:
        cmd.extend(extra_args)
    proc = subprocess.Popen(
        cmd,
        env=isolated_env(extra_vk=True),
        pass_fds=(ev_fd,),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    os.close(ev_fd)
    wait_for_socket(sock_path, proc, timeout=30.0)
    return proc, sock_path, ev_path, ev_fd


def check_schema_and_hashes(editor: pathlib.Path) -> None:
    print("[HELIUM-0] Checking MCP schema budget (23/23, <=3000 tokens) & ClassDB hashes...", flush=True)
    work = QA_DIR / "schema-hashes"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)

    r = subprocess.run(
        [str(editor), "--headless", "--dump-mcp-schema"],
        env=isolated_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    raw = r.stdout.strip()
    data = json.loads(raw)
    tools = data["tools"]
    est_tokens = math.ceil(len(raw.encode("utf-8")) / 3.5)
    assert len(tools) == 23, f"Expected 23/23 tools, got {len(tools)}"
    assert est_tokens <= 3000, f"MCP schema exceeds 3000 tokens: {est_tokens}"

    skills_dir = work / "skills"
    subprocess.run(
        [str(editor), "--headless", "--dump-skills", str(skills_dir)],
        env=isolated_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    summary = json.loads((skills_dir / "classdb_summary.json").read_text())
    assert summary["core_api_hash"] == EXPECTED_CORE_HASH, summary
    assert summary["editor_api_hash"] == EXPECTED_EDITOR_HASH, summary
    print(f"  PASS: {len(tools)}/23 MCP tools (~{est_tokens}/3000 tokens, {len(raw.encode('utf-8'))} B), CORE={EXPECTED_CORE_HASH}, EDITOR={EXPECTED_EDITOR_HASH}", flush=True)


def run_shadow_and_diag_case(editor: pathlib.Path, method: str) -> None:
    print(f"[HELIUM-1/2] Directional shadow opt-out & diag_viewports ({method}, RTX 4060 syncval)...", flush=True)
    work = QA_DIR / f"shadow-{method}"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    extra_cfg = (
        "lights_and_shadows/directional_shadow/size=2048\n"
        "scaling_3d/mode=0\n"
        "scaling_3d/scale=0.5\n"
        "anti_aliasing/quality/use_taa=true\n" if method == "forward_plus" else
        "lights_and_shadows/directional_shadow/size=2048\n"
        "scaling_3d/mode=0\n"
        "scaling_3d/scale=0.5\n"
    )
    write_project(proj, 640, 360, "res://main.tscn", method=method, extra_config=extra_cfg)

    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "var svp_off: SubViewport\n"
        "var svp_def: SubViewport\n"
        "func _ready() -> void:\n"
        "\tvar env := Environment.new()\n"
        "\tenv.background_mode = Environment.BG_COLOR\n"
        "\tenv.background_color = Color(0.02, 0.04, 0.08)\n"
        "\tenv.ambient_light_source = Environment.AMBIENT_SOURCE_DISABLED\n"
        "\tvar we := WorldEnvironment.new()\n"
        "\twe.environment = env\n"
        "\tadd_child(we)\n"
        "\n"
        "\tvar sun := DirectionalLight3D.new()\n"
        "\tsun.rotation_degrees = Vector3(-90.0, 0.0, 0.0)\n"
        "\tsun.light_energy = 1.6\n"
        "\tsun.shadow_enabled = true\n"
        "\tsun.light_cull_mask = 1\n"
        "\tsun.shadow_bias = 0.02\n"
        "\tsun.shadow_normal_bias = 0.0\n"
        "\tsun.directional_shadow_mode = DirectionalLight3D.SHADOW_PARALLEL_4_SPLITS\n"
        "\tsun.directional_shadow_max_distance = 40.0\n"
        "\tadd_child(sun)\n"
        "\n"
        "\tvar white_mat := StandardMaterial3D.new()\n"
        "\twhite_mat.albedo_color = Color(1.0, 1.0, 1.0)\n"
        "\twhite_mat.roughness = 1.0\n"
        "\n"
        "\t# Left floor at x=-3 receives directional sun + blocker above\n"
        "\tvar floor_l := MeshInstance3D.new()\n"
        "\tvar fl_box := BoxMesh.new()\n"
        "\tfl_box.size = Vector3(4.0, 0.2, 4.0)\n"
        "\tfloor_l.mesh = fl_box\n"
        "\tfloor_l.position = Vector3(-3.0, -0.1, 0.0)\n"
        "\tfloor_l.material_override = white_mat\n"
        "\tadd_child(floor_l)\n"
        "\n"
        "\tvar blocker := MeshInstance3D.new()\n"
        "\tvar b_box := BoxMesh.new()\n"
        "\tb_box.size = Vector3(2.4, 0.4, 2.4)\n"
        "\tblocker.mesh = b_box\n"
        "\tblocker.position = Vector3(-3.0, 2.2, 0.0)\n"
        "\tblocker.material_override = white_mat\n"
        "\tadd_child(blocker)\n"
        "\n"
        "\t# Right floor at x=+3 receives SpotLight3D ONLY (layer 2, positional shadow) with blocker above\n"
        "\tvar floor_r := MeshInstance3D.new()\n"
        "\tvar fr_box := BoxMesh.new()\n"
        "\tfr_box.size = Vector3(4.0, 0.2, 4.0)\n"
        "\tfloor_r.mesh = fr_box\n"
        "\tfloor_r.layers = 2\n"
        "\tfloor_r.position = Vector3(3.0, -0.1, 0.0)\n"
        "\tfloor_r.material_override = white_mat\n"
        "\tadd_child(floor_r)\n"
        "\n"
        "\tvar spot := SpotLight3D.new()\n"
        "\tspot.position = Vector3(3.0, 4.0, 0.0)\n"
        "\tspot.rotation_degrees = Vector3(-90.0, 0.0, 0.0)\n"
        "\tspot.light_energy = 10.0\n"
        "\tspot.layers = 2\n"
        "\tspot.light_cull_mask = 2\n"
        "\tspot.spot_range = 12.0\n"
        "\tspot.spot_angle = 40.0\n"
        "\tspot.shadow_enabled = true\n"
        "\tadd_child(spot)\n"
        "\n"
        "\tvar spot_blocker := MeshInstance3D.new()\n"
        "\tvar sb_box := BoxMesh.new()\n"
        "\tsb_box.size = Vector3(1.0, 0.4, 1.0)\n"
        "\tspot_blocker.mesh = sb_box\n"
        "\tspot_blocker.layers = 2\n"
        "\tspot_blocker.position = Vector3(3.0, 2.0, 0.0)\n"
        "\tspot_blocker.material_override = white_mat\n"
        "\tadd_child(spot_blocker)\n"
        "\n"
        "\tvar main_cam := Camera3D.new()\n"
        "\tmain_cam.projection = Camera3D.PROJECTION_ORTHOGONAL\n"
        "\tmain_cam.size = 4.0\n"
        "\tmain_cam.position = Vector3(-3.0, 5.0, 0.0)\n"
        "\tmain_cam.rotation_degrees = Vector3(-90.0, 0.0, 0.0)\n"
        "\tmain_cam.cull_mask = 1\n"
        "\tmain_cam.current = true\n"
        "\tadd_child(main_cam)\n"
        "\n"
        "\t# SubViewport A: directional shadow opt-out ('off')\n"
        "\tsvp_off = SubViewport.new()\n"
        "\tsvp_off.name = 'SubOff'\n"
        "\tsvp_off.size = Vector2i(256, 256)\n"
        "\tsvp_off.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tsvp_off.positional_shadow_atlas_size = 1000\n"
        "\tsvp_off.world_3d = get_viewport().world_3d\n"
        "\tsvp_off.set_meta('flintwake_directional_shadow_mode', 'off')\n"
        "\tvar cam_off := Camera3D.new()\n"
        "\tcam_off.name = 'CamOff'\n"
        "\tcam_off.projection = Camera3D.PROJECTION_ORTHOGONAL\n"
        "\tcam_off.size = 4.0\n"
        "\tcam_off.position = Vector3(-3.0, 1.5, 0.0)\n"
        "\tcam_off.rotation_degrees = Vector3(-90.0, 0.0, 0.0)\n"
        "\tcam_off.current = true\n"
        "\tsvp_off.add_child(cam_off)\n"
        "\tadd_child(svp_off)\n"
        "\n"
        "\t# SubViewport B: default directional shadows (4 splits)\n"
        "\tsvp_def = SubViewport.new()\n"
        "\tsvp_def.name = 'SubDef'\n"
        "\tsvp_def.size = Vector2i(256, 256)\n"
        "\tsvp_def.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tsvp_def.positional_shadow_atlas_size = 512\n"
        "\tsvp_def.world_3d = get_viewport().world_3d\n"
        "\tvar cam_def := Camera3D.new()\n"
        "\tcam_def.name = 'CamDef'\n"
        "\tcam_def.projection = Camera3D.PROJECTION_ORTHOGONAL\n"
        "\tcam_def.size = 4.0\n"
        "\tcam_def.position = Vector3(-3.0, 1.5, 0.0)\n"
        "\tcam_def.rotation_degrees = Vector3(-90.0, 0.0, 0.0)\n"
        "\tcam_def.current = true\n"
        "\tsvp_def.add_child(cam_def)\n"
        "\tadd_child(svp_def)\n"
        "\n"
        "\t# SubViewport C: looking at positional SpotLight3D shadow with dir shadows 'off'\n"
        "\tvar svp_spot := SubViewport.new()\n"
        "\tsvp_spot.name = 'SubSpot'\n"
        "\tsvp_spot.size = Vector2i(256, 256)\n"
        "\tsvp_spot.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tsvp_spot.positional_shadow_atlas_size = 1024\n"
        "\tsvp_spot.world_3d = get_viewport().world_3d\n"
        "\tsvp_spot.set_meta('flintwake_directional_shadow_mode', 'off')\n"
        "\tvar cam_spot := Camera3D.new()\n"
        "\tcam_spot.name = 'CamSpot'\n"
        "\tcam_spot.projection = Camera3D.PROJECTION_ORTHOGONAL\n"
        "\tcam_spot.size = 4.0\n"
        "\tcam_spot.position = Vector3(3.0, 1.5, 0.0)\n"
        "\tcam_spot.rotation_degrees = Vector3(-90.0, 0.0, 0.0)\n"
        "\tcam_spot.cull_mask = 2\n"
        "\tcam_spot.current = true\n"
        "\tsvp_spot.add_child(cam_spot)\n"
        "\tadd_child(svp_spot)\n"
        "\n"
        "\t# Sample all three via tiny corner TextureRects (expand_mode set BEFORE texture/add_child so min size stays 64x64)\n"
        "\tfor i in range(3):\n"
        "\t\tvar tr := TextureRect.new()\n"
        "\t\tvar svp: SubViewport = [svp_off, svp_def, svp_spot][i]\n"
        "\t\ttr.name = 'Rect_' + svp.name\n"
        "\t\ttr.expand_mode = TextureRect.EXPAND_IGNORE_SIZE\n"
        "\t\ttr.texture = svp.get_texture()\n"
        "\t\ttr.custom_minimum_size = Vector2(32, 32)\n"
        "\t\ttr.position = Vector2(i * 36, 0)\n"
        "\t\tadd_child(tr)\n"
        "\t\ttr.size = Vector2(32, 32)\n"
        "\n"
        "\t# Place main_cam below blocker (y=2.2) looking straight down at floor_l\n"
        "\tmain_cam.position = Vector3(-3.0, 1.2, 0.0)\n"
        "\n"
        "func _input(event: InputEvent) -> void:\n"
        "\tif event is InputEventKey and event.pressed:\n"
        "\t\tif event.keycode == KEY_F6:\n"
        "\t\t\tsvp_off.remove_meta('flintwake_directional_shadow_mode')\n"
        "\t\t\tif svp_off.has_meta('flintwake_directional_shadow_mode'):\n"
        "\t\t\t\tpush_error('remove_meta left metadata present')\n"
        "\t\telif event.keycode == KEY_F7:\n"
        "\t\t\tsvp_off.set_meta('flintwake_directional_shadow_mode', 'off')\n"
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n\n"
        "[ext_resource type=\"Script\" path=\"res://main.gd\" id=\"1\"]\n\n"
        "[node name=\"Root\" type=\"Node3D\"]\n"
        "script = ExtResource(\"1\")\n"
    )

    proc, sock_path, ev_path, _ = start_mcp_engine(editor, proj, work, method=method)
    cli = FlintwakeMcpClient(str(sock_path))
    try:
        cli.connect()
        call_ok(cli, "step_frames", {"count": 4})

        dv = call_ok(cli, "diag_viewports")
        by_name = {v["path"].split("/")[-1]: v for v in dv["viewports"]}
        assert "root" in by_name and "SubOff" in by_name and "SubDef" in by_name and "SubSpot" in by_name, by_name

        # Verify every requested telemetry field exists on every viewport
        required_keys = {
            "render_size",
            "scaling_3d_mode",
            "use_taa",
            "directional_shadow_mode",
            "directional_shadow_passes",
            "positional_shadow_atlas_size",
        }
        for name, v in by_name.items():
            assert required_keys.issubset(v.keys()), f"{method}/{name}: missing {required_keys - set(v.keys())}"

        assert by_name["root"]["directional_shadow_mode"] == "default", by_name["root"]
        assert by_name["root"]["directional_shadow_passes"] == 4, by_name["root"]
        assert by_name["root"]["render_size"] == [320, 180], by_name["root"]
        assert by_name["root"]["render_target_size"] == [640, 360], by_name["root"]
        if method == "forward_plus":
            assert by_name["root"]["use_taa"] is True, by_name["root"]

        assert by_name["SubOff"]["directional_shadow_mode"] == "off", by_name["SubOff"]
        assert by_name["SubOff"]["directional_shadow_passes"] == 0, by_name["SubOff"]
        assert by_name["SubOff"]["positional_shadow_atlas_size"] == 1024, by_name["SubOff"]

        assert by_name["SubDef"]["directional_shadow_mode"] == "default", by_name["SubDef"]
        assert by_name["SubDef"]["directional_shadow_passes"] == 4, by_name["SubDef"]
        assert by_name["SubDef"]["positional_shadow_atlas_size"] == 512, by_name["SubDef"]

        assert by_name["SubSpot"]["directional_shadow_mode"] == "off", by_name["SubSpot"]
        assert by_name["SubSpot"]["directional_shadow_passes"] == 0, by_name["SubSpot"]

        # Pixel checks:
        # Center (128,128) is directly under occluder blocker; corner (200,200) is unoccluded lit floor.
        p_main_ctr = call_ok(cli, "render_pixel_probe", {"x": 320, "y": 180})["pixel_rgba8"]
        p_main_lit = call_ok(cli, "render_pixel_probe", {"x": 465, "y": 180})["pixel_rgba8"]
        p_off_ctr = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 128, "viewport": "/root/Root/SubOff"})["pixel_rgba8"]
        p_def_ctr = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 128, "viewport": "/root/Root/SubDef"})["pixel_rgba8"]
        p_spot_ctr = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 128, "viewport": "/root/Root/SubSpot"})["pixel_rgba8"]
        p_spot_lit = call_ok(cli, "render_pixel_probe", {"x": 224, "y": 128, "viewport": "/root/Root/SubSpot"})["pixel_rgba8"]

        print(
            f"  [{method}] main_ctr={p_main_ctr[:3]} main_lit={p_main_lit[:3]} "
            f"suboff_ctr={p_off_ctr[:3]} subdef_ctr={p_def_ctr[:3]} "
            f"subspot_ctr={p_spot_ctr[:3]} subspot_lit={p_spot_lit[:3]}",
            flush=True,
        )
        # Main & SubDef stay shadowed (dark under blocker, bright outside)
        assert p_main_ctr[0] < 40 and p_main_lit[0] > 140, (p_main_ctr, p_main_lit)
        assert p_def_ctr[0] < 40, p_def_ctr
        # SubOff skips directional shadow -> bright under blocker!
        assert p_off_ctr[0] > 140, p_off_ctr
        # SubSpot keeps positional SpotLight3D shadow intact (dark under spot_blocker, bright outside)!
        assert p_spot_ctr[0] < 40 and p_spot_lit[0] > 140, (p_spot_ctr, p_spot_lit)

        # Dynamic toggle: call REAL remove_meta() via KEY_F6 -> must restore 4 directional passes & dark shadow!
        call_ok(cli, "input_inject", {"kind": "key", "key": "F6", "pressed": True})
        call_ok(cli, "step_frames", {"count": 3})
        dv2 = call_ok(cli, "diag_viewports")
        by_name2 = {v["path"].split("/")[-1]: v for v in dv2["viewports"]}
        assert by_name2["SubOff"]["directional_shadow_mode"] == "default", by_name2["SubOff"]
        assert by_name2["SubOff"]["directional_shadow_passes"] == 4, by_name2["SubOff"]
        p_off_restored = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 128, "viewport": "/root/Root/SubOff"})["pixel_rgba8"]
        assert p_off_restored[0] < 40, f"SubOff failed to restore directional shadow: {p_off_restored}"

        # Toggle back to "off" via KEY_F7 -> 0 passes & bright again
        call_ok(cli, "input_inject", {"kind": "key", "key": "F7", "pressed": True})
        call_ok(cli, "step_frames", {"count": 3})
        dv3 = call_ok(cli, "diag_viewports")
        by_name3 = {v["path"].split("/")[-1]: v for v in dv3["viewports"]}
        assert by_name3["SubOff"]["directional_shadow_passes"] == 0, by_name3["SubOff"]
        p_off_reoff = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 128, "viewport": "/root/Root/SubOff"})["pixel_rgba8"]
        assert p_off_reoff[0] > 140, p_off_reoff
        print(f"  PASS [{method}]: real remove_meta toggle off(0)->default(4)->off(0), PoT atlas=1000->1024 & positional shadow intact!", flush=True)
    finally:
        cli.close()
        stop_engine(proc)

    assert_clean_syncval_log(ev_path, f"shadow-{method}")


def run_volumetric_fog_shadow_toggle_test(editor: pathlib.Path) -> None:
    print("[HELIUM-1B] Volumetric fog directional-shadow uniform-set rebuild toggle (off->remove_meta->off)...", flush=True)
    work = QA_DIR / "shadow-vfog-toggle"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    write_project(
        proj,
        320,
        180,
        "res://main.tscn",
        method="forward_plus",
        extra_config="lights_and_shadows/directional_shadow/size=2048\n",
    )
    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "var svp_off: SubViewport\n"
        "func _ready() -> void:\n"
        "\tvar env := Environment.new()\n"
        "\tenv.background_mode = Environment.BG_COLOR\n"
        "\tenv.background_color = Color(0.0, 0.0, 0.0)\n"
        "\tenv.ambient_light_source = Environment.AMBIENT_SOURCE_DISABLED\n"
        "\tenv.volumetric_fog_enabled = true\n"
        "\tenv.volumetric_fog_density = 0.18\n"
        "\tenv.volumetric_fog_albedo = Color(1.0, 1.0, 1.0)\n"
        "\tenv.volumetric_fog_emission_energy = 0.0\n"
        "\tenv.volumetric_fog_ambient_inject = 0.0\n"
        "\tenv.volumetric_fog_length = 24.0\n"
        "\tenv.volumetric_fog_temporal_reprojection_enabled = false\n"
        "\tvar we := WorldEnvironment.new()\n"
        "\twe.environment = env\n"
        "\tadd_child(we)\n"
        "\n"
        "\tvar sun := DirectionalLight3D.new()\n"
        "\tsun.rotation_degrees = Vector3(-90.0, 0.0, 0.0)\n"
        "\tsun.light_energy = 2.5\n"
        "\tsun.light_volumetric_fog_energy = 6.0\n"
        "\tsun.shadow_enabled = true\n"
        "\tsun.shadow_bias = 0.02\n"
        "\tsun.shadow_normal_bias = 0.0\n"
        "\tsun.directional_shadow_mode = DirectionalLight3D.SHADOW_PARALLEL_4_SPLITS\n"
        "\tsun.directional_shadow_max_distance = 40.0\n"
        "\tadd_child(sun)\n"
        "\n"
        "\tvar white_mat := StandardMaterial3D.new()\n"
        "\twhite_mat.albedo_color = Color(1.0, 1.0, 1.0)\n"
        "\twhite_mat.roughness = 1.0\n"
        "\n"
        "\tvar blocker := MeshInstance3D.new()\n"
        "\tvar bbox := BoxMesh.new()\n"
        "\tbbox.size = Vector3(4.0, 0.4, 24.0)\n"
        "\tblocker.mesh = bbox\n"
        "\tblocker.position = Vector3(-2.5, 4.5, -6.0)\n"
        "\tblocker.material_override = white_mat\n"
        "\tadd_child(blocker)\n"
        "\n"
        "\tvar main_cam := Camera3D.new()\n"
        "\tadd_child(main_cam)\n"
        "\tmain_cam.look_at_from_position(Vector3(0.0, 2.0, 7.0), Vector3(0.0, 1.0, 0.0), Vector3.UP)\n"
        "\tmain_cam.current = true\n"
        "\n"
        "\tsvp_off = SubViewport.new()\n"
        "\tsvp_off.name = 'SubOffFog'\n"
        "\tsvp_off.size = Vector2i(256, 256)\n"
        "\tsvp_off.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tsvp_off.world_3d = get_viewport().world_3d\n"
        "\t# Boot 'off' FIRST so VolumetricFog binds DEFAULT_RD_TEXTURE_BLACK initially!\n"
        "\tsvp_off.set_meta('flintwake_directional_shadow_mode', 'off')\n"
        "\tvar cam_off := Camera3D.new()\n"
        "\tcam_off.projection = Camera3D.PROJECTION_ORTHOGONAL\n"
        "\tcam_off.size = 8.0\n"
        "\tcam_off.position = Vector3(0.0, 1.5, 4.0)\n"
        "\tcam_off.current = true\n"
        "\tsvp_off.add_child(cam_off)\n"
        "\tadd_child(svp_off)\n"
        "\n"
        "func _input(event: InputEvent) -> void:\n"
        "\tif event is InputEventKey and event.pressed:\n"
        "\t\tif event.keycode == KEY_F6:\n"
        "\t\t\tsvp_off.remove_meta('flintwake_directional_shadow_mode')\n"
        "\t\telif event.keycode == KEY_F7:\n"
        "\t\t\tsvp_off.set_meta('flintwake_directional_shadow_mode', 'off')\n"
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n\n"
        "[ext_resource type=\"Script\" path=\"res://main.gd\" id=\"1\"]\n\n"
        "[node name=\"Root\" type=\"Node3D\"]\n"
        "script = ExtResource(\"1\")\n"
    )

    proc, sock_path, ev_path, _ = start_mcp_engine(editor, proj, work, method="forward_plus")
    cli = FlintwakeMcpClient(str(sock_path))
    try:
        cli.connect()
        call_ok(cli, "step_frames", {"count": 4})
        dv1 = {v["path"].split("/")[-1]: v for v in call_ok(cli, "diag_viewports")["viewports"]}
        assert dv1["SubOffFog"]["directional_shadow_passes"] == 0, dv1["SubOffFog"]
        # Probe volumetric fog column under blocker (left x=48) vs open sky (right x=208) against pure black bg
        p_off_l = call_ok(cli, "render_pixel_probe", {"x": 48, "y": 140, "viewport": "/root/Root/SubOffFog"})["pixel_rgba8"]
        p_off_r = call_ok(cli, "render_pixel_probe", {"x": 208, "y": 140, "viewport": "/root/Root/SubOffFog"})["pixel_rgba8"]
        print(f"  [vfog-toggle] off L={p_off_l[:3]} R={p_off_r[:3]}", flush=True)
        assert p_off_l[0] > 80 and p_off_r[0] > 80 and abs(p_off_l[0] - p_off_r[0]) < 20, (p_off_l, p_off_r)

        # Restore directional shadows via real remove_meta() -> VolumetricFog MUST rebuild binding 2 off BLACK!
        call_ok(cli, "input_inject", {"kind": "key", "key": "F6", "pressed": True})
        call_ok(cli, "step_frames", {"count": 4})
        dv2 = {v["path"].split("/")[-1]: v for v in call_ok(cli, "diag_viewports")["viewports"]}
        assert dv2["SubOffFog"]["directional_shadow_passes"] == 4, dv2["SubOffFog"]
        p_on_l = call_ok(cli, "render_pixel_probe", {"x": 48, "y": 140, "viewport": "/root/Root/SubOffFog"})["pixel_rgba8"]
        p_on_r = call_ok(cli, "render_pixel_probe", {"x": 208, "y": 140, "viewport": "/root/Root/SubOffFog"})["pixel_rgba8"]
        print(f"  [vfog-toggle] on  L={p_on_l[:3]} R={p_on_r[:3]}", flush=True)
        # Left fog column is shadowed by blocker; right fog column stays brightly sunlit (would be dark if stuck on BLACK!).
        assert p_on_r[0] > 80 and p_on_l[0] < p_on_r[0] - 40, (p_on_l, p_on_r)

        # Toggle back to 'off' -> 0 passes, uniform sunlit fog again, 0 sync hazards
        call_ok(cli, "input_inject", {"kind": "key", "key": "F7", "pressed": True})
        call_ok(cli, "step_frames", {"count": 4})
        dv3 = {v["path"].split("/")[-1]: v for v in call_ok(cli, "diag_viewports")["viewports"]}
        assert dv3["SubOffFog"]["directional_shadow_passes"] == 0, dv3["SubOffFog"]
        p_reoff_l = call_ok(cli, "render_pixel_probe", {"x": 48, "y": 140, "viewport": "/root/Root/SubOffFog"})["pixel_rgba8"]
        p_reoff_r = call_ok(cli, "render_pixel_probe", {"x": 208, "y": 140, "viewport": "/root/Root/SubOffFog"})["pixel_rgba8"]
        print(f"  [vfog-toggle] off L={p_reoff_l[:3]} R={p_reoff_r[:3]}", flush=True)
        assert p_reoff_l[0] > 80 and abs(p_reoff_l[0] - p_reoff_r[0]) < 20, (p_reoff_l, p_reoff_r)
        print("  PASS [vfog-toggle]: volumetric fog shadow uniform set rebuilt off BLACK->real->BLACK!", flush=True)
    finally:
        cli.close()
        stop_engine(proc)

    assert_clean_syncval_log(ev_path, "shadow-vfog-toggle")


def run_mobile_fresh_sun_transition_test(editor: pathlib.Path) -> None:
    print("[HELIUM-1C] Mobile fresh-sun off->remove_meta frame-0 cascade atlas_rect proof...", flush=True)
    work = QA_DIR / "shadow-mobile-fresh-sun"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    write_project(
        proj,
        320,
        180,
        "res://main.tscn",
        method="mobile",
        extra_config="lights_and_shadows/directional_shadow/size=2048\n",
    )
    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "var svp: SubViewport\n"
        "func _ready() -> void:\n"
        "\tvar env := Environment.new()\n"
        "\tenv.background_mode = Environment.BG_COLOR\n"
        "\tenv.background_color = Color(0.0, 0.0, 0.0)\n"
        "\tenv.ambient_light_source = Environment.AMBIENT_SOURCE_DISABLED\n"
        "\tvar we := WorldEnvironment.new()\n"
        "\twe.environment = env\n"
        "\tadd_child(we)\n"
        "\n"
        "\t# Put sun + floor + blocker on layer 2 so main viewport NEVER initializes sun's atlas_rect!\n"
        "\tvar sun := DirectionalLight3D.new()\n"
        "\tsun.layers = 2\n"
        "\tsun.light_cull_mask = 2\n"
        "\tsun.rotation_degrees = Vector3(-90.0, 0.0, 0.0)\n"
        "\tsun.light_energy = 1.6\n"
        "\tsun.shadow_enabled = true\n"
        "\tsun.shadow_bias = 0.02\n"
        "\tsun.shadow_normal_bias = 0.0\n"
        "\tsun.directional_shadow_mode = DirectionalLight3D.SHADOW_PARALLEL_4_SPLITS\n"
        "\tsun.directional_shadow_max_distance = 40.0\n"
        "\tadd_child(sun)\n"
        "\n"
        "\tvar white_mat := StandardMaterial3D.new()\n"
        "\twhite_mat.albedo_color = Color(1.0, 1.0, 1.0)\n"
        "\twhite_mat.roughness = 1.0\n"
        "\n"
        "\tvar fl := MeshInstance3D.new()\n"
        "\tvar fb := BoxMesh.new()\n"
        "\tfb.size = Vector3(4.0, 0.2, 4.0)\n"
        "\tfl.mesh = fb\n"
        "\tfl.layers = 2\n"
        "\tfl.position = Vector3(0.0, -0.1, 0.0)\n"
        "\tfl.material_override = white_mat\n"
        "\tadd_child(fl)\n"
        "\n"
        "\tvar bl := MeshInstance3D.new()\n"
        "\tvar bb := BoxMesh.new()\n"
        "\tbb.size = Vector3(2.4, 0.4, 2.4)\n"
        "\tbl.mesh = bb\n"
        "\tbl.layers = 2\n"
        "\tbl.position = Vector3(0.0, 2.2, 0.0)\n"
        "\tbl.material_override = white_mat\n"
        "\tadd_child(bl)\n"
        "\n"
        "\tvar main_cam := Camera3D.new()\n"
        "\tmain_cam.cull_mask = 1\n"
        "\tmain_cam.current = true\n"
        "\tadd_child(main_cam)\n"
        "\n"
        "\tsvp = SubViewport.new()\n"
        "\tsvp.name = 'FreshSub'\n"
        "\tsvp.size = Vector2i(256, 256)\n"
        "\tsvp.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tsvp.world_3d = get_viewport().world_3d\n"
        "\tsvp.set_meta('flintwake_directional_shadow_mode', 'off')\n"
        "\tvar cam := Camera3D.new()\n"
        "\tcam.projection = Camera3D.PROJECTION_ORTHOGONAL\n"
        "\tcam.size = 4.0\n"
        "\tcam.cull_mask = 2\n"
        "\tcam.position = Vector3(0.0, 1.5, 0.0)\n"
        "\tcam.rotation_degrees = Vector3(-90.0, 0.0, 0.0)\n"
        "\tcam.current = true\n"
        "\tsvp.add_child(cam)\n"
        "\tadd_child(svp)\n"
        "\n"
        "func _input(event: InputEvent) -> void:\n"
        "\tif event is InputEventKey and event.pressed and event.keycode == KEY_F6:\n"
        "\t\tsvp.remove_meta('flintwake_directional_shadow_mode')\n"
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n\n"
        "[ext_resource type=\"Script\" path=\"res://main.gd\" id=\"1\"]\n\n"
        "[node name=\"Root\" type=\"Node3D\"]\n"
        "script = ExtResource(\"1\")\n"
    )

    proc, sock_path, ev_path, _ = start_mcp_engine(editor, proj, work, method="mobile")
    cli = FlintwakeMcpClient(str(sock_path))
    try:
        cli.connect()
        call_ok(cli, "step_frames", {"count": 3})
        p_off = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 128, "viewport": "/root/Root/FreshSub"})["pixel_rgba8"]
        assert p_off[0] > 140, p_off

        # Single-frame transition: frame 0 MUST already have valid atlas_rect shadows!
        call_ok(cli, "input_inject", {"kind": "key", "key": "F6", "pressed": True})
        call_ok(cli, "step_frames", {"count": 1})
        dv = {v["path"].split("/")[-1]: v for v in call_ok(cli, "diag_viewports")["viewports"]}
        assert dv["FreshSub"]["directional_shadow_passes"] == 4, dv["FreshSub"]
        p_f0 = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 128, "viewport": "/root/Root/FreshSub"})["pixel_rgba8"]
        p_f0_lit = call_ok(cli, "render_pixel_probe", {"x": 230, "y": 128, "viewport": "/root/Root/FreshSub"})["pixel_rgba8"]
        print(f"  [mobile-fresh-sun] off={p_off[:3]} frame0_ctr={p_f0[:3]} frame0_lit={p_f0_lit[:3]}", flush=True)
        assert p_f0[0] < 40 and p_f0_lit[0] > 140, (p_f0, p_f0_lit)
        print("  PASS [mobile-fresh-sun]: frame-0 cascade shadow accurate immediately after off->remove_meta!", flush=True)
    finally:
        cli.close()
        stop_engine(proc)

    assert_clean_syncval_log(ev_path, "shadow-mobile-fresh-sun")


def run_fog_blend_case(editor: pathlib.Path, method: str, use_vol_fog: bool, use_depth_fog: bool, legacy_blend: bool = False) -> None:
    label = f"fog-{method}-d{int(use_depth_fog)}-v{int(use_vol_fog)}-leg{int(legacy_blend)}"
    print(f"[HELIUM-3] Testing render_mode fog_blend ({label})...", flush=True)
    work = QA_DIR / label
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    extra_cfg = "environment/fog/use_legacy_blending=true\n" if legacy_blend else ""
    write_project(proj, 700, 120, "res://main.tscn", method=method, extra_config=extra_cfg)

    # Non-black ALBEDO verifies transmittance (fog.a) attenuation; neg_a/over_a verify FOG.a clamping & no NaN/Inf.
    shaders = {
        "env_only": "shader_type spatial;\nrender_mode unshaded;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); }\n",
        "custom_replace": "shader_type spatial;\nrender_mode unshaded;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); FOG = vec4(1.0, 0.0, 0.0, 0.5); }\n",
        "custom_blend": "shader_type spatial;\nrender_mode unshaded, fog_blend;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); FOG = vec4(1.0, 0.0, 0.0, 0.5); }\n",
        "custom_disabled": "shader_type spatial;\nrender_mode unshaded, fog_blend, fog_disabled;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); FOG = vec4(1.0, 0.0, 0.0, 0.5); }\n",
        "custom_identity": "shader_type spatial;\nrender_mode unshaded, fog_blend;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); if (false) { FOG = vec4(1.0, 0.0, 0.0, 1.0); } }\n",
        "fog_neg_a": "shader_type spatial;\nrender_mode unshaded, fog_blend;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); FOG = vec4(1.0, 0.0, 0.0, -2.0); }\n",
        "fog_over_a": "shader_type spatial;\nrender_mode unshaded, fog_blend;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); FOG = vec4(0.5, 0.0, 0.0, 2.0); }\n",
        "fog_full_a": "shader_type spatial;\nrender_mode unshaded, fog_blend;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); FOG = vec4(0.5, 0.0, 0.0, 1.0); }\n",
    }
    for sname, scode in shaders.items():
        (proj / f"{sname}.gdshader").write_text(scode)

    # Validate all 8 shaders via headless --validate-shaders
    val = subprocess.run(
        [str(editor), "--headless", "--path", str(proj), "--validate-shaders"],
        env=isolated_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert val.returncode == 0, f"{label}: --validate-shaders failed:\n{val.stdout}\n{val.stderr}"
    if method == "mobile":
        val_gl = subprocess.run(
            [str(editor), "--headless", "--path", str(proj), "--rendering-method", "gl_compatibility", "--validate-shaders"],
            env=isolated_env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert val_gl.returncode == 0, f"{label} (gl_compatibility): --validate-shaders failed:\n{val_gl.stdout}\n{val_gl.stderr}"

    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "func _ready() -> void:\n"
        "\tvar env := Environment.new()\n"
        "\tenv.background_mode = Environment.BG_COLOR\n"
        "\tenv.background_color = Color(0.0, 0.0, 0.0)\n"
        "\tenv.ambient_light_source = Environment.AMBIENT_SOURCE_DISABLED\n"
        f"\tenv.fog_enabled = {'true' if use_depth_fog else 'false'}\n"
        "\tenv.fog_light_color = Color(0.0, 1.0, 0.0)\n"
        "\tenv.fog_light_energy = 1.0\n"
        "\tenv.fog_density = 0.65\n"
        "\tenv.fog_depth_begin = 2.0\n"
        "\tenv.fog_depth_end = 40.0\n"
        "\tenv.fog_depth_curve = 1.0\n"
        "\tenv.fog_mode = Environment.FOG_MODE_DEPTH\n"
        f"\tenv.volumetric_fog_enabled = {'true' if use_vol_fog else 'false'}\n"
        "\tenv.volumetric_fog_density = 0.06\n"
        "\tenv.volumetric_fog_albedo = Color(0.0, 0.0, 1.0)\n"
        "\tenv.volumetric_fog_emission = Color(0.0, 0.0, 1.0)\n"
        "\tenv.volumetric_fog_emission_energy = 1.2\n"
        "\tenv.volumetric_fog_length = 40.0\n"
        "\tvar we := WorldEnvironment.new()\n"
        "\twe.environment = env\n"
        "\tadd_child(we)\n"
        "\n"
        "\tvar cam := Camera3D.new()\n"
        "\tcam.projection = Camera3D.PROJECTION_ORTHOGONAL\n"
        "\tcam.size = 5.0\n"
        "\tcam.position = Vector3(0.0, 0.0, 0.0)\n"
        "\tcam.near = 0.1\n"
        "\tcam.far = 50.0\n"
        "\tcam.current = true\n"
        "\tadd_child(cam)\n"
        "\n"
        "\tvar names := ['env_only', 'custom_replace', 'custom_blend', 'custom_disabled', 'custom_identity', 'fog_neg_a', 'fog_over_a']\n"
        "\tvar env_shader = load('res://env_only.gdshader')\n"
        "\tfor i in range(names.size()):\n"
        "\t\tvar wx := -12.0 + i * 4.0\n"
        "\t\t# Top row (y=+1.2): test shader; bottom row (y=-1.2): env_only at identical (wx, |y|, z) so length(vertex) matches.\n"
        "\t\tvar mi := MeshInstance3D.new()\n"
        "\t\tmi.name = names[i]\n"
        "\t\tvar q := QuadMesh.new()\n"
        "\t\tq.size = Vector2(3.0, 2.0)\n"
        "\t\tmi.mesh = q\n"
        "\t\tmi.position = Vector3(wx, 1.2, -20.0)\n"
        "\t\tvar sm := ShaderMaterial.new()\n"
        "\t\tsm.shader = load('res://' + names[i] + '.gdshader')\n"
        "\t\tmi.material_override = sm\n"
        "\t\tadd_child(mi)\n"
        "\n"
        "\t\tvar ref_mi := MeshInstance3D.new()\n"
        "\t\tref_mi.name = 'ref_' + names[i]\n"
        "\t\tref_mi.mesh = q\n"
        "\t\tref_mi.position = Vector3(wx, -1.2, -20.0)\n"
        "\t\tvar rsm := ShaderMaterial.new()\n"
        "\t\trsm.shader = load('res://fog_full_a.gdshader') if names[i] == 'fog_over_a' else env_shader\n"
        "\t\tref_mi.material_override = rsm\n"
        "\t\tadd_child(ref_mi)\n"
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n\n"
        "[ext_resource type=\"Script\" path=\"res://main.gd\" id=\"1\"]\n\n"
        "[node name=\"Root\" type=\"Node3D\"]\n"
        "script = ExtResource(\"1\")\n"
    )

    proc, sock_path, ev_path, _ = start_mcp_engine(editor, proj, work, method=method)
    cli = FlintwakeMcpClient(str(sock_path))
    try:
        cli.connect()
        call_ok(cli, "step_frames", {"count": 4})

        half_w = 5.0 * (700.0 / 120.0) / 2.0
        names = ["env_only", "custom_replace", "custom_blend", "custom_disabled", "custom_identity", "fog_neg_a", "fog_over_a"]
        px = {}
        ref_px = {}
        # Ortho size=5.0 over 120px height -> y=+1.2 maps to sy = round(60 - 1.2/2.5*60) = 31; y=-1.2 maps to sy = 89
        for i, name in enumerate(names):
            wx = -12.0 + i * 4.0
            sx = int(round(((wx / half_w) * 0.5 + 0.5) * 700.0))
            px[name] = call_ok(cli, "render_pixel_probe", {"x": sx, "y": 31})["pixel_rgba8"]
            ref_px[name] = call_ok(cli, "render_pixel_probe", {"x": sx, "y": 89})["pixel_rgba8"]
        print(f"  [{label}] { {k: v[:3] for k, v in px.items()} }", flush=True)

        # 1. fog_disabled skips ALL fog -> un-attenuated ALBEDO=0.4 (sRGB ~170 on all 3 channels)
        for c in range(3):
            assert 150 <= px["custom_disabled"][c] <= 185, px["custom_disabled"]
        # 2. Stock custom_replace (NO fog_blend): red fog + attenuated ALBEDO=0.4 (no green/blue env fog boost!)
        assert px["custom_replace"][0] > px["custom_disabled"][0], px["custom_replace"]
        assert px["custom_replace"][1] < px["custom_disabled"][1] - 30 and px["custom_replace"][2] < px["custom_disabled"][2] - 30, px["custom_replace"]
        # 3. fog_blend unwritten branch matches its co-located env_only ref within 3 levels (identity init vec4(0.0)!)
        for c in range(3):
            assert abs(px["custom_identity"][c] - ref_px["custom_identity"][c]) <= 3, (px["custom_identity"], ref_px["custom_identity"])
        # 4. Out-of-range FOG.a=-2.0 clamps cleanly to 0.0 -> matches co-located env_only ref within 3 levels (no Inf/NaN!)
        for c in range(3):
            assert abs(px["fog_neg_a"][c] - ref_px["fog_neg_a"][c]) <= 3, (px["fog_neg_a"], ref_px["fog_neg_a"])
        # 5. Out-of-range FOG.a=+2.0 clamps cleanly to 1.0 (blocks ALBEDO transmittance on unfogged channels!)
        if not use_vol_fog:
            assert px["fog_over_a"][2] <= 5, f"FOG.a=2.0 failed to clamp/block unfogged blue ALBEDO: {px['fog_over_a']}"
        if not use_depth_fog:
            assert px["fog_over_a"][1] <= 5, f"FOG.a=2.0 failed to clamp/block unfogged green ALBEDO: {px['fog_over_a']}"
        # The tile below has FOG.a=1.0. Without the limit red would change too: 0.5 of full red is far from both ends of the scale.
        for c in range(3):
            assert abs(px["fog_over_a"][c] - ref_px["fog_over_a"][c]) <= 3, (px["fog_over_a"], ref_px["fog_over_a"])
        assert 60 <= px["fog_over_a"][0] <= 230, px["fog_over_a"]
        # 6. fog_blend preserves BOTH custom red AND active environment fog channels, AND attenuates unfogged ALBEDO
        cb_ref = ref_px["custom_blend"]
        assert px["custom_blend"][0] > cb_ref[0] + 15, (px["custom_blend"], cb_ref)
        if use_depth_fog:
            # The gray of the surface alone is far above 40. Only the fog of the environment, in front of the shader's own, gives more than this.
            assert cb_ref[1] > px["custom_disabled"][1] and px["custom_blend"][1] > px["custom_replace"][1] + 20, (cb_ref, px["custom_blend"], px["custom_replace"])
            assert px["fog_over_a"][1] > 100, px["fog_over_a"]
        else:
            assert px["custom_blend"][1] < cb_ref[1] - 20, (px["custom_blend"], cb_ref)
        if use_vol_fog:
            if legacy_blend:
                # Legacy blending mixes volumetric fog behind depth fog transmittance, so ALBEDO.b can exceed cb_ref.b;
                # verify volumetric blue survives even when FOG.a=2.0 (clamped to 1.0) completely blocks ALBEDO.
                assert px["custom_blend"][2] > 40 and px["fog_over_a"][2] > 40, (px["custom_blend"], px["fog_over_a"])
            else:
                assert cb_ref[2] > px["custom_disabled"][2] and px["custom_blend"][2] > px["custom_replace"][2] + 20, (cb_ref, px["custom_blend"], px["custom_replace"])
        else:
            assert px["custom_blend"][2] < cb_ref[2] - 20, (px["custom_blend"], cb_ref)
        print(f"  PASS [{label}]", flush=True)
    finally:
        cli.close()
        stop_engine(proc)

    assert_clean_syncval_log(ev_path, label)


def check_png_preserve_16bit(editor: pathlib.Path) -> None:
    print("[HELIUM-4] Testing opt-in png/preserve_16bit (default false vs true + live GPU R16_UNORM)...", flush=True)
    work = QA_DIR / "png-16bit"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    write_project(proj, 256, 256, "res://main.tscn", method="forward_plus")

    # 256x256 linear 16-bit grayscale PNG spanning EVERY uint16 value 0..65535 (65,536 distinct levels!)
    gray16_rows = [
        b"".join(struct.pack(">H", y * 256 + x) for x in range(256))
        for y in range(256)
    ]
    write_png_raw(proj / "ramp_default.png", 256, 256, 16, 0, gray16_rows)
    write_png_raw(proj / "ramp_keep16.png", 256, 256, 16, 0, gray16_rows)
    write_png_raw(proj / "ramp_vram16.png", 256, 256, 16, 0, gray16_rows)

    # 64x64 16-bit RGBA PNG (distinct levels in R,G,B,A)
    rgba16_rows = [
        b"".join(
            struct.pack(">HHHH", (y * 64 + x) * 16, 65535 - (y * 64 + x) * 16, (x * 1024) & 0xFFFF, (y * 1024) & 0xFFFF)
            for x in range(64)
        )
        for y in range(64)
    ]
    write_png_raw(proj / "rgba16.png", 64, 64, 16, 6, rgba16_rows)

    # 64x64 16-bit GRAY_ALPHA PNG (must expand to FORMAT_RGBA16 (L, L, L, A) with zero premultiplication!)
    ga16_rows = [
        b"".join(struct.pack(">HH", 1234 + x * 500, 4096 + y * 500) for x in range(64))
        for y in range(64)
    ]
    write_png_raw(proj / "ga16.png", 64, 64, 16, 4, ga16_rows)

    # 8x8 16-bit GRAY + tRNS PNG (pixel (0,0) value 0x1234 is transparent via tRNS; pixel (1,0) value 0x5678 is opaque!)
    gt16_rows = [
        b"".join(struct.pack(">H", 0x1234 if (x == 0 and y == 0) else 0x5678) for x in range(8))
        for y in range(8)
    ]
    write_png_raw(proj / "gray_trns16.png", 8, 8, 16, 0, gt16_rows, trns=struct.pack(">H", 0x1234))

    # 16x16 16-bit RGB PNG
    rgb16_rows = [
        b"".join(struct.pack(">HHH", x * 4000, y * 4000, 65535 - x * 2000) for x in range(16))
        for y in range(16)
    ]
    write_png_raw(proj / "rgb16.png", 16, 16, 16, 2, rgb16_rows)

    # 8x8 16-bit Adam7 interlaced grayscale PNG
    inter16_rows = [
        b"".join(struct.pack(">H", (y * 8 + x) * 1000) for x in range(8))
        for y in range(8)
    ]
    write_png_raw(
        proj / "interlaced16.png",
        8,
        8,
        16,
        0,
        [],
        interlace=1,
        raw_override=encode_adam7_raw(8, 8, 2, inter16_rows),
    )

    # 64x64 16-bit grayscale PNG imported with COMPRESS_LOSSY (must warn & override to VRAM Uncompressed)
    write_png_raw(proj / "lossy16.png", 64, 64, 16, 0, [b"".join(struct.pack(">H", y * 1024 + x * 16) for x in range(64)) for y in range(64)])

    # 64x64 8-bit grayscale PNG (must stay FORMAT_L8 even with preserve_16bit=true)
    gray8_rows = [bytes((x * 4) & 0xFF for x in range(64)) for _ in range(64)]
    write_png_raw(proj / "gray8.png", 64, 64, 8, 0, gray8_rows)

    # Pre-seed .import files with exact options
    (proj / "ramp_default.png.import").write_text(
        "[remap]\n"
        "importer=\"texture\"\n"
        "type=\"CompressedTexture2D\"\n\n"
        "[deps]\n"
        "source_file=\"res://ramp_default.png\"\n\n"
        "[params]\n"
        "compress/mode=0\n"
        "mipmaps/generate=false\n"
    )
    (proj / "ramp_keep16.png.import").write_text(
        "[remap]\n"
        "importer=\"texture\"\n"
        "type=\"CompressedTexture2D\"\n\n"
        "[deps]\n"
        "source_file=\"res://ramp_keep16.png\"\n\n"
        "[params]\n"
        "compress/mode=0\n"
        "mipmaps/generate=false\n"
        "png/preserve_16bit=true\n"
    )
    (proj / "ramp_vram16.png.import").write_text(
        "[remap]\n"
        "importer=\"texture\"\n"
        "type=\"CompressedTexture2D\"\n\n"
        "[deps]\n"
        "source_file=\"res://ramp_vram16.png\"\n\n"
        "[params]\n"
        "compress/mode=2\n"
        "mipmaps/generate=true\n"
        "detect_3d/compress_to=1\n"
        "png/preserve_16bit=true\n"
    )
    (proj / "rgba16.png.import").write_text(
        "[remap]\n"
        "importer=\"texture\"\n"
        "type=\"CompressedTexture2D\"\n\n"
        "[deps]\n"
        "source_file=\"res://rgba16.png\"\n\n"
        "[params]\n"
        "compress/mode=0\n"
        "mipmaps/generate=false\n"
        "png/preserve_16bit=true\n"
    )
    for fname, cmode in [
        ("ga16.png", 0),
        ("gray_trns16.png", 0),
        ("rgb16.png", 0),
        ("interlaced16.png", 0),
        ("lossy16.png", 1),
    ]:
        (proj / f"{fname}.import").write_text(
            "[remap]\n"
            "importer=\"texture\"\n"
            "type=\"CompressedTexture2D\"\n\n"
            "[deps]\n"
            f"source_file=\"res://{fname}\"\n\n"
            "[params]\n"
            f"compress/mode={cmode}\n"
            "mipmaps/generate=false\n"
            "png/preserve_16bit=true\n"
        )

    (proj / "gray8.png.import").write_text(
        "[remap]\n"
        "importer=\"texture\"\n"
        "type=\"CompressedTexture2D\"\n\n"
        "[deps]\n"
        "source_file=\"res://gray8.png\"\n\n"
        "[params]\n"
        "compress/mode=0\n"
        "mipmaps/generate=false\n"
        "png/preserve_16bit=true\n"
    )

    # Shader decoding R16_UNORM high/low bytes cleanly onto R/G under raw display bypass
    (proj / "decode_r16.gdshader").write_text(
        "shader_type canvas_item;\n"
        "void fragment() {\n"
        "\tfloat s = texture(TEXTURE, UV).r;\n"
        "\tfloat u = floor(s * 65535.0 + 0.5);\n"
        "\tfloat hi = floor(u / 256.0);\n"
        "\tfloat lo = u - hi * 256.0;\n"
        "\tCOLOR = vec4(hi / 255.0, lo / 255.0, 0.0, 1.0);\n"
        "}\n"
    )

    (proj / "main.gd").write_text(
        "extends Control\n"
        "func _count_u16(data: PackedByteArray) -> int:\n"
        "\tvar seen := {}\n"
        "\tvar n := data.size() / 2\n"
        "\tfor i in range(n):\n"
        "\t\tseen[data.decode_u16(i * 2)] = true\n"
        "\treturn seen.size()\n"
        "\n"
        "func _count_u8(data: PackedByteArray) -> int:\n"
        "\tvar seen := {}\n"
        "\tfor b in data:\n"
        "\t\tseen[b] = true\n"
        "\treturn seen.size()\n"
        "\n"
        "func _ready() -> void:\n"
        "\tget_viewport().set_meta('flintwake_raw_display_bypass', true)\n"
        "\tvar t_def: Texture2D = load('res://ramp_default.png')\n"
        "\tvar t_k16: Texture2D = load('res://ramp_keep16.png')\n"
        "\tvar t_v16: Texture2D = load('res://ramp_vram16.png')\n"
        "\tvar t_rgba: Texture2D = load('res://rgba16.png')\n"
        "\tvar t_ga: Texture2D = load('res://ga16.png')\n"
        "\tvar t_gt: Texture2D = load('res://gray_trns16.png')\n"
        "\tvar t_rgb: Texture2D = load('res://rgb16.png')\n"
        "\tvar t_int: Texture2D = load('res://interlaced16.png')\n"
        "\tvar t_lossy: Texture2D = load('res://lossy16.png')\n"
        "\tvar t_g8: Texture2D = load('res://gray8.png')\n"
        "\n"
        "\tvar i_def := t_def.get_image()\n"
        "\tvar i_k16 := t_k16.get_image()\n"
        "\tvar i_v16 := t_v16.get_image()\n"
        "\tvar i_rgba := t_rgba.get_image()\n"
        "\tvar i_ga := t_ga.get_image()\n"
        "\tvar i_gt := t_gt.get_image()\n"
        "\tvar i_rgb := t_rgb.get_image()\n"
        "\tvar i_int := t_int.get_image()\n"
        "\tvar i_lossy := t_lossy.get_image()\n"
        "\tvar i_g8 := t_g8.get_image()\n"
        "\n"
        "\t# Verify exact pixel round-trip on ramp_keep16\n"
        "\tvar max_err := 0\n"
        "\tvar d16 := i_k16.get_data()\n"
        "\tfor idx in range(65536):\n"
        "\t\tvar got: int = d16.decode_u16(idx * 2)\n"
        "\t\tvar diff: int = absi(got - idx)\n"
        "\t\tif diff > max_err:\n"
        "\t\t\tmax_err = diff\n"
        "\tvar v16_data := i_v16.get_data()\n"
        "\tvar mip1_off := i_v16.get_mipmap_offset(1)\n"
        "\tvar mip1_len := i_v16.get_mipmap_offset(2) - mip1_off\n"
        "\tvar ga_d := i_ga.get_data()\n"
        "\tvar gt_d := i_gt.get_data()\n"
        "\tvar rgb_d := i_rgb.get_data()\n"
        "\tvar int_d := i_int.get_data()\n"
        "\n"
        "\tvar report := {\n"
        "\t\t'def_format': i_def.get_format(),\n"
        "\t\t'def_distinct': _count_u8(i_def.get_data()),\n"
        "\t\t'keep16_format': i_k16.get_format(),\n"
        "\t\t'keep16_distinct': _count_u16(d16),\n"
        "\t\t'keep16_max_err': max_err,\n"
        "\t\t'vram16_format': i_v16.get_format(),\n"
        "\t\t'vram16_has_mipmaps': i_v16.has_mipmaps(),\n"
        "\t\t'vram16_mipmap_count': i_v16.get_mipmap_count(),\n"
        "\t\t'vram16_mip1_distinct': _count_u16(v16_data.slice(mip1_off, mip1_off + mip1_len)),\n"
        "\t\t'vram16_distinct': _count_u16(v16_data.slice(0, 65536 * 2)),\n"
        "\t\t'rgba16_format': i_rgba.get_format(),\n"
        "\t\t'rgba16_px123': [i_rgba.get_data().decode_u16(123 * 8), i_rgba.get_data().decode_u16(123 * 8 + 2), i_rgba.get_data().decode_u16(123 * 8 + 4), i_rgba.get_data().decode_u16(123 * 8 + 6)],\n"
        "\t\t'ga16_format': i_ga.get_format(),\n"
        "\t\t'ga16_px': [ga_d.decode_u16((3 * 64 + 7) * 8), ga_d.decode_u16((3 * 64 + 7) * 8 + 2), ga_d.decode_u16((3 * 64 + 7) * 8 + 4), ga_d.decode_u16((3 * 64 + 7) * 8 + 6)],\n"
        "\t\t'gt16_format': i_gt.get_format(),\n"
        "\t\t'gt16_px0': [gt_d.decode_u16(0), gt_d.decode_u16(2), gt_d.decode_u16(4), gt_d.decode_u16(6)],\n"
        "\t\t'gt16_px1': [gt_d.decode_u16(8), gt_d.decode_u16(10), gt_d.decode_u16(12), gt_d.decode_u16(14)],\n"
        "\t\t'rgb16_format': i_rgb.get_format(),\n"
        "\t\t'rgb16_px': [rgb_d.decode_u16((4 * 16 + 5) * 6), rgb_d.decode_u16((4 * 16 + 5) * 6 + 2), rgb_d.decode_u16((4 * 16 + 5) * 6 + 4)],\n"
        "\t\t'int16_format': i_int.get_format(),\n"
        "\t\t'int16_px_37': int_d.decode_u16((4 * 8 + 5) * 2),\n"
        "\t\t'lossy16_format': i_lossy.get_format(),\n"
        "\t\t'gray8_format': i_g8.get_format(),\n"
        "\t\t'fmt_L8': Image.FORMAT_L8,\n"
        "\t\t'fmt_R16': Image.FORMAT_R16,\n"
        "\t\t'fmt_RGB16': Image.FORMAT_RGB16,\n"
        "\t\t'fmt_RGBA16': Image.FORMAT_RGBA16,\n"
        "\t}\n"
        "\tvar f := FileAccess.open('user://png16_report.json', FileAccess.WRITE)\n"
        "\tf.store_string(JSON.stringify(report))\n"
        "\tf.close()\n"
        "\n"
        "\tvar tr := TextureRect.new()\n"
        "\ttr.texture = t_k16\n"
        "\ttr.texture_filter = CanvasItem.TEXTURE_FILTER_NEAREST\n"
        "\ttr.position = Vector2.ZERO\n"
        "\ttr.size = Vector2(256, 256)\n"
        "\tvar sm := ShaderMaterial.new()\n"
        "\tsm.shader = load('res://decode_r16.gdshader')\n"
        "\ttr.material = sm\n"
        "\tadd_child(tr)\n"
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n\n"
        "[ext_resource type=\"Script\" path=\"res://main.gd\" id=\"1\"]\n\n"
        "[node name=\"Root\" type=\"Control\"]\n"
        "script = ExtResource(\"1\")\n"
    )

    # Delete stale report BEFORE running!
    report_path = QA_DIR / "xdg" / "data" / "godot" / "app_userdata" / "FlintwakeHeliumVerify" / "png16_report.json"
    if report_path.exists():
        report_path.unlink()

    # Import textures headlessly via real editor importer
    imp = subprocess.run(
        [str(editor), "--headless", "--path", str(proj), "--import", "--quit"],
        env=isolated_env(),
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert imp.returncode == 0, f"png16 --import failed:\n{imp.stdout}\n{imp.stderr}"
    imp_log = imp.stdout + "\n" + imp.stderr
    assert "lossy16.png: png/preserve_16bit" in imp_log and "overriding compress/mode" in imp_log, f"Missing LOSSY override warning:\n{imp_log}"

    # Verify corrupt & oversized (> Image::MAX_PIXELS) 16-bit PNGs fail cleanly in isolated import project
    bad_proj = work / "bad_proj"
    write_project(bad_proj, 64, 64, "res://main.tscn", method="forward_plus")
    write_png_raw(bad_proj / "corrupt16.png", 16, 16, 16, 0, [], raw_override=b"\x00\x01\x02")
    write_png_raw(bad_proj / "oversized16.png", 32768, 32768, 16, 0, [], raw_override=b"\x00")
    for fname in ("corrupt16.png", "oversized16.png"):
        (bad_proj / f"{fname}.import").write_text(
            "[remap]\nimporter=\"texture\"\ntype=\"CompressedTexture2D\"\n\n"
            f"[deps]\nsource_file=\"res://{fname}\"\n\n"
            "[params]\ncompress/mode=0\nmipmaps/generate=false\npng/preserve_16bit=true\n"
        )
    bad_imp = subprocess.run(
        [str(editor), "--headless", "--path", str(bad_proj), "--import", "--quit"],
        env=isolated_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    bad_log = bad_imp.stdout + "\n" + bad_imp.stderr
    assert bad_imp.returncode >= 0, f"Negative crash exit code on corrupt/oversized PNG: {bad_imp.returncode}\n{bad_log}"
    assert "Error importing" in bad_log or "corrupt16.png" in bad_log, f"Expected import error for corrupt16.png:\n{bad_log}"
    assert "oversized16.png" in bad_log, f"Expected import error for oversized16.png:\n{bad_log}"
    imported_dir = bad_proj / ".godot" / "imported"
    assert not any(imported_dir.glob("oversized16.png-*.ctex")) if imported_dir.exists() else True, "oversized16.png must not produce .ctex!"
    assert not any(imported_dir.glob("corrupt16.png-*.ctex")) if imported_dir.exists() else True, "corrupt16.png must not produce .ctex!"

    # Boot offscreen Vulkan + syncval, capture decoded R16_UNORM framebuffer
    proc, sock_path, ev_path, _ = start_mcp_engine(editor, proj, work, method="forward_plus")
    cli = FlintwakeMcpClient(str(sock_path))
    try:
        cli.connect()
        call_ok(cli, "step_frames", {"count": 3})
        cap = call_ok(cli, "capture_frame", {"name": "gpu_r16.png", "save_png": True})
        gpu_png = pathlib.Path(cap["path"])
        assert gpu_png.is_file(), cap
    finally:
        cli.close()
        stop_engine(proc)

    assert_clean_syncval_log(ev_path, "png-16bit")

    # Check report
    assert report_path.is_file(), f"Missing report: {report_path}"
    rep = json.loads(report_path.read_text())
    print(f"  report: {rep}", flush=True)

    assert rep["def_format"] == rep["fmt_L8"], rep
    assert rep["def_distinct"] <= 256, rep
    assert rep["keep16_format"] == rep["fmt_R16"], rep
    assert rep["keep16_distinct"] == 65536 and rep["keep16_distinct"] > 10000, rep
    assert rep["keep16_max_err"] == 0, rep
    assert rep["vram16_format"] == rep["fmt_R16"], rep
    assert rep["vram16_has_mipmaps"] is True and rep["vram16_mipmap_count"] > 0 and rep["vram16_mip1_distinct"] > 1000, rep
    assert rep["vram16_distinct"] == 65536, rep
    assert rep["rgba16_format"] == rep["fmt_RGBA16"], rep
    assert rep["rgba16_px123"] == [123 * 16, 65535 - 123 * 16, ((123 % 64) * 1024) & 0xFFFF, ((123 // 64) * 1024) & 0xFFFF], rep
    assert rep["ga16_format"] == rep["fmt_RGBA16"], rep
    assert rep["ga16_px"] == [1234 + 7 * 500, 1234 + 7 * 500, 1234 + 7 * 500, 4096 + 3 * 500], rep
    assert rep["gt16_format"] == rep["fmt_RGBA16"], rep
    assert rep["gt16_px0"] == [0x1234, 0x1234, 0x1234, 0], rep
    assert rep["gt16_px1"] == [0x5678, 0x5678, 0x5678, 65535], rep
    assert rep["rgb16_format"] == rep["fmt_RGB16"], rep
    assert rep["rgb16_px"] == [5 * 4000, 4 * 4000, 65535 - 5 * 2000], rep
    assert rep["int16_format"] == rep["fmt_R16"], rep
    assert rep["int16_px_37"] == 37 * 1000, rep
    assert rep["lossy16_format"] == rep["fmt_R16"], rep
    assert rep["gray8_format"] == rep["fmt_L8"], rep

    # Check live RTX 4060 GPU sampling preserved all 65,536 R16_UNORM levels!
    w, h, rgba = read_png_rgba8(gpu_png)
    assert (w, h) == (256, 256), (w, h)
    gpu_levels = set()
    gpu_max_err = 0
    for idx in range(w * h):
        hi = rgba[idx * 4 + 0]
        lo = rgba[idx * 4 + 1]
        val = (hi << 8) | lo
        gpu_levels.add(val)
        err = abs(val - idx)
        if err > gpu_max_err:
            gpu_max_err = err
    print(f"  GPU VK_FORMAT_R16_UNORM distinct_levels={len(gpu_levels)} max_err={gpu_max_err}", flush=True)
    assert len(gpu_levels) > 10000 and gpu_max_err == 0, (len(gpu_levels), gpu_max_err)
    print("  PASS [HELIUM-4]: default=L8(<=256), keep16=R16(65536 exact), vram16+mipmaps(mip1>1000), rgba16/ga16/gt16/rgb16/interlaced16/lossy16 override exact, corrupt/oversized rejected, gray8=L8, GPU R16_UNORM=65536 exact!", flush=True)


def main() -> int:
    editor = find_editor_bin()
    QA_DIR.mkdir(parents=True, exist_ok=True)
    check_schema_and_hashes(editor)

    GPU_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_card(GPU_LOCK):
        run_shadow_and_diag_case(editor, "forward_plus")
        run_shadow_and_diag_case(editor, "mobile")
        run_volumetric_fog_shadow_toggle_test(editor)
        run_mobile_fresh_sun_transition_test(editor)
        run_fog_blend_case(editor, "forward_plus", use_vol_fog=True, use_depth_fog=True, legacy_blend=False)
        run_fog_blend_case(editor, "forward_plus", use_vol_fog=False, use_depth_fog=True, legacy_blend=False)
        run_fog_blend_case(editor, "forward_plus", use_vol_fog=True, use_depth_fog=False, legacy_blend=False)
        run_fog_blend_case(editor, "forward_plus", use_vol_fog=True, use_depth_fog=True, legacy_blend=True)
        run_fog_blend_case(editor, "mobile", use_vol_fog=False, use_depth_fog=True, legacy_blend=False)
        check_png_preserve_16bit(editor)

    print("CORE_HELIUM_ALL_PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
