#!/usr/bin/env python3
"""Live RTX 4060 & security verification suite for Flintwake Outer-Loop C++/MCP deliverables.

Proves on real RTX 4060 with `--gpu-validation=sync` (`DISPLAY`/`WAYLAND_DISPLAY` unset,
holding `/var/tmp/godot-gpu.lock`, `0` sync hazards, `0` unexpected errors):
  1. ClassDB hash preservation (`CORE=3328341454`, `EDITOR=4127424438`), `23/23` MCP tools,
     `<= 3,000` schema tokens, and `template_release` zero-bridge isolation (if built).
  2. Built-in `--isolated-xdg <dir>` CLI flag (fail-closed validation, spaces/relative paths,
     `--` sentinel, zero writes to real `~/.cache/godot` or `~/.config/godot`).
  3. MCP #22 `orbit_sweep`: ring >16 views (`20` views bypassing LRU cap), explicit `poses`
     (incl. zenith pose), contact sheet + `manifest.json` + live `diag_viewports`, camera
     restoration (`FLIP == 0.0`), LRU retention, and path/symlink traversal rejection.
  4. MCP #23 `asset_reload`: warm `< 200 ms` hot-reload of `.gdshader`, `.gdshaderinc`,
     `.png`, and `.glb` (incl. reload #2) with live pixel change (`FLIP > 0.03`), broken
     shader AND broken `.gdshaderinc` detection (`render_valid=false` + `shader_errors`
     without poisoning subsequent valid reload), and path/symlink/`.gltf`/`.glb`/`DATA:`
     URI escape rejection.
"""
from __future__ import annotations

import fcntl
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

QA_DIR = pathlib.Path("/var/tmp/flintwake-qa/outer-loop-cpp")
EXPECTED_CORE_HASH = "3328341454"
EXPECTED_EDITOR_HASH = "4127424438"


def write_solid_png(path: pathlib.Path, width: int, height: int, rgba: tuple[int, int, int, int]) -> None:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    row = bytes(rgba) * width
    raw = b"".join(b"\x00" + row for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    path.write_bytes(b"".join([
        b"\x89PNG\r\n\x1a\n",
        chunk(b"IHDR", ihdr),
        chunk(b"IDAT", zlib.compress(raw, 6)),
        chunk(b"IEND", b""),
    ]))


def write_box_glb(path: pathlib.Path, half_extent: float, color_rgba: tuple[float, float, float, float], offset_x: float = 0.0) -> None:
    """Emit a minimal valid glTF 2.0 binary (.glb) axis-aligned box with normals & PBR color."""
    h = half_extent
    # 6 faces * 4 verts = 24 verts, 36 indices
    faces = [
        ((0, 0, 1), [(-h, -h, h), (h, -h, h), (h, h, h), (-h, h, h)]),
        ((0, 0, -1), [(h, -h, -h), (-h, -h, -h), (-h, h, -h), (h, h, -h)]),
        ((1, 0, 0), [(h, -h, h), (h, -h, -h), (h, h, -h), (h, h, h)]),
        ((-1, 0, 0), [(-h, -h, -h), (-h, -h, h), (-h, h, h), (-h, h, -h)]),
        ((0, 1, 0), [(-h, h, h), (h, h, h), (h, h, -h), (-h, h, -h)]),
        ((0, -1, 0), [(-h, -h, -h), (h, -h, -h), (h, -h, h), (-h, -h, h)]),
    ]
    positions: list[float] = []
    normals: list[float] = []
    indices: list[int] = []
    for fi, (n, verts) in enumerate(faces):
        base = fi * 4
        for vx, vy, vz in verts:
            positions.extend([vx + offset_x, vy, vz])
            normals.extend(n)
        indices.extend([base, base + 1, base + 2, base, base + 2, base + 3])

    pos_bytes = struct.pack(f"<{len(positions)}f", *positions)
    nrm_bytes = struct.pack(f"<{len(normals)}f", *normals)
    idx_bytes = struct.pack(f"<{len(indices)}H", *indices)

    def pad4(b: bytes, fill: bytes = b"\x00") -> bytes:
        rem = len(b) % 4
        return b if rem == 0 else b + fill * (4 - rem)

    pos_off = 0
    nrm_off = len(pos_bytes)
    idx_off = nrm_off + len(nrm_bytes)
    bin_chunk = pad4(pos_bytes + nrm_bytes + idx_bytes)

    gltf = {
        "asset": {"version": "2.0", "generator": "flintwake-test-outer-cpp"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"name": "TestBox", "mesh": 0}],
        "materials": [{
            "name": "BoxMat",
            "pbrMetallicRoughness": {
                "baseColorFactor": list(color_rgba),
                "metallicFactor": 0.0,
                "roughnessFactor": 0.5,
            },
        }],
        "meshes": [{
            "name": "BoxMesh",
            "primitives": [{"attributes": {"POSITION": 0, "NORMAL": 1}, "indices": 2, "material": 0}],
        }],
        "buffers": [{"byteLength": len(bin_chunk)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": pos_off, "byteLength": len(pos_bytes), "target": 34962},
            {"buffer": 0, "byteOffset": nrm_off, "byteLength": len(nrm_bytes), "target": 34962},
            {"buffer": 0, "byteOffset": idx_off, "byteLength": len(idx_bytes), "target": 34963},
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": 24,
                "type": "VEC3",
                "min": [-h + offset_x, -h, -h],
                "max": [h + offset_x, h, h],
            },
            {"bufferView": 1, "componentType": 5126, "count": 24, "type": "VEC3"},
            {"bufferView": 2, "componentType": 5123, "count": 36, "type": "SCALAR"},
        ],
    }
    json_chunk = pad4(json.dumps(gltf, separators=(",", ":")).encode("utf-8"), b" ")
    total_len = 12 + 8 + len(json_chunk) + 8 + len(bin_chunk)
    out = bytearray()
    out += struct.pack("<III", 0x46546C67, 2, total_len)
    out += struct.pack("<II", len(json_chunk), 0x4E4F534A)
    out += json_chunk
    out += struct.pack("<II", len(bin_chunk), 0x004E4942)
    out += bin_chunk
    path.write_bytes(bytes(out))


def snapshot_tree(root: pathlib.Path) -> dict[str, tuple[int, int]]:
    if not root.exists():
        return {}
    snap: dict[str, tuple[int, int]] = {}
    for p in root.rglob("*"):
        try:
            if p.is_file():
                st = p.stat()
                snap[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns)
        except OSError:
            continue
    return snap


def check_schema_and_hashes(editor: pathlib.Path) -> None:
    env = clean_env()
    r = subprocess.run([str(editor), "--quiet", "--dump-mcp-schema"], env=env, text=True, capture_output=True, check=False, timeout=30)
    assert r.returncode == 0, f"--dump-mcp-schema failed: {r.stderr}"
    raw = r.stdout.strip()
    data = json.loads(raw)
    tools = data["tools"]
    names = {t["name"] for t in tools}
    assert len(tools) == 23, f"expected 23 MCP tools, got {len(tools)}: {sorted(names)}"
    assert "orbit_sweep" in names and "asset_reload" in names
    est_tokens = math.ceil(len(raw.encode("utf-8")) / 3.5)
    assert est_tokens <= 3000, f"MCP schema exceeds 3000 tokens: {est_tokens} ({len(raw.encode('utf-8'))} bytes)"

    skills_tmp = QA_DIR / "skills_check"
    if skills_tmp.exists():
        shutil.rmtree(skills_tmp)
    skills_tmp.mkdir(parents=True)
    r2 = subprocess.run([str(editor), "--quiet", "--dump-skills", str(skills_tmp)], env=env, text=True, capture_output=True, check=False, timeout=30)
    assert r2.returncode == 0, f"--dump-skills failed: {r2.stderr}"
    summary = json.loads((skills_tmp / "classdb_summary.json").read_text())
    assert summary["core_api_hash"] == EXPECTED_CORE_HASH, f"CORE hash drift: {summary['core_api_hash']}"
    assert summary["editor_api_hash"] == EXPECTED_EDITOR_HASH, f"EDITOR hash drift: {summary['editor_api_hash']}"
    assert summary["mcp_tool_count"] == 23
    print(f"[PASS] schema/hashes: 23/23 tools, ~{est_tokens}/3000 tokens ({len(raw.encode('utf-8'))} B), CORE={EXPECTED_CORE_HASH}, EDITOR={EXPECTED_EDITOR_HASH}")


def check_template_release_isolation(allow_skip: bool = False) -> None:
    rel_bins = sorted((ROOT / "bin").glob("godot.linuxbsd.template_release.x86_64.llvm.mono"))
    if not rel_bins:
        if allow_skip:
            print("[SKIP] template_release binary not built yet (--allow-skip)")
            return
        raise AssertionError("template_release binary missing (build ./tools/flintwake/build.sh template_release or pass --allow-skip)")
    rel = rel_bins[0]
    # Freshness check: editor, template_release, and profile must be newer than modified C++ sources.
    common_srcs = (
        "core/templates/safe_list.h",
        "platform/linuxbsd/godot_linuxbsd.cpp",
        "main/main.cpp",
        "servers/audio/audio_server.h",
        "servers/audio/audio_server.cpp",
        "servers/rendering/shader_preprocessor.h",
        "servers/rendering/shader_preprocessor.cpp",
        "scene/3d/mesh_instance_3d.h",
        "scene/3d/mesh_instance_3d.cpp",
        "scene/resources/image_texture.cpp",
    )
    rel_mtime = rel.stat().st_mtime
    for src_rel in common_srcs:
        assert rel_mtime >= (ROOT / src_rel).stat().st_mtime, f"stale template_release binary older than {src_rel}"
    editor_bin = find_editor_bin()
    ed_mtime = editor_bin.stat().st_mtime
    for src_rel in common_srcs:
        assert ed_mtime >= (ROOT / src_rel).stat().st_mtime, f"stale editor binary older than {src_rel}"
    for ab_src in (ROOT / "modules" / "agent_bridge").glob("*.[ch]*"):
        assert ed_mtime >= ab_src.stat().st_mtime, f"stale editor binary older than {ab_src.relative_to(ROOT)}"
    for gltf_src in (ROOT / "modules" / "gltf").rglob("*.[ch]*"):
        assert ed_mtime >= gltf_src.stat().st_mtime, f"stale editor binary older than {gltf_src.relative_to(ROOT)}"
    prof_bins = sorted((ROOT / "bin").glob("godot.linuxbsd.template_release.x86_64.llvm.profile.mono"))
    if not prof_bins:
        if not allow_skip:
            raise AssertionError("template_release_profile binary missing (build ./tools/flintwake/build.sh template_release_profile or pass --allow-skip)")
    else:
        prof = prof_bins[0]
        prof_mtime = prof.stat().st_mtime
        for ab_src in (ROOT / "modules" / "agent_bridge").glob("*.[ch]*"):
            assert prof_mtime >= ab_src.stat().st_mtime, f"stale template_release_profile binary older than {ab_src.relative_to(ROOT)}"
        for src_rel in common_srcs:
            assert prof_mtime >= (ROOT / src_rel).stat().st_mtime, f"stale template_release_profile older than {src_rel}"
        r_prof = subprocess.run([str(prof), "--quiet", "--dump-mcp-schema"], env=clean_env(), text=True, capture_output=True, check=False, timeout=30)
        assert r_prof.returncode == 0 and len(json.loads(r_prof.stdout.strip())["tools"]) == 23, f"profile --dump-mcp-schema failed: {r_prof.stderr}"
    nm = subprocess.run(["nm", "-C", str(rel)], text=True, capture_output=True, check=False, timeout=60)
    has_syms = nm.returncode == 0 and "no symbols" not in (nm.stdout + nm.stderr).lower() and len(nm.stdout.strip()) > 0
    forbidden_all = (
        "AgentBridge",
        "AgentOrbitSweep",
        "AgentAssetReload",
        "AgentRenderProbe",
        "diag_viewports",
        "RELEASE_PROFILE",
        "orbit_sweep",
        "asset_reload",
    )
    if has_syms:
        for forbidden in forbidden_all:
            assert forbidden not in nm.stdout, f"forbidden symbol {forbidden!r} leaked into template_release!"
    raw = rel.read_bytes()
    for forbidden in forbidden_all:
        assert forbidden.encode("ascii") not in raw, f"forbidden marker {forbidden!r} found in template_release raw bytes!"

    # Also verify template_release rejects --mcp-socket, accepts --isolated-xdg, and fails closed on missing arg.
    env = clean_env()
    bad_mcp = subprocess.run([str(rel), "--mcp-socket", "/var/tmp/unused_fw.sock"], env=env, text=True, capture_output=True, check=False, timeout=15)
    assert bad_mcp.returncode != 0, "template_release should reject --mcp-socket"
    bad_mcp_txt = (bad_mcp.stdout + bad_mcp.stderr).lower()
    assert "mcp-socket" in bad_mcp_txt or "agent" in bad_mcp_txt or "editor" in bad_mcp_txt, f"unexpected --mcp-socket error message: {bad_mcp_txt}"
    bad = subprocess.run([str(rel), "--isolated-xdg"], env=env, text=True, capture_output=True, check=False, timeout=15)
    assert bad.returncode != 0, "template_release should fail on missing --isolated-xdg arg"
    iso_dir = QA_DIR / "rel_iso xdg"
    if iso_dir.exists():
        shutil.rmtree(iso_dir)
    ok = subprocess.run([str(rel), "--isolated-xdg", str(iso_dir), "--help"], env=env, text=True, capture_output=True, check=False, timeout=15)
    assert ok.returncode == 0, f"template_release --isolated-xdg --help failed: {ok.stderr}"
    for sub in ("config", "data", "cache"):
        assert (iso_dir / sub).is_dir(), f"missing {iso_dir / sub}"
    mode_note = "nm+raw-bytes" if has_syms else "stripped; raw-bytes 0/8"
    print(f"[PASS] template_release isolation ({mode_note}): 0/8 forbidden markers, rejects --mcp-socket, --isolated-xdg OK")


