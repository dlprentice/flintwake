#!/usr/bin/env python3
"""Automated Phase 4 (Opt-In Apex GPU-Driven Cluster-LOD Meshlet Renderer) verification suite.

Verifies:
  1. Exact Flintwake .5 ClassDB API hashes & MIT cleanroom
     provenance (pinned clusterlod.h SHA-256 + CLUSTERLOD_PROVENANCE.md).
  2. Expanded RD::buffer_get_data_async() staging-flush & callback integrity regression suite:
     - 32 x 40 KiB (> 1 MiB staging max) multi-block forced flush
     - Single 1.5 MiB readback (> 2x staging max)
     - Non-zero offset + odd tail size multi-block stitch
     - Re-entrant callback scheduling another buffer_get_data_async()
  3. Default-disabled Forward+ bit-identity (0 apex_telemetry events, FLIP == 0.0 on all 6 waypoints).
  4. Visual parity across all 6 dense-outcrop waypoints + orthographic camera + LOD distinctness +
     visible dynamic mesh mutation (`mesh_surface_update_vertex_region`):
     - Mirrored (negative-det), non-uniform scaled, compressed-attribute, material-chain, custom
       ShaderMaterial moss, alpha-scissor foliage, MultiMesh (colors + animated motion vectors under
       TAA), 4-cascade PSSM directional shadows, terrain, and translucent water.
  5. Honest head-to-head Stock Forward+ vs Opt-In Apex dense benchmark (default MIN_TRIS=64, NO override)
     across a moving 6-waypoint player route:
     - Draw-call reduction >= 3x (whole-route mean)
     - Effective triangle throughput / GPU reduction >= 3x (honestly counting Apex GPU tris + stock remainder!)
     - Frame pacing (p50, p95, worst-window), VRAM peak bounds, and 0 overflow across ALL frames!
  6. Vulkan --gpu-validation=sync via VK_DRIVER_FILES + strict `Using Device #N:` check
     (active layer proof + negative-control canary) achieving 0 sync hazards & 0 Vulkan validation errors
     on NVIDIA RTX 4060, and on Intel Mesa ANV where intel_chip.py allows it (with 2 MultiMeshes, 4-cascade shadows, TAA).
  7. Dynamic mesh mutation / free-recreate stress under syncval + early-shutdown-during-ingestion race test.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pathlib
import re
import shutil
import statistics
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import intel_chip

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

QA_DIR = pathlib.Path("/var/tmp/flintwake-qa/verify-phase4")
LAYERS = pathlib.Path("/var/tmp/flintwake-vk-layers/usr")
NVIDIA_ICD = pathlib.Path("/usr/share/vulkan/icd.d/nvidia_icd.json")
EXPECTED_CLUSTERLOD_SHA256 = "71f95c1f97ef567235540c038b41906091fcef1ef68046f2933cd5989f94ea93"

# Shared 6-waypoint dense-outcrop camera route (exact position + rotation_degrees used by BOTH main.gd and MCP node_set).
WAYPOINTS = [
    ([0.0, 3.2, 6.0], [-4.0, 0.0, 0.0]),
    ([-8.5, 3.8, 3.5], [-5.0, -28.0, 0.0]),
    ([8.0, 4.4, 2.0], [-7.0, 26.0, 0.0]),
    ([0.0, 6.5, -2.0], [-14.0, 0.0, 0.0]),
    ([-5.0, 2.4, -7.0], [-2.0, -22.0, 0.0]),
    ([5.5, 2.8, -9.0], [-4.5, 25.0, 0.0]),
]
ORTHO_POSE = ([0.0, 14.0, 10.0], [-28.0, 0.0, 0.0], 26.0)


def layers_env(base: dict[str, str]) -> dict[str, str]:
    env = dict(base)
    if LAYERS.is_dir():
        env["VK_ADD_LAYER_PATH"] = str(LAYERS / "share/vulkan/explicit_layer.d")
        env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, [str(LAYERS / "lib"), env.get("LD_LIBRARY_PATH")]))
    return env


def call_ok(cli: FlintwakeMcpClient, name: str, arguments: dict | None = None) -> dict:
    payload, is_error, _ = cli.call_tool(name, arguments or {})
    assert not is_error, f"MCP tool {name} failed: {payload}"
    return payload


def _no_dup_keys_hook(pairs: list[tuple[str, object]]) -> dict:
    obj: dict = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"Duplicate JSON key detected in telemetry/error pipe: {k!r}")
        obj[k] = v
    return obj


def parse_jsonl(path: pathlib.Path, *, strict: bool = True) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    for lineno, raw in enumerate(path.read_text(errors="replace").splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            rec = json.loads(line, object_pairs_hook=_no_dup_keys_hook if strict else None)
        except (json.JSONDecodeError, ValueError) as exc:
            if strict:
                raise AssertionError(f"Malformed/duplicate-key JSONL at {path}:{lineno}: {exc}\nline={line[:240]}") from exc
            continue
        out.append(rec)
    return out


# Exact harmless Mono editor printerr emitted under --verbose on pure-GDScript test projects.
BENIGN_MONO_PRINTERRS = frozenset({
    ".NET: Failed to load project assembly",
})


def assert_clean_run_summary(records: list[dict], label: str) -> dict:
    summaries = [r for r in records if r.get("type") == "run_summary"]
    assert summaries, f"{label}: missing terminal run_summary event"
    s = summaries[-1]
    assert s.get("clean_shutdown") is True and s.get("exit_code") == 0, f"{label}: unclean run_summary: {s}"
    for key in ("errors", "shader_errors", "script_errors", "dropped_errors", "dropped_telemetry"):
        assert s.get(key, 0) == 0, f"{label}: non-zero {key} in run_summary: {s}"
    printerr_count = int(s.get("printerrs", 0))
    if printerr_count > 0:
        printerr_recs = [r for r in records if r.get("type") == "printerr"]
        unallowed = [
            r for r in printerr_recs
            if str(r.get("message", "")).strip() not in BENIGN_MONO_PRINTERRS
        ]
        assert not unallowed and len(printerr_recs) == printerr_count, (
            f"{label}: unexpected printerrs in run_summary ({s}): unallowed={unallowed[:5]}, recs={printerr_recs[:5]}"
        )
    return s


def assert_clean_syncval(records: list[dict], label: str) -> None:
    assert any(r.get("type") == "vk_validation_layers" and r.get("sync") is True for r in records), (
        f"{label}: --gpu-validation=sync did not emit active vk_validation_layers.sync=True! records={records[:10]}"
    )
    bad_vk = [
        r for r in records
        if r.get("type") == "vk_validation"
        and (
            r.get("severity") == "error"
            or r.get("is_sync_hazard") is True
            or r.get("message_type") == "VALIDATION"
        )
    ]
    assert not bad_vk, f"{label}: Vulkan validation / sync hazards detected ({len(bad_vk)}): {bad_vk[:5]}"
    assert_clean_run_summary(records, label)


def parse_active_vulkan_device(combined_output: str, label: str) -> tuple[int, str]:
    matches = re.findall(r"Using Device #(\d+):\s*(.+)", combined_output)
    assert matches, f"{label}: could not find 'Using Device #N: ...' in --verbose output!\n{combined_output[-2000:]}"
    idx_s, name = matches[-1]
    return int(idx_s), name.strip()


def write_dense_outcrop_stress_project(
    proj: pathlib.Path,
    *,
    dense: bool = True,
    taa: bool = True,
    disable_lod: bool = False,
    animate_mm: bool = False,
) -> None:
    """Create a rich dense foliage + rock + water + terrain + PSSM shadow stress project."""
    if proj.exists():
        shutil.rmtree(proj)
    proj.mkdir(parents=True)

    proj_godot = (
        'config_version=5\n\n'
        '[application]\n'
        'config/name="FlintwakeApexPhase4"\n'
        'run/main_scene="res://main.tscn"\n\n'
        '[display]\n'
        'window/size/viewport_width=640\n'
        'window/size/viewport_height=360\n\n'
        '[rendering]\n'
        f'anti_aliasing/quality/use_taa={"true" if taa else "false"}\n'
        'lights_and_shadows/directional_shadow/size=2048\n'
        'lights_and_shadows/directional_shadow/soft_shadow_filter_quality=2\n'
    )
    (proj / "project.godot").write_text(proj_godot)

    (proj / "main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n'
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n'
        '[node name="Root" type="Node3D"]\n'
        'script = ExtResource("1")\n'
    )

    # Custom mossy granite rock ShaderMaterial (tests custom fragment shader parity!).
    (proj / "granite_moss.gdshader").write_text(
        "shader_type spatial;\n"
        "render_mode cull_back, depth_draw_opaque;\n"
        "uniform sampler2D albedo_tex : source_color;\n"
        "uniform vec3 rock_tint : source_color = vec3(0.46, 0.44, 0.42);\n"
        "uniform vec3 moss_tint : source_color = vec3(0.18, 0.34, 0.16);\n"
        "varying vec3 world_n;\n"
        "void vertex() {\n"
        "    world_n = normalize((MODEL_MATRIX * vec4(NORMAL, 0.0)).xyz);\n"
        "}\n"
        "void fragment() {\n"
        "    vec3 tex = texture(albedo_tex, UV * 2.0).rgb;\n"
        "    float moss = smoothstep(0.45, 0.85, world_n.y);\n"
        "    ALBEDO = mix(rock_tint * tex, moss_tint * (0.7 + 0.3 * tex), moss);\n"
        "    ROUGHNESS = mix(0.86, 0.94, moss);\n"
        "    METALLIC = 0.02;\n"
        "}\n"
    )

    rock_count = 180 if dense else 32
    tree_count = 120 if dense else 20
    mm_rock_count = 240 if dense else 48
    mm_fern_count = 320 if dense else 64
    rock_rings = 24 if dense else 16
    rock_segs = 32 if dense else 20
    canopy_rings = 14 if dense else 10
    canopy_segs = 20 if dense else 14

    wp_gd_lines = []
    for pos, rot in WAYPOINTS:
        wp_gd_lines.append(
            f"\t\t[Vector3({pos[0]}, {pos[1]}, {pos[2]}), Vector3({rot[0]}, {rot[1]}, {rot[2]})],"
        )
    wp_gd = "\n".join(wp_gd_lines)

    main_gd = f"""extends Node3D

const ROCK_COUNT := {rock_count}
const TREE_COUNT := {tree_count}
const MM_ROCK_COUNT := {mm_rock_count}
const MM_FERN_COUNT := {mm_fern_count}
const ROCK_RINGS := {rock_rings}
const ROCK_SEGS := {rock_segs}
const CANOPY_RINGS := {canopy_rings}
const CANOPY_SEGS := {canopy_segs}
const DISABLE_LOD := {"true" if disable_lod else "false"}
const ANIMATE_MM := {"true" if animate_mm else "false"}
const MIN_WARMUP_FRAMES := 30

var _cam: Camera3D
var _waypoints: Array = []
var _frame_times_us: Array = []
var _frame_drawn_ids: Array = []
var _dc_vis_samples: Array = []
var _dc_sh_samples: Array = []
var _prim_vis_samples: Array = []
var _prim_sh_samples: Array = []
var _vram_samples: Array = []
var _last_ticks_us: int = 0
var _start_ticks_us: int = 0
var _frame_counter: int = 0
var _mut_mesh: ArrayMesh
var _mut_vert_count: int = 0
var _mut_trigger: Node3D
var _anim_tick: Node3D
var _mut_applied: bool = false
var _mm_anim: MultiMesh
var _temp_meshes: Array = []
var _bench_mode: String = ""
var _bench_out: String = ""
var _bench_min_frames: int = 120
var _bench_duration_us: int = 2000000
var _bench_min_warmup_us: int = 1500000
var _bench_expect_apex: bool = false
var _warmup_done: bool = false
var _warmup_done_ticks_us: int = 0
var _warmup_done_drawn_frame: int = 0
var _stage_frames: int = 0
var _mut_phase: int = 0

func _make_rock_texture() -> ImageTexture:
	var img := Image.create_empty(64, 64, false, Image.FORMAT_RGBA8)
	for y in range(64):
		for x in range(64):
			var n := 0.55 + 0.22 * sin(float(x) * 0.31) * cos(float(y) * 0.27) + 0.14 * sin(float(x + y) * 0.53)
			img.set_pixel(x, y, Color(n, n * 0.96, n * 0.92, 1.0))
	img.generate_mipmaps()
	return ImageTexture.create_from_image(img)

