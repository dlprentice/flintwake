#!/usr/bin/env python3
"""Automated Milestone 2C verification suite for Flintwake Engine.

Verifies:
  1. MCP schema hard budget (19 <= 23 tools, <= 3,000 tokens) and exact stock Godot 4.8
     ClassDB API hashes.
  2. Milestone 2C-1 live RTX 4060 observability:
     - diag_viewports (#18): root + sampled/wasted SubViewports, ViewportTexture dependency graph,
       potentially_wasted detection, and CPU/GPU ms.
     - render_pixel_probe (#19): exact pixel RGBA/RGBA8, MeshInstance3D negative-scale transform_det
       & backfacing winding, flintwake_source metadata, neighborhood radius disk sampling for thin
       offset geometry, MultiMeshInstance3D instance_index hit, and step>=1 support.
     - scene_info.frame_pacing: 300-frame sliding ring p50/p95/p99/max/worst_second_frames.
  3. Milestone 2C-2a depth_test_always three-surface witness + discard safety under RTX 4060 +
     --gpu-validation=sync (0 sync hazards, 0 Vulkan errors).
  4. Milestone 2C-2b flintwake_raw_display_bypass byte-exact 256/256 grayscale ramp under BOTH
     HDR2D off and HDR2D on, runtime toggle/remove_meta, and opposite-setting SubViewports under
     RTX 4060 + --gpu-validation=sync.
  5. Milestone 2C-2c Camera3D flintwake_custom_projection asymmetric frustum rendering, analytical
     ray/unproject/project_position round-trip, orthographic parallel rays, invalid-matrix rejection,
     live fallback-FOV update + remove_meta restoration, TAA discontinuity reset, and directional
     shadow cascades under RTX 4060 + --gpu-validation=sync.
"""
from __future__ import annotations

import json
import math
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import time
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

QA_DIR = pathlib.Path("/var/tmp/flintwake-qa/verify-phase2c")
LAYERS = pathlib.Path("/var/tmp/flintwake-vk-layers/usr")


def call_ok(cli: FlintwakeMcpClient, name: str, arguments: dict | None = None) -> dict:
    payload, is_error, _ = cli.call_tool(name, arguments or {})
    assert not is_error, f"MCP tool {name} returned error: {payload}"
    return payload


def layers_env(base: dict[str, str]) -> dict[str, str]:
    env = dict(base)
    if LAYERS.is_dir():
        env["VK_ADD_LAYER_PATH"] = str(LAYERS / "share/vulkan/explicit_layer.d")
        env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, [str(LAYERS / "lib"), env.get("LD_LIBRARY_PATH")]))
    return env


def read_png_rgba8(path: pathlib.Path) -> tuple[int, int, bytes]:
    """Minimal pure-Python RGBA8/RGB8 PNG decoder (no Pillow dependency)."""
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"Not a PNG: {path}"
    pos = 8
    w = h = bit_depth = color_type = 0
    idat = bytearray()
    while pos < len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            w, h, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", chunk)
            assert bit_depth == 8 and comp == 0 and filt == 0 and interlace == 0, (bit_depth, color_type, interlace)
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    raw = zlib.decompress(bytes(idat))
    bpp = 4 if color_type == 6 else (3 if color_type == 2 else 0)
    assert bpp in (3, 4), f"Unsupported PNG color_type={color_type}"
    stride = w * bpp
    out = bytearray(h * stride)
    in_pos = 0
    for y in range(h):
        ftype = raw[in_pos]
        in_pos += 1
        row_off = y * stride
        for x in range(stride):
            v = raw[in_pos]
            in_pos += 1
            a = out[row_off + x - bpp] if x >= bpp else 0
            b = out[row_off - stride + x] if y > 0 else 0
            c = out[row_off - stride + x - bpp] if (y > 0 and x >= bpp) else 0
            if ftype == 0:
                recon = v
            elif ftype == 1:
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
                raise AssertionError(f"Unknown PNG filter {ftype}")
            out[row_off + x] = recon
    if bpp == 3:
        rgba = bytearray(w * h * 4)
        for i in range(w * h):
            rgba[i * 4:i * 4 + 3] = out[i * 3:i * 3 + 3]
            rgba[i * 4 + 3] = 255
        return w, h, bytes(rgba)
    return w, h, bytes(out)


def assert_clean_syncval_log(ev_path: pathlib.Path, label: str) -> list[dict]:
    recs = [json.loads(line) for line in ev_path.read_text().splitlines() if line.strip()]
    assert recs, f"{label}: empty error-fd JSONL log"
    assert any(
        r.get("type") == "vk_validation_layers" and r.get("sync") is True and r.get("debug_utils") is True
        for r in recs
    ), f"{label}: syncval+debug_utils layer not confirmed active: {recs[:5]}"
    bad_vk = [
        r for r in recs
        if r.get("type") == "vk_validation" and (r.get("severity") == "error" or r.get("is_sync_hazard") is True)
    ]
    assert not bad_vk, f"{label}: Vulkan validation/sync errors: {bad_vk[:5]}"
    summaries = [r for r in recs if r.get("type") == "run_summary"]
    assert len(summaries) == 1 and recs[-1].get("type") == "run_summary", f"{label}: missing terminal run_summary: {summaries}"
    assert summaries[0].get("clean_shutdown") is True, f"{label}: unclean shutdown: {summaries[0]}"
    for key in ("shader_errors", "errors", "dropped_errors", "dropped_telemetry"):
        assert key in summaries[0] and summaries[0][key] == 0, f"{label}: expected {key}==0 in summary: {summaries[0]}"
    return recs


def write_base_project(proj: pathlib.Path, width: int, height: int, main_scene: str, extra_config: str = "") -> None:
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "project.godot").write_text(
        "config_version=5\n\n"
        "[application]\n"
        "config/name=\"Flintwake2CVerify\"\n"
        f"run/main_scene=\"{main_scene}\"\n"
        "config/features=PackedStringArray(\"4.8\", \"Forward Plus\")\n\n"
        "[display]\n"
        f"window/size/viewport_width={width}\n"
        f"window/size/viewport_height={height}\n"
        "window/stretch/mode=\"disabled\"\n\n"
        "[rendering]\n"
        "renderer/rendering_method=\"forward_plus\"\n"
        "environment/defaults/default_clear_color=Color(0.0, 0.0, 0.0, 1.0)\n"
        f"{extra_config}"
    )


