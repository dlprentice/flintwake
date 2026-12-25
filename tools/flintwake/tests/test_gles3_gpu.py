#!/usr/bin/env python3
"""Live GPU verification suite for Flintwake GLES3 (`gl_compatibility`) features.

Runs on real OpenGL hardware via `godot-offscreen --binary` (resolved from
`GODOT_OFFSCREEN_BIN`, `GODOT_OFFSCREEN`, `PATH`, or local fallback install;
wrapper holds `/var/tmp/godot-gpu.lock` automatically — NEVER double-lock here!).

Proves live on GLES3:
  1. `render_mode fog_blend;` (depth=1/legacy=0, depth=1/legacy=1 RD-only parity
     no-op smoke, depth=0/legacy=0 hitting spatial `#ifndef DISABLE_FOG` when
     `env.fog_enabled=false`, with `FOG.a = -2.0` / `2.0` clamping vs explicit
     `a=1.0` non-saturating `FOG.rgb`, compositing order, `fog_disabled`, and
     unwritten-branch `vec4(0.0)` identity).
  2. Per-viewport `flintwake_directional_shadow_mode = "off"` vs `"default"` on a
     `SubViewport`, `diag_viewports` `directional_shadow_passes` (`> 0` vs `0`),
     positional `SpotLight3D` shadow intact, and live `remove_meta()` toggle.
  3. `png/preserve_16bit` `FORMAT_RGBA16` upload & accurate shader readback on
     desktop OpenGL3 (`unorm16`), plus optional `opengl3_es` `FORMAT_RGBAHalf`
     fallback check when Mesa allows overriding extensions.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import zlib

import intel_chip
from phase1b_verify import (
    FlintwakeMcpClient,
    clean_env,
    find_editor_bin,
    stop_engine,
    wait_for_socket,
)
from phase2c_verify import call_ok

def resolve_godot_offscreen() -> pathlib.Path | None:
    for env_var in ("GODOT_OFFSCREEN_BIN", "GODOT_OFFSCREEN"):
        val = os.environ.get(env_var, "").strip()
        if val:
            return pathlib.Path(val).expanduser()
    on_path = shutil.which("godot-offscreen")
    if on_path:
        return pathlib.Path(on_path)
    fallback = pathlib.Path.home() / ".local/opt/game-pipeline/bin/godot-offscreen"
    return fallback if fallback.is_file() else None


QA_DIR = pathlib.Path("/var/tmp/flintwake-qa/gles3-gpu")


def write_png_raw(
    path: pathlib.Path,
    width: int,
    height: int,
    bit_depth: int,
    color_type: int,
    rows: list[bytes],
) -> None:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + r for r in rows)
    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, color_type, 0, 0, 0)
    path.write_bytes(b"".join([
        b"\x89PNG\r\n\x1a\n",
        chunk(b"IHDR", ihdr),
        chunk(b"IDAT", zlib.compress(raw, 6)),
        chunk(b"IEND", b""),
    ]))


def write_gles3_project(
    proj: pathlib.Path,
    width: int,
    height: int,
    main_scene: str,
    extra_config: str = "",
) -> None:
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "project.godot").write_text(
        "config_version=5\n\n"
        "[application]\n"
        'config/name="FlintwakeGLES3Verify"\n'
        f'run/main_scene="{main_scene}"\n'
        'config/features=PackedStringArray("4.8", "GL Compatibility")\n\n'
        "[display]\n"
        f"window/size/viewport_width={width}\n"
        f"window/size/viewport_height={height}\n"
        'window/stretch/mode="disabled"\n\n'
        "[rendering]\n"
        'renderer/rendering_method="gl_compatibility"\n'
        "environment/defaults/default_clear_color=Color(0.0, 0.0, 0.0, 1.0)\n"
        f"{extra_config}",
        encoding="utf-8",
    )


def launch_gles3_mcp(
    editor: pathlib.Path,
    proj: pathlib.Path,
    work: pathlib.Path,
    *,
    rendering_driver: str = "opengl3",
    gpu: str = "nvidia",
    extra_env: dict[str, str] | None = None,
    extra_args: list[str] | None = None,
) -> tuple[subprocess.Popen[str], pathlib.Path, pathlib.Path]:
    sock_dir = work / "sock"
    sock_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(sock_dir, 0o700)
    sock_path = sock_dir / "mcp.sock"
    if sock_path.exists():
        sock_path.unlink()
    journal_dir = work / "journal"
    qa_out = work / "qa"
    if qa_out.exists():
        shutil.rmtree(qa_out)
    iso_dir = work / "xdg"

    # Preserve Hyprland/display session variables required by godot-offscreen (wrapper creates a hidden output).
    # Note: hyprctl dispatch exec does not forward arbitrary extra FDs, so we inspect errors_tail via MCP + qa/run.log.
    env = os.environ.copy()
    env.pop("GODOT_GPU_LOCK", None)
    pass_args: list[str] = []
    if extra_env:
        env.update(extra_env)
        for k in extra_env:
            pass_args.extend(["--pass", k])

    offscreen = resolve_godot_offscreen()
    if offscreen is None or not offscreen.is_file():
        raise FileNotFoundError(
            "godot-offscreen wrapper not found (set GODOT_OFFSCREEN_BIN or add godot-offscreen to PATH)"
        )
    cmd = [
        str(offscreen),
        "--binary", str(editor),
        "--path", str(proj),
        "--qa", str(qa_out),
        "--gpu", gpu,
        "--timeout", "90",
        *pass_args,
        "--",
        "--isolated-xdg", str(iso_dir),
        "--path", str(proj),
        "--rendering-driver", rendering_driver,
        "--rendering-method", "gl_compatibility",
        "--audio-driver", "Dummy",
        "--sim-clock",
        "--mcp-paused",
        f"--mcp-socket={sock_path}",
        f"--agent-journal={journal_dir}",
    ]
    if extra_args:
        cmd.extend(extra_args)

    out_log = work / "wrapper.stdout.log"
    err_log = work / "wrapper.stderr.log"
    with open(out_log, "w", encoding="utf-8") as out_f, open(err_log, "w", encoding="utf-8") as err_f:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=out_f,
            stderr=err_f,
            text=True,
        )
    try:
        wait_for_socket(sock_path, proc, timeout=7200.0)  # The wrapper may wait for the card first.
    except BaseException:
        stop_engine(proc)
        raise
    return proc, sock_path, qa_out / "run.log"


def finish_and_check_log(
    cli: FlintwakeMcpClient,
    proc: subprocess.Popen[str],
    run_log_path: pathlib.Path,
    label: str,
    *,
    expect_vendor: str = "NVIDIA",
    allow_warnings: tuple[str, ...] = (),
) -> str:
    err_recs = []
    warn_recs = []
    tail_gap = 0
    tail_count = 0
    sent_quit = False
    try:
        tail = call_ok(cli, "errors_tail", {"since_seq": 1, "max": 256})
        tail_gap = int(tail["dropped_gap"])
        recs = tail.get("records", [])
        tail_count = len(recs)
        for e in recs:
            lvl = e.get("level")
            etype = e.get("type")
            msg = str(e.get("message") or e.get("error") or "")
            if etype == "printerr" and ".NET: Failed to load project assembly" in msg:
                continue
            if lvl in ("error", "fatal") or etype in ("error", "script_error", "shader_error", "shader"):
                err_recs.append(e)
            elif lvl == "warning" and not any(tok in msg for tok in allow_warnings):
                warn_recs.append(e)
        # Trigger clean in-engine quit via KEY_F12 so godot-offscreen exits rc=0 and runs full ObjectDB cleanup.
        try:
            call_ok(cli, "input_inject", {"kind": "key", "key": "F12", "pressed": True})
            sent_quit = True
            call_ok(cli, "step_frames", {"count": 2})
        except Exception:
            pass
    finally:
        try:
            cli.close()
        finally:
            if sent_quit:
                try:
                    rc = proc.wait(timeout=20.0)
                except subprocess.TimeoutExpired:
                    rc = stop_engine(proc)
            else:
                rc = stop_engine(proc)
    work = run_log_path.parent.parent
    w_out = (work / "wrapper.stdout.log").read_text(encoding="utf-8", errors="replace") if (work / "wrapper.stdout.log").is_file() else ""
    w_err = (work / "wrapper.stderr.log").read_text(encoding="utf-8", errors="replace") if (work / "wrapper.stderr.log").is_file() else ""
    assert rc == 0, f"{label}: godot-offscreen exited rc={rc}\nSTDOUT:\n{w_out}\nSTDERR:\n{w_err}"
    assert tail_gap == 0 and tail_count < 256, (
        f"{label}: errors_tail dropped/truncated (dropped_gap={tail_gap}, count={tail_count})"
    )
    run_log = run_log_path.read_text(encoding="utf-8", errors="replace") if run_log_path.is_file() else ""
    assert re.search(rf"Using Device:.*{re.escape(expect_vendor)}", run_log), (
        f"{label}: expected GL device matching {expect_vendor!r}:\n{run_log[:2000]}"
    )
    for bad in (
        "ObjectDB instance was leaked at exit",
        "ObjectDB instances were leaked at exit",
        "resources still in use at exit",
        "SHADER ERROR",
        "GL ERROR",
        "ERROR:",
    ):
        assert bad not in run_log, f"{label}: bad marker {bad!r} in run.log:\n{run_log[-3000:]}"
    for line in run_log.splitlines():
        if line.lstrip().startswith("WARNING:") and not any(tok in line for tok in allow_warnings):
            raise AssertionError(f"{label}: unexpected WARNING in run.log: {line}")
    assert not err_recs, f"{label}: MCP errors_tail recorded errors: {err_recs[:5]}"
    assert not warn_recs, f"{label}: MCP errors_tail recorded unexpected warnings: {warn_recs[:5]}"
    return run_log


def _cleanup_gles3(
    cli: FlintwakeMcpClient,
    proc: subprocess.Popen[str],
    run_log_path: pathlib.Path,
    label: str,
    primary_exc: BaseException | None,
    *,
    expect_vendor: str = "NVIDIA",
    allow_warnings: tuple[str, ...] = (),
) -> str:
    try:
        return finish_and_check_log(cli, proc, run_log_path, label, expect_vendor=expect_vendor, allow_warnings=allow_warnings)
    except BaseException as cleanup_exc:
        if primary_exc is not None:
            primary_exc.add_note(f"cleanup/log-check failed for {label}: {cleanup_exc}")
            return ""
        raise


def check_gles3_fog_blend(editor: pathlib.Path, use_depth_fog: bool, legacy_blend: bool) -> None:
    label = f"gles3-fog-d{int(use_depth_fog)}-leg{int(legacy_blend)}"
    print(f"[GLES3-FOG] Running {label} on real OpenGL3 RTX 4060...", flush=True)
    work = QA_DIR / label
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    extra_cfg = "environment/fog/use_legacy_blending=true\n" if legacy_blend else ""
    write_gles3_project(proj, 800, 120, "res://main.tscn", extra_config=extra_cfg)

    # Covers: stock env_only, custom replace, fog_blend, fog_disabled, unwritten branch identity,
    # and clamped FOG.a=-2.0 / 2.0 (using non-saturating RGB=0.5 vs explicit a=1.0 control so a
    # dropped upper 1.0 clamp fails loudly). When use_depth_fog=False, GLES3 compiles with
    # DISABLE_FOG set, proving the clamp executes outside #ifndef DISABLE_FOG live on GPU.
    shaders = {
        "env_only": "shader_type spatial;\nrender_mode unshaded;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); }\n",
        "custom_replace": "shader_type spatial;\nrender_mode unshaded;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); FOG = vec4(1.0, 0.0, 0.0, 0.5); }\n",
        "custom_blend": "shader_type spatial;\nrender_mode unshaded, fog_blend;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); FOG = vec4(1.0, 0.0, 0.0, 0.5); }\n",
        "custom_disabled": "shader_type spatial;\nrender_mode unshaded, fog_blend, fog_disabled;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); FOG = vec4(1.0, 0.0, 0.0, 0.5); }\n",
        "custom_identity": "shader_type spatial;\nrender_mode unshaded, fog_blend;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); if (false) { FOG = vec4(1.0, 0.0, 0.0, 1.0); } }\n",
        "fog_neg_a": "shader_type spatial;\nrender_mode unshaded, fog_blend;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); FOG = vec4(1.0, 0.0, 0.0, -2.0); }\n",
        "fog_unit_a": "shader_type spatial;\nrender_mode unshaded, fog_blend;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); FOG = vec4(0.5, 0.0, 0.0, 1.0); }\n",
        "fog_over_a": "shader_type spatial;\nrender_mode unshaded, fog_blend;\nvoid fragment() { ALBEDO = vec3(0.4, 0.4, 0.4); FOG = vec4(0.5, 0.0, 0.0, 2.0); }\n",
    }
    names = list(shaders.keys())
    for sname, scode in shaders.items():
        (proj / f"{sname}.gdshader").write_text(scode, encoding="utf-8")

    # Headless shader-language check first (gl_compatibility)
    val = subprocess.run(
        [str(editor), "--isolated-xdg", str(work / "val_xdg"), "--headless", "--path", str(proj), "--rendering-method", "gl_compatibility", "--validate-shaders"],
        env=clean_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert val.returncode == 0, f"{label}: --validate-shaders failed:\n{val.stdout}\n{val.stderr}"

    names_gd = ", ".join(f"'{n}'" for n in names)
    # Render into an exact 800x120 SubViewport so compositor tiling (e.g. Hyprland 1896x1030)
    # cannot shift camera aspect ratio or pixel probe coordinates.
    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "func _ready() -> void:\n"
        "\tvar svp := SubViewport.new()\n"
        "\tsvp.name = 'FogVP'\n"
        "\tsvp.size = Vector2i(800, 120)\n"
        "\tsvp.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tadd_child(svp)\n"
        "\tvar env := Environment.new()\n"
        "\tenv.background_mode = Environment.BG_COLOR\n"
        "\tenv.background_color = Color(0.0, 0.0, 0.0)\n"
        "\tenv.ambient_light_source = Environment.AMBIENT_SOURCE_DISABLED\n"
        f"\tenv.fog_enabled = {'true' if use_depth_fog else 'false'}\n"
        "\tenv.fog_mode = Environment.FOG_MODE_DEPTH\n"
        "\tenv.fog_light_color = Color(0.0, 1.0, 0.0)\n"
        "\tenv.fog_light_energy = 1.0\n"
        "\tenv.fog_density = 0.65\n"
        "\tenv.fog_depth_begin = 2.0\n"
        "\tenv.fog_depth_end = 40.0\n"
        "\tenv.fog_depth_curve = 1.0\n"
        "\tvar we := WorldEnvironment.new()\n"
        "\twe.environment = env\n"
        "\tsvp.add_child(we)\n"
        "\tvar cam := Camera3D.new()\n"
        "\tcam.projection = Camera3D.PROJECTION_ORTHOGONAL\n"
        "\tcam.size = 5.0\n"
        "\tcam.position = Vector3(0.0, 0.0, 0.0)\n"
        "\tcam.near = 0.1\n"
        "\tcam.far = 50.0\n"
        "\tcam.current = true\n"
        "\tsvp.add_child(cam)\n"
        f"\tvar names := [{names_gd}]\n"
        "\tvar env_shader = load('res://env_only.gdshader')\n"
        "\tfor i in range(names.size()):\n"
        "\t\tvar wx := -14.0 + i * 4.0\n"
        "\t\tvar q := QuadMesh.new()\n"
        "\t\tq.size = Vector2(3.0, 2.0)\n"
        "\t\tvar mi := MeshInstance3D.new()\n"
        "\t\tmi.name = names[i]\n"
        "\t\tmi.mesh = q\n"
        "\t\tmi.position = Vector3(wx, 1.2, -20.0)\n"
        "\t\tvar sm := ShaderMaterial.new()\n"
        "\t\tsm.shader = load('res://' + names[i] + '.gdshader')\n"
        "\t\tmi.material_override = sm\n"
        "\t\tsvp.add_child(mi)\n"
        "\t\tvar ref_mi := MeshInstance3D.new()\n"
        "\t\tref_mi.name = 'ref_' + names[i]\n"
        "\t\tref_mi.mesh = q\n"
        "\t\tref_mi.position = Vector3(wx, -1.2, -20.0)\n"
        "\t\tvar rsm := ShaderMaterial.new()\n"
        "\t\trsm.shader = load('res://fog_unit_a.gdshader') if names[i] == 'fog_over_a' else env_shader\n"
        "\t\tref_mi.material_override = rsm\n"
        "\t\tsvp.add_child(ref_mi)\n"
        "func _input(event: InputEvent) -> void:\n"
        "\tif event is InputEventKey and event.pressed and event.keycode == KEY_F12:\n"
        "\t\tget_tree().quit(0)\n",
        encoding="utf-8",
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n"
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n'
        '[node name="Root" type="Node3D"]\n'
        'script = ExtResource("1")\n',
        encoding="utf-8",
    )

    proc, sock_path, run_log_path = launch_gles3_mcp(editor, proj, work)
    cli = FlintwakeMcpClient(str(sock_path))
    connected = False
    primary_exc: BaseException | None = None
    try:
        cli.connect()
        connected = True
        call_ok(cli, "step_frames", {"count": 4})

        half_w = 5.0 * (800.0 / 120.0) / 2.0
        px = {}
        ref_px = {}
        for i, name in enumerate(names):
            wx = -14.0 + i * 4.0
            sx = int(round(((wx / half_w) * 0.5 + 0.5) * 800.0))
            px[name] = call_ok(cli, "render_pixel_probe", {"x": sx, "y": 31, "viewport": "/root/Root/FogVP"})["pixel_rgba8"]
            ref_px[name] = call_ok(cli, "render_pixel_probe", {"x": sx, "y": 89, "viewport": "/root/Root/FogVP"})["pixel_rgba8"]
        print(f"  [{label}] { {k: v[:3] for k, v in px.items()} }", flush=True)

        # 1. fog_disabled skips ALL fog -> un-attenuated ALBEDO=0.4 (GLES3 direct sRGB write: round(0.4*255)=102)
        for c in range(3):
            assert 92 <= px["custom_disabled"][c] <= 112, px["custom_disabled"]
        # 2. Stock custom_replace (NO fog_blend): red fog + attenuated ALBEDO=0.4 (no green env fog)
        assert px["custom_replace"][0] > px["custom_disabled"][0] + 50, px["custom_replace"]
        assert px["custom_replace"][1] < px["custom_disabled"][1] - 20 and px["custom_replace"][2] < px["custom_disabled"][2] - 20, px["custom_replace"]
        # 3. fog_blend unwritten branch matches co-located env_only ref <= 3 LSB
        for c in range(3):
            assert abs(px["custom_identity"][c] - ref_px["custom_identity"][c]) <= 3, (px["custom_identity"], ref_px["custom_identity"])
        # 4. FOG.a=-2.0 clamps cleanly to 0.0 -> matches co-located env_only ref <= 3 LSB
        for c in range(3):
            assert abs(px["fog_neg_a"][c] - ref_px["fog_neg_a"][c]) <= 3, (px["fog_neg_a"], ref_px["fog_neg_a"])
        # 5. FOG.a=+2.0 (non-saturating RGB=0.5) clamps cleanly to 1.0: matches co-located a=1.0 control
        #    (at identical length(vertex)!) <= 3 LSB and blocks unfogged blue ALBEDO (plus green when depth fog
        #    is off; green > 100 when depth fog is on proves env fog composites in front of custom FOG).
        assert px["fog_over_a"][2] <= 5, f"FOG.a=2.0 failed to clamp/block blue ALBEDO: {px['fog_over_a']}"
        if use_depth_fog:
            assert px["fog_over_a"][1] > 100, f"env depth fog must composite in front of custom FOG: {px['fog_over_a']}"
        else:
            assert px["fog_over_a"][1] <= 5, f"FOG.a=2.0 failed to clamp/block green ALBEDO: {px['fog_over_a']}"
        for c in range(3):
            assert abs(px["fog_over_a"][c] - ref_px["fog_over_a"][c]) <= 3, (px["fog_over_a"], ref_px["fog_over_a"])
        # 6. fog_blend preserves custom red AND depth green fog (strictly distinct from stock custom_replace!)
        cb_ref = ref_px["custom_blend"]
        assert px["custom_blend"][0] > cb_ref[0] + 15, (px["custom_blend"], cb_ref)
        if use_depth_fog:
            assert cb_ref[1] > px["custom_disabled"][1], (cb_ref, px["custom_disabled"])
            assert px["custom_blend"][1] > px["custom_replace"][1] + 50, (px["custom_blend"], px["custom_replace"])
            assert px["custom_blend"][0] < px["custom_replace"][0] - 15, (px["custom_blend"], px["custom_replace"])
        else:
            assert px["custom_blend"][1] < cb_ref[1] - 20, (px["custom_blend"], cb_ref)
        print(f"  PASS [{label}]" + (" (DISABLE_FOG branch active!)" if not use_depth_fog else ""), flush=True)
    except BaseException as exc:
        primary_exc = exc
        raise
    finally:
        if connected:
            _cleanup_gles3(cli, proc, run_log_path, label, primary_exc)
        else:
            stop_engine(proc)


def check_gles3_directional_shadow_mode(editor: pathlib.Path) -> None:
    label = "gles3-shadow-mode"
    print(f"[GLES3-SHADOW] Running {label} on real OpenGL3 RTX 4060...", flush=True)
    work = QA_DIR / label
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    write_gles3_project(proj, 640, 360, "res://main.tscn", extra_config="lights_and_shadows/directional_shadow/size=2048\n")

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
        "\tmain_cam.position = Vector3(-3.0, 1.2, 0.0)\n"
        "\tmain_cam.rotation_degrees = Vector3(-90.0, 0.0, 0.0)\n"
        "\tmain_cam.cull_mask = 1\n"
        "\tmain_cam.current = true\n"
        "\tadd_child(main_cam)\n"
        "\n"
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
        "func _input(event: InputEvent) -> void:\n"
        "\tif event is InputEventKey and event.pressed:\n"
        "\t\tif event.keycode == KEY_F6:\n"
        "\t\t\tsvp_off.remove_meta('flintwake_directional_shadow_mode')\n"
        "\t\telif event.keycode == KEY_F7:\n"
        "\t\t\tsvp_off.set_meta('flintwake_directional_shadow_mode', 'off')\n"
        "\t\telif event.keycode == KEY_F12:\n"
        "\t\t\tget_tree().quit(0)\n",
        encoding="utf-8",
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n"
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n'
        '[node name="Root" type="Node3D"]\n'
        'script = ExtResource("1")\n',
        encoding="utf-8",
    )

    proc, sock_path, run_log_path = launch_gles3_mcp(editor, proj, work)
    cli = FlintwakeMcpClient(str(sock_path))
    connected = False
    primary_exc: BaseException | None = None
    try:
        cli.connect()
        connected = True
        call_ok(cli, "step_frames", {"count": 4})

        dv = call_ok(cli, "diag_viewports")
        by_name = {v["path"].split("/")[-1]: v for v in dv["viewports"]}
        assert {"root", "SubOff", "SubDef", "SubSpot"}.issubset(by_name.keys()), by_name
        print(
            "  [gles3-shadow] passes: "
            f"root={by_name['root']['directional_shadow_passes']}, "
            f"SubDef={by_name['SubDef']['directional_shadow_passes']}, "
            f"SubOff={by_name['SubOff']['directional_shadow_passes']}, "
            f"SubSpot={by_name['SubSpot']['directional_shadow_passes']}",
            flush=True,
        )
        assert by_name["root"]["directional_shadow_mode"] == "default"
        assert by_name["root"]["directional_shadow_passes"] > 0, by_name["root"]
        assert by_name["SubDef"]["directional_shadow_mode"] == "default"
        assert by_name["SubDef"]["directional_shadow_passes"] > 0, by_name["SubDef"]
        assert by_name["SubOff"]["directional_shadow_mode"] == "off"
        assert by_name["SubOff"]["directional_shadow_passes"] == 0, by_name["SubOff"]
        assert by_name["SubSpot"]["directional_shadow_mode"] == "off"
        assert by_name["SubSpot"]["directional_shadow_passes"] == 0, by_name["SubSpot"]

        dv_main = by_name["root"]["render_target_size"]
        mw, mh = int(dv_main[0]), int(dv_main[1])
        p_main_ctr = call_ok(cli, "render_pixel_probe", {"x": mw // 2, "y": mh // 2})["pixel_rgba8"]
        p_main_lit = call_ok(cli, "render_pixel_probe", {"x": int(mw * 0.72), "y": mh // 2})["pixel_rgba8"]
        p_off_ctr = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 128, "viewport": "/root/Root/SubOff"})["pixel_rgba8"]
        p_def_ctr = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 128, "viewport": "/root/Root/SubDef"})["pixel_rgba8"]
        p_spot_ctr = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 128, "viewport": "/root/Root/SubSpot"})["pixel_rgba8"]
        p_spot_lit = call_ok(cli, "render_pixel_probe", {"x": 224, "y": 128, "viewport": "/root/Root/SubSpot"})["pixel_rgba8"]
        print(
            f"  [gles3-shadow] main_ctr={p_main_ctr[:3]} main_lit={p_main_lit[:3]} "
            f"suboff_ctr={p_off_ctr[:3]} subdef_ctr={p_def_ctr[:3]} "
            f"subspot_ctr={p_spot_ctr[:3]} subspot_lit={p_spot_lit[:3]}",
            flush=True,
        )
        assert p_main_ctr[0] < 40 and p_main_lit[0] > 140, (p_main_ctr, p_main_lit)
        assert p_def_ctr[0] < 40, p_def_ctr
        assert p_off_ctr[0] > 140, p_off_ctr
        assert p_spot_ctr[0] < 40 and p_spot_lit[0] > 140, (p_spot_ctr, p_spot_lit)

        # Dynamic toggle off -> default -> off
        call_ok(cli, "input_inject", {"kind": "key", "key": "F6", "pressed": True})
        call_ok(cli, "step_frames", {"count": 3})
        by_name2 = {v["path"].split("/")[-1]: v for v in call_ok(cli, "diag_viewports")["viewports"]}
        assert by_name2["SubOff"]["directional_shadow_mode"] == "default"
        assert by_name2["SubOff"]["directional_shadow_passes"] > 0, by_name2["SubOff"]
        p_restored = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 128, "viewport": "/root/Root/SubOff"})["pixel_rgba8"]
        assert p_restored[0] < 40, p_restored

        call_ok(cli, "input_inject", {"kind": "key", "key": "F7", "pressed": True})
        call_ok(cli, "step_frames", {"count": 3})
        by_name3 = {v["path"].split("/")[-1]: v for v in call_ok(cli, "diag_viewports")["viewports"]}
        assert by_name3["SubOff"]["directional_shadow_passes"] == 0, by_name3["SubOff"]
        p_reoff = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 128, "viewport": "/root/Root/SubOff"})["pixel_rgba8"]
        assert p_reoff[0] > 140, p_reoff
        print(
            f"  PASS [{label}]: off(0)->default({by_name2['SubOff']['directional_shadow_passes']})->off(0), "
            "directional + positional SpotLight3D shadows exact!",
            flush=True,
        )
    except BaseException as exc:
        primary_exc = exc
        raise
    finally:
        if connected:
            _cleanup_gles3(cli, proc, run_log_path, label, primary_exc)
        else:
            stop_engine(proc)


def check_gles3_rgba16(
    editor: pathlib.Path,
    *,
    label: str = "gles3-rgba16-gl3",
    rendering_driver: str = "opengl3",
    gpu: str = "nvidia",
    expect_vendor: str = "NVIDIA",
    extra_env: dict[str, str] | None = None,
    expect_rgbah_fallback: bool = False,
) -> None:
    print(f"[GLES3-RGBA16] Running {label} (driver={rendering_driver}, gpu={gpu}, expect_rgbah={expect_rgbah_fallback})...", flush=True)
    work = QA_DIR / label
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    write_gles3_project(proj, 256, 256, "res://main.tscn")

    # 64x64 16-bit RGBA PNG (0..65535 values covering exact half-float representable values too!)
    rgba16_rows = [
        b"".join(
            struct.pack(
                ">HHHH",
                (x * 1024) & 0xFFFF,
                (y * 1024) & 0xFFFF,
                ((x * 16 + y * 16) * 32) & 0xFFFF,
                65535 - ((y * 512) & 0xFFFF),
            )
            for x in range(64)
        )
        for y in range(64)
    ]
    # Also ensure corner test values are distinct & exact for both UNORM16 and RGBAH readback
    write_png_raw(proj / "rgba16.png", 64, 64, 16, 6, rgba16_rows)
    (proj / "rgba16.png.import").write_text(
        "[remap]\nimporter=\"texture\"\ntype=\"CompressedTexture2D\"\n\n"
        "[deps]\nsource_file=\"res://rgba16.png\"\n\n"
        "[params]\ncompress/mode=0\nmipmaps/generate=false\npng/preserve_16bit=true\n",
        encoding="utf-8",
    )

    (proj / "show_rgba16.gdshader").write_text(
        "shader_type canvas_item;\n"
        "void fragment() {\n"
        "\tvec4 c = texture(TEXTURE, UV);\n"
        "\tCOLOR = vec4(c.rgb, 1.0);\n"
        "}\n",
        encoding="utf-8",
    )

    # Render into an exact 256x256 SubViewport with raw_display_bypass so compositor tiling cannot resize it.
    (proj / "main.gd").write_text(
        "extends Control\n"
        "var svp: SubViewport\n"
        "func _ready() -> void:\n"
        "\tsvp = SubViewport.new()\n"
        "\tsvp.name = 'RgbaVP'\n"
        "\tsvp.size = Vector2i(256, 256)\n"
        "\tsvp.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tsvp.set_meta('flintwake_raw_display_bypass', true)\n"
        "\tadd_child(svp)\n"
        "\tvar t_imp: Texture2D = load('res://rgba16.png')\n"
        "\tvar img_imp := t_imp.get_image()\n"
        "\tvar px := img_imp.get_data()\n"
        "\tvar tr := TextureRect.new()\n"
        "\ttr.name = 'ImpRect'\n"
        "\ttr.texture = t_imp\n"
        "\ttr.texture_filter = CanvasItem.TEXTURE_FILTER_NEAREST\n"
        "\ttr.position = Vector2(0, 0)\n"
        "\ttr.size = Vector2(256, 256)\n"
        "\tvar sm := ShaderMaterial.new()\n"
        "\tsm.shader = load('res://show_rgba16.gdshader')\n"
        "\ttr.material = sm\n"
        "\tsvp.add_child(tr)\n"
        "\tvar rep := {\n"
        "\t\t'format': img_imp.get_format(),\n"
        "\t\t'fmt_RGBA16': Image.FORMAT_RGBA16,\n"
        "\t\t'width': img_imp.get_width(),\n"
        "\t\t'height': img_imp.get_height(),\n"
        "\t\t'px_0_0': [px.decode_u16(0), px.decode_u16(2), px.decode_u16(4), px.decode_u16(6)],\n"
        "\t\t'px_32_16': [px.decode_u16((16*64+32)*8), px.decode_u16((16*64+32)*8+2), px.decode_u16((16*64+32)*8+4), px.decode_u16((16*64+32)*8+6)],\n"
        "\t}\n"
        "\tprint('GLES3_RGBA16_REPORT ', JSON.stringify(rep))\n"
        "func _input(event: InputEvent) -> void:\n"
        "\tif event is InputEventKey and event.pressed and event.keycode == KEY_F12:\n"
        "\t\tget_tree().quit(0)\n",
        encoding="utf-8",
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n"
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n'
        '[node name="Root" type="Control"]\n'
        'script = ExtResource("1")\n',
        encoding="utf-8",
    )

    # Headless import via editor
    imp = subprocess.run(
        [str(editor), "--isolated-xdg", str(work / "imp_xdg"), "--headless", "--path", str(proj), "--import", "--quit"],
        env=clean_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert imp.returncode == 0, f"{label}: --import failed:\n{imp.stdout}\n{imp.stderr}"

    proc, sock_path, run_log_path = launch_gles3_mcp(
        editor,
        proj,
        work,
        rendering_driver=rendering_driver,
        gpu=gpu,
        extra_env=extra_env,
    )
    cli = FlintwakeMcpClient(str(sock_path))
    samples: list[tuple[int, int, list[int]]] = []
    connected = False
    primary_exc: BaseException | None = None
    run_log = ""
    try:
        cli.connect()
        connected = True
        call_ok(cli, "step_frames", {"count": 3})
        for ty in (0, 16, 32, 48, 63):
            for tx in (0, 16, 32, 48, 63):
                sx = tx * 4 + 2
                sy = ty * 4 + 2
                px_rgba = call_ok(cli, "render_pixel_probe", {"x": sx, "y": sy, "viewport": "/root/Root/RgbaVP"})["pixel_rgba8"]
                samples.append((tx, ty, px_rgba))
    except BaseException as exc:
        primary_exc = exc
        raise
    finally:
        if connected:
            allow_w = ("converting to RGBAHalf",) if expect_rgbah_fallback else ()
            run_log = _cleanup_gles3(cli, proc, run_log_path, label, primary_exc, expect_vendor=expect_vendor, allow_warnings=allow_w)
        else:
            stop_engine(proc)

    if expect_rgbah_fallback:
        assert "Image format RGBA16 not supported by hardware, converting to RGBAHalf." in run_log, (
            f"{label}: expected FORMAT_RGBAH fallback warning in run.log:\n{run_log[-2500:]}"
        )

    m = re.search(r"GLES3_RGBA16_REPORT (\{.*\})", run_log)
    assert m, f"{label}: missing GLES3_RGBA16_REPORT:\n{run_log[-2000:]}"
    rep = json.loads(m.group(1))
    assert rep["format"] == rep["fmt_RGBA16"], rep
    assert rep["width"] == 64 and rep["height"] == 64, rep
    exp_px00 = [0, 0, 0, 65535]
    exp_px = [32 * 1024, 16 * 1024, ((32 * 16 + 16 * 16) * 32) & 0xFFFF, 65535 - ((16 * 512) & 0xFFFF)]
    if rendering_driver == "opengl3_es":
        # OpenGL ES 3.2 lacks glGetTexImage; TextureStorage::texture_2d_get() reads back RGBA8 (128*257=32896).
        for got_c, exp_c in zip(rep["px_0_0"], exp_px00):
            assert abs(got_c - exp_c) <= 257, (rep["px_0_0"], exp_px00)
        for got_c, exp_c in zip(rep["px_32_16"], exp_px):
            assert abs(got_c - exp_c) <= 257, (rep["px_32_16"], exp_px)
    else:
        assert rep["px_0_0"] == exp_px00, (rep["px_0_0"], exp_px00)
        assert rep["px_32_16"] == exp_px, (rep["px_32_16"], exp_px)

    max_err = 0
    for tx, ty, got in samples:
        exp_r = round((((tx * 1024) & 0xFFFF) / 65535.0) * 255.0)
        exp_g = round((((ty * 1024) & 0xFFFF) / 65535.0) * 255.0)
        exp_b = round(((((tx * 16 + ty * 16) * 32) & 0xFFFF) / 65535.0) * 255.0)
        for g, e in zip(got[:3], (exp_r, exp_g, exp_b)):
            max_err = max(max_err, abs(g - e))
    # Allow <= 2 LSB across sRGB/half-float rounding on RGBAH fallback or <= 1 LSB on desktop GL3 unorm16
    tol = 2 if expect_rgbah_fallback else 1
    assert max_err <= tol, f"{label}: shader readback max_err={max_err} > {tol}"
    print(f"  PASS [{label}]: format=RGBA16, fallback={'RGBAH' if expect_rgbah_fallback else 'native_unorm16'}, 25-point max_err={max_err}/{tol} LSB!", flush=True)


def main() -> int:
    editor = find_editor_bin()
    offscreen = resolve_godot_offscreen()
    if offscreen is None or not offscreen.is_file():
        raise SystemExit(
            "godot-offscreen not found (set GODOT_OFFSCREEN_BIN or add godot-offscreen to PATH)"
        )
    QA_DIR.mkdir(parents=True, exist_ok=True)

    check_gles3_fog_blend(editor, use_depth_fog=True, legacy_blend=False)
    # use_legacy_blending is RD-only (volumetric fog); verify it stays a harmless no-op on GLES3.
    check_gles3_fog_blend(editor, use_depth_fog=True, legacy_blend=True)
    check_gles3_fog_blend(editor, use_depth_fog=False, legacy_blend=False)
    check_gles3_directional_shadow_mode(editor)
    check_gles3_rgba16(editor)

    if "--try-rgbah-fallback" in sys.argv[1:] and not intel_chip.skipped("--try-rgbah-fallback"):
        check_gles3_rgba16(
            editor,
            label="gles3-rgba16-rgbah-fallback",
            rendering_driver="opengl3_es",
            gpu="intel",
            expect_vendor="Intel",
            extra_env={"MESA_EXTENSION_OVERRIDE": "-GL_EXT_texture_norm16 -GL_OES_texture_float_linear"},
            expect_rgbah_fallback=True,
        )

    print("GLES3_GPU_ALL_PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