func _make_foliage_alpha_texture() -> ImageTexture:
	var img := Image.create_empty(64, 64, false, Image.FORMAT_RGBA8)
	for y in range(64):
		for x in range(64):
			var u := (float(x) + 0.5) / 64.0
			var v := (float(y) + 0.5) / 64.0
			var dx := absf(u - 0.5) * 2.0
			var width := (1.0 - v * 0.85) * (0.65 + 0.35 * sin(v * 38.0))
			var alpha := 1.0 if (dx < width and v > 0.04 and v < 0.96) else 0.0
			var shade := 0.22 + 0.26 * (1.0 - v) + 0.08 * sin(u * 25.0)
			img.set_pixel(x, y, Color(shade * 0.55, shade * 1.15, shade * 0.45, alpha))
	img.generate_mipmaps()
	return ImageTexture.create_from_image(img)

func _make_displaced_rock_mesh(seed_id: int, rings: int, segs: int, mat: Material, compress_attrs: bool = false) -> ArrayMesh:
	var st := SurfaceTool.new()
	st.begin(Mesh.PRIMITIVE_TRIANGLES)
	var ph1 := float(seed_id) * 1.37
	var ph2 := float(seed_id) * 2.19
	var r_scale := 0.55 + 0.35 * fmod(float(seed_id) * 0.618, 1.0)
	var verts := PackedVector3Array()
	var uvs := PackedVector2Array()
	verts.resize((rings + 1) * (segs + 1))
	uvs.resize((rings + 1) * (segs + 1))
	for j in range(rings + 1):
		var v := float(j) / float(rings)
		var theta := v * PI
		var st_t := sin(theta)
		var ct_t := cos(theta)
		for i in range(segs + 1):
			var u := float(i) / float(segs)
			var phi := u * TAU
			var dir := Vector3(st_t * cos(phi), ct_t, st_t * sin(phi))
			var disp := 1.0 + 0.24 * sin(dir.x * 3.7 + ph1) * cos(dir.z * 3.1 + ph2) + 0.12 * sin(dir.y * 5.3 + ph1)
			var idx := j * (segs + 1) + i
			verts[idx] = dir * (r_scale * disp)
			uvs[idx] = Vector2(u * 2.0, v * 2.0)
	for j in range(rings):
		for i in range(segs):
			var a := j * (segs + 1) + i
			var b := a + 1
			var c := (j + 1) * (segs + 1) + i
			var d := c + 1
			st.set_uv(uvs[a]); st.add_vertex(verts[a])
			st.set_uv(uvs[b]); st.add_vertex(verts[b])
			st.set_uv(uvs[c]); st.add_vertex(verts[c])
			st.set_uv(uvs[b]); st.add_vertex(verts[b])
			st.set_uv(uvs[d]); st.add_vertex(verts[d])
			st.set_uv(uvs[c]); st.add_vertex(verts[c])
	st.index()
	st.generate_normals()
	st.generate_tangents()
	var flags: int = Mesh.ARRAY_FLAG_COMPRESS_ATTRIBUTES if compress_attrs else 0
	var mesh := st.commit(null, flags)
	mesh.surface_set_material(0, mat)
	return mesh

func _make_tree_canopy_mesh(seed_id: int, rings: int, segs: int, mat: Material) -> ArrayMesh:
	var st := SurfaceTool.new()
	st.begin(Mesh.PRIMITIVE_TRIANGLES)
	var ph := float(seed_id) * 0.91
	var verts := PackedVector3Array()
	var uvs := PackedVector2Array()
	verts.resize((rings + 1) * (segs + 1))
	uvs.resize((rings + 1) * (segs + 1))
	for j in range(rings + 1):
		var v := float(j) / float(rings)
		var y := 1.6 + v * 5.2
		var base_r := (1.0 - v * 0.88) * (1.85 + 0.35 * sin(v * 18.0 + ph))
		for i in range(segs + 1):
			var u := float(i) / float(segs)
			var phi := u * TAU
			var wobble := 1.0 + 0.18 * sin(phi * 5.0 + ph + v * 6.0)
			var idx := j * (segs + 1) + i
			verts[idx] = Vector3(cos(phi) * base_r * wobble, y, sin(phi) * base_r * wobble)
			uvs[idx] = Vector2(fmod(u * 4.0, 1.0), v)
	for j in range(rings):
		for i in range(segs):
			var a := j * (segs + 1) + i
			var b := a + 1
			var c := (j + 1) * (segs + 1) + i
			var d := c + 1
			st.set_uv(uvs[a]); st.add_vertex(verts[a])
			st.set_uv(uvs[b]); st.add_vertex(verts[b])
			st.set_uv(uvs[c]); st.add_vertex(verts[c])
			st.set_uv(uvs[b]); st.add_vertex(verts[b])
			st.set_uv(uvs[d]); st.add_vertex(verts[d])
			st.set_uv(uvs[c]); st.add_vertex(verts[c])
	st.index()
	st.generate_normals()
	var mesh := st.commit()
	mesh.surface_set_material(0, mat)
	return mesh

func _make_terrain_mesh(mat: Material) -> ArrayMesh:
	var st := SurfaceTool.new()
	st.begin(Mesh.PRIMITIVE_TRIANGLES)
	var n := 32
	var half := 48.0
	for j in range(n):
		for i in range(n):
			var coords: Array[Vector2] = [
				Vector2(i, j), Vector2(i + 1, j), Vector2(i, j + 1),
				Vector2(i + 1, j), Vector2(i + 1, j + 1), Vector2(i, j + 1),
			]
			for p: Vector2 in coords:
				var x := (p.x / float(n) - 0.5) * 2.0 * half
				var z := (p.y / float(n) - 0.5) * 2.0 * half
				var h := 0.7 * sin(x * 0.08) * cos(z * 0.08) - 0.35 * maxf(0.0, (-z - 12.0) * 0.12)
				st.set_uv(Vector2(p.x / 4.0, p.y / 4.0))
				st.add_vertex(Vector3(x, h, z))
	st.index()
	st.generate_normals()
	var mesh := st.commit()
	mesh.surface_set_material(0, mat)
	return mesh

func _ready() -> void:
	if DISABLE_LOD:
		get_viewport().mesh_lod_threshold = 0.0

	_bench_mode = OS.get_environment("FW_PHASE4_BENCH_MODE")
	_bench_out = OS.get_environment("FW_PHASE4_BENCH_OUT")
	var bf := OS.get_environment("FW_PHASE4_BENCH_FRAMES")
	_bench_min_frames = int(bf) if bf.is_valid_int() else 120
	var bdur := OS.get_environment("FW_PHASE4_BENCH_DURATION_MS")
	_bench_duration_us = (int(bdur) if bdur.is_valid_int() else 2000) * 1000
	var bwarm := OS.get_environment("FW_PHASE4_BENCH_WARMUP_MS")
	_bench_min_warmup_us = (int(bwarm) if bwarm.is_valid_int() else 1500) * 1000
	var apex_env := OS.get_environment("FLINTWAKE_APEX").strip_edges().to_lower()
	_bench_expect_apex = (apex_env == "1" or apex_env == "true" or apex_env == "on" or apex_env == "yes")

	var env := Environment.new()
	var sky := Sky.new()
	sky.sky_material = PhysicalSkyMaterial.new()
	env.background_mode = Environment.BG_SKY
	env.sky = sky
	env.ambient_light_source = Environment.AMBIENT_SOURCE_SKY
	env.tonemap_mode = Environment.TONE_MAPPER_ACES
	var we := WorldEnvironment.new()
	we.environment = env
	add_child(we)

	var sun := DirectionalLight3D.new()
	sun.light_energy = 1.6
	sun.shadow_enabled = true
	sun.directional_shadow_mode = DirectionalLight3D.SHADOW_PARALLEL_4_SPLITS
	sun.directional_shadow_max_distance = 75.0
	sun.directional_shadow_pancake_size = 20.0
	sun.rotation_degrees = Vector3(-38.0, 32.0, 0.0)
	add_child(sun)

	var rock_tex := _make_rock_texture()
	var foliage_tex := _make_foliage_alpha_texture()

	var rock_std_mat := StandardMaterial3D.new()
	rock_std_mat.albedo_texture = rock_tex
	rock_std_mat.albedo_color = Color(0.62, 0.58, 0.54, 1.0)
	rock_std_mat.roughness = 0.85

	var rock_custom_mat := ShaderMaterial.new()
	rock_custom_mat.shader = load("res://granite_moss.gdshader")
	rock_custom_mat.set_shader_parameter("albedo_tex", rock_tex)

	var foliage_mat := StandardMaterial3D.new()
	foliage_mat.albedo_texture = foliage_tex
	foliage_mat.transparency = BaseMaterial3D.TRANSPARENCY_ALPHA_SCISSOR
	foliage_mat.alpha_scissor_threshold = 0.5
	foliage_mat.cull_mode = BaseMaterial3D.CULL_DISABLED
	foliage_mat.roughness = 0.82

	var bark_mat := StandardMaterial3D.new()
	bark_mat.albedo_color = Color(0.28, 0.20, 0.14, 1.0)
	bark_mat.roughness = 0.92

	var terrain_mat := StandardMaterial3D.new()
	terrain_mat.albedo_color = Color(0.26, 0.31, 0.20, 1.0)
	terrain_mat.roughness = 0.95

	var water_mat := StandardMaterial3D.new()
	water_mat.albedo_color = Color(0.08, 0.24, 0.32, 0.72)
	water_mat.transparency = BaseMaterial3D.TRANSPARENCY_ALPHA
	water_mat.roughness = 0.08
	water_mat.metallic = 0.1

	var overlay_mat := StandardMaterial3D.new()
	overlay_mat.albedo_color = Color(0.22, 0.55, 0.30, 0.35)
	overlay_mat.transparency = BaseMaterial3D.TRANSPARENCY_ALPHA

	var terrain := MeshInstance3D.new()
	terrain.name = "Terrain"
	terrain.mesh = _make_terrain_mesh(terrain_mat)
	add_child(terrain)

	var water_plane := PlaneMesh.new()
	water_plane.size = Vector2(90.0, 36.0)
	var water := MeshInstance3D.new()
	water.name = "Water"
	water.mesh = water_plane
	water.material_override = water_mat
	water.position = Vector3(0.0, -0.35, -24.0)
	add_child(water)

	# Hero mutable rock directly in front of Waypoint 0 (tests live mesh_surface_update_vertex_region!).
	_mut_mesh = _make_displaced_rock_mesh(777, 14, 18, rock_std_mat, false)
	var hero_arr := _mut_mesh.surface_get_arrays(0)
	_mut_vert_count = (hero_arr[Mesh.ARRAY_VERTEX] as PackedVector3Array).size()
	var hero := MeshInstance3D.new()
	hero.name = "HeroMutRock"
	hero.mesh = _mut_mesh
	hero.position = Vector3(0.0, 2.2, 1.2)
	add_child(hero)

	_mut_trigger = Node3D.new()
	_mut_trigger.name = "MutTrigger"
	add_child(_mut_trigger)

	_anim_tick = Node3D.new()
	_anim_tick.name = "AnimTick"
	add_child(_anim_tick)

	# Distinct high-poly rock meshes (standard + custom moss shader + mirrored + non-uniform + compressed attrs + overlay chain!)
	for i in range(ROCK_COUNT):
		var col := i % 15
		var row := i / 15
		var x := (float(col) - 7.0) * 3.1 + sin(float(i) * 1.7) * 0.9
		var z := -4.0 - float(row) * 3.0 + cos(float(i) * 1.3) * 0.8
		var y := 0.35 + 0.7 * sin(x * 0.08) * cos(z * 0.08)
		var mat: Material = rock_custom_mat if (i % 2 == 0) else rock_std_mat
		var use_comp := (i % 7 == 0)
		var mi := MeshInstance3D.new()
		mi.name = "Rock_%d" % i
		mi.mesh = _make_displaced_rock_mesh(i + 1, ROCK_RINGS, ROCK_SEGS, mat, use_comp)
		mi.position = Vector3(x, y, z)
		mi.rotation = Vector3(fmod(float(i) * 0.4, TAU), fmod(float(i) * 1.1, TAU), 0.0)
		if i % 11 == 3:
			mi.scale = Vector3(-1.15, 1.0, 1.0) # Negative determinant mirror check
		elif i % 11 == 5:
			mi.scale = Vector3(1.45, 0.72, 1.18) # Non-uniform scale check
		elif i == 4:
			mi.material_overlay = overlay_mat # Material-chain stock fallback check
		add_child(mi)

	var trunk_mesh := CylinderMesh.new()
	trunk_mesh.top_radius = 0.14
	trunk_mesh.bottom_radius = 0.24
	trunk_mesh.height = 3.2
	trunk_mesh.radial_segments = 12
	trunk_mesh.rings = 4
	trunk_mesh.material = bark_mat

	for i in range(TREE_COUNT):
		var col := i % 12
		var row := i / 12
		var x := (float(col) - 5.5) * 4.2 + cos(float(i) * 2.1) * 1.2
		var z := -6.5 - float(row) * 3.8 + sin(float(i) * 1.9) * 1.1
		var y := 0.7 * sin(x * 0.08) * cos(z * 0.08)

		var trunk := MeshInstance3D.new()
		trunk.mesh = trunk_mesh
		trunk.position = Vector3(x, y + 1.4, z)
		add_child(trunk)

		var canopy := MeshInstance3D.new()
		canopy.name = "Canopy_%d" % i
		canopy.mesh = _make_tree_canopy_mesh(i + 1, CANOPY_RINGS, CANOPY_SEGS, foliage_mat)
		canopy.position = Vector3(x, y, z)
		add_child(canopy)

	# MultiMesh #1: Colored granite cobble scatter (non-uniform child scales + HAS_COLOR + shadows!)
	var mm_rock := MultiMesh.new()
	mm_rock.transform_format = MultiMesh.TRANSFORM_3D
	mm_rock.use_colors = true
	mm_rock.instance_count = MM_ROCK_COUNT
	mm_rock.mesh = _make_displaced_rock_mesh(999, ROCK_RINGS, ROCK_SEGS, rock_std_mat, false)
	for i in range(MM_ROCK_COUNT):
		var x := (fmod(float(i) * 3.71, 46.0) - 23.0)
		var z := -2.5 - fmod(float(i) * 5.13, 38.0)
		var y := 0.25 + 0.7 * sin(x * 0.08) * cos(z * 0.08)
		var b := Basis().rotated(Vector3.UP, float(i) * 0.73).scaled(Vector3(0.42, 0.32, 0.46))
		mm_rock.set_instance_transform(i, Transform3D(b, Vector3(x, y, z)))
		mm_rock.set_instance_color(i, Color(0.85 + 0.15 * sin(float(i)), 0.85, 0.85, 1.0))
	var mmi_rock := MultiMeshInstance3D.new()
	mmi_rock.name = "MultiMeshRocks"
	mmi_rock.multimesh = mm_rock
	add_child(mmi_rock)

	# MultiMesh #2: Alpha-scissor fern/shrub clumps (exercises multi-job MultiMesh expand barrier!)
	var mm_fern := MultiMesh.new()
	mm_fern.transform_format = MultiMesh.TRANSFORM_3D
	mm_fern.use_colors = false
	mm_fern.instance_count = MM_FERN_COUNT
	mm_fern.mesh = _make_tree_canopy_mesh(888, 8, 12, foliage_mat)
	for i in range(MM_FERN_COUNT):
		var x := (fmod(float(i) * 4.37, 44.0) - 22.0)
		var z := -3.0 - fmod(float(i) * 6.19, 36.0)
		var y := -0.45 + 0.7 * sin(x * 0.08) * cos(z * 0.08)
		var b := Basis().rotated(Vector3.UP, float(i) * 1.13).scaled(Vector3(0.45, 0.28, 0.45))
		mm_fern.set_instance_transform(i, Transform3D(b, Vector3(x, y, z)))
	var mmi_fern := MultiMeshInstance3D.new()
	mmi_fern.name = "MultiMeshFerns"
	mmi_fern.multimesh = mm_fern
	add_child(mmi_fern)

	# Optional MultiMesh #3: Animated boulders for MultiMesh motion-vector verification under TAA.
	if ANIMATE_MM:
		_mm_anim = MultiMesh.new()
		_mm_anim.transform_format = MultiMesh.TRANSFORM_3D
		_mm_anim.instance_count = 4
		_mm_anim.mesh = _make_displaced_rock_mesh(654, 10, 12, rock_std_mat, false)
		for i in range(4):
			_mm_anim.set_instance_transform(i, Transform3D(Basis().scaled(Vector3(0.4, 0.4, 0.4)), Vector3(-1.5 + float(i), 3.4, -1.0)))
		var mmi_anim := MultiMeshInstance3D.new()
		mmi_anim.name = "MultiMeshAnim"
		mmi_anim.multimesh = _mm_anim
		add_child(mmi_anim)

	if _bench_mode == "mutate_stress":
		# Always-updating ReflectionProbe exercises earlier-in-frame RSG::scene->render_probes() draws
		# before draw_viewports() while HeroMutRock mutates and temp meshes churn (syncval VUID guard!).
		var probe := ReflectionProbe.new()
		probe.name = "AlwaysUpdateProbe"
		probe.update_mode = ReflectionProbe.UPDATE_ALWAYS
		probe.size = Vector3(40.0, 20.0, 40.0)
		probe.position = Vector3(0.0, 3.0, -4.0)
		add_child(probe)

	_waypoints = [
{wp_gd}
	]

	_cam = Camera3D.new()
	_cam.name = "Camera3D"
	_cam.fov = 65.0
	_cam.near = 0.1
	_cam.far = 200.0
	add_child(_cam)
	_apply_waypoint(0)
	_cam.make_current()
	_last_ticks_us = Time.get_ticks_usec()
	_start_ticks_us = _last_ticks_us