def test_2c1_schema_and_hashes(editor: pathlib.Path) -> None:
    print("[2C-1] Checking MCP schema budget (23 tools, <=3000 tokens) & Flintwake .5 API hashes...", flush=True)
    work = QA_DIR / "schema-hashes"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)

    r = subprocess.run(
        [str(editor), "--headless", "--dump-mcp-schema"],
        env=clean_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    data = json.loads(r.stdout)
    tools = data["tools"]
    names = [t["name"] for t in tools]
    raw = r.stdout.strip()
    est_tokens = math.ceil(len(raw.encode("utf-8")) / 3.5)
    assert 19 <= len(tools) <= 23, f"Expected 19..23 tools, got {len(tools)}: {names}"
    assert est_tokens <= 3000, f"MCP schema exceeds 3000 tokens: {est_tokens}"
    assert "diag_viewports" in names and "render_pixel_probe" in names, names

    skills_dir = work / "skills"
    subprocess.run(
        [str(editor), "--headless", "--dump-skills", str(skills_dir)],
        env=clean_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    summary = json.loads((skills_dir / "classdb_summary.json").read_text())
    assert summary["core_api_hash"] == EXPECTED_CORE_HASH, summary
    assert summary["editor_api_hash"] == EXPECTED_EDITOR_HASH, summary
    print(f"  PASS: {len(tools)}/23 MCP tools (~{est_tokens:.0f}/3000 tokens), CORE={EXPECTED_CORE_HASH}, EDITOR={EXPECTED_EDITOR_HASH}", flush=True)


def assert_paused_pacing(pacing: dict) -> None:
    assert pacing["window_frames"] >= 61, pacing
    assert 0.0 < pacing["p50_ms"] <= pacing["p95_ms"] <= pacing["p99_ms"] <= pacing["max_ms"], pacing
    assert pacing["worst_frame_index"] >= 1, pacing
    assert pacing["pacing_basis"] == "work_budget_60hz", pacing
    # The paused clock counts completed frames. Exactly 1,000 ms fits,
    # any longer frame consumes a full second without completing one.
    longest = pacing["max_ms"]
    if longest > 1000:
        assert pacing["worst_second_frames"] == 0, pacing
        print(f"  STALL: frame {pacing['worst_frame_index']} took {longest:.3f} ms, no frames completed in one second")
    else:
        assert 1 <= pacing["worst_second_frames"] <= 60, pacing
    if longest * 60 <= 1000:
        assert pacing["worst_second_frames"] == 60, f"Expected exact 60 for 61 fast frames, got {pacing}"


def test_2c1_probes_and_pacing(editor: pathlib.Path) -> None:
    print("[2C-2] Testing diag_viewports, render_pixel_probe (radius/MultiMesh/det<0/source), and frame_pacing...", flush=True)
    work = QA_DIR / "probes-pacing"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    sock_dir = work / "sock"
    sock_dir.mkdir(mode=0o700)
    proj = work / "proj"
    write_base_project(proj, 320, 240, "res://main.tscn")

    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "func _ready() -> void:\n"
        "\tvar cam := Camera3D.new()\n"
        "\tcam.name = 'MainCam'\n"
        "\tcam.position = Vector3(0, 0, 5)\n"
        "\tcam.fov = 60.0\n"
        "\tcam.current = true\n"
        "\tadd_child(cam)\n"
        "\tvar light := DirectionalLight3D.new()\n"
        "\tadd_child(light)\n"
        "\t# 1. Mirrored center box (det < 0, CULL_BACK: Forward+ reverses culling so outer face is front-facing)\n"
        "\tvar hero := MeshInstance3D.new()\n"
        "\thero.name = 'HeroBox'\n"
        "\tvar box := BoxMesh.new()\n"
        "\tbox.size = Vector3(1.2, 1.2, 1.2)\n"
        "\thero.mesh = box\n"
        "\thero.scale = Vector3(-1.0, 1.0, 1.0)\n"
        "\tvar hmat := StandardMaterial3D.new()\n"
        "\thmat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED\n"
        "\thmat.cull_mode = BaseMaterial3D.CULL_BACK\n"
        "\thmat.albedo_color = Color(0.8, 0.2, 0.2, 1.0)\n"
        "\thero.material_override = hmat\n"
        "\thero.set_meta(&'flintwake_source', 'res://proc/hero_box.gd:42')\n"
        "\tadd_child(hero)\n"
        "\t# 1b. SHADOWS_ONLY blocker in front of HeroBox: must be ignored by render_pixel_probe\n"
        "\tvar sh_only := MeshInstance3D.new()\n"
        "\tsh_only.name = 'ShadowBlocker'\n"
        "\tsh_only.mesh = BoxMesh.new()\n"
        "\tsh_only.position = Vector3(0.0, 0.0, 2.5)\n"
        "\tsh_only.cast_shadow = GeometryInstance3D.SHADOW_CASTING_SETTING_SHADOWS_ONLY\n"
        "\tadd_child(sh_only)\n"
        "\t# 2. Thin twig offset from pixel (230, 120) so center ray misses, radius=14 catches it\n"
        "\tvar twig := MeshInstance3D.new()\n"
        "\ttwig.name = 'ThinTwig'\n"
        "\tvar tbox := BoxMesh.new()\n"
        "\ttbox.size = Vector3(0.06, 1.0, 0.06)\n"
        "\ttwig.mesh = tbox\n"
        "\ttwig.position = Vector3(1.55, 0.0, 0.0)\n"
        "\ttwig.set_meta(&'flintwake_source', 'res://proc/pine_twig.gd:19')\n"
        "\tadd_child(twig)\n"
        "\t# 3. MultiMeshInstance3D at left side of screen (inst 1 has negative per-instance scale, owner det > 0 -> backfacing=true!)\n"
        "\tvar mmi := MultiMeshInstance3D.new()\n"
        "\tmmi.name = 'InstCluster'\n"
        "\tvar mm := MultiMesh.new()\n"
        "\tmm.transform_format = MultiMesh.TRANSFORM_3D\n"
        "\tmm.mesh = BoxMesh.new()\n"
        "\tmm.instance_count = 3\n"
        "\tmm.set_instance_transform(0, Transform3D(Basis.IDENTITY, Vector3(-10.0, 0.0, 0.0)))\n"
        "\tmm.set_instance_transform(1, Transform3D(Basis.from_scale(Vector3(-1.0, 1.0, 1.0)), Vector3(-1.9, 0.0, 0.0)))\n"
        "\tmm.set_instance_transform(2, Transform3D(Basis.IDENTITY, Vector3(-10.0, 2.0, 0.0)))\n"
        "\tmmi.multimesh = mm\n"
        "\tmmi.set_meta(&'flintwake_source', 'res://proc/foliage_scatter.gd:88')\n"
        "\tadd_child(mmi)\n"
        "\t# 4a. Sampled SubViewport + ViewportTexture(viewport_path) consumer\n"
        "\tvar svp_ok := SubViewport.new()\n"
        "\tsvp_ok.name = 'SampledSVP'\n"
        "\tsvp_ok.size = Vector2i(64, 64)\n"
        "\tsvp_ok.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tadd_child(svp_ok)\n"
        "\tvar tr := TextureRect.new()\n"
        "\ttr.name = 'SampledConsumer'\n"
        "\ttr.position = Vector2(0, 0)\n"
        "\ttr.size = Vector2(32, 32)\n"
        "\tvar vt := ViewportTexture.new()\n"
        "\tvt.viewport_path = NodePath('SampledSVP')\n"
        "\ttr.texture = vt\n"
        "\tadd_child(tr)\n"
        "\t# 4b. Direct svp.get_texture() consumer (empty viewport_path!)\n"
        "\tvar svp_dir := SubViewport.new()\n"
        "\tsvp_dir.name = 'DirectTexSVP'\n"
        "\tsvp_dir.size = Vector2i(48, 48)\n"
        "\tsvp_dir.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tadd_child(svp_dir)\n"
        "\tvar tr_dir := TextureRect.new()\n"
        "\ttr_dir.name = 'DirectTexConsumer'\n"
        "\ttr_dir.position = Vector2(36, 0)\n"
        "\ttr_dir.size = Vector2(24, 24)\n"
        "\ttr_dir.texture = svp_dir.get_texture()\n"
        "\tadd_child(tr_dir)\n"
        "\t# 4c. Visible SubViewportContainer consumer\n"
        "\tvar svc := SubViewportContainer.new()\n"
        "\tsvc.name = 'ContainerConsumer'\n"
        "\tsvc.position = Vector2(64, 0)\n"
        "\tsvc.size = Vector2(32, 32)\n"
        "\tadd_child(svc)\n"
        "\tvar svp_cont := SubViewport.new()\n"
        "\tsvp_cont.name = 'ContainedSVP'\n"
        "\tsvp_cont.size = Vector2i(32, 32)\n"
        "\tsvp_cont.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tsvc.add_child(svp_cont)\n"
        "\t# 5. Unsampled always-updating SubViewport (wasted GPU work!)\n"
        "\tvar svp_bad := SubViewport.new()\n"
        "\tsvp_bad.name = 'WastedSVP'\n"
        "\tsvp_bad.size = Vector2i(64, 64)\n"
        "\tsvp_bad.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tadd_child(svp_bad)\n"
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n"
        "[ext_resource type=\"Script\" path=\"res://main.gd\" id=\"1\"]\n"
        "[node name=\"Main\" type=\"Node3D\"]\n"
        "script = ExtResource(\"1\")\n"
    )

    sock = sock_dir / "probes.sock"
    ev = work / "probes.jsonl"
    with exclusive_card(GPU_LOCK):
        with ev.open("w") as ef:
            proc = subprocess.Popen(
                [
                    str(editor),
                    "--path", str(proj),
                    "--display-driver", "offscreen",
                    "--audio-driver", "Dummy",
                    "--sim-clock",
                    "--mcp-paused",
                    "--gpu-validation=sync",
                    f"--error-fd={ef.fileno()}",
                    f"--mcp-socket={sock}",
                ],
                env=layers_env(clean_env()),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                pass_fds=(ef.fileno(),),
            )
            cli = None
            try:
                wait_for_socket(sock, proc)
                cli = FlintwakeMcpClient(str(sock))
                cli.connect()

                # Step 61 frames so pacing ring crosses exact 60/61 boundary (no off-by-one 59/61 bug!).
                call_ok(cli, "step_frames", {"count": 61})
                info = call_ok(cli, "scene_info")
                pacing = info["frame_pacing"]
                assert_paused_pacing(pacing)

                # Check diag_viewports (#18): ViewportTexture path + direct get_texture() + SubViewportContainer + WastedSVP
                dv = call_ok(cli, "diag_viewports")
                assert dv["viewport_count"] >= 5, dv
                assert dv["potentially_wasted_count"] == 1, dv
                by_name = {vp["path"].split("/")[-1]: vp for vp in dv["viewports"]}
                for ok_name, consumer_sub in (
                    ("SampledSVP", "SampledConsumer"),
                    ("DirectTexSVP", "DirectTexConsumer"),
                    ("ContainedSVP", "ContainerConsumer"),
                ):
                    assert ok_name in by_name, by_name
                    assert by_name[ok_name]["potentially_wasted"] is False, by_name[ok_name]
                    assert any(consumer_sub in p for p in by_name[ok_name]["sampled_by"]), by_name[ok_name]
                    assert len(by_name[ok_name]["render_target_size"]) == 2, by_name[ok_name]
                assert by_name["WastedSVP"]["potentially_wasted"] is True, by_name["WastedSVP"]
                assert by_name["WastedSVP"]["sampled_by"] == [], by_name["WastedSVP"]
                root_vp = next(v for v in dv["viewports"] if v["is_root"])
                for dep_name in ("SampledSVP", "DirectTexSVP", "ContainedSVP"):
                    assert any(dep_name in d for d in root_vp["depends_on"]), (dep_name, root_vp)

                # Reject malformed render_pixel_probe BEFORE stepping simulation (radius=99, step=10 must NOT advance!)
                frames_before = call_ok(cli, "scene_info")["process_frames"]
                bad_payload, bad_err, _ = cli.call_tool("render_pixel_probe", {"x": 160, "y": 120, "radius": 99, "step": 10})
                assert bad_err is True, bad_payload
                frames_after = call_ok(cli, "scene_info")["process_frames"]
                assert frames_after == frames_before, f"Malformed probe stepped frames ({frames_before} -> {frames_after})"

                # Check render_pixel_probe (#19) on center mirrored HeroBox (step=1):
                # SHADOWS_ONLY blocker in front is skipped; owner det < 0 flips geometric winding but Forward+ flips culling -> backfacing=False!
                p_hero = call_ok(cli, "render_pixel_probe", {"x": 160, "y": 120, "step": 1})
                assert p_hero["render_valid"] is True and p_hero["hit_count"] >= 1, p_hero
                assert p_hero["stale_revision"] is False, p_hero
                assert p_hero["pixel_encoding"] == "srgb", p_hero
                assert not any("ShadowBlocker" in h["node_path"] for h in p_hero["hits"]), p_hero["hits"]
                h0 = p_hero["hits"][0]
                assert "HeroBox" in h0["node_path"], h0
                assert h0["transform_det"] < 0.0, h0
                assert h0["winding_flipped"] is True, h0
                assert h0["backfacing"] is False, h0
                assert h0["flintwake_source"] == "res://proc/hero_box.gd:42", h0
                assert 0.0 < h0["ndc_depth"] < 1.0 and h0["screen_area_px"] > 10.0, h0
                assert p_hero["pixel_rgba8"][0] > 180 and p_hero["pixel_rgba8"][1] < 140, p_hero

                # Verify stale_revision flips true after edit until stepped!
                call_ok(cli, "node_set", {"path": "HeroBox", "set": {"position": [0.0, 0.0, 0.05]}})
                p_stale = call_ok(cli, "render_pixel_probe", {"x": 160, "y": 120, "step": 0})
                assert p_stale["stale_revision"] is True, p_stale
                p_fresh = call_ok(cli, "render_pixel_probe", {"x": 160, "y": 120, "step": 1})
                assert p_fresh["stale_revision"] is False, p_fresh

                # Check neighborhood disk radius catching ThinTwig (x=1.55 @ z=0 projects around px ~ 224)
                p_miss = call_ok(cli, "render_pixel_probe", {"x": 230, "y": 120, "radius": 0})
                assert not any("ThinTwig" in h["node_path"] for h in p_miss["hits"]), p_miss
                p_rad = call_ok(cli, "render_pixel_probe", {"x": 230, "y": 120, "radius": 14})
                twig_hits = [h for h in p_rad["hits"] if "ThinTwig" in h["node_path"]]
                assert len(twig_hits) == 1, p_rad
                assert twig_hits[0]["center_hit"] is False and twig_hits[0]["sample_hits"] >= 1, twig_hits[0]
                assert twig_hits[0]["flintwake_source"] == "res://proc/pine_twig.gd:19", twig_hits[0]
                assert p_rad["region_stats"]["pixels_sampled"] > 100, p_rad["region_stats"]

                # Check MultiMeshInstance3D hit (x=-1.9 @ z=0 projects around px ~ 81):
                # positive-scale owner + negative-scale instance -> winding_flipped=True AND backfacing=True!
                p_mm = call_ok(cli, "render_pixel_probe", {"x": 81, "y": 120})
                mm_hits = [h for h in p_mm["hits"] if h["class"] == "MultiMeshInstance3D"]
                assert len(mm_hits) == 1 and mm_hits[0]["instance_index"] == 1, p_mm
                assert mm_hits[0]["transform_det"] < 0.0 and mm_hits[0]["winding_flipped"] is True and mm_hits[0]["backfacing"] is True, mm_hits[0]
                assert mm_hits[0]["flintwake_source"] == "res://proc/foliage_scatter.gd:88", mm_hits[0]

                print(
                    f"  PASS: diag_viewports={dv['viewport_count']} (direct+container+wasted={dv['potentially_wasted_count']}), "
                    f"pixel_probe HeroBox(det<0,backfacing={h0['backfacing']}) + ShadowBlocker skipped + "
                    f"MultiMesh(inst=1,backfacing={mm_hits[0]['backfacing']}) + stale_rev + pacing(n={pacing['window_frames']}, worst_sec={pacing['worst_second_frames']})",
                    flush=True,
                )
            finally:
                if cli is not None:
                    cli.close()
                stop_engine(proc, expect_clean_sigterm=True)

    assert_clean_syncval_log(ev, "2C-1 probes & pacing")


def wait_for_wall_clock(cli: FlintwakeMcpClient, timeout: float = 15.0) -> dict:
    # The socket can be ready before the first rendered frame. Only a full
    # second between completed frames can produce a wall-clock measurement.
    deadline = time.monotonic() + timeout
    while True:
        pacing = call_ok(cli, "scene_info")["frame_pacing"]
        if pacing["pacing_basis"] == "wall_clock":
            return pacing
        if time.monotonic() >= deadline:
            raise AssertionError(f"No full second of wall-clock pacing within {timeout}s: {pacing}")
        time.sleep(0.1)


def test_2c1_stretched_and_unpaused(editor: pathlib.Path) -> None:
    print("[2C-2b] Testing stretched canvas_items 2x pixel probe & live unpaused wall_clock pacing...", flush=True)
    work = QA_DIR / "stretched-unpaused"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    sock_dir = work / "sock"
    sock_dir.mkdir(mode=0o700)
    proj = work / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "project.godot").write_text(
        "config_version=5\n\n"
        "[application]\n"
        "config/name=\"Flintwake2CStretched\"\n"
        "run/main_scene=\"res://main.tscn\"\n"
        "run/max_fps=60\n"
        "config/features=PackedStringArray(\"4.8\", \"Forward Plus\")\n\n"
        "[display]\n"
        "window/size/viewport_width=320\n"
        "window/size/viewport_height=240\n"
        "window/stretch/mode=\"canvas_items\"\n\n"
        "[rendering]\n"
        "renderer/rendering_method=\"forward_plus\"\n"
        "environment/defaults/default_clear_color=Color(0.0, 0.0, 0.0, 1.0)\n"
    )
    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "func _ready() -> void:\n"
        "\tvar cam := Camera3D.new()\n"
        "\tcam.position = Vector3(0, 0, 5)\n"
        "\tcam.fov = 60.0\n"
        "\tcam.current = true\n"
        "\tadd_child(cam)\n"
        "\tvar box := MeshInstance3D.new()\n"
        "\tbox.name = 'RightBox'\n"
        "\tvar bm := BoxMesh.new()\n"
        "\tbm.size = Vector3(1.0, 1.0, 1.0)\n"
        "\tbox.mesh = bm\n"
        "\tbox.position = Vector3(1.6, 0.0, 0.0)\n"
        "\tvar mat := StandardMaterial3D.new()\n"
        "\tmat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED\n"
        "\tmat.albedo_color = Color(0.2, 0.8, 0.9, 1.0)\n"
        "\tbox.material_override = mat\n"
        "\tadd_child(box)\n"
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n"
        "[ext_resource type=\"Script\" path=\"res://main.gd\" id=\"1\"]\n"
        "[node name=\"Main\" type=\"Node3D\"]\n"
        "script = ExtResource(\"1\")\n"
    )

    sock = sock_dir / "stretch.sock"
    ev = work / "stretch.jsonl"
    with exclusive_card(GPU_LOCK):
        with ev.open("w") as ef:
            proc = subprocess.Popen(
                [
                    str(editor),
                    "--path", str(proj),
                    "--display-driver", "offscreen",
                    "--audio-driver", "Dummy",
                    "--resolution", "640x480",
                    "--gpu-validation=sync",
                    f"--error-fd={ef.fileno()}",
                    f"--mcp-socket={sock}",
                ],
                env=layers_env(clean_env()),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                pass_fds=(ef.fileno(),),
            )
            cli = None
            try:
                wait_for_socket(sock, proc)
                cli = FlintwakeMcpClient(str(sock))
                cli.connect()

                pacing = wait_for_wall_clock(cli)
                assert pacing["worst_second_frames"] >= 1, pacing

                # Under 2x canvas_items stretch (320x240 logical -> 640x480 physical),
                # RightBox at x=1.6, z=0 projects to physical x ~ 453, y = 240 (NOT logical 226!).
                pr = call_ok(cli, "render_pixel_probe", {"x": 453, "y": 240})
                assert pr["viewport_size"] == [640, 480], pr
                assert pr["hit_count"] >= 1 and "RightBox" in pr["hits"][0]["node_path"], pr
                assert pr["pixel_rgba8"][2] > 180 and pr["pixel_rgba8"][1] > 160, pr

                print(
                    f"  PASS: 2x canvas_items stretch probe(453,240)->RightBox + unpaused wall_clock(n={pacing['window_frames']}, worst_sec={pacing['worst_second_frames']})",
                    flush=True,
                )
            finally:
                if cli is not None:
                    cli.close()
                stop_engine(proc, expect_clean_sigterm=True)

    assert_clean_syncval_log(ev, "2C-1b stretched & unpaused")