def check_isolated_xdg_cli_and_live(editor: pathlib.Path) -> None:
    env = clean_env()
    # Fail-closed argument validation (incl. single-dash flag after missing arg)
    for bad_args in (
        ["--isolated-xdg"],
        ["--isolated-xdg", ""],
        ["--isolated-xdg="],
        ["--isolated-xdg", "--headless"],
        ["--isolated-xdg", "-h"],
        ["--isolated-xdg", str(QA_DIR / "dup_a"), "--isolated-xdg", str(QA_DIR / "dup_b"), "--help"],
    ):
        r = subprocess.run([str(editor), *bad_args], env=env, text=True, capture_output=True, check=False, timeout=15)
        assert r.returncode != 0, f"expected failure for {bad_args}, got rc=0"

    # Relative path & spaces
    rel_base = QA_DIR / "xdg_rel_cwd"
    if rel_base.exists():
        shutil.rmtree(rel_base)
    rel_base.mkdir(parents=True)
    r_rel = subprocess.run(
        [str(editor), "--isolated-xdg", "sub dir with spaces", "--help"],
        cwd=str(rel_base), env=env, text=True, capture_output=True, check=False, timeout=15,
    )
    assert r_rel.returncode == 0 and "--isolated-xdg" in r_rel.stdout, f"relative/spaces --isolated-xdg --help failed: {r_rel.stderr}"
    for sub in ("config", "data", "cache"):
        assert (rel_base / "sub dir with spaces" / sub).is_dir()

    # -- and ++ sentinels must stop scanning so trailing --isolated-xdg is NOT consumed as an engine dir
    for sentinel in ("--", "++"):
        sent_dir = QA_DIR / f"sentinel_{'dd' if sentinel == '--' else 'pp'}"
        if sent_dir.exists():
            shutil.rmtree(sent_dir)
        r_sent = subprocess.run([str(editor), "--help", sentinel, "--isolated-xdg", str(sent_dir)], env=env, text=True, capture_output=True, check=False, timeout=15)
        assert r_sent.returncode == 0 and not sent_dir.exists(), f"{sentinel} sentinel failed to stop --isolated-xdg scanning!"

    # Planted symlink <dir>/cache -> outside must fail closed!
    sym_xdg = QA_DIR / "sym_xdg"
    if sym_xdg.exists():
        shutil.rmtree(sym_xdg)
    (sym_xdg / "config").mkdir(parents=True)
    (sym_xdg / "data").mkdir(parents=True)
    outside_cache = QA_DIR / "sym_outside_cache"
    outside_cache.mkdir(parents=True, exist_ok=True)
    os.symlink(outside_cache, sym_xdg / "cache")
    r_sym = subprocess.run([str(editor), "--isolated-xdg", str(sym_xdg), "--help"], env=env, text=True, capture_output=True, check=False, timeout=15)
    assert r_sym.returncode != 0, "expected symlink <dir>/cache to be rejected!"

    # Live regular file target must fail closed
    blocker = QA_DIR / "not_a_dir"
    blocker.write_text("file")
    r_blk = subprocess.run([str(editor), "--isolated-xdg", str(blocker), "--help"], env=env, text=True, capture_output=True, check=False, timeout=15)
    assert r_blk.returncode != 0

    # Live RTX 4060 check: zero writes to real ~/.cache/godot, ~/.config/godot, and ~/.local/share/godot
    real_cache = pathlib.Path.home() / ".cache" / "godot"
    real_config = pathlib.Path.home() / ".config" / "godot"
    real_data = pathlib.Path.home() / ".local" / "share" / "godot"
    before_cache = snapshot_tree(real_cache)
    before_config = snapshot_tree(real_config)
    before_data = snapshot_tree(real_data)

    iso_live = QA_DIR / "live_xdg"
    if iso_live.exists():
        shutil.rmtree(iso_live)
    proj = QA_DIR / "proj_xdg"
    if proj.exists():
        shutil.rmtree(proj)
    proj.mkdir(parents=True)
    (proj / "project.godot").write_text(
        "config_version=5\n[application]\nconfig/name=\"XdgTest\"\nrun/main_scene=\"res://main.tscn\"\n"
        "[display]\nwindow/size/viewport_width=320\nwindow/size/viewport_height=180\n"
    )
    (proj / "main.tscn").write_text(
        "[gd_scene format=3]\n[node name=\"Root\" type=\"Node3D\"]\n"
        "[node name=\"Cam\" type=\"Camera3D\" parent=\".\"]\ntransform = Transform3D(1,0,0,0,1,0,0,0,1,0,0,4)\n"
        "[node name=\"Mesh\" type=\"MeshInstance3D\" parent=\".\"]\n"
    )

    live_env = layers_env(clean_env())
    # Explicitly strip XDG_* so we prove --isolated-xdg alone redirects everything!
    for k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        live_env.pop(k, None)

    ev_path = QA_DIR / "xdg_events.jsonl"
    ev_fd = os.open(ev_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        r_live = subprocess.run(
            [
                str(editor),
                "--isolated-xdg", str(iso_live),
                "--path", str(proj),
                "--display-driver", "offscreen",
                "--audio-driver", "Dummy",
                "--gpu-validation=sync",
                "--quit-after", "3",
                f"--error-fd={ev_fd}",
            ],
            env=live_env,
            pass_fds=(ev_fd,),
            text=True,
            capture_output=True,
            check=False,
            timeout=60,
        )
    finally:
        os.close(ev_fd)
    assert r_live.returncode == 0, f"live --isolated-xdg failed (rc={r_live.returncode}):\n{r_live.stderr}\n{r_live.stdout}"
    assert_clean_syncval_log(ev_path, "isolated_xdg")
    live_log = r_live.stdout + "\n" + r_live.stderr
    assert re.search(r"Using Device[^\n]*RTX 4060", live_log), f"expected RTX 4060 on Using Device line:\n{live_log}"
    for marker in ("SYNC-HAZARD", "VUID-", "VALIDATION ERROR"):
        assert marker not in live_log, f"Vulkan validation issue ({marker}) in isolated_xdg log:\n{live_log}"

    after_cache = snapshot_tree(real_cache)
    after_config = snapshot_tree(real_config)
    after_data = snapshot_tree(real_data)
    assert after_cache == before_cache, f"real ~/.cache/godot was touched! diff keys: {set(after_cache.items()) ^ set(before_cache.items())}"
    assert after_config == before_config, f"real ~/.config/godot was touched! diff keys: {set(after_config.items()) ^ set(before_config.items())}"
    assert after_data == before_data, f"real ~/.local/share/godot was touched! diff keys: {set(after_data.items()) ^ set(before_data.items())}"
    assert (iso_live / "cache").is_dir() and (iso_live / "data").is_dir() and (iso_live / "config").is_dir()
    iso_files = list(iso_live.rglob("*"))
    assert any(p.is_file() for p in iso_files), f"expected Godot cache/data files inside {iso_live}"
    print(f"[PASS] --isolated-xdg live RTX 4060: 0 real ~/.cache|config|local/share/godot mutations, {sum(1 for p in iso_files if p.is_file())} files isolated inside {iso_live}")


def setup_scene_project(proj: pathlib.Path) -> None:
    if proj.exists():
        shutil.rmtree(proj)
    proj.mkdir(parents=True)

    write_solid_png(proj / "tex.png", 64, 64, (0, 220, 255, 255))
    write_solid_png(proj / "ctex_test.png", 64, 64, (140, 40, 220, 255))
    write_solid_png(proj / "alpha_swap.png", 16, 16, (0, 0, 0, 0))
    write_box_glb(proj / "prop.glb", 0.5, (0.95, 0.25, 0.85, 1.0), offset_x=0.0)

    (proj / "tint_inc.gdshaderinc").write_text(
        "vec3 get_tint() { return vec3(0.9, 0.1, 0.1); }\n"
    )
    (proj / "tint.gdshader").write_text(
        "shader_type spatial;\n"
        "#include \"res://tint_inc.gdshaderinc\"\n"
        "void fragment() {\n"
        "    ALBEDO = get_tint();\n"
        "    ROUGHNESS = 0.4;\n"
        "}\n"
    )
    (proj / "rel_inc.gdshaderinc").write_text(
        "vec3 get_rel_tint() { return vec3(0.2, 0.6, 0.9); }\n"
    )
    (proj / "sub").mkdir(parents=True, exist_ok=True)
    (proj / "sub" / "rel_mat.gdshader").write_text(
        "shader_type spatial;\n"
        "#include \"../rel_inc.gdshaderinc\"\n"
        "void fragment() {\n"
        "    ALBEDO = get_rel_tint();\n"
        "    ROUGHNESS = 0.5;\n"
        "}\n"
    )
    (proj / "cyc_inc.gdshaderinc").write_text(
        "#include \"res://cyc_inc.gdshaderinc\"\n"
    )
    (proj / "bad_missing_inc.gdshaderinc").write_text(
        "#include \"res://no_such_include_xyz.gdshaderinc\"\n"
    )
    (proj / "bad_header_jpeg.jpg").write_bytes(b"\xFF\xD8\xFF\xDA\x00\x02\xFF\xD9")
    (proj / "bad_exr_dw.exr").write_bytes(struct.pack("<II", 20000630, 2) + b"\x00")
    # Valid EXR header with dataWindow + chlist containing only 'A' (must be rejected pre-decode before tinyexr crash).
    _ch_a = b"A\x00" + struct.pack("<IBBBBii", 2, 0, 0, 0, 0, 1, 1) + b"\x00"
    _exr_a = (
        struct.pack("<II", 20000630, 2)
        + b"dataWindow\x00box2i\x00" + struct.pack("<Iiiii", 16, 0, 0, 1, 1)
        + b"channels\x00chlist\x00" + struct.pack("<I", len(_ch_a)) + _ch_a
        + b"\x00"
    )
    (proj / "bad_exr_a_only.exr").write_bytes(_exr_a)
    (proj / "bad_glb_v1.glb").write_bytes(struct.pack("<IIIII", 0x46546C67, 1, 20, 0, 0x4E4F534A))
    (proj / "ext.bin ").write_bytes(b"\x00" * 16)
    (proj / "bad_ws_uri.gltf").write_text(json.dumps({
        "asset": {"version": "2.0"},
        "buffers": [{"uri": "ext.bin ", "byteLength": 16}],
    }))
    (proj / "authored_stub.gd").write_text("extends Node3D\n@export var keep_tag: String = \"intact\"\n")
    (proj / "consumed_once_probe.gd").write_text(
        "extends Node\n"
        "@export var sample_now: bool = false\n"
        "@export var center_r: float = -1.0\n"
        "@export var center_g: float = -1.0\n"
        "@export var center_b: float = -1.0\n"
        "@export var center_a: float = -1.0\n"
        "@export var sample_seq: int = 0\n"
        "var target_svp: SubViewport = null\n"
        "func _process(_delta: float) -> void:\n"
        "    if not sample_now or target_svp == null:\n"
        "        return\n"
        "    sample_now = false\n"
        "    var tex := target_svp.get_texture()\n"
        "    if tex == null:\n"
        "        return\n"
        "    var img := tex.get_image()\n"
        "    if img == null or img.is_empty():\n"
        "        return\n"
        "    var c := img.get_pixel(img.get_width() / 2, img.get_height() / 2)\n"
        "    center_r = c.r\n"
        "    center_g = c.g\n"
        "    center_b = c.b\n"
        "    center_a = c.a\n"
        "    sample_seq += 1\n"
    )
    (proj / "opaque_probe.gd").write_text(
        "extends Node\n"
        "@export var initial_opaque: bool = true\n"
        "@export var live_opaque: bool = false\n"
        "@export var cb_fired: bool = false\n"
        "@export var cb_opaque: bool = false\n"
        "@export var same_tex_id: bool = false\n"
        "@export var btn_hover_w: int = 0\n"
        "@export var btn_hover_h: int = 0\n"
        "@export var btn_hover_swapped: bool = false\n"
        "@export var glb_aabb_x: float = 0.0\n"
        "var tex_btn: TextureButton = null\n"
        "var alpha_spr: Sprite2D = null\n"
        "var initial_tex_id: int = 0\n"
        "var initial_hover_id: int = 0\n"
        "func _on_alpha_changed() -> void:\n"
        "    if not cb_fired:\n"
        "        cb_opaque = (alpha_spr != null and alpha_spr.texture != null and alpha_spr.is_pixel_opaque(Vector2(1.0, 1.0)))\n"
        "    cb_fired = true\n"
        "    if alpha_spr != null and alpha_spr.texture != null:\n"
        "        same_tex_id = (alpha_spr.texture.get_instance_id() == initial_tex_id)\n"
        "func _refresh() -> void:\n"
        "    if alpha_spr != null and alpha_spr.texture != null:\n"
        "        live_opaque = alpha_spr.is_pixel_opaque(Vector2(1.0, 1.0))\n"
        "        same_tex_id = (alpha_spr.texture.get_instance_id() == initial_tex_id)\n"
        "    if tex_btn != null and tex_btn.texture_hover != null:\n"
        "        btn_hover_w = tex_btn.texture_hover.get_width()\n"
        "        btn_hover_h = tex_btn.texture_hover.get_height()\n"
        "        btn_hover_swapped = (tex_btn.texture_hover.get_instance_id() != initial_hover_id)\n"
        "    var tb := get_node_or_null(\"/root/Root/AuthoredGlb/TestBox\") as MeshInstance3D\n"
        "    if tb != null and tb.mesh != null:\n"
        "        glb_aabb_x = tb.mesh.get_aabb().size.x\n"
        "func _process(_delta: float) -> void:\n"
        "    _refresh()\n"
    )

    # Also emit a subdir .gltf referencing sibling .bin + .png (tests single get_base_dir() fix).
    sub_gltf_bin = struct.pack("<9f3H", 0.0, 0.0, 0.0, 0.8, 0.0, 0.0, 0.0, 0.8, 0.0, 0, 1, 2)
    sub_gltf_bin += b"\x00" * ((4 - (len(sub_gltf_bin) % 4)) % 4)
    (proj / "sub" / "ext_prop.bin").write_bytes(sub_gltf_bin)
    write_solid_png(proj / "sub" / "ext_tex.png", 16, 16, (20, 220, 120, 255))
    (proj / "sub" / "ext_prop.gltf").write_text(json.dumps({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"name": "ExtTri", "mesh": 0}],
        "materials": [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}],
        "textures": [{"source": 0}],
        "images": [{"uri": "ext_tex.png"}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1, "material": 0}]}],
        "buffers": [{"uri": "ext_prop.bin", "byteLength": len(sub_gltf_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": 36, "target": 34962},
            {"buffer": 0, "byteOffset": 36, "byteLength": 6, "target": 34963},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3", "min": [0, 0, 0], "max": [0.8, 0.8, 0]},
            {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"},
        ],
    }))

    (proj / "project.godot").write_text(
        "config_version=5\n\n"
        "[application]\n"
        "config/name=\"OuterLoopCppVerify\"\n"
        "run/main_scene=\"res://main.tscn\"\n"
        "config/features=PackedStringArray(\"4.8\", \"Forward Plus\")\n\n"
        "[display]\n"
        "window/size/viewport_width=640\n"
        "window/size/viewport_height=360\n"
        "window/stretch/mode=\"disabled\"\n\n"
        "[rendering]\n"
        "renderer/rendering_method=\"forward_plus\"\n"
        "environment/defaults/default_clear_color=Color(0.08, 0.10, 0.14, 1.0)\n"
    )

    # Pure runtime loader script (zero editor import dependency needed for ImageTexture + GLTFDocument)
    # attaches res://tex.png (ImageTexture w/ path set), res://tint.gdshader (ShaderMaterial), and res://prop.glb!
    (proj / "setup.gd").write_text(
        "extends Node3D\n"
        "func _ready() -> void:\n"
        "    var sh: Shader = Shader.new()\n"
        "    sh.take_over_path(\"res://tint.gdshader\")\n"
        "    sh.code = FileAccess.get_file_as_string(\"res://tint.gdshader\")\n"
        "    var sm := ShaderMaterial.new()\n"
        "    sm.shader = sh\n"
        "    var q := MeshInstance3D.new()\n"
        "    q.name = \"ShaderBox\"\n"
        "    var bm := BoxMesh.new()\n"
        "    bm.size = Vector3(1.35, 1.35, 1.35)\n"
        "    q.mesh = bm\n"
        "    q.material_override = sm\n"
        "    q.position = Vector3(-1.8, 0.85, 0.0)\n"
        "    add_child(q)\n"
        "    q.owner = self\n\n"
        "    var img := Image.load_from_file(ProjectSettings.globalize_path(\"res://tex.png\"))\n"
        "    var it := ImageTexture.create_from_image(img)\n"
        "    it.take_over_path(\"res://tex.png\")\n"
        "    var tmat := StandardMaterial3D.new()\n"
        "    tmat.albedo_texture = it\n"
        "    tmat.roughness = 0.6\n"
        "    var tbox := MeshInstance3D.new()\n"
        "    tbox.name = \"TexBox\"\n"
        "    var bm2 := BoxMesh.new()\n"
        "    bm2.size = Vector3(1.35, 1.35, 1.35)\n"
        "    tbox.mesh = bm2\n"
        "    tbox.material_override = tmat\n"
        "    tbox.position = Vector3(0.0, 0.85, 0.0)\n"
        "    add_child(tbox)\n"
        "    tbox.owner = self\n\n"
        "    var doc := GLTFDocument.new()\n"
        "    var st := GLTFState.new()\n"
        "    var gerr := doc.append_from_file(ProjectSettings.globalize_path(\"res://prop.glb\"), st)\n"
        "    if gerr == OK:\n"
        "        var prop := doc.generate_scene(st)\n"
        "        prop.name = \"GlbProp\"\n"
        "        prop.scene_file_path = \"res://prop.glb\"\n"
        "        prop.position = Vector3(1.8, 0.85, 0.0)\n"
        "        add_child(prop)\n"
        "        prop.owner = self\n\n"
        "    var doc_a := GLTFDocument.new()\n"
        "    var st_a := GLTFState.new()\n"
        "    if doc_a.append_from_file(ProjectSettings.globalize_path(\"res://prop.glb\"), st_a) == OK:\n"
        "        var aprop := doc_a.generate_scene(st_a)\n"
        "        aprop.name = \"AuthoredGlb\"\n"
        "        aprop.scene_file_path = \"res://prop.glb\"\n"
        "        aprop.position = Vector3(1.8, -0.85, 0.0)\n"
        "        aprop.set_script(load(\"res://authored_stub.gd\"))\n"
        "        aprop.add_to_group(\"authored_grp\")\n"
        "        var extra := MeshInstance3D.new()\n"
        "        extra.name = \"LocalCube\"\n"
        "        extra.mesh = BoxMesh.new()\n"
        "        extra.position = Vector3(0.9, 0.0, 0.0)\n"
        "        aprop.add_child(extra)\n"
        "        add_child(aprop)\n"
        "        aprop.owner = self\n"
        "        extra.owner = self\n\n"
        "    if ResourceLoader.exists(\"res://ctex_test.png\"):\n"
        "        var ctex := load(\"res://ctex_test.png\") as Texture2D\n"
        "        if ctex != null:\n"
        "            var cmat := StandardMaterial3D.new()\n"
        "            cmat.albedo_texture = ctex\n"
        "            var cbox := MeshInstance3D.new()\n"
        "            cbox.name = \"CtexBox\"\n"
        "            var cbm := BoxMesh.new()\n"
        "            cbm.size = Vector3(1.35, 1.35, 1.35)\n"
        "            cbox.mesh = cbm\n"
        "            cbox.material_override = cmat\n"
        "            cbox.position = Vector3(0.0, -0.85, 0.0)\n"
        "            add_child(cbox)\n"
        "            cbox.owner = self\n\n"
        "    var rsh := Shader.new()\n"
        "    rsh.take_over_path(\"res://sub/rel_mat.gdshader\")\n"
        "    rsh.code = FileAccess.get_file_as_string(\"res://sub/rel_mat.gdshader\")\n"
        "    var rsm := ShaderMaterial.new()\n"
        "    rsm.shader = rsh\n"
        "    var rbox := MeshInstance3D.new()\n"
        "    rbox.name = \"RelShaderBox\"\n"
        "    var rbm := BoxMesh.new()\n"
        "    rbm.size = Vector3(1.35, 1.35, 1.35)\n"
        "    rbox.mesh = rbm\n"
        "    rbox.material_override = rsm\n"
        "    rbox.position = Vector3(-1.8, -0.85, 0.0)\n"
        "    add_child(rbox)\n"
        "    rbox.owner = self\n\n"
        "    var aimg := Image.load_from_file(ProjectSettings.globalize_path(\"res://alpha_swap.png\"))\n"
        "    var ait := ImageTexture.create_from_image(aimg)\n"
        "    ait.take_over_path(\"res://alpha_swap.png\")\n"
        "    var abtn := TextureButton.new()\n"
        "    abtn.name = \"AlphaBtn\"\n"
        "    abtn.texture_normal = ait\n"
        "    abtn.visible = false\n"
        "    var init_hover_id := 0\n"
        "    if ResourceLoader.exists(\"res://ctex_test.png\"):\n"
        "        var htex := load(\"res://ctex_test.png\") as Texture2D\n"
        "        if htex != null:\n"
        "            abtn.texture_hover = htex\n"
        "            init_hover_id = htex.get_instance_id()\n"
        "    add_child(abtn)\n"
        "    abtn.owner = self\n"
        "    var aspr := Sprite2D.new()\n"
        "    aspr.name = \"AlphaSprite\"\n"
        "    aspr.centered = false\n"
        "    aspr.texture = ait\n"
        "    aspr.visible = false\n"
        "    add_child(aspr)\n"
        "    aspr.owner = self\n"
        "    var pnode := Node.new()\n"
        "    pnode.name = \"OpaqueProbe\"\n"
        "    pnode.set_script(load(\"res://opaque_probe.gd\"))\n"
        "    pnode.tex_btn = abtn\n"
        "    pnode.alpha_spr = aspr\n"
        "    pnode.initial_tex_id = ait.get_instance_id()\n"
        "    pnode.initial_hover_id = init_hover_id\n"
        "    pnode.initial_opaque = aspr.is_pixel_opaque(Vector2(1.0, 1.0))\n"
        "    ait.changed.connect(pnode._on_alpha_changed)\n"
        "    add_child(pnode)\n"
        "    pnode.owner = self\n"
        "    pnode._refresh()\n\n"
        "    var pop_win := Window.new()\n"
        "    pop_win.name = \"PopupWin\"\n"
        "    pop_win.visible = false\n"
        "    add_child(pop_win)\n"
        "    pop_win.owner = self\n\n"
        "    var no3d_svp := SubViewport.new()\n"
        "    no3d_svp.name = \"No3DSVP\"\n"
        "    no3d_svp.size = Vector2i(64, 64)\n"
        "    no3d_svp.disable_3d = true\n"
        "    no3d_svp.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "    add_child(no3d_svp)\n"
        "    no3d_svp.owner = self\n\n"
        "    var dis_svp := SubViewport.new()\n"
        "    dis_svp.name = \"DisabledSVP\"\n"
        "    dis_svp.size = Vector2i(64, 64)\n"
        "    dis_svp.render_target_update_mode = SubViewport.UPDATE_DISABLED\n"
        "    add_child(dis_svp)\n"
        "    dis_svp.owner = self\n\n"
        "    var once_svp := SubViewport.new()\n"
        "    once_svp.name = \"OnceSVP\"\n"
        "    once_svp.size = Vector2i(96, 96)\n"
        "    once_svp.own_world_3d = true\n"
        "    once_svp.render_target_update_mode = SubViewport.UPDATE_ONCE\n"
        "    once_svp.render_target_clear_mode = SubViewport.CLEAR_MODE_ONCE\n"
        "    var o_env := WorldEnvironment.new()\n"
        "    var oe := Environment.new()\n"
        "    oe.background_mode = Environment.BG_COLOR\n"
        "    oe.background_color = Color(0.05, 0.05, 0.08)\n"
        "    oe.ambient_light_source = Environment.AMBIENT_SOURCE_COLOR\n"
        "    oe.ambient_light_color = Color(1, 1, 1)\n"
        "    oe.ambient_light_energy = 1.0\n"
        "    o_env.environment = oe\n"
        "    once_svp.add_child(o_env)\n"
        "    var o_green := MeshInstance3D.new()\n"
        "    o_green.name = \"GreenBox\"\n"
        "    var og_bm := BoxMesh.new()\n"
        "    og_bm.size = Vector3(1.5, 1.5, 1.5)\n"
        "    var og_mat := StandardMaterial3D.new()\n"
        "    og_mat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED\n"
        "    og_mat.albedo_color = Color(0, 1, 0)\n"
        "    o_green.mesh = og_bm\n"
        "    o_green.material_override = og_mat\n"
        "    once_svp.add_child(o_green)\n"
        "    var o_red := MeshInstance3D.new()\n"
        "    o_red.name = \"RedBox\"\n"
        "    var or_bm := BoxMesh.new()\n"
        "    or_bm.size = Vector3(1.5, 1.5, 1.5)\n"
        "    var or_mat := StandardMaterial3D.new()\n"
        "    or_mat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED\n"
        "    or_mat.albedo_color = Color(1, 0, 0)\n"
        "    o_red.mesh = or_bm\n"
        "    o_red.material_override = or_mat\n"
        "    o_red.position = Vector3(6.0, 0.0, 0.0)\n"
        "    once_svp.add_child(o_red)\n"
        "    var o_cam := Camera3D.new()\n"
        "    o_cam.name = \"OnceCam\"\n"
        "    o_cam.position = Vector3(0.0, 0.0, 3.0)\n"
        "    o_cam.current = true\n"
        "    once_svp.add_child(o_cam)\n"
        "    add_child(once_svp)\n"
        "    once_svp.owner = self\n"
        "    o_env.owner = self\n"
        "    o_green.owner = self\n"
        "    o_red.owner = self\n"
        "    o_cam.owner = self\n\n"
        "    var co_svp := SubViewport.new()\n"
        "    co_svp.name = \"ConsumedOnceSVP\"\n"
        "    co_svp.size = Vector2i(64, 64)\n"
        "    co_svp.own_world_3d = true\n"
        "    co_svp.transparent_bg = true\n"
        "    co_svp.render_target_update_mode = SubViewport.UPDATE_ALWAYS\n"
        "    co_svp.render_target_clear_mode = SubViewport.CLEAR_MODE_ONCE\n"
        "    var co_env := WorldEnvironment.new()\n"
        "    var coe := Environment.new()\n"
        "    coe.tonemap_mode = Environment.TONE_MAPPER_LINEAR\n"
        "    coe.background_mode = Environment.BG_CANVAS\n"
        "    coe.ambient_light_source = Environment.AMBIENT_SOURCE_COLOR\n"
        "    coe.ambient_light_color = Color(1, 1, 1)\n"
        "    coe.ambient_light_energy = 1.0\n"
        "    co_env.environment = coe\n"
        "    co_svp.add_child(co_env)\n"
        "    var co_green := MeshInstance3D.new()\n"
        "    co_green.name = \"GreenBox\"\n"
        "    co_green.mesh = og_bm\n"
        "    co_green.material_override = og_mat\n"
        "    co_svp.add_child(co_green)\n"
        "    var co_red := MeshInstance3D.new()\n"
        "    co_red.name = \"RedBox\"\n"
        "    co_red.mesh = or_bm\n"
        "    co_red.material_override = or_mat\n"
        "    co_red.position = Vector3(6.0, 0.0, 0.0)\n"
        "    co_svp.add_child(co_red)\n"
        "    var co_cam := Camera3D.new()\n"
        "    co_cam.name = \"OnceCam\"\n"
        "    co_cam.position = Vector3(0.0, 0.0, 3.0)\n"
        "    co_cam.current = true\n"
        "    co_svp.add_child(co_cam)\n"
        "    var co_probe := Node.new()\n"
        "    co_probe.name = \"ConsumedOnceProbe\"\n"
        "    co_probe.set_script(load(\"res://consumed_once_probe.gd\"))\n"
        "    co_probe.target_svp = co_svp\n"
        "    add_child(co_svp)\n"
        "    add_child(co_probe)\n"
        "    co_svp.owner = self\n"
        "    co_env.owner = self\n"
        "    co_green.owner = self\n"
        "    co_red.owner = self\n"
        "    co_cam.owner = self\n"
        "    co_probe.owner = self\n"
    )

    (proj / "main.tscn").write_text(
        "[gd_scene load_steps=2 format=3]\n"
        "[ext_resource type=\"Script\" path=\"res://setup.gd\" id=\"1\"]\n"
        "[node name=\"Root\" type=\"Node3D\"]\n"
        "script = ExtResource(\"1\")\n\n"
        "[node name=\"Cam\" type=\"Camera3D\" parent=\".\"]\n"
        "transform = Transform3D(1,0,0,0,0.996195,0.087156,0,-0.087156,0.996195,0,0.4,4.8)\n"
        "current = true\n"
        "fov = 58.0\n\n"
        "[node name=\"Sun\" type=\"DirectionalLight3D\" parent=\".\"]\n"
        "transform = Transform3D(0.866025,-0.25,0.433013,0,0.866025,0.5,-0.5,-0.433013,0.75,0,5,0)\n"
        "light_energy = 1.6\n"
    )