func _apply_waypoint(idx: int) -> void:
	var wp = _waypoints[idx % _waypoints.size()]
	_cam.position = wp[0]
	_cam.rotation_degrees = wp[1]

func _apply_hero_vertex_shift(dy: float) -> void:
	if _mut_mesh == null or _mut_vert_count <= 0:
		return
	var rid := _mut_mesh.get_rid()
	var arr := _mut_mesh.surface_get_arrays(0)
	var verts: PackedVector3Array = arr[Mesh.ARRAY_VERTEX]
	var patch := PackedByteArray()
	patch.resize(verts.size() * 12)
	for i in range(verts.size()):
		var v := verts[i]
		patch.encode_float(i * 12 + 0, v.x)
		patch.encode_float(i * 12 + 4, v.y + dy)
		patch.encode_float(i * 12 + 8, v.z)
	RenderingServer.mesh_surface_update_vertex_region(rid, 0, 0, patch)

func _process(_delta: float) -> void:
	var now := Time.get_ticks_usec()
	var dt := now - _last_ticks_us
	_last_ticks_us = now
	_frame_counter += 1

	if _mm_anim != null:
		var dx := sin(float(_frame_counter) * 0.25) * 0.35 if _bench_mode != "" else _anim_tick.position.x
		for i in range(4):
			_mm_anim.set_instance_transform(i, Transform3D(Basis().scaled(Vector3(0.4, 0.4, 0.4)), Vector3(-1.5 + float(i) + dx, 3.4, -1.0)))

	if not _mut_applied and _mut_trigger != null and _mut_trigger.position.y > 0.5:
		_mut_applied = true
		_apply_hero_vertex_shift(1.6)

	if _bench_mode == "benchmark":
		var vp_rid := get_viewport().get_viewport_rid()
		var cur_dc_vis := RenderingServer.viewport_get_render_info(vp_rid, RenderingServer.VIEWPORT_RENDER_INFO_TYPE_VISIBLE, RenderingServer.VIEWPORT_RENDER_INFO_DRAW_CALLS_IN_FRAME)
		if not _warmup_done:
			var elapsed_warm := now - _start_ticks_us
			var apex_ready := (not _bench_expect_apex) or (cur_dc_vis > 0 and cur_dc_vis < 80) or (elapsed_warm >= 15000000)
			if _frame_counter >= MIN_WARMUP_FRAMES and elapsed_warm >= _bench_min_warmup_us and apex_ready:
				_warmup_done = true
				_warmup_done_ticks_us = now
				_warmup_done_drawn_frame = Engine.get_frames_drawn()
				_apply_waypoint(0)
		else:
			_frame_times_us.append(dt)
			_frame_drawn_ids.append(Engine.get_frames_drawn())
			_dc_vis_samples.append(cur_dc_vis)
			_dc_sh_samples.append(RenderingServer.viewport_get_render_info(vp_rid, RenderingServer.VIEWPORT_RENDER_INFO_TYPE_SHADOW, RenderingServer.VIEWPORT_RENDER_INFO_DRAW_CALLS_IN_FRAME))
			_prim_vis_samples.append(RenderingServer.viewport_get_render_info(vp_rid, RenderingServer.VIEWPORT_RENDER_INFO_TYPE_VISIBLE, RenderingServer.VIEWPORT_RENDER_INFO_PRIMITIVES_IN_FRAME))
			_prim_sh_samples.append(RenderingServer.viewport_get_render_info(vp_rid, RenderingServer.VIEWPORT_RENDER_INFO_TYPE_SHADOW, RenderingServer.VIEWPORT_RENDER_INFO_PRIMITIVES_IN_FRAME))
			_vram_samples.append(RenderingServer.get_rendering_info(RenderingServer.RENDERING_INFO_VIDEO_MEM_USED))
			var elapsed_meas := now - _warmup_done_ticks_us
			var t := clampf(float(elapsed_meas) / float(max(1, _bench_duration_us)), 0.0, 1.0)
			var seg_f := t * float(_waypoints.size() - 1)
			var i0 := clampi(int(floor(seg_f)), 0, _waypoints.size() - 2)
			var frac := seg_f - float(i0)
			var p0: Vector3 = _waypoints[i0][0]
			var p1: Vector3 = _waypoints[i0 + 1][0]
			var r0: Vector3 = _waypoints[i0][1]
			var r1: Vector3 = _waypoints[i0 + 1][1]
			_cam.position = p0.lerp(p1, frac)
			_cam.rotation_degrees = r0.lerp(r1, frac)
			if _frame_times_us.size() >= _bench_min_frames and elapsed_meas >= _bench_duration_us:
				var out_data := {{
					"frames_measured": _frame_times_us.size(),
					"warmup_done_drawn_frame": _warmup_done_drawn_frame,
					"measured_duration_ms": float(elapsed_meas) / 1000.0,
					"frame_drawn_ids": _frame_drawn_ids,
					"frame_times_us": _frame_times_us,
					"draw_calls_visible_samples": _dc_vis_samples,
					"draw_calls_shadow_samples": _dc_sh_samples,
					"primitives_visible_samples": _prim_vis_samples,
					"primitives_shadow_samples": _prim_sh_samples,
					"video_mem_used_samples": _vram_samples,
				}}
				if _bench_out != "":
					var f := FileAccess.open(_bench_out, FileAccess.WRITE)
					f.store_string(JSON.stringify(out_data))
					f.close()
				get_tree().quit(0)
	elif _bench_mode == "syncval_run":
		var vp_rid := get_viewport().get_viewport_rid()
		var cur_dc_vis := RenderingServer.viewport_get_render_info(vp_rid, RenderingServer.VIEWPORT_RENDER_INFO_TYPE_VISIBLE, RenderingServer.VIEWPORT_RENDER_INFO_DRAW_CALLS_IN_FRAME)
		if not _warmup_done:
			var elapsed_warm := now - _start_ticks_us
			var apex_ready := (cur_dc_vis > 0 and cur_dc_vis < 40) or (elapsed_warm >= 20000000)
			if _frame_counter >= 20 and apex_ready:
				_warmup_done = true
				_stage_frames = 0
		else:
			_stage_frames += 1
			_apply_waypoint(_stage_frames % _waypoints.size())
			if _stage_frames >= 12:
				get_tree().quit(0)
	elif _bench_mode == "mutate_stress":
		var vp_rid := get_viewport().get_viewport_rid()
		var cur_dc_vis := RenderingServer.viewport_get_render_info(vp_rid, RenderingServer.VIEWPORT_RENDER_INFO_TYPE_VISIBLE, RenderingServer.VIEWPORT_RENDER_INFO_DRAW_CALLS_IN_FRAME)
		if _mut_phase == 0:
			var elapsed_warm := now - _start_ticks_us
			if _frame_counter >= 18 and ((cur_dc_vis > 0 and cur_dc_vis < 40) or elapsed_warm >= 20000000):
				_mut_phase = 1
				_stage_frames = 0
				_apply_hero_vertex_shift(1.1)
				for k in range(6):
					var tmp := MeshInstance3D.new()
					tmp.mesh = _make_displaced_rock_mesh(5000 + k, 12, 16, StandardMaterial3D.new(), false)
					tmp.position = Vector3(float(k) * 1.5 - 4.0, 2.0, -5.0)
					add_child(tmp)
					_temp_meshes.append(tmp)
		elif _mut_phase == 1:
			_stage_frames += 1
			if _stage_frames >= 10:
				_mut_phase = 2
				_stage_frames = 0
				for tmp in _temp_meshes:
					tmp.queue_free()
				_temp_meshes.clear()
		else:
			_stage_frames += 1
			if _stage_frames >= 10:
				get_tree().quit(0)