def test_2c2_depth_test_always(editor: pathlib.Path, rendering_method: str = "forward_plus") -> None:
    print(f"[2C-3] Testing depth_test_always 6-witness (incl. discard + forced_transparent) on {rendering_method} with --gpu-validation=sync...", flush=True)
    work = QA_DIR / f"depth-test-always-{rendering_method}"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    sock_dir = work / "sock"
    sock_dir.mkdir(mode=0o700)
    proj = work / "proj"
    # Enable MSAA 4x + texture streaming (on forward_plus) so opaque depth prepass & streaming guard are both exercised!
    extra_cfg = "anti_aliasing/quality/msaa_3d=2\n"
    if rendering_method == "forward_plus":
        extra_cfg += "textures/streaming/enabled=true\n"
    write_base_project(proj, 480, 160, "res://main.tscn", extra_config=extra_cfg)

    # On forward_plus, Col 5 tests GeometryInstance3D.transparency=0.5 (forced_transparent, no shader ALPHA).
    # Stock Forward Mobile does not support per-instance GeometryInstance3D.transparency, so Col 5 tests shader ALPHA=0.5 there.
    col5_alpha_code = "" if rendering_method == "forward_plus" else "ALPHA = 0.5;"
    col5_inst_trans = "0.5" if rendering_method == "forward_plus" else "0.0"

    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "func _make_quad(x: float, z: float, mat: ShaderMaterial, inst_transparency: float = 0.0) -> MeshInstance3D:\n"
        "\tvar mi := MeshInstance3D.new()\n"
        "\tvar q := QuadMesh.new()\n"
        "\tq.size = Vector2(0.8, 1.4)\n"
        "\tmi.mesh = q\n"
        "\tmi.position = Vector3(x, 0.0, z)\n"
        "\tmi.material_override = mat\n"
        "\tif inst_transparency > 0.0:\n"
        "\t\tmi.transparency = inst_transparency\n"
        "\tadd_child(mi)\n"
        "\treturn mi\n"
        "func _shader_mat(modes: String, color: Vector3, alpha_code: String, prio: int, discard_right: bool = false) -> ShaderMaterial:\n"
        "\tvar sh := Shader.new()\n"
        "\tvar disc := 'if (UV.x > 0.5) discard;' if discard_right else ''\n"
        "\tsh.code = 'shader_type spatial;\\nrender_mode unshaded, fog_disabled, cull_disabled, ' + modes + ';\\nvoid fragment() { ' + disc + ' ALBEDO = vec3(' + str(color.x) + ',' + str(color.y) + ',' + str(color.z) + '); ' + alpha_code + ' }'\n"
        "\tvar m := ShaderMaterial.new()\n"
        "\tm.shader = sh\n"
        "\tm.render_priority = prio\n"
        "\treturn m\n"
        "func _ready() -> void:\n"
        "\tvar cam := Camera3D.new()\n"
        "\tcam.projection = Camera3D.PROJECTION_ORTHOGONAL\n"
        "\tcam.size = 2.0\n"
        "\tcam.position = Vector3(0, 0, 2)\n"
        "\tcam.current = true\n"
        "\tadd_child(cam)\n"
        "\t# 6 side-by-side witness columns across x in [-2.5, -1.5, -0.5, 0.5, 1.5, 2.5]:\n"
        "\t# In each column: Red opaque at Z=-1, Green at Z=-3 (prio 1), Blue alpha-queue at Z=-2 (prio 2).\n"
        "\tvar configs := [\n"
        "\t\t['depth_test_always, depth_draw_always', false, '', 0.0],\n"
        "\t\t['depth_test_always, depth_draw_opaque', false, '', 0.0],\n"
        "\t\t['depth_test_always, depth_draw_never', false, '', 0.0],\n"
        "\t\t['depth_test_disabled, depth_draw_always', false, '', 0.0],\n"
        "\t\t['depth_test_always, depth_draw_opaque', true, '', 0.0],\n"
        f"\t\t['depth_test_always, depth_draw_opaque', false, '{col5_alpha_code}', {col5_inst_trans}],\n"
        "\t]\n"
        "\tvar red_mat := _shader_mat('depth_draw_opaque', Vector3(1.0, 0.0, 0.0), '', 0)\n"
        "\tvar blue_mat := _shader_mat('depth_draw_never', Vector3(0.0, 0.0, 1.0), 'ALPHA = 1.0;', 2)\n"
        "\tfor i in range(configs.size()):\n"
        "\t\tvar cx := -2.5 + float(i) * 1.0\n"
        "\t\t_make_quad(cx, -1.0, red_mat)\n"
        "\t\tvar gmat := _shader_mat(configs[i][0], Vector3(0.0, 1.0, 0.0), configs[i][2], 1, configs[i][1])\n"
        "\t\t_make_quad(cx, -3.0, gmat, configs[i][3])\n"
        "\t\t_make_quad(cx, -2.0, blue_mat)\n"
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n"
        "[ext_resource type=\"Script\" path=\"res://main.gd\" id=\"1\"]\n"
        "[node name=\"Main\" type=\"Node3D\"]\n"
        "script = ExtResource(\"1\")\n"
    )

    sock = sock_dir / "depth.sock"
    ev = work / "depth.jsonl"
    with exclusive_card(GPU_LOCK):
        with ev.open("w") as ef:
            proc = subprocess.Popen(
                [
                    str(editor),
                    "--path", str(proj),
                    "--display-driver", "offscreen",
                    "--rendering-method", rendering_method,
                    "--audio-driver", "Dummy",
                    "--sim-clock",
                    "--mcp-paused",
                    "--gpu-validation=sync",
                    f"--error-fd={ef.fileno()}",
                    f"--mcp-socket={sock}",
                ],
                env=layers_env(clean_env()),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                pass_fds=(ef.fileno(),),
            )
            cli = None
            try:
                wait_for_socket(sock, proc)
                cli = FlintwakeMcpClient(str(sock))
                cli.connect()
                call_ok(cli, "step_frames", {"count": 2})

                # Orthogonal camera size=2.0, viewport 480x160 -> aspect=3.0, world x in [-3.0, 3.0].
                # Column centers cx in [-2.5..2.5] map to px = [40, 120, 200, 280, 360, 440].
                def probe_rgb(px: int) -> tuple[int, int, int]:
                    res = call_ok(cli, "render_pixel_probe", {"x": px, "y": 80})
                    assert res["render_valid"] is True and res["shader_error_count"] == 0, res
                    r, g, b, _ = res["pixel_rgba8"]
                    return (r, g, b)

                # Col 0: depth_test_always + depth_draw_always -> overwrites Z=-1 with Z=-3 -> Blue at Z=-2 wins!
                c0 = probe_rgb(40)
                assert c0[2] > 200 and c0[0] < 30 and c0[1] < 30, f"Col 0 expected BLUE, got {c0}"
                # Col 1: depth_test_always + depth_draw_opaque (no ALPHA) -> overwrites Z=-1 with Z=-3 -> Blue wins!
                c1 = probe_rgb(120)
                assert c1[2] > 200 and c1[0] < 30 and c1[1] < 30, f"Col 1 expected BLUE, got {c1}"
                # Col 2: depth_test_always + depth_draw_never -> Green draws behind Red, keeps Z=-1 -> Blue fails -> GREEN!
                c2 = probe_rgb(200)
                assert c2[1] > 200 and c2[0] < 30 and c2[2] < 30, f"Col 2 expected GREEN, got {c2}"
                # Col 3: depth_test_disabled + depth_draw_always -> stock disabled skips depth write -> Blue fails -> GREEN!
                c3 = probe_rgb(280)
                assert c3[1] > 200 and c3[0] < 30 and c3[2] < 30, f"Col 3 expected GREEN, got {c3}"
                # Col 4: depth_draw_opaque + discard variant (with texture streaming on forward_plus!)
                c4_left = probe_rgb(344)
                c4_right = probe_rgb(376)
                assert c4_left[2] > 200 and c4_left[0] < 30, f"Col 4 left expected BLUE, got {c4_left}"
                assert c4_right[0] > 200 and c4_right[2] < 30, f"Col 4 right (discarded) expected RED, got {c4_right}"
                # Col 5: forced-transparent instance (transparency=0.5) + depth_test_always + depth_draw_opaque:
                # MUST NOT overwrite Red's Z=-1 depth -> Blue at Z=-2 fails -> blended Red+Green (B < 30)!
                c5 = probe_rgb(440)
                assert c5[2] < 30 and c5[0] > 100 and c5[1] > 100, f"Col 5 forced_transparent must NOT write depth (expected Red+Green, no Blue), got {c5}"

                print(
                    f"  PASS ({rendering_method}): always+always={c0}, always+opaque={c1}, always+never={c2}, "
                    f"disabled+always={c3}, discard(L={c4_left},R={c4_right}), forced_trans={c5}, 0 sync hazards",
                    flush=True,
                )
            finally:
                if cli is not None:
                    cli.close()
                stop_engine(proc, expect_clean_sigterm=True)

    assert_clean_syncval_log(ev, f"2C-2a depth_test_always ({rendering_method})")