def run_mcp_tests(editor: pathlib.Path) -> None:
    work = QA_DIR / "mcp_work"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    setup_scene_project(proj)

    # Create external escape targets outside res:// and journal/user://
    outside = work / "outside"
    outside.mkdir()
    (outside / "evil.gdshader").write_text("shader_type spatial; void fragment(){ ALBEDO = vec3(1,0,0); }\n")
    (outside / "evil.bin").write_bytes(b"\x00" * 64)
    os.symlink(outside / "evil.gdshader", proj / "sym_shader.gdshader")
    sym_dir = proj / "sym_dir"
    os.symlink(outside, sym_dir)

    # Bad .gltf / .glb URIs (incl. DATA: case-bypass, leading-space data:, and binary .glb JSON chunk URI!)
    (proj / "bad_rel.gltf").write_text(json.dumps({
        "asset": {"version": "2.0"},
        "buffers": [{"uri": "../outside/evil.bin", "byteLength": 64}],
    }))
    (proj / "bad_pct.gltf").write_text(json.dumps({
        "asset": {"version": "2.0"},
        "buffers": [{"uri": "%2e%2e/outside/evil.bin", "byteLength": 64}],
    }))
    (proj / "bad_sym.gltf").write_text(json.dumps({
        "asset": {"version": "2.0"},
        "buffers": [{"uri": "sym_dir/evil.bin", "byteLength": 64}],
    }))
    (proj / "bad_DATA.gltf").write_text(json.dumps({
        "asset": {"version": "2.0"},
        "images": [{"uri": "DATA:/../../outside/evil.bin"}],
    }))
    (proj / "bad_space_data.gltf").write_text(json.dumps({
        "asset": {"version": "2.0"},
        "images": [{"uri": " data:image/png;base64,AAAA"}],
    }))
    bad_glb_json = json.dumps({
        "asset": {"version": "2.0"},
        "buffers": [{"uri": "../outside/evil.bin", "byteLength": 64}],
    }, separators=(",", ":")).encode("utf-8")
    pad_len = (4 - (len(bad_glb_json) % 4)) % 4
    bad_glb_json += b" " * pad_len
    (proj / "bad_ext_uri.glb").write_bytes(
        struct.pack("<III", 0x46546C67, 2, 12 + 8 + len(bad_glb_json))
        + struct.pack("<II", len(bad_glb_json), 0x4E4F534A)
        + bad_glb_json
    )
    # Trailing bytes after GLB declared total_len (must reject 4 GiB BIN header differential)
    trailing_ok_json = json.dumps({"asset": {"version": "2.0"}}, separators=(",", ":")).encode("utf-8")
    trailing_ok_json += b" " * ((4 - (len(trailing_ok_json) % 4)) % 4)
    (proj / "bad_trailing.glb").write_bytes(
        struct.pack("<III", 0x46546C67, 2, 12 + 8 + len(trailing_ok_json))
        + struct.pack("<II", len(trailing_ok_json), 0x4E4F534A)
        + trailing_ok_json
        + struct.pack("<II", 0xFFFF0000, 0x004E4942)
    )
    # Root .gltf parent-escape decoy test: decoy.bin exists ONLY in work/ (parent of proj/)
    (work / "decoy.bin").write_bytes(b"\x00" * 64)
    (proj / "root_decoy.gltf").write_text(json.dumps({
        "asset": {"version": "2.0"},
        "buffers": [{"uri": "decoy.bin", "byteLength": 64}],
    }))

    sock_dir = work / "sock"
    sock_dir.mkdir()
    os.chmod(sock_dir, 0o700)
    sock_path = sock_dir / "mcp.sock"
    journal_dir = work / "journal"
    iso_dir = work / "xdg"

    # Pre-import proj headless (isolated XDG) so ctex_test.png loads as a real CompressedTexture2D!
    imp_res = subprocess.run(
        [str(editor), "--isolated-xdg", str(iso_dir), "--headless", "--path", str(proj), "--import"],
        env=clean_env(), text=True, capture_output=True, check=False, timeout=60,
    )
    assert imp_res.returncode == 0, f"headless import failed:\n{imp_res.stderr}\n{imp_res.stdout}"
    assert any((proj / ".godot" / "imported").glob("ctex_test.png-*.ctex")), "expected imported .ctex for ctex_test.png"

    ev_path = work / "events.jsonl"
    stdout_path = work / "stdout.log"
    stderr_path = work / "stderr.log"

    ev_fd = os.open(ev_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    out_f = open(stdout_path, "w")
    err_f = open(stderr_path, "w")
    proc = subprocess.Popen(
        [
            str(editor),
            "--isolated-xdg", str(iso_dir),
            "--path", str(proj),
            "--display-driver", "offscreen",
            "--audio-driver", "Dummy",
            "--rendering-method", "forward_plus",
            "--gpu-validation=sync",
            "--sim-clock",
            "--mcp-paused",
            f"--mcp-socket={sock_path}",
            f"--agent-journal={journal_dir}",
            f"--error-fd={ev_fd}",
        ],
        env=layers_env(clean_env()),
        pass_fds=(ev_fd,),
        stdout=out_f,
        stderr=err_f,
        text=True,
    )
    os.close(ev_fd)

    client: FlintwakeMcpClient | None = None
    try:
        wait_for_socket(sock_path, proc, timeout=30.0)
        client = FlintwakeMcpClient(str(sock_path), timeout=30.0)
        client.connect()

        # Verify 23/23 tools live over socket
        tlist = client.request("tools/list", {})
        assert len(tlist["tools"]) == 23

        call_ok(client, "step_frames", {"count": 2})

        # Baseline capture (must survive >16-view orbit_sweep in LRU!)
        base_cap = call_ok(client, "capture_frame", {"step": 1, "name": "baseline.png"})
        base_id = base_cap["artifact_id"]
        assert base_cap["render_valid"] is True

        # --- ORBIT SWEEP #22 ---
        # Prepare symlink escape traps in journal captures/ and user://
        cap_sym = journal_dir / "captures" / "sym_escape"
        os.symlink(outside, cap_sym)
        user_root = iso_dir / "data" / "godot" / "app_userdata" / "OuterLoopCppVerify"
        user_root.mkdir(parents=True, exist_ok=True)
        os.symlink(outside, user_root / "sym_user_escape")

        # Security rejections
        for bad_dir in ("../escape", "/tmp/evil", "res://evil", "user://../escape", "a/b", "sym_escape", "user://sym_user_escape"):
            payload, is_err, _ = client.call_tool("orbit_sweep", {"dir": bad_dir, "count": 2})
            assert is_err, f"orbit_sweep should reject dir={bad_dir!r}, got {payload}"

        # 20-view ring sweep (elevations=[10, 35], count=10 -> > 16 MAX_CAPTURE_ARTIFACTS LRU cap!)
        sweep_res = call_ok(client, "orbit_sweep", {
            "center": [0, 0, 0],
            "radius": 5.2,
            "elevations": [10, 35],
            "count": 10,
            "fov": 55,
            "dir": "ring20",
            "tile_width": 200,
        })
        assert sweep_res["view_count"] == 20, sweep_res
        assert sweep_res["render_valid"] is True
        assert sweep_res["shader_error_count"] == 0
        sdir = pathlib.Path(sweep_res["dir"])
        manifest = json.loads((sdir / "manifest.json").read_text())
        assert manifest["view_count"] == 20
        assert len(manifest["views"]) == 20
        assert "diag_viewports" in manifest and manifest["diag_viewports"].get("viewport_count", 0) >= 1
        sw = manifest["contact_sheet_width"]
        sh = manifest["contact_sheet_height"]
        cs_w, cs_h, _ = read_png_rgba8(sdir / "contact_sheet.png")
        assert (cs_w, cs_h) == (sw, sh)
        hashes = set()
        for v in manifest["views"]:
            vp = sdir / v["file"]
            assert vp.is_file(), f"missing per-view PNG {vp}"
            tr = v["tile_rect"]
            assert 0 <= tr["x"] and 0 <= tr["y"] and tr["x"] + tr["w"] <= sw and tr["y"] + tr["h"] <= sh
            hashes.add(v["pixel_sha256"])
        assert len(hashes) >= 15, f"expected distinct orbit views, got only {len(hashes)} unique hashes"

        # Verify baseline artifact survived 20-view sweep in LRU cache!
        lru_check = call_ok(client, "visual_diff", {"ref": base_id, "test": base_id})
        assert lru_check["mean_flip"] == 0.0

        # Explicit poses mode incl. zenith straight-down + user:// subdir confinement
        poses_res = call_ok(client, "orbit_sweep", {
            "poses": [
                {"name": "front", "pos": [0, 0.5, 5.0], "look_at": [0, 0, 0], "fov": 50},
                {"name": "zenith", "pos": [0, 6.0, 0], "look_at": [0, 0, 0], "fov": 50},
            ],
            "dir": "user://sweeps/explicit_2",
            "tile_width": 160,
        })
        assert poses_res["view_count"] == 2
        assert (pathlib.Path(poses_res["dir"]) / "00_front.png").is_file()
        assert (pathlib.Path(poses_res["dir"]) / "01_zenith.png").is_file()

        # Verify reusing non-empty sweep dir is rejected (no mixed manifest/frame generations)
        dup_sweep, dup_err, _ = client.call_tool("orbit_sweep", {"dir": "ring20", "count": 2})
        assert dup_err, f"expected non-empty sweep dir reuse to fail: {dup_sweep}"

        # Real post-draw failure (drew_any == true): empty read-only dir passes emptiness check,
        # renders view 0 from a shifted pose, then fails write_bytes_in_pinned_dir with EACCES!
        ro_sweep_dir = journal_dir / "captures" / "post_draw_ro"
        ro_sweep_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(ro_sweep_dir, 0o500)
        try:
            ro_res, ro_err, _ = client.call_tool("orbit_sweep", {
                "poses": [{"name": "shift", "pos": [-4.0, -3.0, 2.0], "look_at": [0, 0, 0], "fov": 70}],
                "dir": "post_draw_ro",
            })
            ro_msg = str(ro_res).lower()
            assert ro_err and "failed creating temp output file" in ro_msg and "errno=13" in ro_msg, f"expected post-draw EACCES failure text: {ro_res}"
        finally:
            os.chmod(ro_sweep_dir, 0o700)
        # Unreadable 0300 non-empty sweep dir must fail closed (list_dir_begin() error check!)
        dir_0300 = journal_dir / "captures" / "unreadable_0300"
        dir_0300.mkdir(parents=True, exist_ok=True)
        (dir_0300 / "stale.png").write_bytes(b"stale")
        os.chmod(dir_0300, 0o300)
        try:
            r03, err03, _ = client.call_tool("orbit_sweep", {"dir": "unreadable_0300", "count": 2})
            assert err03 and "cannot enumerate" in str(r03).lower(), f"expected 0300 unreadable non-empty sweep dir 'cannot enumerate' failure: {r03}"
        finally:
            os.chmod(dir_0300, 0o700)
        after_err_cap = call_ok(client, "capture_frame", {"step": 0, "save_png": False})
        err_restore_diff = call_ok(client, "visual_diff", {"ref": base_id, "test": after_err_cap["artifact_id"]})
        assert err_restore_diff["mean_flip"] == 0.0, f"step=0 framebuffer corrupted after post-draw error: {err_restore_diff}"

        # Verify original active camera was cleanly restored (FLIP == 0.0)!
        after_sweep_cap = call_ok(client, "capture_frame", {"step": 1, "name": "after_sweep.png"})
        restore_diff = call_ok(client, "visual_diff", {"ref": base_id, "test": after_sweep_cap["artifact_id"]})
        assert restore_diff["mean_flip"] == 0.0, f"camera restore drifted! FLIP={restore_diff}"
        print(f"[PASS] orbit_sweep: 20 views (>16 LRU), contact sheet {sw}x{sh}, {len(hashes)} unique hashes, explicit+zenith+user://, reuse rejected, camera+step=0 restore FLIP=0.0, security rejections OK ({sweep_res['elapsed_ms']:.1f}ms)")

        # Viewport guard & SubViewport UPDATE_ONCE / CLEAR_MODE_ONCE preservation checks
        for bad_vp, bad_sub in (
            ("/root/Root/PopupWin", "subviewport"),
            ("/root/Root/No3DSVP", "disable_3d"),
            ("/root/Root/DisabledSVP", "update_disabled"),
        ):
            vp_res, vp_err, _ = client.call_tool("orbit_sweep", {
                "viewport": bad_vp,
                "dir": f"bad_vp_{pathlib.Path(bad_vp).name}",
                "count": 2,
            })
            assert vp_err and bad_sub in str(vp_res).lower(), f"orbit_sweep should reject viewport={bad_vp!r} ({bad_sub}), got {vp_res}"

        # Valid SubViewport UPDATE_ONCE + CLEAR_MODE_ONCE sweep + post-draw error cleanup
        svp_res = call_ok(client, "orbit_sweep", {
            "viewport": "/root/Root/OnceSVP",
            "dir": "svp_once",
            "tile_width": 64,
            "poses": [
                {"name": "green", "pos": [0.0, 0.0, 3.0], "look_at": [0.0, 0.0, 0.0], "fov": 50.0},
                {"name": "red", "pos": [6.0, 0.0, 3.0], "look_at": [6.0, 0.0, 0.0], "fov": 50.0},
            ],
        })
        assert svp_res["view_count"] == 2 and svp_res["viewport"] == "/root/Root/OnceSVP", svp_res
        svp_hashes = {v["pixel_sha256"] for v in svp_res["views"]}
        assert len(svp_hashes) == 2, svp_res
        svp_dir = pathlib.Path(svp_res["dir"])
        gw, gh, gpx = read_png_rgba8(svp_dir / svp_res["views"][0]["file"])
        rw, rh, rpx = read_png_rgba8(svp_dir / svp_res["views"][1]["file"])
        gc = gpx[((gh // 2) * gw + (gw // 2)) * 4 : ((gh // 2) * gw + (gw // 2)) * 4 + 3]
        rc = rpx[((rh // 2) * rw + (rw // 2)) * 4 : ((rh // 2) * rw + (rw // 2)) * 4 + 3]
        assert gc[1] > 180 and gc[0] < 80, f"OnceSVP view 0 expected green, got {list(gc)}"
        assert rc[0] > 180 and rc[1] < 80, f"OnceSVP view 1 expected red, got {list(rc)}"

        ro_svp_dir = journal_dir / "captures" / "svp_post_draw_ro"
        ro_svp_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(ro_svp_dir, 0o500)
        try:
            ro_svp_res, ro_svp_err, _ = client.call_tool("orbit_sweep", {
                "viewport": "/root/Root/OnceSVP",
                "poses": [{"name": "shift", "pos": [6.0, 0.0, 3.0], "look_at": [6.0, 0.0, 0.0], "fov": 50.0}],
                "dir": "svp_post_draw_ro",
            })
            assert ro_svp_err and "errno=13" in str(ro_svp_res).lower(), ro_svp_res
        finally:
            os.chmod(ro_svp_dir, 0o700)

        once_info = call_ok(client, "node_inspect", {"path": "/root/Root/OnceSVP", "include_defaults": True})
        assert once_info["properties"]["render_target_update_mode"] == 1, once_info
        assert once_info["properties"]["render_target_clear_mode"] == 2, once_info
        once_tree = call_ok(client, "scene_tree", {"root_path": "/root/Root/OnceSVP", "max_depth": 3})
        assert "__flintwake_orbit_sweep_cam" not in json.dumps(once_tree), once_tree
        after_svp_root = call_ok(client, "capture_frame", {"step": 0, "save_png": False})
        svp_root_diff = call_ok(client, "visual_diff", {"ref": base_id, "test": after_svp_root["artifact_id"]})
        assert svp_root_diff["mean_flip"] == 0.0, f"SubViewport orbit_sweep disturbed root framebuffer: {svp_root_diff}"
        print("[PASS] orbit_sweep viewport guards: PopupWin/disable_3d/UPDATE_DISABLED rejected, OnceSVP preserved UPDATE_ONCE+CLEAR_MODE_ONCE, 0 leaked temp cameras, root untouched")

        # Regression: consumed CLEAR_MODE_ONCE SubViewport must NOT have RS VIEWPORT_CLEAR_ONLY_NEXT_FRAME
        # re-armed by orbit_sweep restore (node clear_mode stays CLEAR_MODE_ONCE while RS is CLEAR_NEVER).
        def sample_consumed_center(prev_seq: int) -> dict:
            call_ok(client, "node_set", {"path": "/root/Root/ConsumedOnceProbe", "set": {"sample_now": True}})
            call_ok(client, "step_frames", {"count": 1})
            props = call_ok(client, "node_inspect", {"path": "/root/Root/ConsumedOnceProbe", "include_defaults": True})["properties"]
            assert props["sample_seq"] > prev_seq, f"ConsumedOnceProbe did not sample: {props}"
            return props

        call_ok(client, "step_frames", {"count": 2})
        co0 = sample_consumed_center(0)
        assert co0["center_g"] > 0.8 and co0["center_a"] > 0.8, f"ConsumedOnceSVP initial frame expected opaque green, got {co0}"
        co_sweep = call_ok(client, "orbit_sweep", {
            "viewport": "/root/Root/ConsumedOnceSVP",
            "dir": "svp_consumed_once",
            "tile_width": 64,
            "poses": [
                {"name": "green", "pos": [0.0, 0.0, 3.0], "look_at": [0.0, 0.0, 0.0], "fov": 50.0},
                {"name": "red", "pos": [6.0, 0.0, 3.0], "look_at": [6.0, 0.0, 0.0], "fov": 50.0},
            ],
        })
        assert co_sweep["view_count"] == 2 and len({v["pixel_sha256"] for v in co_sweep["views"]}) == 2, co_sweep
        # Hide GreenBox and step frames: BG_CANVAS preserves render_target when RS clear_mode is
        # VIEWPORT_CLEAR_NEVER; if orbit_sweep re-armed CLEAR_MODE_ONCE, render_target clears to transparent (0,0,0,0).
        call_ok(client, "node_set", {"path": "/root/Root/ConsumedOnceSVP/GreenBox", "set": {"visible": False}})
        call_ok(client, "step_frames", {"count": 2})
        co1 = sample_consumed_center(co0["sample_seq"])
        assert co1["center_g"] > 0.8 and co1["center_a"] > 0.8, f"orbit_sweep re-armed consumed CLEAR_MODE_ONCE (cleared green): {co1}"
        # Positive control: explicitly re-arming CLEAR_MODE_ONCE on the node clears hidden green box to transparent.
        call_ok(client, "node_set", {"path": "/root/Root/ConsumedOnceSVP", "set": {"render_target_clear_mode": 2}})
        call_ok(client, "step_frames", {"count": 2})
        co2 = sample_consumed_center(co1["sample_seq"])
        assert co2["center_g"] < 0.2 and co2["center_a"] < 0.2, f"explicit CLEAR_MODE_ONCE re-arm did not clear to transparent: {co2}"
        print("[PASS] orbit_sweep consumed CLEAR_MODE_ONCE regression: RS CLEAR_NEVER preserved (green persisted), explicit re-arm cleared")

        # --- ASSET RELOAD #23 ---
        # Security rejections (must NOT reload any escaped file)
        for bad_path in (
            "../outside/evil.gdshader",
            "/etc/passwd",
            "user://x.png",
            "res://sym_shader.gdshader",
            "res://sym_dir/evil.gdshader",
            "res://bad_rel.gltf",
            "res://bad_pct.gltf",
            "res://bad_sym.gltf",
            "res://bad_DATA.gltf",
            "res://bad_space_data.gltf",
            "res://bad_ext_uri.glb",
            "res://bad_trailing.glb",
            "res://root_decoy.gltf",
            "res://cyc_inc.gdshaderinc",
            "res://bad_missing_inc.gdshaderinc",
            "res://bad_header_jpeg.jpg",
            "res://bad_exr_dw.exr",
            "res://bad_ws_uri.gltf",
        ):
            rbad = call_ok(client, "asset_reload", {"paths": [bad_path]})
            assert rbad["reloaded"] == [], f"asset_reload should not reload {bad_path!r}: {rbad}"
            assert len(rbad["failed"]) == 1, f"asset_reload should fail {bad_path!r}: {rbad}"

        # Verify exact failure reason substrings for Round-4/5 negative checks.
        for bad_path, expected_substr in (
            ("res://bad_glb_v1.glb", "version 1"),
            ("res://bad_header_jpeg.jpg", "SOF"),
            ("res://bad_exr_dw.exr", "dataWindow"),
            ("res://bad_exr_a_only.exr", "channel combination"),
            ("res://bad_ws_uri.gltf", "whitespace"),
        ):
            rr = call_ok(client, "asset_reload", {"paths": [bad_path]})
            assert rr["reloaded"] == [] and len(rr["failed"]) == 1 and expected_substr in rr["failed"][0]["error"], (bad_path, expected_substr, rr)

        # 0. Valid subdir .gltf referencing sibling .bin + .png (proves single get_base_dir() fix)
        sub_gltf_res = call_ok(client, "asset_reload", {"paths": ["res://sub/ext_prop.gltf"]})
        assert sub_gltf_res["reloaded"] == ["res://sub/ext_prop.gltf"] and sub_gltf_res["failed"] == [] and sub_gltf_res["render_valid"] is True, sub_gltf_res

        # 1. Hot-reload .gdshader (red -> bright green)
        prev_id = after_sweep_cap["artifact_id"]
        (proj / "tint.gdshader").write_text(
            "shader_type spatial;\n"
            "#include \"res://tint_inc.gdshaderinc\"\n"
            "void fragment() {\n"
            "    ALBEDO = vec3(0.05, 0.95, 0.15);\n"
            "    ROUGHNESS = 0.4;\n"
            "}\n"
        )
        sh_res = call_ok(client, "asset_reload", {"paths": ["res://tint.gdshader"]})
        assert sh_res["reloaded"] == ["res://tint.gdshader"], sh_res
        assert sh_res["failed"] == [] and sh_res["shader_errors"] == [] and sh_res["render_valid"] is True, sh_res
        assert sh_res["mutated"] is True and sh_res["scene_revision"] > after_sweep_cap["scene_revision"], sh_res
        sh_cap = call_ok(client, "capture_frame", {"step": 1, "save_png": False})
        sh_diff = call_ok(client, "visual_diff", {"ref": prev_id, "test": sh_cap["artifact_id"]})
        assert sh_diff["mean_flip"] > 0.03, f"shader reload did not change pixels: {sh_diff}"

        # 2. Hot-reload .gdshaderinc (back to include-driven bright blue)
        (proj / "tint.gdshader").write_text(
            "shader_type spatial;\n"
            "#include \"res://tint_inc.gdshaderinc\"\n"
            "void fragment() {\n"
            "    ALBEDO = get_tint();\n"
            "    ROUGHNESS = 0.4;\n"
            "}\n"
        )
        call_ok(client, "asset_reload", {"paths": ["res://tint.gdshader"]})
        pre_inc = call_ok(client, "capture_frame", {"step": 1, "save_png": False})
        (proj / "tint_inc.gdshaderinc").write_text("vec3 get_tint() { return vec3(0.1, 0.25, 1.0); }\n")
        inc_res = call_ok(client, "asset_reload", {"paths": ["res://tint_inc.gdshaderinc"]})
        assert inc_res["reloaded"] == ["res://tint_inc.gdshaderinc"] and inc_res["render_valid"] is True, inc_res
        inc_cap = call_ok(client, "capture_frame", {"step": 1, "save_png": False})
        inc_diff = call_ok(client, "visual_diff", {"ref": pre_inc["artifact_id"], "test": inc_cap["artifact_id"]})
        assert inc_diff["mean_flip"] > 0.03, f"shaderinc reload did not change pixels: {inc_diff}"

        # 2b. Catch broken .gdshaderinc WITHOUT poisoning active_shader_errors
        (proj / "tint_inc.gdshaderinc").write_text("vec3 get_tint() { BROKEN_INC(;;; }\n")
        inc_brk = call_ok(client, "asset_reload", {"paths": ["res://tint_inc.gdshaderinc"]})
        assert inc_brk["render_valid"] is False and len(inc_brk["shader_errors"]) >= 1 and len(inc_brk["failed"]) == 1, inc_brk
        # Restore valid include -> MUST return render_valid=True cleanly!
        (proj / "tint_inc.gdshaderinc").write_text("vec3 get_tint() { return vec3(0.1, 0.25, 1.0); }\n")
        inc_fix = call_ok(client, "asset_reload", {"paths": ["res://tint_inc.gdshaderinc"]})
        assert inc_fix["render_valid"] is True and inc_fix["shader_errors"] == [] and inc_fix["failed"] == [], inc_fix

        # 2c. Catch broken relative ../ .gdshaderinc WITHOUT poisoning active_shader_errors
        (proj / "rel_inc.gdshaderinc").write_text("vec3 get_rel_tint() { BROKEN_REL_INC(;;; }\n")
        rel_brk = call_ok(client, "asset_reload", {"paths": ["res://rel_inc.gdshaderinc"]})
        assert rel_brk["render_valid"] is False and len(rel_brk["shader_errors"]) >= 1 and len(rel_brk["failed"]) == 1, rel_brk
        (proj / "rel_inc.gdshaderinc").write_text("vec3 get_rel_tint() { return vec3(0.95, 0.7, 0.1); }\n")
        rel_fix = call_ok(client, "asset_reload", {"paths": ["res://rel_inc.gdshaderinc"]})
        assert rel_fix["render_valid"] is True and rel_fix["shader_errors"] == [] and rel_fix["failed"] == [], rel_fix

        # 3. Catch broken .gdshader (render_valid=false + shader_errors)
        (proj / "tint.gdshader").write_text("shader_type spatial;\nvoid fragment() { THIS_IS_BROKEN(123; }\n")
        brk_res = call_ok(client, "asset_reload", {"paths": ["res://tint.gdshader"]})
        assert brk_res["render_valid"] is False, f"expected render_valid=false: {brk_res}"
        assert len(brk_res["shader_errors"]) >= 1, f"expected shader_errors: {brk_res}"
        assert len(brk_res["failed"]) == 1, brk_res

        # Restore valid shader
        (proj / "tint.gdshader").write_text(
            "shader_type spatial;\n"
            "#include \"res://tint_inc.gdshaderinc\"\n"
            "void fragment() { ALBEDO = get_tint(); ROUGHNESS = 0.4; }\n"
        )
        fix_res = call_ok(client, "asset_reload", {"paths": ["res://tint.gdshader"]})
        assert fix_res["render_valid"] is True and fix_res["shader_errors"] == [] and fix_res["failed"] == [], fix_res

        # 4. Hot-reload .png texture (cyan -> vivid orange)
        pre_tex = call_ok(client, "capture_frame", {"step": 1, "save_png": False})
        write_solid_png(proj / "tex.png", 64, 64, (255, 110, 0, 255))
        tex_res = call_ok(client, "asset_reload", {"paths": ["res://tex.png"]})
        assert tex_res["reloaded"] == ["res://tex.png"] and tex_res["failed"] == [] and tex_res["render_valid"] is True, tex_res
        assert tex_res["updated_resources"] >= 1, tex_res
        tex_cap = call_ok(client, "capture_frame", {"step": 1, "save_png": False})
        tex_diff = call_ok(client, "visual_diff", {"ref": pre_tex["artifact_id"], "test": tex_cap["artifact_id"]})
        assert tex_diff["mean_flip"] > 0.03, f"png reload did not change pixels: {tex_diff}"

        # 4b. Hot-reload resized imported CompressedTexture2D (96x48 vivid yellow; proves path_cache bug fixed!)
        pre_ctex = call_ok(client, "capture_frame", {"step": 1, "save_png": False})
        write_solid_png(proj / "ctex_test.png", 96, 48, (250, 240, 20, 255))
        ctex_res = call_ok(client, "asset_reload", {"paths": ["res://ctex_test.png"]})
        assert ctex_res["reloaded"] == ["res://ctex_test.png"] and ctex_res["failed"] == [] and ctex_res["render_valid"] is True, ctex_res
        assert ctex_res["updated_resources"] >= 1, ctex_res
        ctex_cap = call_ok(client, "capture_frame", {"step": 1, "save_png": False})
        ctex_diff = call_ok(client, "visual_diff", {"ref": pre_ctex["artifact_id"], "test": ctex_cap["artifact_id"]})
        assert ctex_diff["mean_flip"] > 0.03, f"ctex resize reload did not change pixels: {ctex_diff}"

        # 4c. Transparent -> opaque ImageTexture reload must invalidate alpha_cache synchronously before emit_changed(),
        # keep the same ImageTexture instance ID, AND verify AlphaBtn.texture_hover swapped to 96x48 ctex_test.png!
        probe_before = call_ok(client, "node_inspect", {"path": "/root/Root/OpaqueProbe", "include_defaults": True})
        assert probe_before["properties"]["initial_opaque"] is False and probe_before["properties"]["live_opaque"] is False and probe_before["properties"]["cb_fired"] is False, probe_before
        assert probe_before["properties"]["btn_hover_swapped"] is True and probe_before["properties"]["btn_hover_w"] == 96 and probe_before["properties"]["btn_hover_h"] == 48, f"AlphaBtn.texture_hover did not ref-swap to 96x48: {probe_before}"
        assert abs(float(probe_before["properties"]["glb_aabb_x"]) - 1.0) < 1e-3, probe_before
        write_solid_png(proj / "alpha_swap.png", 16, 16, (255, 0, 128, 255))
        alpha_res = call_ok(client, "asset_reload", {"paths": ["res://alpha_swap.png"]})
        assert alpha_res["reloaded"] == ["res://alpha_swap.png"] and alpha_res["failed"] == [] and alpha_res["render_valid"] is True, alpha_res
        probe_after = call_ok(client, "node_inspect", {"path": "/root/Root/OpaqueProbe", "include_defaults": True})
        assert probe_after["properties"]["cb_fired"] is True and probe_after["properties"]["cb_opaque"] is True, f"ImageTexture::set_image alpha_cache stayed stale during changed signal: {probe_after}"
        assert probe_after["properties"]["same_tex_id"] is True, probe_after
        call_ok(client, "capture_frame", {"step": 1, "save_png": False})
        probe_after_step = call_ok(client, "node_inspect", {"path": "/root/Root/OpaqueProbe", "include_defaults": True})
        assert probe_after_step["properties"]["live_opaque"] is True, probe_after_step

        # 5. Hot-reload .glb geometry/material (reload #1 AND reload #2!)
        pre_glb = call_ok(client, "capture_frame", {"step": 1, "save_png": False})
        write_box_glb(proj / "prop.glb", 0.85, (1.0, 0.95, 0.05, 1.0), offset_x=0.3)
        glb_res = call_ok(client, "asset_reload", {"paths": ["res://prop.glb"]})
        assert glb_res["reloaded"] == ["res://prop.glb"] and glb_res["failed"] == [] and glb_res["render_valid"] is True, glb_res
        assert glb_res["updated_nodes"] >= 2, f"expected BOTH GlbProp and AuthoredGlb updated: {glb_res}"
        glb_cap = call_ok(client, "capture_frame", {"step": 1, "save_png": False})
        glb_diff = call_ok(client, "visual_diff", {"ref": pre_glb["artifact_id"], "test": glb_cap["artifact_id"]})
        assert glb_diff["mean_flip"] > 0.03, f"glb reload did not change pixels: {glb_diff}"
        assert "finding_count" in glb_res["scene_lint_summary"] and "codes" in glb_res["scene_lint_summary"], glb_res
        probe_g1 = call_ok(client, "node_inspect", {"path": "/root/Root/OpaqueProbe", "include_defaults": True})
        assert abs(float(probe_g1["properties"]["glb_aabb_x"]) - 1.7) < 1e-3, f"AuthoredGlb/TestBox mesh AABB did not update on reload #1: {probe_g1}"

        write_box_glb(proj / "prop.glb", 0.55, (0.2, 1.0, 0.4, 1.0), offset_x=-0.1)
        glb_res2 = call_ok(client, "asset_reload", {"paths": ["res://prop.glb"]})
        assert glb_res2["reloaded"] == ["res://prop.glb"] and glb_res2["updated_nodes"] >= 2 and glb_res2["render_valid"] is True, f"expected BOTH GlbProp and AuthoredGlb updated on reload #2: {glb_res2}"
        glb_cap2 = call_ok(client, "capture_frame", {"step": 1, "save_png": False})
        glb_diff2 = call_ok(client, "visual_diff", {"ref": glb_cap["artifact_id"], "test": glb_cap2["artifact_id"]})
        assert glb_diff2["mean_flip"] > 0.03, f"glb reload #2 did not change pixels: {glb_diff2}"
        probe_g2 = call_ok(client, "node_inspect", {"path": "/root/Root/OpaqueProbe", "include_defaults": True})
        assert abs(float(probe_g2["properties"]["glb_aabb_x"]) - 1.1) < 1e-3, f"AuthoredGlb/TestBox mesh AABB did not update on reload #2: {probe_g2}"
        # Verify AuthoredGlb preserved script state, local extra child, and local child mesh (not replaced)!
        insp_auth = call_ok(client, "node_inspect", {"path": "/root/Root/AuthoredGlb", "include_defaults": True})
        assert insp_auth.get("properties", {}).get("keep_tag") == "intact", insp_auth
        insp_local = call_ok(client, "node_inspect", {"path": "/root/Root/AuthoredGlb/LocalCube", "include_defaults": True})
        assert insp_local.get("class") == "MeshInstance3D" and "BoxMesh" in str(insp_local.get("properties", {}).get("mesh", "")), insp_local

        print(
            "[PASS] asset_reload (syncval): "
            f".gdshader {sh_res['elapsed_ms']:.1f}ms (FLIP={sh_diff['mean_flip']:.4f}), "
            f".gdshaderinc {inc_res['elapsed_ms']:.1f}ms (FLIP={inc_diff['mean_flip']:.4f}), "
            f"broken shader caught (render_valid=False), "
            f".png {tex_res['elapsed_ms']:.1f}ms (FLIP={tex_diff['mean_flip']:.4f}), "
            f".glb {glb_res['elapsed_ms']:.1f}ms (FLIP={glb_diff['mean_flip']:.4f}), "
            "all security escapes rejected!"
        )
    finally:
        if client is not None:
            client.close()
        sync_rc = stop_engine(proc)
        out_f.close()
        err_f.close()
    assert sync_rc == 0, f"syncval MCP engine exited non-zero: {sync_rc}"

    combined_log = stdout_path.read_text(errors="replace") + "\n" + stderr_path.read_text(errors="replace")
    assert_clean_syncval_log(ev_path, "outer_loop_mcp")
    for marker in ("SYNC-HAZARD", "VUID-", "VALIDATION ERROR"):
        assert marker not in combined_log, f"Vulkan validation issue ({marker}) in outer_loop_mcp log:\n{combined_log}"
    print("[PASS] Vulkan --gpu-validation=sync: 0 sync hazards, 0 unexpected errors")


def bench_warm_asset_reload(editor: pathlib.Path) -> None:
    """Measure real warm RTX 4060 asset_reload latency without VK_LAYER_KHRONOS_validation overhead (<200 ms gate)."""
    work = QA_DIR / "bench_work"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    setup_scene_project(proj)

    sock_dir = work / "sock"
    sock_dir.mkdir()
    os.chmod(sock_dir, 0o700)
    sock_path = sock_dir / "mcp.sock"
    journal_dir = work / "journal"
    iso_dir = work / "xdg"
    ev_path = work / "events.jsonl"
    ev_fd = os.open(ev_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    proc = subprocess.Popen(
        [
            str(editor),
            "--isolated-xdg", str(iso_dir),
            "--path", str(proj),
            "--display-driver", "offscreen",
            "--audio-driver", "Dummy",
            "--rendering-method", "forward_plus",
            "--sim-clock",
            "--mcp-paused",
            f"--mcp-socket={sock_path}",
            f"--agent-journal={journal_dir}",
            f"--error-fd={ev_fd}",
        ],
        env=clean_env(),
        pass_fds=(ev_fd,),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    os.close(ev_fd)
    client: FlintwakeMcpClient | None = None
    try:
        wait_for_socket(sock_path, proc, timeout=30.0)
        client = FlintwakeMcpClient(str(sock_path), timeout=30.0)
        client.connect()
        call_ok(client, "step_frames", {"count": 2})

        # Cold brand-new shader (compiles new Forward+ Vulkan PSOs)
        orig_shader = (proj / "tint.gdshader").read_text()
        (proj / "tint.gdshader").write_text(
            "shader_type spatial;\nvoid fragment() { ALBEDO = vec3(0.05, 0.95, 0.15); ROUGHNESS = 0.4; }\n"
        )
        sh_cold = call_ok(client, "asset_reload", {"paths": ["res://tint.gdshader"]})
        assert sh_cold["render_valid"] is True and sh_cold["failed"] == []

        # Warm shader reload (PSO cache hit — proves <200ms engine reload overhead)
        (proj / "tint.gdshader").write_text(orig_shader)
        sh_warm = call_ok(client, "asset_reload", {"paths": ["res://tint.gdshader"]})
        assert sh_warm["render_valid"] is True and sh_warm["failed"] == [] and sh_warm["mutated"] is True and sh_warm["updated_resources"] >= 1

        # Warm shaderinc reload too (cached PSO)
        orig_inc = (proj / "tint_inc.gdshaderinc").read_text()
        (proj / "tint_inc.gdshaderinc").write_text("vec3 get_tint() { return vec3(0.2, 0.8, 0.3); }\n")
        inc_cold = call_ok(client, "asset_reload", {"paths": ["res://tint_inc.gdshaderinc"]})
        assert inc_cold["render_valid"] is True and inc_cold["failed"] == []
        (proj / "tint_inc.gdshaderinc").write_text(orig_inc)
        inc_warm = call_ok(client, "asset_reload", {"paths": ["res://tint_inc.gdshaderinc"]})
        assert inc_warm["render_valid"] is True and inc_warm["failed"] == [] and inc_warm["mutated"] is True and inc_warm["updated_resources"] >= 1

        write_solid_png(proj / "tex.png", 64, 64, (255, 110, 0, 255))
        tex_res = call_ok(client, "asset_reload", {"paths": ["res://tex.png"]})
        assert tex_res["render_valid"] is True and tex_res["failed"] == [] and tex_res["mutated"] is True and tex_res["updated_resources"] >= 1

        write_box_glb(proj / "prop.glb", 0.85, (1.0, 0.95, 0.05, 1.0), offset_x=0.3)
        glb_res = call_ok(client, "asset_reload", {"paths": ["res://prop.glb"]})
        assert glb_res["render_valid"] is True and glb_res["failed"] == [] and glb_res["mutated"] is True and glb_res["updated_nodes"] >= 1

        print(
            "[PASS] warm asset_reload (RTX 4060, no syncval): "
            f".gdshader_cold_pso={sh_cold['elapsed_ms']:.1f}ms, "
            f".gdshader_warm={sh_warm['elapsed_ms']:.1f}ms, "
            f".gdshaderinc_warm={inc_warm['elapsed_ms']:.1f}ms, "
            f".png={tex_res['elapsed_ms']:.1f}ms, "
            f".glb={glb_res['elapsed_ms']:.1f}ms"
        )
        assert sh_warm["elapsed_ms"] < 200.0, f"warm .gdshader reload >= 200ms: {sh_warm['elapsed_ms']:.1f}ms"
        assert inc_warm["elapsed_ms"] < 200.0, f"warm .gdshaderinc reload >= 200ms: {inc_warm['elapsed_ms']:.1f}ms"
        assert tex_res["elapsed_ms"] < 200.0, f"warm .png reload >= 200ms: {tex_res['elapsed_ms']:.1f}ms"
        assert glb_res["elapsed_ms"] < 200.0, f"warm .glb reload >= 200ms: {glb_res['elapsed_ms']:.1f}ms"
    finally:
        if client is not None:
            client.close()
        rc = stop_engine(proc)
        assert rc == 0, f"warm bench engine exited non-zero: {rc}"
    # Verify clean error-fd summary on warm bench too
    evs = [json.loads(ln) for ln in ev_path.read_text().splitlines() if ln.strip()]
    summaries = [e for e in evs if e.get("type") == "run_summary"]
    assert len(summaries) == 1 and summaries[0]["errors"] == 0 and summaries[0]["shader_errors"] == 0 and summaries[0]["clean_shutdown"] is True, f"warm bench run_summary unhealthy: {summaries}"


def check_dogfood_regressions(editor: pathlib.Path) -> None:
    """Live RTX 4060 regressions for real-game dogfood findings & 4-family council P1s:
    1. render_pixel_probe camera_pos/camera_look_at/camera_fov works when _process() locks the player camera
       AND when physics/common/physics_interpolation=true.
    2. replay_tape rewind drains active AudioStreamPlayer voices synchronously on both threaded Dummy
       and non-threaded Capture, and discards queued to_mix PCM frames so zero old tone bleeds into Capture.
    """
    import struct
    import wave

    for mode in ("dummy_syncval", "dummy_fti", "capture"):
        work = QA_DIR / f"dogfood_{mode}"
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True)
        proj = work / "proj"
        proj.mkdir()
        phys_cfg = "[physics]\ncommon/physics_interpolation=true\n\n" if mode == "dummy_fti" else ""
        (proj / "project.godot").write_text(
            "config_version=5\n\n"
            "[application]\n"
            'config/name="DogfoodRegress"\n'
            'run/main_scene="res://main.tscn"\n\n'
            "[autoload]\n"
            'AudioWatch="*res://audio_watch.gd"\n\n'
            + phys_cfg
            + "[display]\n"
            "window/size/viewport_width=320\n"
            "window/size/viewport_height=240\n\n"
            "[rendering]\n"
            'renderer/rendering_method="forward_plus"\n'
        )
        (proj / "audio_watch.gd").write_text(
            "extends Node\n"
            "var old_pb_ref: WeakRef = null\n"
            "@export var watch_count: int = 0\n"
            "@export var old_pb_alive: bool = false:\n"
            "\tget:\n"
            "\t\treturn old_pb_ref != null and old_pb_ref.get_ref() != null\n"
            "\tset(_v):\n"
            "\t\tpass\n"
            "func record_pb(pb: Object) -> void:\n"
            "\tif old_pb_ref == null:\n"
            "\t\told_pb_ref = weakref(pb)\n"
            "\twatch_count += 1\n"
        )
        (proj / "locked_cam.gd").write_text(
            "extends Camera3D\n"
            "func _process(_delta: float) -> void:\n"
            "\tglobal_transform = Transform3D(Basis.IDENTITY, Vector3(0, 0, 8))\n"
            "\tfov = 60.0\n"
        )
        (proj / "main.gd").write_text(
            "extends Node3D\n"
            "var player: AudioStreamPlayer\n"
            "var tone_player: AudioStreamPlayer\n"
            "@export var play_tone: bool = false:\n"
            "\tset(v):\n"
            "\t\tplay_tone = v\n"
            "\t\tif tone_player != null:\n"
            "\t\t\tif v and not tone_player.playing:\n"
            "\t\t\t\ttone_player.play()\n"
            "\t\t\telif not v and tone_player.playing:\n"
            "\t\t\t\ttone_player.stop()\n"
            "func _make_sine_wav(hz: float, amp: float = 16000.0) -> AudioStreamWAV:\n"
            "\tvar wav := AudioStreamWAV.new()\n"
            "\twav.format = AudioStreamWAV.FORMAT_16_BITS\n"
            "\twav.mix_rate = 8000\n"
            "\twav.stereo = false\n"
            "\tvar frames := 4000\n"
            "\tvar pcm := PackedByteArray()\n"
            "\tpcm.resize(frames * 2)\n"
            "\tfor i in range(frames):\n"
            "\t\tvar s := int(round(sin(TAU * hz * float(i) / 8000.0) * amp))\n"
            "\t\tpcm.encode_s16(i * 2, s)\n"
            "\twav.data = pcm\n"
            "\twav.loop_mode = AudioStreamWAV.LOOP_FORWARD\n"
            "\twav.loop_begin = 0\n"
            "\twav.loop_end = frames\n"
            "\treturn wav\n"
            "func _ready() -> void:\n"
            "\tvar cam := Camera3D.new()\n"
            "\tcam.name = \"PlayerCam\"\n"
            "\tcam.set_script(preload(\"res://locked_cam.gd\"))\n"
            "\tcam.global_transform = Transform3D(Basis.IDENTITY, Vector3(0, 0, 8))\n"
            "\tcam.fov = 60.0\n"
            "\tcam.current = true\n"
            "\tadd_child(cam)\n"
            "\tvar light := DirectionalLight3D.new()\n"
            "\tlight.rotation_degrees = Vector3(-35, 30, 0)\n"
            "\tlight.light_energy = 2.0\n"
            "\tadd_child(light)\n"
            "\tvar origin_box := MeshInstance3D.new()\n"
            "\torigin_box.name = \"OriginBox\"\n"
            "\tvar bm0 := BoxMesh.new()\n"
            "\tbm0.size = Vector3(2, 2, 2)\n"
            "\torigin_box.mesh = bm0\n"
            "\tvar m0 := StandardMaterial3D.new()\n"
            "\tm0.albedo_color = Color(0.1, 0.9, 0.2)\n"
            "\tm0.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED\n"
            "\torigin_box.material_override = m0\n"
            "\tadd_child(origin_box)\n"
            "\tvar target_box := MeshInstance3D.new()\n"
            "\ttarget_box.name = \"TargetBox\"\n"
            "\tvar bm1 := BoxMesh.new()\n"
            "\tbm1.size = Vector3(2, 2, 2)\n"
            "\ttarget_box.mesh = bm1\n"
            "\ttarget_box.position = Vector3(10, 0, 0)\n"
            "\tvar m1 := StandardMaterial3D.new()\n"
            "\tm1.albedo_color = Color(0.95, 0.1, 0.1)\n"
            "\tm1.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED\n"
            "\ttarget_box.material_override = m1\n"
            "\tadd_child(target_box)\n"
            "\tplayer = AudioStreamPlayer.new()\n"
            "\tplayer.name = \"LoopAudio\"\n"
            "\tplayer.stream = _make_sine_wav(440.0, 0.0)\n"
            "\tadd_child(player)\n"
            "\tplayer.play()\n"
            "\tvar pb := player.get_stream_playback()\n"
            "\tif pb != null:\n"
            "\t\tAudioWatch.record_pb(pb)\n"
            "\ttone_player = AudioStreamPlayer.new()\n"
            "\ttone_player.name = \"TonePlayer\"\n"
            "\ttone_player.stream = _make_sine_wav(440.0)\n"
            "\tadd_child(tone_player)\n"
            "\tif play_tone:\n"
            "\t\ttone_player.play()\n"
        )
        (proj / "main.tscn").write_text(
            "[gd_scene load_steps=2 format=3]\n"
            '[ext_resource type="Script" path="res://main.gd" id="1"]\n'
            '[node name="Root" type="Node3D"]\n'
            'script = ExtResource("1")\n'
        )
        sock_dir = work / "sock"
        sock_dir.mkdir()
        os.chmod(sock_dir, 0o700)
        sock_path = sock_dir / "mcp.sock"
        journal_dir = work / "journal"
        iso_dir = work / "xdg"
        ev_path = work / "events.jsonl"
        stdout_path = work / "stdout.log"
        stderr_path = work / "stderr.log"
        wav_path = work / "capture.wav"

        cmd = [
            str(editor),
            "--isolated-xdg", str(iso_dir),
            "--path", str(proj),
            "--display-driver", "offscreen",
            "--rendering-method", "forward_plus",
            "--sim-clock",
            "--mcp-paused",
            "--verbose",
            f"--mcp-socket={sock_path}",
            f"--agent-journal={journal_dir}",
        ]
        if mode in ("dummy_syncval", "dummy_fti"):
            cmd += ["--audio-driver", "Dummy", "--gpu-validation=sync"]
            proc_env = layers_env(clean_env())
        else:
            cmd += [f"--audio-out={wav_path}", "--audio-out-rate=8000"]
            proc_env = clean_env()

        ev_fd = os.open(ev_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        cmd.append(f"--error-fd={ev_fd}")
        out_f = open(stdout_path, "w")
        err_f = open(stderr_path, "w")
        proc = subprocess.Popen(cmd, env=proc_env, pass_fds=(ev_fd,), stdout=out_f, stderr=err_f, text=True)
        os.close(ev_fd)
        client: FlintwakeMcpClient | None = None
        try:
            wait_for_socket(sock_path, proc, timeout=30.0)
            client = FlintwakeMcpClient(str(sock_path), timeout=30.0)
            client.connect()

            # Verify tools/list exposes camera_pos/camera_look_at/camera_fov on render_pixel_probe
            tlist = client.request("tools/list", {})
            probe_def = next(t for t in tlist["tools"] if t["name"] == "render_pixel_probe")
            for k in ("camera_pos", "camera_look_at", "camera_fov"):
                assert k in probe_def["inputSchema"]["properties"], f"missing {k} in render_pixel_probe schema"

            call_ok(client, "step_frames", {"count": 2})
            base_cap = call_ok(client, "capture_frame", {"step": 0, "save_png": False})

            # Probe off-screen TargetBox via step=0 temporary camera override while _process() locks PlayerCam!
            ov_probe = call_ok(client, "render_pixel_probe", {
                "x": 160,
                "y": 120,
                "radius": 2,
                "step": 0,
                "camera_pos": [10.0, 0.0, 5.0],
                "camera_look_at": [10.0, 0.0, 0.0],
                "camera_fov": 50.0,
            })
            assert ov_probe["render_valid"] is True and ov_probe["camera"].get("override") is True, ov_probe
            assert abs(float(ov_probe["camera"]["fov"]) - 50.0) < 1e-2, ov_probe
            assert all(abs(float(a) - float(b)) < 1e-2 for a, b in zip(ov_probe["camera"]["origin"], [10.0, 0.0, 5.0])), ov_probe
            assert all(abs(float(a) - float(b)) < 1e-2 for a, b in zip(ov_probe["camera"]["forward"], [0.0, 0.0, -1.0])), ov_probe
            assert ov_probe["hits"] and ov_probe["hits"][0]["node_path"] == "/root/Root/TargetBox", ov_probe
            assert ov_probe["pixel_rgba8"][0] > 180 and ov_probe["pixel_rgba8"][1] < 100, ov_probe

            # Restore verification: framebuffer + locked PlayerCam both intact!
            after_ov = call_ok(client, "capture_frame", {"step": 0, "save_png": False})
            restore_diff = call_ok(client, "visual_diff", {"ref": base_cap["artifact_id"], "test": after_ov["artifact_id"]})
            assert restore_diff["mean_flip"] == 0.0, f"{mode}: probe override corrupted step=0 framebuffer: {restore_diff}"
            cam_info = call_ok(client, "node_inspect", {"path": "/root/Root/PlayerCam", "include_defaults": True})
            assert all(abs(float(a) - float(b)) < 1e-3 for a, b in zip(cam_info["properties"]["global_transform"][9:12], [0.0, 0.0, 8.0])), cam_info
            assert abs(float(cam_info["properties"]["fov"]) - 60.0) < 1e-3, cam_info

            # Also verify step=1 still overrides AFTER _process() locks PlayerCam!
            ov_step1 = call_ok(client, "render_pixel_probe", {
                "x": 160,
                "y": 120,
                "step": 1,
                "camera_pos": [10.0, 0.0, 5.0],
                "camera_look_at": [10.0, 0.0, 0.0],
            })
            assert ov_step1["camera"].get("override") is True and abs(float(ov_step1["camera"]["fov"]) - 60.0) < 1e-2, ov_step1
            assert ov_step1["hits"] and ov_step1["hits"][0]["node_path"] == "/root/Root/TargetBox", ov_step1

            # Negative validation checks (incl. sub-CMP_EPSILON offset!)
            for bad_args in (
                {"x": 160, "y": 120, "camera_pos": [0, 0, 5]},
                {"x": 160, "y": 120, "camera_look_at": [0, 0, 0]},
                {"x": 160, "y": 120, "camera_fov": 50},
                {"x": 160, "y": 120, "camera_pos": [1, 1, 1], "camera_look_at": [1, 1, 1]},
                {"x": 160, "y": 120, "camera_pos": [0, 0, 0], "camera_look_at": [0, 0, 2e-6]},
                {"x": 160, "y": 120, "camera_pos": [0, 0, 5], "camera_look_at": [0, 0, 0], "camera_fov": 200},
                {"x": 160, "y": 120, "camera_pos": ["bad", 0, 5], "camera_look_at": [0, 0, 0]},
                {"x": 160, "y": 120, "camera_pos": [0, 0, 5], "camera_look_at": [0, 0, 0], "camera_fov": True},
            ):
                b_res, b_err, _ = client.call_tool("render_pixel_probe", bad_args)
                assert b_err, f"{mode}: expected validation error for {bad_args}, got {b_res}"

            # orbit_sweep regression under physics_interpolation=true + locked player camera:
            # distinct non-IDENTITY views (OriginBox green vs TargetBox red vs side) and restore FLIP=0.0!
            if mode == "dummy_fti":
                fti_sweep = call_ok(client, "orbit_sweep", {
                    "dir": "fti_sweep",
                    "tile_width": 160,
                    "poses": [
                        {"name": "origin_front", "pos": [0.0, 0.0, 5.0], "look_at": [0.0, 0.0, 0.0], "fov": 50.0},
                        {"name": "target_front", "pos": [10.0, 0.0, 5.0], "look_at": [10.0, 0.0, 0.0], "fov": 50.0},
                        {"name": "origin_oblique", "pos": [3.0, 2.5, 4.0], "look_at": [0.0, 0.0, 0.0], "fov": 50.0},
                    ],
                })
                assert fti_sweep["view_count"] == 3 and fti_sweep["render_valid"] is True and fti_sweep["shader_error_count"] == 0, fti_sweep
                fti_hashes = {v["pixel_sha256"] for v in fti_sweep["views"]}
                assert len(fti_hashes) == 3, f"dummy_fti: orbit_sweep collapsed views (FTI identity pose bug?): {fti_sweep['views']}"
                sw_dir = pathlib.Path(fti_sweep["dir"])
                w0, h0, px0 = read_png_rgba8(sw_dir / fti_sweep["views"][0]["file"])
                w1, h1, px1 = read_png_rgba8(sw_dir / fti_sweep["views"][1]["file"])
                c0 = px0[((h0 // 2) * w0 + (w0 // 2)) * 4 : ((h0 // 2) * w0 + (w0 // 2)) * 4 + 3]
                c1 = px1[((h1 // 2) * w1 + (w1 // 2)) * 4 : ((h1 // 2) * w1 + (w1 // 2)) * 4 + 3]
                assert c0[1] > 180 and c0[0] < 100, f"dummy_fti: orbit_sweep view 0 expected green OriginBox, got {list(c0)}"
                assert c1[0] > 180 and c1[1] < 100, f"dummy_fti: orbit_sweep view 1 expected red TargetBox, got {list(c1)}"
                after_fti_sw = call_ok(client, "capture_frame", {"step": 0, "save_png": False})
                fti_sw_diff = call_ok(client, "visual_diff", {"ref": base_cap["artifact_id"], "test": after_fti_sw["artifact_id"]})
                assert fti_sw_diff["mean_flip"] == 0.0, f"dummy_fti: orbit_sweep restore corrupted framebuffer: {fti_sw_diff}"
                # Isolate 1e-8f guard ([5e-5, 5e-5, 0] exceeds CMP_EPSILON=1e-5 on both axes, sq_dist=5e-9 < 1e-8f),
                # verify accepted 2e-4 control, and verify float32 ring-mode collapse rejection.
                bad_sp, bad_sp_err, _ = client.call_tool("orbit_sweep", {
                    "dir": "bad_subeps",
                    "poses": [{"name": "tiny", "pos": [0.0, 0.0, 0.0], "look_at": [5e-5, 5e-5, 0.0]}],
                })
                assert bad_sp_err and "must differ" in str(bad_sp).lower(), f"dummy_fti: expected 5e-5 orbit_sweep 'must differ' rejection, got {bad_sp}"
                bad_ring, bad_ring_err, _ = client.call_tool("orbit_sweep", {
                    "dir": "bad_ring_collapse",
                    "center": [1e6, 0.0, 0.0],
                    "radius": 0.01,
                    "height": 0.0,
                    "count": 4,
                })
                assert bad_ring_err and "must differ" in str(bad_ring).lower(), f"dummy_fti: expected float32 ring collapse rejection, got {bad_ring}"
                ok_sp = call_ok(client, "orbit_sweep", {
                    "dir": "ok_near_eps",
                    "tile_width": 64,
                    "poses": [{"name": "ctrl", "pos": [0.0, 0.0, 0.0], "look_at": [0.0, 0.0, 2e-4], "fov": 50.0}],
                })
                assert ok_sp["view_count"] == 1 and ok_sp["render_valid"] is True, ok_sp

            # Live audio rewind regression: verify old AudioStreamPlayback is retired SYNCHRONOUSLY
            # on rewind (zero poll loop!) and exit immediately with 0 ObjectDB / resource leaks!
            aw_before = call_ok(client, "node_inspect", {"path": "/root/AudioWatch", "include_defaults": True})
            assert aw_before["properties"]["watch_count"] == 1 and aw_before["properties"]["old_pb_alive"] is True, aw_before
            call_ok(client, "replay_tape", {"op": "bookmark", "label": "a0"})
            if mode == "capture":
                # Start 440 Hz tone, step 1 frame (queues 379 leftover frames in AudioServer::to_mix at 8 kHz/60 fps!)
                call_ok(client, "node_set", {"path": "/root/Root", "set": {"play_tone": True}})
                call_ok(client, "step_frames", {"count": 1})
            else:
                call_ok(client, "step_frames", {"count": 2})
            call_ok(client, "replay_tape", {"op": "rewind", "bookmark": "a0"})
            aw_after = call_ok(client, "node_inspect", {"path": "/root/AudioWatch", "include_defaults": True})
            assert aw_after["properties"]["watch_count"] == 2, aw_after
            assert aw_after["properties"]["old_pb_alive"] is False, f"{mode}: old AudioStreamPlayback survived synchronous rewind drain: {aw_after}"
            if mode == "capture":
                # Step 2 silent frames post-rewind; with to_mix discarded, final 266 frames MUST be exact zero!
                call_ok(client, "step_frames", {"count": 2})
        finally:
            if client is not None:
                client.close()
            rc = stop_engine(proc)
            out_f.close()
            err_f.close()

        assert rc == 0, f"{mode}: dogfood regression engine exited non-zero: {rc}"
        combined = stdout_path.read_text(errors="replace") + "\n" + stderr_path.read_text(errors="replace")
        for bad_marker in ("ObjectDB instances were leaked at exit", "resources still in use at exit", "SYNC-HAZARD", "VUID-", "VALIDATION ERROR"):
            assert bad_marker not in combined, f"{mode}: unexpected marker {bad_marker!r} in logs:\n{combined[-3000:]}"
        if mode == "dummy_fti":
            for line in combined.splitlines():
                low = line.lower()
                if "scenetreefti: traversal method" in low:
                    continue
                if "warning:" in low or "error:" in low:
                    for fti_bad in ("physics interpolation", "fti", "interpolat"):
                        assert fti_bad not in low, f"dummy_fti: unexpected FTI warning/error ({fti_bad!r}): {line}"
        evs = [json.loads(ln) for ln in ev_path.read_text().splitlines() if ln.strip()]
        summaries = [e for e in evs if e.get("type") == "run_summary"]
        assert len(summaries) == 1 and summaries[0]["errors"] == 0 and summaries[0]["shader_errors"] == 0 and summaries[0]["clean_shutdown"] is True, f"{mode}: unhealthy run_summary: {summaries}"
        if mode == "dummy_fti":
            assert summaries[0].get("warnings", 0) == 0, f"dummy_fti: expected 0 warnings, got {summaries[0]}"
        if mode == "capture":
            assert wav_path.is_file() and wav_path.stat().st_size > 44, f"capture WAV missing/empty: {wav_path}"
            with wave.open(str(wav_path), "rb") as wf:
                nch = wf.getnchannels()
                sw = wf.getsampwidth()
                nfr = wf.getnframes()
                raw_pcm = wf.readframes(nfr)
            assert sw == 2 and nfr >= 500, f"unexpected capture WAV shape: ch={nch} sw={sw} nfr={nfr}"
            samples = struct.unpack(f"<{nfr * nch}h", raw_pcm)
            pre_peak = max(abs(s) for s in samples[: -(260 * nch)])
            tail_peak = max(abs(s) for s in samples[-(260 * nch) :])
            assert pre_peak > 1000, f"expected audible 440 Hz tone before rewind, got peak={pre_peak}"
            assert tail_peak == 0, f"old-timeline audio bled into post-rewind Capture frames (to_mix not discarded!): tail_peak={tail_peak}"
        print(f"[PASS] dogfood regressions ({mode}): locked-cam probe override (step=0/1, restore FLIP=0.0, 8 negative checks), synchronous audio rewind drain + 0 leaks/errors")


def main() -> int:
    os.environ.pop("DISPLAY", None)
    os.environ.pop("WAYLAND_DISPLAY", None)
    allow_skip = "--allow-skip" in sys.argv[1:]
    QA_DIR.mkdir(parents=True, exist_ok=True)
    editor = find_editor_bin()

    check_schema_and_hashes(editor)
    check_template_release_isolation(allow_skip=allow_skip)

    with open(GPU_LOCK, "w") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            check_isolated_xdg_cli_and_live(editor)
            run_mcp_tests(editor)
            check_dogfood_regressions(editor)
            bench_warm_asset_reload(editor)
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)

    print("OUTER_CPP_ALL_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