"""
    (proj / "main.gd").write_text(main_gd)


def test_api_hashes_and_cleanroom(editor: pathlib.Path) -> None:
    print("[4-1] Checking exact Flintwake .5 API hashes & MIT cleanroom provenance...", flush=True)
    work = QA_DIR / "api-hashes"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    r = subprocess.run(
        [str(editor), "--headless", "--verbose", "--quit"],
        cwd=work,
        env=clean_env(),
        text=True,
        capture_output=True,
        timeout=60,
        check=True,
    )
    combined = r.stdout + "\n" + r.stderr
    core_m = re.search(r"CORE API HASH:\s*(\d+)", combined)
    editor_m = re.search(r"EDITOR API HASH:\s*(\d+)", combined)
    assert core_m and core_m.group(1) == EXPECTED_CORE_HASH, f"CORE API HASH drift: {core_m}"
    assert editor_m and editor_m.group(1) == EXPECTED_EDITOR_HASH, f"EDITOR API HASH drift: {editor_m}"

    clod = ROOT / "thirdparty/meshoptimizer/clusterlod.h"
    prov = ROOT / "thirdparty/meshoptimizer/CLUSTERLOD_PROVENANCE.md"
    assert clod.is_file() and "MIT License" in clod.read_text(errors="replace"), "clusterlod.h missing MIT notice"
    actual_sha = hashlib.sha256(clod.read_bytes()).hexdigest()
    assert actual_sha == EXPECTED_CLUSTERLOD_SHA256, f"clusterlod.h SHA-256 mismatch: {actual_sha} != {EXPECTED_CLUSTERLOD_SHA256}"
    assert prov.is_file() and EXPECTED_CLUSTERLOD_SHA256 in prov.read_text(errors="replace"), "CLUSTERLOD_PROVENANCE.md missing/stale"
    print(f"  PASS: CORE={core_m.group(1)}, EDITOR={editor_m.group(1)}, clusterlod.h MIT + SHA-256 verified", flush=True)


def test_rd_async_readback_staging_flush(editor: pathlib.Path) -> None:
    print("[4-2] Testing RD::{buffer,texture}_get_data_async() multi-block, >2x staging, odd-offset/tail, & re-entrant callback...", flush=True)
    work = QA_DIR / "rd-async-flush"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    proj.mkdir()
    ev_path = work / "rd_async.jsonl"
    # Force minimum 4 KiB staging blocks with DEFAULT 64px texture regions (16 KiB > 4 KiB block!) and 1 MiB max
    # so all 6 scenarios trigger real staging flushes AND automatic texture-region subdivision!
    (proj / "project.godot").write_text(
        'config_version=5\n'
        '[application]\n'
        'config/name="RDAsyncFlushTest"\n'
        'run/main_scene="res://main.tscn"\n'
        '[rendering]\n'
        'rendering_device/staging_buffer/block_size_kb=4\n'
        'rendering_device/staging_buffer/max_size_mb=1\n'
    )
    (proj / "main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n'
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n'
        '[node name="Root" type="Node3D"]\n'
        'script = ExtResource("1")\n'
    )
    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "var _rd: RenderingDevice\n"
        "var _bufs: Array = []\n"
        "var _expected: Array = []\n"
        "var _received: int = 0\n"
        "var _mismatch: int = 0\n"
        "var _reentrant_ok: bool = false\n"
        "var _reentrant_buf: RID\n"
        "var _reentrant_exp: PackedByteArray\n"
        "var _small_tex: RID\n"
        "var _small_tex_exp: PackedByteArray\n"
        "var _sync_tex_cb_ok: bool = false\n"
        "var _tex_rid: RID\n"
        "var _tex_ok: bool = false\n"
        "var _upd_buf: RID\n"
        "var _tex_upd_rid: RID\n"
        "var _upd_ok: bool = false\n"
        "var _frames: int = 0\n"
        "func _fill_pattern(sz: int, seed_v: int) -> PackedByteArray:\n"
        "\tvar data := PackedByteArray()\n"
        "\tdata.resize(sz)\n"
        "\tfor i in range(sz):\n"
        "\t\tdata[i] = ((seed_v * 31) + (i * 17) + (i >> 8)) & 0xFF\n"
        "\treturn data\n"
        "func _ready() -> void:\n"
        "\t_rd = RenderingServer.get_rendering_device()\n"
        "\t# Prepare re-entrant secondary buffer & texture read FROM INSIDE completed callbacks!\n"
        "\t_reentrant_exp = _fill_pattern(13579, 99)\n"
        "\t_reentrant_buf = _rd.storage_buffer_create(13580, _fill_pattern(13580, 99))\n"
        "\tvar stf := RDTextureFormat.new()\n"
        "\tstf.width = 64\n"
        "\tstf.height = 64\n"
        "\tstf.format = RenderingDevice.DATA_FORMAT_R8G8B8A8_UNORM\n"
        "\tstf.usage_bits = RenderingDevice.TEXTURE_USAGE_CAN_COPY_FROM_BIT | RenderingDevice.TEXTURE_USAGE_CAN_COPY_TO_BIT | RenderingDevice.TEXTURE_USAGE_SAMPLING_BIT\n"
        "\t_small_tex_exp = _fill_pattern(64 * 64 * 4, 42)\n"
        "\t_small_tex = _rd.texture_create(stf, RDTextureView.new(), [_small_tex_exp])\n"
        "\t# (a) 32 x 40 KiB = 1.28 MiB > 1 MiB max_size_mb in one frame -> guaranteed staging flush!\n"
        "\tfor k in range(32):\n"
        "\t\tvar sz := 40960\n"
        "\t\tvar data := _fill_pattern(sz, k + 1)\n"
        "\t\tvar b := _rd.storage_buffer_create(sz, data)\n"
        "\t\t_bufs.append(b)\n"
        "\t\t_expected.append(data)\n"
        "\t\tvar idx := k\n"
        "\t\t_rd.buffer_get_data_async(b, func(got: PackedByteArray):\n"
        "\t\t\tif got.size() != sz or got != _expected[idx]:\n"
        "\t\t\t\t_mismatch += 1\n"
        "\t\t\t_received += 1\n"
        "\t\t\tif idx == 5:\n"
        "\t\t\t\t# Re-entrant buffer_get_data_async() from inside callback!\n"
        "\t\t\t\t_rd.buffer_get_data_async(_reentrant_buf, func(rgot: PackedByteArray):\n"
        "\t\t\t\t\tif rgot.size() == 13579 and rgot == _reentrant_exp:\n"
        "\t\t\t\t\t\t_reentrant_ok = true\n"
        "\t\t\t\t\telse:\n"
        "\t\t\t\t\t\t_mismatch += 1\n"
        "\t\t\t\t\t_received += 1\n"
        "\t\t\t\t, 0, 13579)\n"
        "\t\t\tif idx == 8:\n"
        "\t\t\t\t# Re-entrant synchronous texture_get_data() from inside callback!\n"
        "\t\t\t\tvar sgot := _rd.texture_get_data(_small_tex, 0)\n"
        "\t\t\t\tif sgot.size() == _small_tex_exp.size() and sgot == _small_tex_exp:\n"
        "\t\t\t\t\t_sync_tex_cb_ok = true\n"
        "\t\t\t\telse:\n"
        "\t\t\t\t\t_mismatch += 1\n"
        "\t\t)\n"
        "\t# (b) Single 1.5 MiB buffer readback (> 1.5x staging max_size_mb=1 MiB, spans 384 blocks + multiple forced flushes!)\n"
        "\tvar big_sz := 1572864\n"
        "\tvar big_data := _fill_pattern(big_sz, 77)\n"
        "\tvar big_b := _rd.storage_buffer_create(big_sz, big_data)\n"
        "\t_bufs.append(big_b)\n"
        "\t_expected.append(big_data)\n"
        "\t_rd.buffer_get_data_async(big_b, func(got: PackedByteArray):\n"
        "\t\tif got.size() != big_sz or got != big_data:\n"
        "\t\t\t_mismatch += 1\n"
        "\t\t_received += 1\n"
        "\t)\n"
        "\t# (c) Non-zero offset (123) + odd multi-block tail size (19001 bytes across 5x 4 KiB blocks)\n"
        "\tvar odd_total := 24576\n"
        "\tvar odd_full := _fill_pattern(odd_total, 88)\n"
        "\tvar odd_off := 123\n"
        "\tvar odd_len := 19001\n"
        "\tvar odd_exp := odd_full.slice(odd_off, odd_off + odd_len)\n"
        "\tvar odd_b := _rd.storage_buffer_create(odd_total, odd_full)\n"
        "\t_bufs.append(odd_b)\n"
        "\t_expected.append(odd_exp)\n"
        "\t_rd.buffer_get_data_async(odd_b, func(got: PackedByteArray):\n"
        "\t\tif got.size() != odd_len or got != odd_exp:\n"
        "\t\t\t_mismatch += 1\n"
        "\t\t_received += 1\n"
        "\t, odd_off, odd_len)\n"
        "\t# (d) Single 1.5 MiB texture upload + texture_get_data_async() with 4 KiB blocks & default 64px region!\n"
        "\tvar tf := RDTextureFormat.new()\n"
        "\ttf.width = 512\n"
        "\ttf.height = 768\n"
        "\ttf.format = RenderingDevice.DATA_FORMAT_R8G8B8A8_UNORM\n"
        "\ttf.usage_bits = RenderingDevice.TEXTURE_USAGE_CAN_COPY_FROM_BIT | RenderingDevice.TEXTURE_USAGE_CAN_COPY_TO_BIT | RenderingDevice.TEXTURE_USAGE_CAN_UPDATE_BIT | RenderingDevice.TEXTURE_USAGE_SAMPLING_BIT\n"
        "\tvar tex_sz := 512 * 768 * 4\n"
        "\tvar tex_data := _fill_pattern(tex_sz, 55)\n"
        "\t_tex_rid = _rd.texture_create(tf, RDTextureView.new(), [tex_data])\n"
        "\t_rd.texture_get_data_async(_tex_rid, 0, func(tgot: PackedByteArray):\n"
        "\t\tif tgot.size() == tex_sz and tgot == tex_data:\n"
        "\t\t\t_tex_ok = true\n"
        "\t\telse:\n"
        "\t\t\t_mismatch += 1\n"
        "\t\t_received += 1\n"
        "\t)\n"
        "\t# (e) Explicit 1.5 MiB buffer_update() + texture_update() forced-flush re-entrancy + sync texture_get_data()!\n"
        "\tvar upd_data := _fill_pattern(big_sz, 61)\n"
        "\t_upd_buf = _rd.storage_buffer_create(big_sz)\n"
        "\t_rd.buffer_update(_upd_buf, 0, big_sz, upd_data)\n"
        "\tvar tex_upd_data := _fill_pattern(tex_sz, 63)\n"
        "\t_tex_upd_rid = _rd.texture_create(tf, RDTextureView.new())\n"
        "\t_rd.texture_update(_tex_upd_rid, 0, tex_upd_data)\n"
        "\tvar got_upd_buf := _rd.buffer_get_data(_upd_buf)\n"
        "\tvar got_upd_tex := _rd.texture_get_data(_tex_upd_rid, 0)\n"
        "\tif got_upd_buf == upd_data and got_upd_tex == tex_upd_data:\n"
        "\t\t_upd_ok = true\n"
        "\telse:\n"
        "\t\t_mismatch += 1\n"
        "func _process(_delta: float) -> void:\n"
        "\t_frames += 1\n"
        "\tif _received >= 36:\n"
        "\t\tfor b in _bufs:\n"
        "\t\t\t_rd.free_rid(b)\n"
        "\t\t_bufs.clear()\n"
        "\t\tif _reentrant_buf.is_valid():\n"
        "\t\t\t_rd.free_rid(_reentrant_buf)\n"
        "\t\tif _small_tex.is_valid():\n"
        "\t\t\t_rd.free_rid(_small_tex)\n"
        "\t\tif _tex_rid.is_valid():\n"
        "\t\t\t_rd.free_rid(_tex_rid)\n"
        "\t\tif _upd_buf.is_valid():\n"
        "\t\t\t_rd.free_rid(_upd_buf)\n"
        "\t\tif _tex_upd_rid.is_valid():\n"
        "\t\t\t_rd.free_rid(_tex_upd_rid)\n"
        "\t\tprint('RD_ASYNC_FLUSH_RESULT=', _received, ' MISMATCH=', _mismatch, ' REENTRANT=', _reentrant_ok, ' TEX_OK=', _tex_ok, ' UPD_OK=', _upd_ok, ' SYNC_TEX_OK=', _sync_tex_cb_ok)\n"
        "\t\tget_tree().quit(0 if (_mismatch == 0 and _reentrant_ok and _tex_ok and _upd_ok and _sync_tex_cb_ok) else 9)\n"
        "\telif _frames > 60:\n"
        "\t\tprint('RD_ASYNC_FLUSH_TIMEOUT received=', _received, ' mismatch=', _mismatch, ' reentrant=', _reentrant_ok, ' tex_ok=', _tex_ok, ' upd_ok=', _upd_ok, ' sync_tex_ok=', _sync_tex_cb_ok)\n"
        "\t\tget_tree().quit(8)\n"
    )
    with exclusive_card(GPU_LOCK):
        with ev_path.open("w") as ef:
            r = subprocess.run(
                [
                    str(editor), "--path", str(proj),
                    "--display-driver", "offscreen", "--audio-driver", "Dummy",
                    f"--error-fd={ef.fileno()}",
                ],
                env=clean_env(),
                text=True,
                capture_output=True,
                pass_fds=(ef.fileno(),),
                timeout=90,
            )
    assert r.returncode == 0 and "RD_ASYNC_FLUSH_RESULT=36 MISMATCH=0 REENTRANT=true TEX_OK=true UPD_OK=true SYNC_TEX_OK=true" in r.stdout, (
        f"RD async staging flush test failed (rc={r.returncode}):\n{r.stdout}\n{r.stderr}"
    )
    recs = parse_jsonl(ev_path)
    assert_clean_run_summary(recs, "rd_async_flush")
    print("  PASS: 4KiB-block texture subdivision + 32x40KiB + 1.5MiB buf/tex async + buffer_update/texture_update flush + re-entrant sync texture_get_data verified (0 mismatches, 0 errors)", flush=True)


def run_mcp_captures(
    editor: pathlib.Path,
    proj: pathlib.Path,
    work: pathlib.Path,
    journal_dir: pathlib.Path,
    tag: str,
    extra_env: dict[str, str],
    *,
    expect_apex: bool,
    waypoint_indices: list[int] | None = None,
    capture_ortho: bool = False,
    test_mutation: bool = False,
    pulse_anim_mm: bool = False,
) -> tuple[dict[str, str], list[dict], dict[str, int]]:
    sock_dir = work / f"sock_{tag}"
    if sock_dir.exists():
        shutil.rmtree(sock_dir)
    sock_dir.mkdir(mode=0o700, exist_ok=True)
    sock = sock_dir / "mcp.sock"
    ev_path = work / f"{tag}.jsonl"
    env = clean_env()
    env.update(extra_env)
    wp_list = waypoint_indices if waypoint_indices is not None else list(range(len(WAYPOINTS)))

    cap_names: dict[str, str] = {}
    wp_gpu_tris: dict[str, int] = {}
    with ev_path.open("w") as ef:
        proc = subprocess.Popen(
            [
                str(editor),
                "--path", str(proj),
                "--display-driver", "offscreen",
                "--audio-driver", "Dummy",
                "--sim-clock", "--fixed-fps", "60",
                "--mcp-paused",
                f"--journal-dir={journal_dir}",
                f"--error-fd={ef.fileno()}",
                f"--mcp-socket={sock}",
            ],
            env=env,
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

            cur_frame = 0

            def do_step(count: int) -> None:
                nonlocal cur_frame
                res = call_ok(cli, "step_frames", {"count": count})
                cur_frame = int(res.get("frame", cur_frame + count))

            def do_capture(name: str, step: int) -> dict:
                nonlocal cur_frame
                cap_res = call_ok(cli, "capture_frame", {"name": name, "step": step})
                cur_frame = int(cap_res.get("frame", cur_frame + step))
                return cap_res

            def align_taa_phase() -> None:
                # Align process/render frame mod 16 (Godot TAA 16-sample Halton jitter + soft-shadow Vogel noise phase)
                # so Stock and Apex settle and capture on the exact same Halton phase despite variable async polling.
                pad = (16 - (cur_frame % 16)) % 16
                if pad > 0:
                    do_step(pad)

            # Wait with real wall-clock sleep for background async cluster DAG builds AND cold color/shadow PSO compilation!
            if expect_apex:
                ready = False
                deadline = time.monotonic() + 25.0
                last_tel: dict = {}
                while time.monotonic() < deadline:
                    step_n = 4 if last_tel.get("pending_surfaces", 1) > 0 else 2
                    do_step(step_n)
                    ef.flush()
                    cur_recs = parse_jsonl(ev_path, strict=False)
                    tels = [r for r in cur_recs if r.get("type") == "apex_telemetry"]
                    if tels:
                        last_tel = tels[-1]
                        if (
                            last_tel.get("pending_surfaces", 1) == 0
                            and last_tel.get("indirect_draws_main", 0) > 0
                            and last_tel.get("indirect_draws_shadow", 0) > 0
                            and last_tel.get("gpu_visible_tris_main", 0) > 0
                            and last_tel.get("gpu_visible_tris_shadow", 0) > 0
                            and last_tel.get("skip_pso_compiling", 0) == 0
                        ):
                            ready = True
                            break
                    if last_tel.get("pending_surfaces", 1) == 0:
                        time.sleep(0.05)
                    else:
                        time.sleep(0.01)
                assert ready, f"{tag}: Apex did not finish ingestion & PSO compile within 25s! last_tel={last_tel}"
            else:
                # On a cold cache the first stock draw compiles the dense
                # scene's shaders. This is a correctness check. Keep the
                # normal RPC timeout for captures and the Apex deadline above.
                assert cli.sock is not None
                started = time.monotonic()
                cli.sock.settimeout(120.0)
                try:
                    do_step(12)
                finally:
                    cli.sock.settimeout(cli.timeout)
                    print(f"  {tag} initial 12 frames in {time.monotonic() - started:.2f}s", flush=True)

            # Capture requested waypoints using exact shared (pos, rotation_degrees) and locked TAA Halton phase.
            for wi in wp_list:
                align_taa_phase()
                pre_wp_rframe = 0
                if expect_apex:
                    ef.flush()
                    pre_tels = [r for r in parse_jsonl(ev_path, strict=False) if r.get("type") == "apex_telemetry"]
                    if pre_tels:
                        pre_wp_rframe = int(pre_tels[-1].get("render_frame", 0))
                pos, rot = WAYPOINTS[wi]
                call_ok(cli, "node_set", {"path": "Camera3D", "set": {"position": pos, "rotation_degrees": rot, "projection": 0}})
                if pulse_anim_mm:
                    call_ok(cli, "node_set", {"path": "AnimTick", "set": {"position": [0.0, 0.0, 0.0]}})
                    do_step(5)
                    call_ok(cli, "node_set", {"path": "AnimTick", "set": {"position": [0.15, 0.0, 0.0]}})
                    do_step(1)
                    call_ok(cli, "node_set", {"path": "AnimTick", "set": {"position": [0.30, 0.0, 0.0]}})
                    fname = f"{tag}_wp{wi}.png"
                    cap = do_capture(fname, 1)
                else:
                    do_step(6)
                    fname = f"{tag}_wp{wi}.png"
                    cap = do_capture(fname, 2)
                assert cap.get("render_valid", True) is True, f"{tag} wp{wi}: render_valid=False: {cap}"
                assert pathlib.Path(cap["path"]).is_file(), f"{tag} wp{wi}: missing capture file {cap}"
                cap_names[f"wp{wi}"] = fname
                if expect_apex:
                    # Wait until a fresh frame-synchronized GPU stats sample strictly from THIS settled waypoint arrives!
                    fresh_wp_tris = None
                    for _ in range(10):
                        do_step(2)
                        ef.flush()
                        cur_recs = parse_jsonl(ev_path, strict=False)
                        tels = [
                            r for r in cur_recs
                            if r.get("type") == "apex_telemetry"
                            and int(r.get("gpu_stats_frame", 0)) > pre_wp_rframe + 3
                            and r.get("gpu_visible_tris_main", 0) > 0
                        ]
                        if tels:
                            fresh_wp_tris = int(tels[-1]["gpu_visible_tris_main"])
                            break
                    assert fresh_wp_tris is not None, (
                        f"{tag} wp{wi}: never received fresh GPU stats frame > {pre_wp_rframe + 3} for waypoint!"
                    )
                    wp_gpu_tris[f"wp{wi}"] = fresh_wp_tris

            if capture_ortho:
                align_taa_phase()
                pre_ortho_rframe = 0
                if expect_apex:
                    ef.flush()
                    pre_tels = [r for r in parse_jsonl(ev_path, strict=False) if r.get("type") == "apex_telemetry"]
                    if pre_tels:
                        pre_ortho_rframe = int(pre_tels[-1].get("render_frame", 0))
                opos, orot, osize = ORTHO_POSE
                call_ok(cli, "node_set", {"path": "Camera3D", "set": {"position": opos, "rotation_degrees": orot, "projection": 1, "size": osize}})
                do_step(6)
                fname = f"{tag}_ortho.png"
                cap = do_capture(fname, 2)
                assert cap.get("render_valid", True) is True, f"{tag} ortho: render_valid=False: {cap}"
                cap_names["ortho"] = fname
                if expect_apex:
                    # Wait for a fresh frame-synchronized GPU stats sample strictly from the settled orthographic pose!
                    fresh_ortho_tris = None
                    for _ in range(10):
                        do_step(2)
                        ef.flush()
                        cur_recs = parse_jsonl(ev_path, strict=False)
                        tels = [
                            r for r in cur_recs
                            if r.get("type") == "apex_telemetry"
                            and int(r.get("gpu_stats_frame", 0)) > pre_ortho_rframe + 3
                            and r.get("gpu_visible_tris_main", 0) > 0
                        ]
                        if tels:
                            fresh_ortho_tris = int(tels[-1]["gpu_visible_tris_main"])
                            break
                    assert fresh_ortho_tris is not None, (
                        f"{tag} ortho: never received fresh GPU stats frame > {pre_ortho_rframe + 3} for ortho pose!"
                    )
                    wp_gpu_tris["ortho"] = fresh_ortho_tris

            if test_mutation:
                align_taa_phase()
                pos0, rot0 = WAYPOINTS[0]
                call_ok(cli, "node_set", {"path": "Camera3D", "set": {"position": pos0, "rotation_degrees": rot0, "projection": 0}})
                do_step(6)
                before_name = f"{tag}_mut_before.png"
                cap_b = do_capture(before_name, 2)
                assert cap_b.get("render_valid", True) is True
                cap_names["mut_before"] = before_name

                pre_mut_rframe = 0
                pre_mut_skip_nr = 0
                pre_mut_cached = 0
                if expect_apex:
                    ef.flush()
                    pre_tels = [r for r in parse_jsonl(ev_path, strict=False) if r.get("type") == "apex_telemetry"]
                    if pre_tels:
                        pre_mut_rframe = int(pre_tels[-1].get("render_frame", 0))
                        pre_mut_skip_nr = int(pre_tels[-1].get("skip_not_resident", 0))
                        pre_mut_cached = int(pre_tels[-1].get("cached_surfaces", 0))

                # Trigger live RenderingServer.mesh_surface_update_vertex_region() on resident HeroMutRock!
                call_ok(cli, "node_set", {"path": "MutTrigger", "set": {"position": [0.0, 2.0, 0.0]}})
                if expect_apex:
                    mut_deadline = time.monotonic() + 10.0
                    mut_ready = False
                    last_mut_tel: dict = {}
                    # Step 4 frames so MutTrigger applies vertex shift and Apex starts re-ingesting the mutated surface.
                    do_step(4)
                    while time.monotonic() < mut_deadline:
                        do_step(2)
                        ef.flush()
                        cur_recs = parse_jsonl(ev_path, strict=False)
                        tels = [r for r in cur_recs if r.get("type") == "apex_telemetry"]
                        if tels:
                            last_mut_tel = tels[-1]
                            if (
                                last_mut_tel.get("pending_surfaces", 1) == 0
                                and int(last_mut_tel.get("skip_not_resident", 999999)) <= pre_mut_skip_nr
                                and last_mut_tel.get("skip_pso_compiling", 1) == 0
                                and last_mut_tel.get("skip_cap_or_budget", 1) == 0
                                and int(last_mut_tel.get("cached_surfaces", 0)) >= pre_mut_cached
                                and last_mut_tel.get("indirect_draws_main", 0) > 0
                                and int(last_mut_tel.get("gpu_stats_frame", 0)) > pre_mut_rframe + 2
                            ):
                                mut_ready = True
                                break
                        time.sleep(0.03)
                    assert mut_ready, (
                        f"{tag}: mutated HeroMutRock did not finish re-ingestion into Apex within 10s! "
                        f"pre_skip_nr={pre_mut_skip_nr}, pre_cached={pre_mut_cached}, last_tel={last_mut_tel}"
                    )
                else:
                    do_step(10)
                align_taa_phase()
                do_step(6)
                after_name = f"{tag}_mut_after.png"
                cap_a = do_capture(after_name, 2)
                assert cap_a.get("render_valid", True) is True
                cap_names["mut_after"] = after_name
        finally:
            if cli is not None:
                cli.close()
            stop_engine(proc, expect_clean_sigterm=True)

    recs = parse_jsonl(ev_path, strict=True)
    assert_clean_run_summary(recs, tag)
    return cap_names, recs, wp_gpu_tris


def compute_flip_via_mcp(
    editor: pathlib.Path,
    proj: pathlib.Path,
    work: pathlib.Path,
    journal_dir: pathlib.Path,
    pairs: list[tuple[str, str]],
) -> list[dict]:
    sock_dir = work / "sock_flip"
    if sock_dir.exists():
        shutil.rmtree(sock_dir)
    sock_dir.mkdir(mode=0o700, exist_ok=True)
    sock = sock_dir / "mcp.sock"
    proc = subprocess.Popen(
        [
            str(editor),
            "--path", str(proj),
            "--display-driver", "offscreen",
            "--audio-driver", "Dummy",
            "--mcp-paused",
            f"--journal-dir={journal_dir}",
            f"--mcp-socket={sock}",
        ],
        env=clean_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    results: list[dict] = []
    cli = None
    try:
        wait_for_socket(sock, proc)
        cli = FlintwakeMcpClient(str(sock))
        cli.connect()
        for ref_name, tst_name in pairs:
            res = call_ok(cli, "visual_diff", {"ref": ref_name, "test": tst_name})
            results.append(res)
    finally:
        if cli is not None:
            cli.close()
        stop_engine(proc, expect_clean_sigterm=True)
    return results


def test_default_off_and_visual_parity(editor: pathlib.Path) -> None:
    print("[4-3 & 4-4] Testing default-off bit-identity, 6-waypoint LOD=0 & LOD=1.25px parity, ortho camera, dense parity, & unconfounded dynamic mutation...", flush=True)
    work = QA_DIR / "parity"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    journal_dir = work / "shared_journal"
    journal_dir.mkdir(parents=True)

    proj_nolod = work / "proj_nolod"
    write_dense_outcrop_stress_project(proj_nolod, dense=False, taa=True, disable_lod=True, animate_mm=True)
    proj_lod = work / "proj_lod"
    write_dense_outcrop_stress_project(proj_lod, dense=False, taa=True, disable_lod=False, animate_mm=True)
    # Static-MM project isolates live vertex-region mutation from moving MultiMesh animation.
    proj_mut = work / "proj_mut"
    write_dense_outcrop_stress_project(proj_mut, dense=False, taa=True, disable_lod=False, animate_mm=False)
    # Dense stress scene for direct Stock-vs-Apex dense visual parity proof.
    proj_dense = work / "proj_dense_parity"
    write_dense_outcrop_stress_project(proj_dense, dense=True, taa=True, disable_lod=False, animate_mm=False)

    with exclusive_card(GPU_LOCK):
        # 1) Stock Forward+ baseline (default settings, Apex OFF)
        caps_stock, ev_stock, _ = run_mcp_captures(
            editor, proj_nolod, work, journal_dir, "stock_off", {},
            expect_apex=False, capture_ortho=True, pulse_anim_mm=True,
        )
        assert not [r for r in ev_stock if r.get("type") in ("apex_telemetry", "apex_gpu_stats")], "Apex emitted telemetry while disabled!"

        # 2) Explicit FLINTWAKE_APEX=0 -> MUST be bit-identical (FLIP == 0.0 on all 6 waypoints!)
        caps_off0, ev_off0, _ = run_mcp_captures(
            editor, proj_nolod, work, journal_dir, "explicit_off0", {"FLINTWAKE_APEX": "0"},
            expect_apex=False, pulse_anim_mm=True,
        )
        assert not [r for r in ev_off0 if r.get("type") in ("apex_telemetry", "apex_gpu_stats")], "Apex emitted telemetry with FLINTWAKE_APEX=0!"

        # 3) Full-resolution Apex (FLINTWAKE_APEX=1, FLINTWAKE_APEX_LOD_ERROR=0, default MIN_TRIS=64)
        caps_apex0, ev_apex0, wp_tris_lod0 = run_mcp_captures(
            editor, proj_nolod, work, journal_dir, "apex_fullres",
            {"FLINTWAKE_APEX": "1", "FLINTWAKE_APEX_LOD_ERROR": "0"},
            expect_apex=True, capture_ortho=True, pulse_anim_mm=True,
        )
        apex0_tels = [r for r in ev_apex0 if r.get("type") == "apex_telemetry" and r.get("gpu_visible_tris_main", 0) > 0]
        assert apex0_tels, "Apex full-res produced 0 GPU telemetry records!"
        assert max(r.get("gpu_overflow_total", 0) for r in apex0_tels) == 0, f"Apex full-res had overflow: {apex0_tels[-1]}"

        # 4) Default LOD-enabled Stock vs Apex (1.25px default error, default MIN_TRIS=64) + ortho at 1.25px!
        caps_stock_lod, _, _ = run_mcp_captures(
            editor, proj_lod, work, journal_dir, "stock_lod", {},
            expect_apex=False, capture_ortho=True, pulse_anim_mm=True,
        )
        caps_apex_lod, ev_apex_lod, wp_tris_lod125 = run_mcp_captures(
            editor, proj_lod, work, journal_dir, "apex_lod",
            {"FLINTWAKE_APEX": "1"},
            expect_apex=True, capture_ortho=True, pulse_anim_mm=True,
        )
        apex_lod_tels = [r for r in ev_apex_lod if r.get("type") == "apex_telemetry" and r.get("gpu_visible_tris_main", 0) > 0]
        assert apex_lod_tels, "Apex LOD-enabled produced 0 GPU telemetry records!"
        assert max(r.get("gpu_overflow_total", 0) for r in apex_lod_tels) == 0, f"Apex LOD-enabled had overflow: {apex_lod_tels[-1]}"

        # Verify LOD actively simplifies clusters at 1.25px vs LOD=0 on IDENTICAL 6 camera waypoints + fresh ortho!
        assert all(f"wp{wi}" in wp_tris_lod0 and f"wp{wi}" in wp_tris_lod125 for wi in range(6)), (
            f"Missing per-waypoint GPU tris! lod0={wp_tris_lod0}, lod125={wp_tris_lod125}"
        )
        assert "ortho" in wp_tris_lod0 and "ortho" in wp_tris_lod125, (
            f"Missing fresh ortho GPU tris! lod0={wp_tris_lod0}, lod125={wp_tris_lod125}"
        )
        max_lod_culled = max(r.get("gpu_culled_lod_main", 0) for r in apex_lod_tels)
        mean_tris_lod0 = statistics.mean(wp_tris_lod0[f"wp{wi}"] for wi in range(6))
        mean_tris_lod125 = statistics.mean(wp_tris_lod125[f"wp{wi}"] for wi in range(6))
        print(f"  LOD check (identical 6 wps): lod0_tris={mean_tris_lod0:.0f}, lod125_tris={mean_tris_lod125:.0f}, culled_lod_max={max_lod_culled}", flush=True)
        assert max_lod_culled > 0 and mean_tris_lod125 < mean_tris_lod0 * 0.85, (
            f"LOD at 1.25px failed to simplify relative to LOD=0! lod0={mean_tris_lod0:.0f}, lod125={mean_tris_lod125:.0f}, culled_lod={max_lod_culled}"
        )

        # 5) Unconfounded live vertex-region mutation (animate_mm=False): BOTH Stock and Apex mutate HeroMutRock!
        caps_stock_mut, _, _ = run_mcp_captures(
            editor, proj_mut, work, journal_dir, "stock_mut", {},
            expect_apex=False, waypoint_indices=[], test_mutation=True,
        )
        caps_apex_mut, ev_apex_mut, _ = run_mcp_captures(
            editor, proj_mut, work, journal_dir, "apex_mut", {"FLINTWAKE_APEX": "1"},
            expect_apex=True, waypoint_indices=[], test_mutation=True,
        )
        assert max(r.get("gpu_overflow_total", 0) for r in ev_apex_mut if r.get("type") == "apex_telemetry") == 0

        # 6) Direct Dense-Scene Visual Parity (3 representative dense-outcrop waypoints on dense=True!)
        dense_wps = [0, 2, 4]
        caps_stock_dense, _, _ = run_mcp_captures(
            editor, proj_dense, work, journal_dir, "stock_dense", {},
            expect_apex=False, waypoint_indices=dense_wps,
        )
        caps_apex_dense, ev_apex_dense, _ = run_mcp_captures(
            editor, proj_dense, work, journal_dir, "apex_dense", {"FLINTWAKE_APEX": "1"},
            expect_apex=True, waypoint_indices=dense_wps,
        )
        assert max(r.get("gpu_overflow_total", 0) for r in ev_apex_dense if r.get("type") == "apex_telemetry") == 0

        pairs: list[tuple[str, str]] = []
        for wi in range(6):
            pairs.append((caps_stock[f"wp{wi}"], caps_off0[f"wp{wi}"]))
        for wi in range(6):
            pairs.append((caps_stock[f"wp{wi}"], caps_apex0[f"wp{wi}"]))
        for wi in range(6):
            pairs.append((caps_stock_lod[f"wp{wi}"], caps_apex_lod[f"wp{wi}"]))
        pairs.append((caps_stock["ortho"], caps_apex0["ortho"]))
        pairs.append((caps_stock_lod["ortho"], caps_apex_lod["ortho"]))
        pairs.append((caps_apex_mut["mut_before"], caps_apex_mut["mut_after"]))
        pairs.append((caps_stock_mut["mut_after"], caps_apex_mut["mut_after"]))
        for wi in dense_wps:
            pairs.append((caps_stock_dense[f"wp{wi}"], caps_apex_dense[f"wp{wi}"]))

        diffs = compute_flip_via_mcp(editor, proj_nolod, work, journal_dir, pairs)

    off_diffs = diffs[0:6]
    fullres_diffs = diffs[6:12]
    lod_diffs = diffs[12:18]
    ortho0_diff = diffs[18]
    ortho125_diff = diffs[19]
    mut_change_diff = diffs[20]
    mut_parity_diff = diffs[21]
    dense_diffs = diffs[22:25]

    print(f"  Default-off FLIP (6 wps):  means={[round(d['mean_flip'], 5) for d in off_diffs]}", flush=True)
    print(f"  Full-res LOD=0 (6 wps):    means={[round(d['mean_flip'], 4) for d in fullres_diffs]}, p99s={[round(d['p99_flip'], 4) for d in fullres_diffs]}", flush=True)
    print(f"  Default 1.25px (6 wps):    means={[round(d['mean_flip'], 4) for d in lod_diffs]}, p99s={[round(d['p99_flip'], 4) for d in lod_diffs]}", flush=True)
    print(f"  Ortho LOD=0 / LOD=1.25px:  lod0={ortho0_diff['mean_flip']:.4f} (p99={ortho0_diff['p99_flip']:.4f}), lod125={ortho125_diff['mean_flip']:.4f} (p99={ortho125_diff['p99_flip']:.4f})", flush=True)
    print(f"  Mutation (static MM):      before->after={mut_change_diff['mean_flip']:.4f}, post_mut Stock-vs-Apex={mut_parity_diff['mean_flip']:.4f}", flush=True)
    print(f"  Dense scene (wps 0,2,4):   means={[round(d['mean_flip'], 4) for d in dense_diffs]}, p99s={[round(d['p99_flip'], 4) for d in dense_diffs]}", flush=True)

    assert all(d["identical"] is True and d["mean_flip"] == 0.0 for d in off_diffs), f"Default-off Forward+ not bit-identical: {off_diffs}"
    assert max(d["mean_flip"] for d in fullres_diffs) < 0.04, f"Full-res Apex mean FLIP >= 0.04: {fullres_diffs}"
    assert max(d["p99_flip"] for d in fullres_diffs) < 0.35, f"Full-res Apex p99 FLIP >= 0.35: {fullres_diffs}"
    assert max(d["mean_flip"] for d in lod_diffs) < 0.06, f"LOD-enabled Apex mean FLIP >= 0.06: {lod_diffs}"
    assert max(d["p99_flip"] for d in lod_diffs) < 0.45, f"LOD-enabled Apex p99 FLIP >= 0.45: {lod_diffs}"
    assert ortho0_diff["mean_flip"] < 0.04, f"Orthographic LOD=0 Apex mean FLIP >= 0.04: {ortho0_diff}"
    assert ortho125_diff["mean_flip"] < 0.06, f"Orthographic LOD=1.25px Apex mean FLIP >= 0.06: {ortho125_diff}"
    assert mut_change_diff["identical"] is False and mut_change_diff["mean_flip"] > 0.005, (
        f"Live vertex-region mutation did not visibly update Apex-rendered mesh: {mut_change_diff}"
    )
    assert mut_parity_diff["mean_flip"] < 0.06, (
        f"Post-mutation Apex did not match post-mutation Stock Forward+: {mut_parity_diff}"
    )
    assert max(d["mean_flip"] for d in dense_diffs) < 0.07, f"Dense scene Apex mean FLIP >= 0.07: {dense_diffs}"
    assert max(d["p99_flip"] for d in dense_diffs) < 0.50, f"Dense scene Apex p99 FLIP >= 0.50: {dense_diffs}"
    print("  PASS: Default-off bit-identical (0.0), 6-wp + ortho + dense FLIP parity, active LOD, & unconfounded mutation parity verified!", flush=True)


def run_benchmark_pass(
    editor: pathlib.Path,
    proj: pathlib.Path,
    work: pathlib.Path,
    tag: str,
    extra_env: dict[str, str],
    *,
    min_frames: int = 120,
    duration_ms: int = 2000,
    warmup_ms: int = 1500,
) -> tuple[dict, list[dict]]:
    out_json = work / f"bench_{tag}.json"
    ev_path = work / f"bench_{tag}.jsonl"
    env = clean_env()
    env["FW_PHASE4_BENCH_MODE"] = "benchmark"
    env["FW_PHASE4_BENCH_OUT"] = str(out_json)
    env["FW_PHASE4_BENCH_FRAMES"] = str(min_frames)
    env["FW_PHASE4_BENCH_DURATION_MS"] = str(duration_ms)
    env["FW_PHASE4_BENCH_WARMUP_MS"] = str(warmup_ms)
    env.update(extra_env)

    with ev_path.open("w") as ef:
        r = subprocess.run(
            [
                str(editor),
                "--path", str(proj),
                "--display-driver", "offscreen",
                "--audio-driver", "Dummy",
                f"--error-fd={ef.fileno()}",
            ],
            env=env,
            text=True,
            capture_output=True,
            pass_fds=(ef.fileno(),),
            timeout=180,
        )
    assert r.returncode == 0 and out_json.is_file(), (
        f"Benchmark {tag} failed (rc={r.returncode}):\n{r.stdout}\n{r.stderr}"
    )
    data = json.loads(out_json.read_text())
    recs = parse_jsonl(ev_path, strict=True)
    assert_clean_run_summary(recs, f"bench_{tag}")
    return data, recs


def summarize_times_ms(us_list: list[int]) -> dict:
    ms = sorted(x / 1000.0 for x in us_list)
    n = len(ms)
    p50 = ms[n // 2]
    p95 = ms[min(n - 1, int(math.ceil(n * 0.95)) - 1)]
    mean_ms = sum(ms) / max(1, n)
    # True 1.0-second sliding wall-clock window over measured frame times!
    worst_1s_mean = mean_ms
    worst_1s_p95 = p95
    total_us = sum(us_list)
    if total_us >= 1_000_000:
        j = 0
        acc_us = 0
        found = False
        for i in range(n):
            while j < n and acc_us < 1_000_000:
                acc_us += us_list[j]
                j += 1
            if acc_us >= 1_000_000:
                cnt = j - i
                win_mean = (acc_us / 1000.0) / max(1, cnt)
                win_sorted = sorted(us_list[i:j])
                win_p95 = win_sorted[min(cnt - 1, int(math.ceil(cnt * 0.95)) - 1)] / 1000.0
                if not found or win_mean > worst_1s_mean:
                    worst_1s_mean = win_mean
                if not found or win_p95 > worst_1s_p95:
                    worst_1s_p95 = win_p95
                found = True
            acc_us -= us_list[i]
    return {
        "frames": n,
        "total_s": round(total_us / 1_000_000.0, 2),
        "mean_ms": round(mean_ms, 3),
        "p50_ms": round(p50, 3),
        "p95_ms": round(p95, 3),
        "worst_1s_mean_ms": round(worst_1s_mean, 3),
        "worst_1s_p95_ms": round(worst_1s_p95, 3),
    }


def test_dense_benchmark(editor: pathlib.Path) -> None:
    print("[4-5] Running warmed dense outcrop stress benchmark (>=2s route, default MIN_TRIS=64)...", flush=True)
    work = QA_DIR / "benchmark"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    write_dense_outcrop_stress_project(proj, dense=True, taa=True, disable_lod=False)

    with exclusive_card(GPU_LOCK, alone=True) as timed:
        stock_data, _ = run_benchmark_pass(editor, proj, work, "stock", {}, min_frames=120, duration_ms=2000, warmup_ms=1500)
        # NO FLINTWAKE_APEX_MIN_TRIS override: test true default engine behavior!
        apex_data, apex_ev = run_benchmark_pass(
            editor, proj, work, "apex", {"FLINTWAKE_APEX": "1"}, min_frames=120, duration_ms=2000, warmup_ms=1500
        )

    stock_t = summarize_times_ms(stock_data["frame_times_us"])
    apex_t = summarize_times_ms(apex_data["frame_times_us"])
    assert stock_t["total_s"] >= 1.5 and apex_t["total_s"] >= 1.5, (
        f"Benchmark duration too short for true 1s sliding window! stock={stock_t}, apex={apex_t}"
    )

    stock_dc_vis = statistics.mean(stock_data["draw_calls_visible_samples"])
    stock_dc_sh = statistics.mean(stock_data["draw_calls_shadow_samples"])
    stock_dc_total = stock_dc_vis + stock_dc_sh
    apex_dc_vis = statistics.mean(apex_data["draw_calls_visible_samples"])
    apex_dc_sh = statistics.mean(apex_data["draw_calls_shadow_samples"])
    apex_dc_total = apex_dc_vis + apex_dc_sh
    dc_reduction = stock_dc_total / max(1.0, apex_dc_total)

    all_tels = [r for r in apex_ev if r.get("type") == "apex_telemetry"]
    all_gpu_stats = [r for r in apex_ev if r.get("type") == "apex_gpu_stats"]
    assert all_tels, "No apex_telemetry records emitted in dense benchmark!"
    assert all_gpu_stats, "No apex_gpu_stats records emitted in dense benchmark!"
    max_overflow_total = max(
        max(r.get("gpu_overflow_total", 0) for r in all_tels),
        max(r.get("gpu_overflow_total", 0) for r in all_gpu_stats),
    )
    max_overflow_main = max(
        max(r.get("gpu_overflow_main", 0) for r in all_tels),
        max(r.get("gpu_overflow_main", 0) for r in all_gpu_stats),
    )
    max_overflow_shadow = max(
        max(r.get("gpu_overflow_shadow", 0) for r in all_tels),
        max(r.get("gpu_overflow_shadow", 0) for r in all_gpu_stats),
    )

    frame_drawn_ids = [int(fid) for fid in apex_data.get("frame_drawn_ids", [])]
    drawn_to_raw_prims = {
        int(fid): int(pr)
        for fid, pr in zip(frame_drawn_ids, apex_data["primitives_visible_samples"])
    }
    total_measured_frames = len(drawn_to_raw_prims)
    assert total_measured_frames >= 40 and total_measured_frames == len(frame_drawn_ids), (
        f"Invalid/duplicate measured drawn frame IDs: unique={total_measured_frames}, total={len(frame_drawn_ids)}"
    )

    # Join directly on the EXACT same completed-draw counter (`drawn_frame == Engine.get_frames_drawn()`),
    # never mixing Engine::get_process_frames() with Engine::get_frames_drawn()!
    warmup_done_frame = int(apex_data.get("warmup_done_drawn_frame", 0))
    measured_tels = [r for r in all_tels if int(r.get("drawn_frame", 0)) > warmup_done_frame]
    assert len(measured_tels) >= 40, f"Too few post-warmup Apex telemetry frames ({len(measured_tels)})!"

    tel_by_drawn: dict[int, list[dict]] = {}
    for r in all_tels:
        df = int(r.get("drawn_frame", 0))
        if df in drawn_to_raw_prims:
            tel_by_drawn.setdefault(df, []).append(r)

    active_apex_drawn_frames: list[int] = []
    fallback_only_drawn_frames: list[int] = []
    for fid in frame_drawn_ids:
        recs_f = tel_by_drawn.get(fid, [])
        if any(r.get("indirect_draws_main", 0) > 0 for r in recs_f):
            active_apex_drawn_frames.append(fid)
        else:
            fallback_only_drawn_frames.append(fid)

    apex_coverage_ratio = len(active_apex_drawn_frames) / float(total_measured_frames)
    assert apex_coverage_ratio >= 0.95, (
        f"Apex active coverage across measured frames {apex_coverage_ratio:.1%} "
        f"({len(active_apex_drawn_frames)}/{total_measured_frames}) < 95% gate!"
    )

    # Collect lossless per-frame GPU stats snapshots keyed directly on completed `drawn_frame`.
    gpu_by_drawn: dict[int, dict] = {}
    for r in all_gpu_stats:
        df = int(r.get("drawn_frame", 0))
        if df in drawn_to_raw_prims:
            assert df not in gpu_by_drawn, f"Duplicate apex_gpu_stats emitted for drawn_frame={df}!"
            gpu_by_drawn[df] = r

    exact_gpu_join_ratio = len(gpu_by_drawn) / float(total_measured_frames)
    assert len(gpu_by_drawn) >= 40 and exact_gpu_join_ratio >= 0.95, (
        f"Insufficient direct per-frame GPU stats coverage: {len(gpu_by_drawn)}/{total_measured_frames} "
        f"({exact_gpu_join_ratio:.1%} < 95% gate; total_gpu_events={len(all_gpu_stats)})"
    )

    # Every synchronized GPU snapshot MUST carry BOTH main AND shadow pools from the SAME frame!
    both_main_shadow = [
        r for r in gpu_by_drawn.values()
        if r.get("gpu_visible_tris_main", 0) > 0 and r.get("gpu_visible_tris_shadow", 0) > 0
    ]
    assert len(both_main_shadow) == len(gpu_by_drawn), (
        f"Incomplete GPU telemetry frames (missing main or shadow): {len(both_main_shadow)}/{len(gpu_by_drawn)}"
    )

    # Whole-route honest triangle average across ALL measured frames with ZERO estimation:
    # - Exact GPU-joined frames use exact (gpu_visible_tris_main + (raw_prims - suppressed_tris_main))
    #   and assert raw_prims >= suppressed_tris_main (no silent clamping hiding frame misalignment).
    # - Any remaining unsampled/pipeline-tail/fallback frame is charged conservatively at FULL raw_prims!
    whole_route_total_tris: list[float] = []
    whole_route_gpu_tris: list[float] = []
    whole_route_rem_tris: list[float] = []
    unsampled_tail_frames = 0
    for fid in frame_drawn_ids:
        raw_prims = drawn_to_raw_prims[fid]
        if fid in gpu_by_drawn:
            r = gpu_by_drawn[fid]
            gpu_tris = float(r["gpu_visible_tris_main"])
            supp_tris = int(r["suppressed_tris_main"])
            assert raw_prims >= supp_tris, (
                f"Misaligned CPU/GPU join on drawn_frame={fid}: raw_prims={raw_prims} < suppressed_tris_main={supp_tris}"
            )
            rem_tris = float(raw_prims - supp_tris)
            whole_route_gpu_tris.append(gpu_tris)
            whole_route_rem_tris.append(rem_tris)
            whole_route_total_tris.append(gpu_tris + rem_tris)
        else:
            unsampled_tail_frames += 1
            whole_route_gpu_tris.append(0.0)
            whole_route_rem_tris.append(float(raw_prims))
            whole_route_total_tris.append(float(raw_prims))

    stock_tris_main = statistics.mean(stock_data["primitives_visible_samples"])
    apex_gpu_tris_main = statistics.mean(whole_route_gpu_tris)
    stock_remainder_tris_main = statistics.mean(whole_route_rem_tris)
    total_apex_rendered_tris_main = statistics.mean(whole_route_total_tris)
    tri_reduction_ratio = stock_tris_main / max(1.0, total_apex_rendered_tris_main)
    scene_fps_ratio = stock_t["mean_ms"] / max(0.05, apex_t["mean_ms"])
    stock_rendered_mtris_s = (stock_tris_main / max(0.05, stock_t["mean_ms"])) / 1000.0
    apex_rendered_mtris_s = (total_apex_rendered_tris_main / max(0.05, apex_t["mean_ms"])) / 1000.0

    stock_vram_peak_mib = max(stock_data["video_mem_used_samples"]) / (1024.0 * 1024.0)
    apex_vram_peak_mib = max(apex_data["video_mem_used_samples"]) / (1024.0 * 1024.0)
    last_gpu = all_gpu_stats[-1]
    apex_slab_mib = max(r.get("vram_slab_bytes", 0) for r in all_tels) / (1024.0 * 1024.0)
    apex_trans_mib = max(r.get("vram_transient_bytes", 0) for r in all_tels) / (1024.0 * 1024.0)
    apex_gpu_footprint_peak_mib = max(
        (r.get("vram_slab_bytes", 0) + r.get("vram_transient_bytes", 0)) for r in all_tels
    ) / (1024.0 * 1024.0)
    vram_overhead_mib = apex_vram_peak_mib - stock_vram_peak_mib

    print(
        f"  STOCK Forward+: mean_draw_calls={stock_dc_total:.1f} (vis={stock_dc_vis:.1f}, sh={stock_dc_sh:.1f}), "
        f"mean_tris_vis={stock_tris_main:.0f} ({stock_rendered_mtris_s:.1f} Mtris/s), frame={stock_t}, vram_peak={stock_vram_peak_mib:.1f} MiB",
        flush=True,
    )
    print(
        f"  OPT-IN Apex:    mean_draw_calls={apex_dc_total:.1f} (vis={apex_dc_vis:.1f}, sh={apex_dc_sh:.1f}), "
        f"apex_coverage={apex_coverage_ratio:.1%} ({len(active_apex_drawn_frames)}/{total_measured_frames}, fallback={len(fallback_only_drawn_frames)}), "
        f"exact_gpu_frames={len(gpu_by_drawn)}/{total_measured_frames} ({exact_gpu_join_ratio:.1%}, tail_charged_raw={unsampled_tail_frames}), "
        f"whole_route_tris_vis={apex_gpu_tris_main:.0f} + stock_rem={stock_remainder_tris_main:.0f} = {total_apex_rendered_tris_main:.0f} ({apex_rendered_mtris_s:.1f} Mtris/s) "
        f"(lod_cull={last_gpu['gpu_culled_lod_main']}, fru_cull={last_gpu['gpu_culled_frustum_main']}, cone_cull={last_gpu['gpu_culled_cone_main']}, ovf_tot={max_overflow_total}), "
        f"frame={apex_t}, vram_peak={apex_vram_peak_mib:.1f} MiB (peak_slabs={apex_slab_mib:.1f} MiB, peak_trans={apex_trans_mib:.1f} MiB, peak_apex={apex_gpu_footprint_peak_mib:.1f} MiB, overhead={vram_overhead_mib:+.1f} MiB)",
        flush=True,
    )
    print(
        f"  RATIOS: draw_call_reduction={dc_reduction:.2f}x, whole_route_triangle_reduction={tri_reduction_ratio:.2f}x, "
        f"equivalent_scene_fps_ratio={scene_fps_ratio:.2f}x",
        flush=True,
    )

    assert dc_reduction >= 3.0, f"Draw-call reduction {dc_reduction:.2f}x < 3.0x gate!"
    assert tri_reduction_ratio >= 3.0, f"Whole-route honest triangle reduction {tri_reduction_ratio:.2f}x < 3.0x gate!"
    assert max_overflow_total == 0 and max_overflow_main == 0 and max_overflow_shadow == 0, (
        f"Apex had non-zero overflow across frames! total={max_overflow_total}, main={max_overflow_main}, shadow={max_overflow_shadow}"
    )
    assert not timed or apex_t["mean_ms"] <= stock_t["mean_ms"] * 1.05 + 0.15, (
        f"Apex mean frame time regressed vs stock! apex={apex_t}, stock={stock_t}"
    )
    assert not timed or apex_t["p95_ms"] <= stock_t["p95_ms"] * 1.10 + 0.25, (
        f"Apex p95 frame time regressed vs stock! apex={apex_t}, stock={stock_t}"
    )
    assert not timed or apex_t["worst_1s_mean_ms"] <= stock_t["worst_1s_mean_ms"] * 1.10 + 0.25, (
        f"Apex worst-1s mean frame time regressed vs stock! apex={apex_t}, stock={stock_t}"
    )
    assert apex_gpu_footprint_peak_mib <= 140.0, (
        f"Peak Apex slab+transient GPU footprint across all frames {apex_gpu_footprint_peak_mib:.1f} MiB exceeded 140 MiB bound!"
    )
    assert vram_overhead_mib <= 160.0, (
        f"Apex VRAM peak overhead {vram_overhead_mib:.1f} MiB exceeded strict 160 MiB ceiling!"
    )
    print(f"  PASS: >= 3x draw-call reduction, >= 3x zero-estimation whole-route triangle reduction (>= 95% exact GPU frames), {'matched-route frame-rate/p95/worst-1s parity' if timed else 'frame times NOT judged'}, compact peak VRAM, 0 overflow!", flush=True)


def run_syncval_gpu(
    editor: pathlib.Path,
    proj: pathlib.Path,
    work: pathlib.Path,
    label: str,
    *,
    icd_path: pathlib.Path,
    require_device_substr: str,
    mode: str,
) -> str:
    assert icd_path.is_file(), f"{label}: Vulkan ICD manifest missing: {icd_path}"
    ev_path = work / f"syncval_{label}.jsonl"
    env = layers_env(clean_env())
    env["VK_DRIVER_FILES"] = str(icd_path)
    env["FLINTWAKE_APEX"] = "1"
    # NO FLINTWAKE_APEX_MIN_TRIS override: validate default threshold!
    env["FW_PHASE4_BENCH_MODE"] = mode

    lock_path = intel_chip.LOCK if "intel" in require_device_substr.lower() else GPU_LOCK
    with exclusive_card(lock_path):
        with ev_path.open("w") as ef:
            cmd = [
                str(editor),
                "--path", str(proj),
                "--display-driver", "offscreen",
                "--audio-driver", "Dummy",
                "--verbose",
                "--gpu-validation=sync",
                f"--error-fd={ef.fileno()}",
            ]
            r = subprocess.run(
                cmd,
                env=env,
                text=True,
                capture_output=True,
                pass_fds=(ef.fileno(),),
                timeout=180,
            )

    combined = r.stdout + "\n" + r.stderr
    assert r.returncode == 0, f"{label}: failed rc={r.returncode}\n{combined[-3000:]}"
    dev_idx, dev_name = parse_active_vulkan_device(combined, label)
    assert require_device_substr.lower() in dev_name.lower(), (
        f"{label}: expected active Vulkan device containing '{require_device_substr}', got Device #{dev_idx}: '{dev_name}'"
    )
    recs = parse_jsonl(ev_path, strict=True)
    assert_clean_syncval(recs, label)
    tels = [x for x in recs if x.get("type") == "apex_telemetry" and x.get("indirect_draws_main", 0) > 0]
    assert tels, f"{label}: Apex did not execute main indirect draws under syncval!"
    last = tels[-1]
    assert last.get("indirect_draws_shadow", 0) > 0, f"{label}: Apex did not execute shadow indirect draws!"
    assert max(x.get("gpu_overflow_total", 0) for x in tels) == 0, f"{label}: non-zero overflow under syncval!"
    print(
        f"  PASS {label} (Device #{dev_idx}: {dev_name}): 0 sync hazards, 0 vk errors, "
        f"indirect_main={last['indirect_draws_main']}, indirect_shadow={last['indirect_draws_shadow']}, "
        f"gpu_vis_main={last.get('gpu_visible_main', 0)}, ovf_tot=0",
        flush=True,
    )
    return dev_name


def test_dual_vendor_syncval_and_mutation(editor: pathlib.Path) -> None:
    print("[4-6 & 4-7] Running --gpu-validation=sync (NVIDIA RTX 4060, then Intel ANV) + mutation/shutdown race...", flush=True)
    work = QA_DIR / "syncval"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    write_dense_outcrop_stress_project(proj, dense=False, taa=True, disable_lod=False, animate_mm=True)

    # 1) Negative-control canary confirms syncval catches real hazards.
    canary_ev = work / "canary.jsonl"
    with exclusive_card(GPU_LOCK):
        with canary_ev.open("w") as cf:
            env_c = layers_env(clean_env())
            env_c["VK_DRIVER_FILES"] = str(NVIDIA_ICD)
            canary = subprocess.run(
                [
                    str(editor), "--path", str(proj),
                    "--display-driver", "offscreen", "--audio-driver", "Dummy",
                    "--gpu-validation=sync", "--flintwake-syncval-canary",
                    f"--error-fd={cf.fileno()}", "--quit-after", "2",
                ],
                env=env_c,
                text=True,
                capture_output=True,
                pass_fds=(cf.fileno(),),
                timeout=60,
            )
    assert canary.returncode == 0, canary.stdout[-2000:] + canary.stderr[-2000:]
    can_recs = parse_jsonl(canary_ev, strict=True)
    assert any(
        r.get("type") == "vk_validation" and r.get("is_sync_hazard") is True and "SYNC-HAZARD-READ-AFTER-WRITE" in str(r.get("message_id_name", ""))
        for r in can_recs
    ), f"Syncval negative canary failed to trigger! recs={can_recs[:10]}"
    print("  PASS syncval negative-control canary fired SYNC-HAZARD-READ-AFTER-WRITE", flush=True)

    # 2) NVIDIA RTX 4060 full Apex pass + 4-cascade shadows + 3 MultiMeshes + TAA
    nv_dev = run_syncval_gpu(
        editor, proj, work, "rtx4060_apex",
        icd_path=NVIDIA_ICD, require_device_substr="RTX 4060", mode="syncval_run",
    )

    # 3) Intel Mesa ANV full Apex pass + 4-cascade shadows + 3 MultiMeshes + TAA
    if not intel_chip.skipped("4-6 on Intel ANV"):
        intel_dev = run_syncval_gpu(
            editor, proj, work, "intel_anv_apex",
            icd_path=intel_chip.DRIVER, require_device_substr="Intel", mode="syncval_run",
        )
        assert nv_dev != intel_dev, f"Dual-vendor syncval did not exercise two distinct GPUs: {nv_dev!r} == {intel_dev!r}"

    # 4) Dynamic mesh mutation (mesh_surface_update_vertex_region) & free/recreate lifetime stress under syncval!
    run_syncval_gpu(
        editor, proj, work, "rtx4060_mutate",
        icd_path=NVIDIA_ICD, require_device_substr="RTX 4060", mode="mutate_stress",
    )

    # 5) Early-shutdown-during-ingestion race test (quit on frames 2..5 while WorkerThreadPool DAG builds are actively running!)
    proj_dense = work / "proj_dense_shutdown"
    write_dense_outcrop_stress_project(proj_dense, dense=True, taa=False, disable_lod=False)
    saw_active_pending = False
    saw_active_building = False
    for quit_frame in (2, 3, 4, 5):
        sd_ev = work / f"early_shutdown_f{quit_frame}.jsonl"
        with exclusive_card(GPU_LOCK):
            with sd_ev.open("w") as sf:
                env_s = clean_env()
                env_s["VK_DRIVER_FILES"] = str(NVIDIA_ICD)
                env_s["FLINTWAKE_APEX"] = "1"
                r = subprocess.run(
                    [
                        str(editor), "--path", str(proj_dense),
                        "--display-driver", "offscreen", "--audio-driver", "Dummy",
                        f"--error-fd={sf.fileno()}", "--quit-after", str(quit_frame),
                    ],
                    env=env_s,
                    text=True,
                    capture_output=True,
                    pass_fds=(sf.fileno(),),
                    timeout=60,
                )
        assert r.returncode == 0, f"Early shutdown during ingestion (quit-after {quit_frame}) crashed (rc={r.returncode}):\n{r.stderr[-2000:]}"
        sd_recs = parse_jsonl(sd_ev, strict=True)
        assert_clean_run_summary(sd_recs, f"early_shutdown_f{quit_frame}")
        tels = [rec for rec in sd_recs if rec.get("type") == "apex_telemetry"]
        if tels:
            last_sd_tel = tels[-1]
            if last_sd_tel.get("pending_surfaces", 0) > 0:
                saw_active_pending = True
            if last_sd_tel.get("building_surfaces", 0) > 0 or last_sd_tel.get("active_workers", 0) > 0:
                saw_active_building = True
    assert saw_active_pending and saw_active_building, (
        f"Early-shutdown test did not observe active DAG builds on the final frame right before exit! "
        f"pending={saw_active_pending}, building={saw_active_building}"
    )
    print("  PASS early-shutdown-during-ingestion race test (quit on frames 2..5 with active DAG workers at exit, 0 deadlocks, 0 crashes)", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=["all", "hashes", "rd_async", "parity", "benchmark", "syncval"], default="all")
    args = parser.parse_args()

    editor = find_editor_bin().resolve()
    QA_DIR.mkdir(parents=True, exist_ok=True)

    if args.only in ("all", "hashes"):
        test_api_hashes_and_cleanroom(editor)
    if args.only in ("all", "rd_async"):
        test_rd_async_readback_staging_flush(editor)
    if args.only in ("all", "parity"):
        test_default_off_and_visual_parity(editor)
    if args.only in ("all", "benchmark"):
        test_dense_benchmark(editor)
    if args.only in ("all", "syncval"):
        test_dual_vendor_syncval_and_mutation(editor)

    print("PHASE4_APEX_VERIFY_PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