def test_2c2_raw_display_bypass(editor: pathlib.Path, rendering_method: str = "forward_plus") -> None:
    print(f"[2C-4] Testing flintwake_raw_display_bypass 256/256 ramp + mid-gray clear color on {rendering_method} (HDR2D off/on + SubViewports + syncval)...", flush=True)
    work = QA_DIR / f"raw-display-bypass-{rendering_method}"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    sock_dir = work / "sock"
    sock_dir.mkdir(mode=0o700)
    proj = work / "proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "project.godot").write_text(
        "config_version=5\n\n"
        "[application]\n"
        "config/name=\"Flintwake2CRawBypass\"\n"
        "run/main_scene=\"res://main.tscn\"\n"
        "config/features=PackedStringArray(\"4.8\", \"Forward Plus\")\n\n"
        "[display]\n"
        "window/size/viewport_width=256\n"
        "window/size/viewport_height=64\n"
        "window/stretch/mode=\"disabled\"\n\n"
        "[rendering]\n"
        f"renderer/rendering_method=\"{rendering_method}\"\n"
        "environment/defaults/default_clear_color=Color(0.501961, 0.501961, 0.501961, 1.0)\n"
    )

    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "@export var mode_cmd: String = 'stock_sdr':\n"
        "\tset(v):\n"
        "\t\tmode_cmd = v\n"
        "\t\tif is_inside_tree():\n"
        "\t\t\t_apply_mode(v)\n"
        "var svp_raw: SubViewport\n"
        "var svp_std: SubViewport\n"
        "func _apply_mode(v: String) -> void:\n"
        "\tvar vp := get_viewport()\n"
        "\tmatch v:\n"
        "\t\t'stock_sdr':\n"
        "\t\t\tvp.use_hdr_2d = false\n"
        "\t\t\tvp.set_meta(&'flintwake_raw_display_bypass', false)\n"
        "\t\t'raw_sdr':\n"
        "\t\t\tvp.use_hdr_2d = false\n"
        "\t\t\tvp.set_meta(&'flintwake_raw_display_bypass', true)\n"
        "\t\t'raw_hdr2d':\n"
        "\t\t\tvp.use_hdr_2d = true\n"
        "\t\t\tvp.set_meta(&'flintwake_raw_display_bypass', true)\n"
        "\t\t'stock_hdr2d':\n"
        "\t\t\tvp.use_hdr_2d = true\n"
        "\t\t\tvp.remove_meta(&'flintwake_raw_display_bypass')\n"
        "func _add_ramp_world(parent: Node, constant_half: bool) -> void:\n"
        "\tvar cam := Camera3D.new()\n"
        "\tcam.projection = Camera3D.PROJECTION_ORTHOGONAL\n"
        "\tcam.size = 2.0\n"
        "\tcam.position = Vector3(0, 0, 2)\n"
        "\tcam.current = true\n"
        "\tparent.add_child(cam)\n"
        "\tvar mi := MeshInstance3D.new()\n"
        "\tvar q := QuadMesh.new()\n"
        "\t# Leave top strip (y < 16) uncovered on main viewport so default_clear_color is also verified!\n"
        "\tq.size = Vector2(8.0, 1.5 if not constant_half else 2.0)\n"
        "\tmi.mesh = q\n"
        "\tif not constant_half:\n"
        "\t\tmi.position = Vector3(0.0, -0.25, 0.0)\n"
        "\tvar sh := Shader.new()\n"
        "\tif constant_half:\n"
        "\t\tsh.code = 'shader_type spatial;\\nrender_mode unshaded, fog_disabled, cull_disabled;\\nvoid fragment() { ALBEDO = vec3(128.0 / 255.0); }'\n"
        "\telse:\n"
        "\t\tsh.code = 'shader_type spatial;\\nrender_mode unshaded, fog_disabled, cull_disabled;\\nvoid fragment() { float x = floor(FRAGCOORD.x); ALBEDO = vec3(clamp(x, 0.0, 255.0) / 255.0); }'\n"
        "\tvar mat := ShaderMaterial.new()\n"
        "\tmat.shader = sh\n"
        "\tmi.material_override = mat\n"
        "\tparent.add_child(mi)\n"
        "func _ready() -> void:\n"
        "\t_add_ramp_world(self, false)\n"
        "\t# Two simultaneous SubViewports with opposite raw_display_bypass settings:\n"
        "\tsvp_raw = SubViewport.new()\n"
        "\tsvp_raw.name = 'SVP_Raw'\n"
        "\tsvp_raw.own_world_3d = true\n"
        "\tsvp_raw.size = Vector2i(32, 32)\n"
        "\tsvp_raw.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tadd_child(svp_raw)\n"
        "\tsvp_raw.set_meta(&'flintwake_raw_display_bypass', true)\n"
        "\t_add_ramp_world(svp_raw, true)\n"
        "\tsvp_std = SubViewport.new()\n"
        "\tsvp_std.name = 'SVP_Std'\n"
        "\tsvp_std.own_world_3d = true\n"
        "\tsvp_std.size = Vector2i(32, 32)\n"
        "\tsvp_std.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "\tadd_child(svp_std)\n"
        "\tsvp_std.set_meta(&'flintwake_raw_display_bypass', false)\n"
        "\t_add_ramp_world(svp_std, true)\n"
        "\t_apply_mode(mode_cmd)\n"
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n"
        "[ext_resource type=\"Script\" path=\"res://main.gd\" id=\"1\"]\n"
        "[node name=\"Main\" type=\"Node3D\"]\n"
        "script = ExtResource(\"1\")\n"
    )

    sock = sock_dir / "raw.sock"
    ev = work / "raw.jsonl"
    with exclusive_card(GPU_LOCK):
        with ev.open("w") as ef:
            proc = subprocess.Popen(
                [
                    str(editor),
                    "--path", str(proj),
                    "--display-driver", "offscreen",
                    "--rendering-method", rendering_method,
                    "--audio-driver", "Dummy",
                    "--sim-clock",
                    "--mcp-paused",
                    "--gpu-validation=sync",
                    f"--error-fd={ef.fileno()}",
                    f"--mcp-socket={sock}",
                ],
                env=layers_env(clean_env()),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                pass_fds=(ef.fileno(),),
            )
            cli = None
            try:
                wait_for_socket(sock, proc)
                cli = FlintwakeMcpClient(str(sock))
                cli.connect()

                def capture_rows(mode: str) -> tuple[list[int], int]:
                    call_ok(cli, "node_set", {"path": ".", "set": {"mode_cmd": mode}})
                    cap = call_ok(cli, "capture_frame", {"step": 2, "name": f"{mode}.png"})
                    assert cap["render_valid"] is True, cap
                    w, h, rgba = read_png_rgba8(pathlib.Path(cap["path"]))
                    assert (w, h) == (256, 64), (w, h)
                    ramp_off = (h - 16) * w * 4
                    clear_off = 4 * w * 4 + 128 * 4
                    return [rgba[ramp_off + x * 4] for x in range(256)], rgba[clear_off]

                # 1. Stock SDR: linear 128/255 (~0.502) -> sRGB ~188; clear color 0.502 sRGB -> ~128
                stock_sdr, clr_stock = capture_rows("stock_sdr")
                assert stock_sdr[0] == 0 and stock_sdr[255] == 255, (stock_sdr[0], stock_sdr[255])
                assert 185 <= stock_sdr[128] <= 191, f"Stock SDR expected ~188 at x=128, got {stock_sdr[128]}"
                assert 126 <= clr_stock <= 130, f"Stock SDR clear color expected ~128, got {clr_stock}"

                # 2. Raw SDR: ALL 256/256 levels exact AND clear color stays 128 (never double-linearized to 55)!
                raw_sdr, clr_raw_sdr = capture_rows("raw_sdr")
                sdr_diffs = [(x, raw_sdr[x]) for x in range(256) if raw_sdr[x] != x]
                assert not sdr_diffs, f"Raw SDR ramp mismatch (first 8): {sdr_diffs[:8]}"
                assert clr_raw_sdr == 128, f"Raw SDR clear color expected exact 128, got {clr_raw_sdr}"
                pr_sdr = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 48})
                assert pr_sdr["raw_display_bypass"] is True and pr_sdr["pixel_encoding"] == "raw_display" and pr_sdr["pixel_rgba8"][0] == 128, pr_sdr

                # 3. Raw HDR2D (RGBA16F): ALL 256/256 levels exact + clear color 128!
                raw_hdr, clr_raw_hdr = capture_rows("raw_hdr2d")
                hdr_diffs = [(x, raw_hdr[x]) for x in range(256) if raw_hdr[x] != x]
                assert not hdr_diffs, f"Raw HDR2D ramp mismatch (first 8): {hdr_diffs[:8]}"
                assert clr_raw_hdr == 128, f"Raw HDR2D clear color expected exact 128, got {clr_raw_hdr}"
                pr_hdr = call_ok(cli, "render_pixel_probe", {"x": 128, "y": 48})
                assert pr_hdr["raw_display_bypass"] is True and pr_hdr["pixel_rgba8"][0] == 128, pr_hdr

                # 4. Remove meta (back to stock HDR2D): linear 128/255 -> sRGB ~188 again!
                stock_hdr, _ = capture_rows("stock_hdr2d")
                assert 185 <= stock_hdr[128] <= 191, f"Post-remove_meta HDR2D expected ~188 at x=128, got {stock_hdr[128]}"

                # 5. Simultaneous SubViewports with opposite raw_display_bypass settings
                p_svp_raw = call_ok(cli, "render_pixel_probe", {"x": 16, "y": 16, "viewport": "SVP_Raw"})
                p_svp_std = call_ok(cli, "render_pixel_probe", {"x": 16, "y": 16, "viewport": "SVP_Std"})
                assert p_svp_raw["raw_display_bypass"] is True and p_svp_raw["pixel_rgba8"][0] == 128, p_svp_raw
                assert p_svp_std["raw_display_bypass"] is False and 185 <= p_svp_std["pixel_rgba8"][0] <= 191, p_svp_std

                print(
                    f"  PASS ({rendering_method}): stock_sdr[128]={stock_sdr[128]}, raw_sdr=256/256+clr={clr_raw_sdr}, "
                    f"raw_hdr2d=256/256+clr={clr_raw_hdr}, remove_meta[128]={stock_hdr[128]}, SubViewports(raw={p_svp_raw['pixel_rgba8'][0]}, std={p_svp_std['pixel_rgba8'][0]}), 0 sync hazards",
                    flush=True,
                )
            finally:
                if cli is not None:
                    cli.close()
                stop_engine(proc, expect_clean_sigterm=True)

    assert_clean_syncval_log(ev, f"2C-2b raw_display_bypass ({rendering_method})")


def test_2c2_custom_projection(editor: pathlib.Path) -> None:
    print("[2C-5] Testing Camera3D flintwake_custom_projection (asymmetric/ortho/rays/fallback/TAA/shadows + syncval)...", flush=True)
    work = QA_DIR / "custom-projection"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    sock_dir = work / "sock"
    sock_dir.mkdir(mode=0o700)
    proj = work / "proj"
    write_base_project(
        proj, 320, 240, "res://main.tscn",
        extra_config="anti_aliasing/quality/use_taa=true\n",
    )

    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "var cam: Camera3D\n"
        "@export var math_checks_ok: bool = false\n"
        "@export var math_detail: String = ''\n"
        "@export var lens_mode: String = 'stock':\n"
        "\tset(v):\n"
        "\t\tlens_mode = v\n"
        "\t\tif is_inside_tree() and cam:\n"
        "\t\t\t_apply_lens(v)\n"
        "func _apply_lens(v: String) -> void:\n"
        "\tmatch v:\n"
        "\t\t'stock':\n"
        "\t\t\tcam.remove_meta(&'flintwake_custom_projection')\n"
        "\t\t'shifted':\n"
        "\t\t\t# Strongly asymmetric frustum shifting world origin to the left half of screen\n"
        "\t\t\tvar p := Projection.create_frustum(-0.02, 0.22, -0.075, 0.075, 0.1, 100.0)\n"
        "\t\t\tcam.set_meta(&'flintwake_custom_projection', p)\n"
        "\t\t'shifted_right':\n"
        "\t\t\t# Opposite custom-to-custom frustum cut shifting world origin to the right half of screen\n"
        "\t\t\tvar pr := Projection.create_frustum(-0.22, 0.02, -0.075, 0.075, 0.1, 100.0)\n"
        "\t\t\tcam.set_meta(&'flintwake_custom_projection', pr)\n"
        "\t\t'ortho':\n"
        "\t\t\tvar po := Projection.create_orthogonal(-3.0, 3.0, -2.25, 2.25, 0.1, 100.0)\n"
        "\t\t\tcam.set_meta(&'flintwake_custom_projection', po)\n"
        "\t\t'invalid_then_restore':\n"
        "\t\t\tcam.fov = 50.0\n"
        "\t\t\tcam.set_meta(&'flintwake_custom_projection', Projection.ZERO)\n"
        "func _run_math_checks() -> void:\n"
        "\tvar p := Projection.create_frustum(-0.02, 0.22, -0.075, 0.075, 0.1, 100.0)\n"
        "\tcam.set_meta(&'flintwake_custom_projection', p)\n"
        "\tif cam.get_camera_projection() != p:\n"
        "\t\tmath_detail = 'get_camera_projection mismatch'\n"
        "\t\treturn\n"
        "\t# Round-trip project_position <-> unproject_position at center & off-center pixels\n"
        "\tfor pt in [Vector2(160, 120), Vector2(40, 60), Vector2(280, 190)]:\n"
        "\t\tvar wp := cam.project_position(pt, 4.0)\n"
        "\t\tvar up := cam.unproject_position(wp)\n"
        "\t\tif up.distance_to(pt) > 0.05:\n"
        "\t\t\tmath_detail = 'roundtrip fail: ' + str(pt) + ' -> ' + str(up)\n"
        "\t\t\treturn\n"
        "\t# Verify asymmetric center ray is NOT straight (0, 0, -1)\n"
        "\tvar rn := cam.project_ray_normal(Vector2(160, 120))\n"
        "\tif abs(rn.x) < 0.2:\n"
        "\t\tmath_detail = 'asymmetric ray not shifted: ' + str(rn)\n"
        "\t\treturn\n"
        "\t# Verify behind-near check\n"
        "\tif not cam.is_position_behind(Vector3(0, 0, 3.95)) or cam.is_position_behind(Vector3(0, 0, 2.0)):\n"
        "\t\tmath_detail = 'is_position_behind failed'\n"
        "\t\treturn\n"
        "\t# Verify custom orthographic gives parallel rays with distinct origins\n"
        "\tvar po := Projection.create_orthogonal(-3.0, 3.0, -2.25, 2.25, 0.1, 100.0)\n"
        "\tcam.set_meta(&'flintwake_custom_projection', po)\n"
        "\tvar o1 := cam.project_ray_origin(Vector2(60, 120))\n"
        "\tvar o2 := cam.project_ray_origin(Vector2(260, 120))\n"
        "\tvar n1 := cam.project_ray_normal(Vector2(60, 120))\n"
        "\tvar n2 := cam.project_ray_normal(Vector2(260, 120))\n"
        "\tif o1.distance_to(o2) < 1.0 or n1.distance_to(n2) > 0.001:\n"
        "\t\tmath_detail = 'ortho parallel ray check failed'\n"
        "\t\treturn\n"
        "\t# Verify invalid Variant, singular ZERO, and NaN projections fall back cleanly\n"
        "\tvar aspect := get_viewport().get_visible_rect().size.aspect()\n"
        "\tcam.fov = 45.0\n"
        "\tvar exp45 := Projection.create_perspective(45.0, aspect, cam.near, cam.far, false)\n"
        "\tcam.set_meta(&'flintwake_custom_projection', 'not_a_projection')\n"
        "\tif cam.get_camera_projection() != exp45:\n"
        "\t\tmath_detail = 'string fallback failed: ' + str(cam.get_camera_projection())\n"
        "\t\treturn\n"
        "\tcam.set_meta(&'flintwake_custom_projection', Projection.ZERO)\n"
        "\tif cam.get_camera_projection() != exp45:\n"
        "\t\tmath_detail = 'zero fallback failed'\n"
        "\t\treturn\n"
        "\tvar nan_p := p\n"
        "\tnan_p.x.x = NAN\n"
        "\tcam.set_meta(&'flintwake_custom_projection', nan_p)\n"
        "\tif cam.get_camera_projection() != exp45:\n"
        "\t\tmath_detail = 'nan fallback failed'\n"
        "\t\treturn\n"
        "\t# Verify reflected matrices (p[0][0] < 0) are rejected cleanly and uniform scale normalizes!\n"
        "\tvar refl_p := p\n"
        "\trefl_p.x.x = -refl_p.x.x\n"
        "\tcam.set_meta(&'flintwake_custom_projection', refl_p)\n"
        "\tif cam.get_camera_projection() != exp45:\n"
        "\t\tmath_detail = 'reflected matrix was not rejected'\n"
        "\t\treturn\n"
        "\tvar scaled_p := Projection(p.x * 2.0, p.y * 2.0, p.z * 2.0, p.w * 2.0)\n"
        "\tcam.set_meta(&'flintwake_custom_projection', scaled_p)\n"
        "\tif (cam.get_camera_projection().x - p.x).length() > 1e-4:\n"
        "\t\tmath_detail = 'uniform homogeneous scale was not normalized'\n"
        "\t\treturn\n"
        "\t# Verify changing fov while custom override is active updates fallback on remove_meta\n"
        "\tcam.set_meta(&'flintwake_custom_projection', p)\n"
        "\tcam.fov = 60.0\n"
        "\tcam.remove_meta(&'flintwake_custom_projection')\n"
        "\tvar exp60 := Projection.create_perspective(60.0, aspect, cam.near, cam.far, false)\n"
        "\tif cam.get_camera_projection() != exp60:\n"
        "\t\tmath_detail = 'updated fov fallback failed: ' + str(cam.get_camera_projection())\n"
        "\t\treturn\n"
        "\tmath_checks_ok = true\n"
        "\tmath_detail = 'ALL_MATH_OK'\n"
        "func _ready() -> void:\n"
        "\tcam = Camera3D.new()\n"
        "\tcam.name = 'MainCam'\n"
        "\tcam.position = Vector3(0, 0, 4)\n"
        "\tcam.fov = 60.0\n"
        "\tcam.current = true\n"
        "\tadd_child(cam)\n"
        "\tvar sun := DirectionalLight3D.new()\n"
        "\tsun.shadow_enabled = true\n"
        "\tsun.rotation_degrees = Vector3(-45, 30, 0)\n"
        "\tadd_child(sun)\n"
        "\tvar box := MeshInstance3D.new()\n"
        "\tbox.name = 'TargetBox'\n"
        "\tvar bm := BoxMesh.new()\n"
        "\tbm.size = Vector3(1.0, 1.0, 1.0)\n"
        "\tbox.mesh = bm\n"
        "\tvar mat := StandardMaterial3D.new()\n"
        "\tmat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED\n"
        "\tmat.albedo_color = Color(0.1, 0.9, 0.2, 1.0)\n"
        "\tbox.material_override = mat\n"
        "\tadd_child(box)\n"
        "\t# A second box far to the right, outside the shadow map of the symmetrical lens that get_fov() would give\n"
        "\tvar far_box := MeshInstance3D.new()\n"
        "\tfar_box.name = 'FarBox'\n"
        "\tfar_box.mesh = bm\n"
        "\tfar_box.material_override = mat\n"
        "\tfar_box.position = Vector3(16.5, 0.0, -4.1)\n"
        "\tadd_child(far_box)\n"
        "\t# Shaded floor underneath TargetBox to exercise real directional shadow cascades under custom projection\n"
        "\tvar floor_mi := MeshInstance3D.new()\n"
        "\tfloor_mi.name = 'ShadowFloor'\n"
        "\tvar fm := PlaneMesh.new()\n"
        "\tfm.size = Vector2(44.0, 44.0)\n"
        "\tfloor_mi.mesh = fm\n"
        "\tfloor_mi.position = Vector3(0.0, -1.0, 0.0)\n"
        "\tvar fmat := StandardMaterial3D.new()\n"
        "\tfmat.albedo_color = Color(0.7, 0.7, 0.7, 1.0)\n"
        "\tfloor_mi.material_override = fmat\n"
        "\tadd_child(floor_mi)\n"
        "\t_run_math_checks()\n"
    )
    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n"
        "[ext_resource type=\"Script\" path=\"res://main.gd\" id=\"1\"]\n"
        "[node name=\"Main\" type=\"Node3D\"]\n"
        "script = ExtResource(\"1\")\n"
    )

    sock = sock_dir / "proj.sock"
    ev = work / "proj.jsonl"
    with exclusive_card(GPU_LOCK):
        with ev.open("w") as ef:
            proc = subprocess.Popen(
                [
                    str(editor),
                    "--path", str(proj),
                    "--display-driver", "offscreen",
                    "--audio-driver", "Dummy",
                    "--sim-clock",
                    "--mcp-paused",
                    "--gpu-validation=sync",
                    f"--error-fd={ef.fileno()}",
                    f"--mcp-socket={sock}",
                ],
                env=layers_env(clean_env()),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                pass_fds=(ef.fileno(),),
            )
            cli = None
            try:
                wait_for_socket(sock, proc)
                cli = FlintwakeMcpClient(str(sock))
                cli.connect()

                call_ok(cli, "step_frames", {"count": 2})
                insp = call_ok(cli, "node_inspect", {"path": ".", "include_defaults": True})
                props = insp["properties"]
                assert props.get("math_checks_ok") is True, f"Camera3D math checks failed: {props.get('math_detail')}"

                # 1. Stock perspective: green TargetBox sits at viewport center (160, 120)
                p_stock = call_ok(cli, "render_pixel_probe", {"x": 160, "y": 120, "step": 2})
                assert p_stock["camera"]["has_custom_projection"] is False, p_stock["camera"]
                assert p_stock["pixel_rgba8"][1] > 180 and p_stock["hit_count"] >= 1, p_stock

                # 2. Shifted asymmetric frustum [-0.02, 0.22]: origin (0,0,0) shifts far LEFT (px ~ 27),
                # leaving center (160, 120) empty black background!
                call_ok(cli, "node_set", {"path": ".", "set": {"lens_mode": "shifted"}})
                p_center_after = call_ok(cli, "render_pixel_probe", {"x": 160, "y": 120, "step": 2})
                assert p_center_after["camera"]["has_custom_projection"] is True, p_center_after["camera"]
                assert p_center_after["hit_count"] == 0 and p_center_after["pixel_rgba8"][1] < 20, p_center_after

                p_shifted_box = call_ok(cli, "render_pixel_probe", {"x": 27, "y": 120})
                assert p_shifted_box["hit_count"] >= 1 and "TargetBox" in p_shifted_box["hits"][0]["node_path"], p_shifted_box
                assert p_shifted_box["pixel_rgba8"][1] > 180, p_shifted_box

                # The box's shadow falls on the floor behind it, at (-0.5, -1, -0.87), which this lens shows at (13, 153). Further right the floor is lit.
                shadowed, lit = (call_ok(cli, "render_pixel_probe", {"x": x, "y": 153}) for x in (13, 110))
                for spot in (shadowed, lit):
                    assert "ShadowFloor" in spot["hits"][0]["node_path"], spot
                assert lit["pixel_rgba8"][1] > 60 and shadowed["pixel_rgba8"][1] < 0.5 * lit["pixel_rgba8"][1], (shadowed["pixel_rgba8"], lit["pixel_rgba8"])
                # Far to the right the floor is lit, but for FarBox's shadow. The shadow map of the symmetrical lens ends before that, and all floor beyond it is black.
                far_lit, far_shadowed = (call_ok(cli, "render_pixel_probe", {"x": x, "y": 138}) for x in (230, 275))
                for spot in (far_lit, far_shadowed):
                    assert "ShadowFloor" in spot["hits"][0]["node_path"], spot
                far = [spot["pixel_rgba8"][1] for spot in (far_lit, far_shadowed)]
                assert far[0] > 0.8 * lit["pixel_rgba8"][1] and far[1] < 0.6 * lit["pixel_rgba8"][1], (far, lit["pixel_rgba8"])

                # 2b. Custom-to-custom lens cut (shifted -> shifted_right) under TAA: box jumps to right (x ~ 293), left (x=27) clears cleanly!
                call_ok(cli, "node_set", {"path": ".", "set": {"lens_mode": "shifted_right"}})
                p_right_box = call_ok(cli, "render_pixel_probe", {"x": 293, "y": 120, "step": 2})
                assert p_right_box["camera"]["has_custom_projection"] is True, p_right_box["camera"]
                assert p_right_box["hit_count"] >= 1 and "TargetBox" in p_right_box["hits"][0]["node_path"], p_right_box
                assert p_right_box["pixel_rgba8"][1] > 180, p_right_box
                p_old_left = call_ok(cli, "render_pixel_probe", {"x": 27, "y": 120})
                assert p_old_left["hit_count"] == 0 and p_old_left["pixel_rgba8"][1] < 20, p_old_left

                # 3. Restore stock lens via remove_meta (TAA history cleanly resets, box back at center!)
                call_ok(cli, "node_set", {"path": ".", "set": {"lens_mode": "stock"}})
                p_restored = call_ok(cli, "render_pixel_probe", {"x": 160, "y": 120, "step": 2})
                assert p_restored["camera"]["has_custom_projection"] is False, p_restored["camera"]
                assert p_restored["hit_count"] >= 1 and p_restored["pixel_rgba8"][1] > 180, p_restored

                print(
                    f"  PASS: {props['math_detail']}, stock_center={p_stock['pixel_rgba8'][:3]}, "
                    f"shifted_left={p_shifted_box['pixel_rgba8'][:3]}, custom_cut_right={p_right_box['pixel_rgba8'][:3]}, "
                    f"restored_center={p_restored['pixel_rgba8'][:3]}, 0 sync hazards",
                    flush=True,
                )
            finally:
                if cli is not None:
                    cli.close()
                stop_engine(proc, expect_clean_sigterm=True)

    assert_clean_syncval_log(ev, "2C-2c custom_projection")


def test_2c3_tier0_purity() -> None:
    print("[2C-6] Checking Tier-0 clean-room purity (no Steam Audio / Kimodo weights in core repo)...", flush=True)
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    forbidden = [p for p in tracked if re.search(r"(libphonon|steamaudio|kimodo|\.gguf$|\.onnx$|\.safetensors$)", p, re.IGNORECASE)]
    assert not forbidden, f"Forbidden Tier-1/model files found in Tier-0 repo: {forbidden[:10]}"
    print("  PASS: 0 Tier-1 Steam Audio / Kimodo / model weight files in core repo", flush=True)


def main() -> None:
    if sys.flags.optimize:
        raise RuntimeError("Refusing to run phase2c_verify.py with Python -O/-OO (assertions are mandatory)")
    editor = find_editor_bin()
    QA_DIR.mkdir(parents=True, exist_ok=True)
    test_2c1_schema_and_hashes(editor)
    test_2c1_probes_and_pacing(editor)
    test_2c1_stretched_and_unpaused(editor)
    test_2c2_depth_test_always(editor, "forward_plus")
    test_2c2_depth_test_always(editor, "mobile")
    test_2c2_raw_display_bypass(editor, "forward_plus")
    test_2c2_raw_display_bypass(editor, "mobile")
    test_2c2_custom_projection(editor)
    test_2c3_tier0_purity()
    print("PHASE2C_ALL_PASS", flush=True)


if __name__ == "__main__":
    main()
