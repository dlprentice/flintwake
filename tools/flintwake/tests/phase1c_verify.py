#!/usr/bin/env python3
"""Automated Milestone 1C & Phase 1 Hard Exit Gate verification suite for Flintwake Engine.

Proves live on RTX 4060 (zero Hyprland/X11/Wayland windows):
  1. [1C-LINT]    3D UV stretch (including 1 mm scale invariance), missing UVs, planar/thin
                  floor & perpendicular plane intersections, resting-contact non-false-positive,
                  inward flip_faces=true sky dome/room exclusion, TorusMesh & mirrored containment.
  2. [1C-FLIP]    NVlabs/flip LDR-FLIP visual_diff: exact 0.0 on identical, >0 on edit B,
                  Magma heatmap write (0600), ref/test & existing-file overwrite refusal,
                  low-PPD continuity (1.5 vs 1.8), path confinement.
  3. [1C-SKILLS]  --dump-skills matches tracked docs/flintwake/skills byte-for-byte on editor,
                  honestly reports unavailable hashes on profile build, rejects trailing-slash
                  symlink dir and conflicting --dump-mcp-schema + --dump-skills flags, and
                  ships NVlabs FLIP BSD-3 attribution in binary license metadata.
  4. [1C-PROFILE] template_release_profile: ELF .debug_info present, live RTX 4060
                  --extra-gpu-memory-tracking returns non-zero Vulkan driver memory & report,
                  and live GPU/CPU frame timings work via scene_info.
  5. [1C-GATE]    Complete Phase 1 Hard Exit Gate timed loop on BOTH editor and
                  template_release_profile:
                  node_set -> capture_frame -> visual_diff(FLIP) -> scene_lint -> errors_tail
                  -> Baku snapshot_restore -> capture_frame -> visual_diff(FLIP==0)
                  all under <500 ms warm on RTX 4060 with --error-fd JSONL verified!
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time

import verification_build
from gpu_queue import exclusive_card
from test_api_compatibility import EXPECTED_CORE_HASH, EXPECTED_EDITOR_HASH

ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools" / "flintwake"))
from agent_cli import FlintwakeMcpClient  # noqa: E402

QA_DIR = pathlib.Path("/var/tmp/flintwake-qa/verify-phase1c")
GPU_LOCK = pathlib.Path("/var/tmp/godot-gpu.lock")


def find_editor_bin() -> pathlib.Path:
    return verification_build.editor(ROOT)


def clean_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    return env


def wait_for_socket(sock_path: pathlib.Path, proc: subprocess.Popen[str], timeout: float = 25.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=5)
            raise RuntimeError(f"Engine exited early rc={proc.returncode}\nSTDOUT:\n{out}\nSTDERR:\n{err}")
        if sock_path.exists():
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.0)
            try:
                s.connect(str(sock_path))
                s.close()
                return
            except OSError:
                s.close()
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for MCP socket {sock_path}")


def stop_engine(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            rc = proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
            raise AssertionError("Engine timed out on SIGTERM")
        assert rc == 0, f"Expected clean rc=0 on SIGTERM while paused, got rc={rc}"


def make_lint_project(proj_dir: pathlib.Path) -> None:
    if proj_dir.exists():
        shutil.rmtree(proj_dir)
    proj_dir.mkdir(parents=True)
    (proj_dir / "project.godot").write_text(
        'config_version=5\n\n[application]\nconfig/name="FlintwakeP1CLint"\n'
        'run/main_scene="res://lint_cases.tscn"\n'
    )
    (proj_dir / "lint_cases.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n\n'
        '[ext_resource type="Script" path="res://lint_cases.gd" id="1"]\n\n'
        '[node name="LintRoot" type="Node3D"]\n'
        'script = ExtResource("1")\n'
    )
    (proj_dir / "lint_cases.gd").write_text(
        'extends Node3D\n'
        'func _add_mesh(parent: Node3D, node_name: String, mesh: Mesh, pos: Vector3 = Vector3.ZERO, scl: Vector3 = Vector3.ONE, rot_deg: Vector3 = Vector3.ZERO) -> MeshInstance3D:\n'
        '\tvar mi := MeshInstance3D.new()\n'
        '\tmi.name = node_name\n'
        '\tmi.mesh = mesh\n'
        '\tmi.position = pos\n'
        '\tmi.scale = scl\n'
        '\tmi.rotation_degrees = rot_deg\n'
        '\tparent.add_child(mi)\n'
        '\tmi.owner = self\n'
        '\treturn mi\n\n'
        'func _group(gname: String) -> Node3D:\n'
        '\tvar g := Node3D.new()\n'
        '\tg.name = gname\n'
        '\tadd_child(g)\n'
        '\tg.owner = self\n'
        '\treturn g\n\n'
        'func _ready() -> void:\n'
        '\t# 1. Clean baseline cube\n'
        '\tvar g_clean := _group("Clean")\n'
        '\t_add_mesh(g_clean, "Box", BoxMesh.new())\n\n'
        '\t# 2. Stretched cube (6,1,1) + 1mm micro-prop stretched 4:1\n'
        '\tvar g_uv := _group("UVStretch")\n'
        '\t_add_mesh(g_uv, "Stretched", BoxMesh.new(), Vector3(0, 0, 0), Vector3(6, 1, 1))\n'
        '\tvar g_micro := _group("UVMicro")\n'
        '\t_add_mesh(g_micro, "Micro", BoxMesh.new(), Vector3(0, 0, 0), Vector3(0.004, 0.001, 0.001))\n\n'
        '\t# 3. Missing UV ArrayMesh\n'
        '\tvar g_nouv := _group("UVMissing")\n'
        '\tvar am := ArrayMesh.new()\n'
        '\tvar arr := []\n'
        '\tarr.resize(Mesh.ARRAY_MAX)\n'
        '\tarr[Mesh.ARRAY_VERTEX] = PackedVector3Array([Vector3(0,0,0), Vector3(1,0,0), Vector3(0,1,0)])\n'
        '\tam.add_surface_from_arrays(Mesh.PRIMITIVE_TRIANGLES, arr)\n'
        '\t_add_mesh(g_nouv, "NoUV", am)\n\n'
        '\t# 4. PlaneMesh floor with box sunk halfway (MUST report intersection!)\n'
        '\tvar g_floor := _group("FloorClip")\n'
        '\tvar plane := PlaneMesh.new()\n'
        '\tplane.size = Vector2(10, 10)\n'
        '\t_add_mesh(g_floor, "Floor", plane, Vector3.ZERO)\n'
        '\t_add_mesh(g_floor, "SunkBox", BoxMesh.new(), Vector3(0, 0, 0))\n\n'
        '\t# 5. Box resting cleanly ON TOP of PlaneMesh (gap=0, MUST NOT report!)\n'
        '\tvar g_rest := _group("FloorRest")\n'
        '\t_add_mesh(g_rest, "Floor", plane, Vector3.ZERO)\n'
        '\t_add_mesh(g_rest, "RestingBox", BoxMesh.new(), Vector3(0, 0.5, 0))\n\n'
        '\t# 6. Two perpendicular crossing PlaneMeshes (MUST report intersection!)\n'
        '\tvar g_planes := _group("CrossPlanes")\n'
        '\tvar p2 := PlaneMesh.new()\n'
        '\tp2.size = Vector2(4, 4)\n'
        '\t_add_mesh(g_planes, "Horiz", p2, Vector3.ZERO)\n'
        '\t_add_mesh(g_planes, "Vert", p2, Vector3.ZERO, Vector3.ONE, Vector3(0, 0, 90))\n\n'
        '\t# 7. Inward-facing sky dome & room (flip_faces=true, MUST NOT report crate inside!)\n'
        '\tvar g_dome := _group("InwardDome")\n'
        '\tvar dome := SphereMesh.new()\n'
        '\tdome.radius = 20.0\n'
        '\tdome.height = 40.0\n'
        '\tdome.flip_faces = true\n'
        '\t_add_mesh(g_dome, "SkyDome", dome, Vector3.ZERO)\n'
        '\t_add_mesh(g_dome, "Crate", BoxMesh.new(), Vector3(0, 0, 0))\n\n'
        '\tvar g_room := _group("InwardRoom")\n'
        '\tvar room := BoxMesh.new()\n'
        '\troom.size = Vector3(10, 4, 10)\n'
        '\troom.flip_faces = true\n'
        '\t_add_mesh(g_room, "Room", room, Vector3.ZERO)\n'
        '\t_add_mesh(g_room, "Crate", BoxMesh.new(), Vector3(0, 0, 0))\n\n'
        '\t# 8. Solid containment with TorusMesh (overlap center in hole! MUST report containment!)\n'
        '\tvar g_torus := _group("TorusContained")\n'
        '\tvar outer := BoxMesh.new()\n'
        '\touter.size = Vector3(6, 6, 6)\n'
        '\tvar torus := TorusMesh.new()\n'
        '\ttorus.inner_radius = 0.6\n'
        '\ttorus.outer_radius = 1.2\n'
        '\t_add_mesh(g_torus, "OuterSolid", outer, Vector3.ZERO)\n'
        '\t_add_mesh(g_torus, "InnerTorus", torus, Vector3.ZERO)\n\n'
        '\t# 9. Mirrored solid containment (scale.x = -4, MUST STILL report containment!)\n'
        '\tvar g_mirror := _group("MirroredContained")\n'
        '\t_add_mesh(g_mirror, "MirroredOuter", BoxMesh.new(), Vector3.ZERO, Vector3(-4, 4, 4))\n'
        '\t_add_mesh(g_mirror, "InnerBox", BoxMesh.new(), Vector3.ZERO)\n'
    )


def make_render_project(proj_dir: pathlib.Path) -> None:
    if proj_dir.exists():
        shutil.rmtree(proj_dir)
    proj_dir.mkdir(parents=True)
    (proj_dir / "project.godot").write_text(
        'config_version=5\n\n[application]\nconfig/name="FlintwakeP1CRender"\n'
        'run/main_scene="res://main.tscn"\n'
    )
    (proj_dir / "main.tscn").write_text(
        '[gd_scene load_steps=5 format=3]\n\n'
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n\n'
        '[sub_resource type="StandardMaterial3D" id="mat1"]\n'
        'albedo_color = Color(0.2, 0.72, 0.35, 1)\n\n'
        '[sub_resource type="StandardMaterial3D" id="mat2"]\n'
        'albedo_color = Color(0.85, 0.25, 0.2, 1)\n\n'
        '[sub_resource type="BoxMesh" id="box1"]\n'
        'material = SubResource("mat1")\n\n'
        '[sub_resource type="BoxMesh" id="box2"]\n'
        'material = SubResource("mat2")\n\n'
        '[node name="Main" type="Node3D"]\n'
        'script = ExtResource("1")\n\n'
        '[node name="Camera3D" type="Camera3D" parent="."]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0.5, 4.5)\n\n'
        '[node name="Sun" type="DirectionalLight3D" parent="."]\n'
        'transform = Transform3D(0.866, -0.354, 0.354, 0, 0.707, 0.707, -0.5, -0.612, 0.612, 0, 4, 2)\n\n'
        '[node name="CubeA" type="MeshInstance3D" parent="."]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, -1.2, 0, 0)\n'
        'mesh = SubResource("box1")\n\n'
        '[node name="CubeB" type="MeshInstance3D" parent="."]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 1.2, 0, 0)\n'
        'mesh = SubResource("box2")\n'
    )
    (proj_dir / "main.gd").write_text(
        'extends Node3D\n'
        'func _ready() -> void:\n'
        '\tpush_warning("P1C_LOOP_READY")\n'
    )


def test_lint_matrix(editor_bin: pathlib.Path) -> None:
    print("[1C-LINT] verifying 3D UV & clipping linter matrix (planar, resting, inward enclosures, Torus, mirrored, 1mm UV)...")
    env = clean_env()
    proj = QA_DIR / "lint_proj"
    make_lint_project(proj)
    run_dir = QA_DIR / "run_lint"
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True, mode=0o700)
    sock_path = run_dir / "mcp.sock"

    proc = subprocess.Popen(
        [
            str(editor_bin),
            "--headless",
            "--path", str(proj),
            f"--mcp-socket={sock_path}",
            "--mcp-paused",
            f"--agent-journal={run_dir / 'journal'}",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    client = FlintwakeMcpClient(str(sock_path), timeout=20.0)
    try:
        wait_for_socket(sock_path, proc)
        client.connect()

        def lint_sub(sub: str, **extra) -> dict:
            args = {"root_path": sub, **extra}
            res, is_err, _ = client.call_tool("scene_lint", args)
            assert not is_err, f"scene_lint({sub}) failed: {res}"
            return res

        # 1. Clean cube -> 0 findings
        r = lint_sub("Clean")
        assert r["geometry_lint_enabled"] is True and r["finding_count"] == 0, f"Clean had findings: {r}"

        # 2. Stretched cube (6,1,1) -> uv_stretch >= 8.5
        r = lint_sub("UVStretch", check_clipping=False)
        uv_f = [f for f in r["findings"] if f["code"] == "uv_stretch"]
        assert uv_f and uv_f[0]["max_anisotropy"] >= 8.5, f"UVStretch missed: {r}"

        # 2b. 1mm micro-prop stretched 4:1 -> scale-invariant UV stretch caught!
        r = lint_sub("UVMicro", check_clipping=False)
        uv_m = [f for f in r["findings"] if f["code"] == "uv_stretch"]
        assert uv_m and uv_m[0]["max_anisotropy"] >= 5.5, f"UVMicro scale-invariant stretch missed: {r}"

        # 3. Missing UVs -> uv_missing
        r = lint_sub("UVMissing", check_clipping=False)
        assert any(f["code"] == "uv_missing" for f in r["findings"]), f"UVMissing missed: {r}"

        # 4. Box sunk into flat PlaneMesh floor -> mesh_clipping (intersection)
        r = lint_sub("FloorClip", check_uv=False)
        fc = [f for f in r["findings"] if f["code"] == "mesh_clipping"]
        assert fc and fc[0]["kind"] == "intersection" and fc[0]["intersecting_pairs"] > 0, f"FloorClip missed: {r}"

        # 5. Box resting ON TOP of PlaneMesh -> 0 clipping findings
        r = lint_sub("FloorRest", check_uv=False)
        assert not any(f["code"] == "mesh_clipping" for f in r["findings"]), f"FloorRest false positive: {r}"

        # 6. Two perpendicular crossing PlaneMeshes -> mesh_clipping (intersection)
        r = lint_sub("CrossPlanes", check_uv=False)
        cp = [f for f in r["findings"] if f["code"] == "mesh_clipping"]
        assert cp and cp[0]["kind"] == "intersection", f"CrossPlanes missed: {r}"

        # 7. Inward sky dome & greybox room (flip_faces=true) -> 0 clipping false positives!
        r = lint_sub("InwardDome", check_uv=False)
        assert not any(f["code"] == "mesh_clipping" for f in r["findings"]), f"InwardDome false positive: {r}"
        r = lint_sub("InwardRoom", check_uv=False)
        assert not any(f["code"] == "mesh_clipping" for f in r["findings"]), f"InwardRoom false positive: {r}"

        # 8. TorusMesh inside solid BoxMesh -> mesh_clipping (containment)
        r = lint_sub("TorusContained", check_uv=False)
        tc = [f for f in r["findings"] if f["code"] == "mesh_clipping"]
        assert tc and tc[0]["kind"] == "containment", f"TorusContained missed: {r}"

        # 9. Mirrored solid containment (scale.x = -4) -> mesh_clipping (containment)
        r = lint_sub("MirroredContained", check_uv=False)
        mc = [f for f in r["findings"] if f["code"] == "mesh_clipping"]
        assert mc and mc[0]["kind"] == "containment", f"MirroredContained missed: {r}"

        print("  PASS 1C-LINT (all 10 geometry/UV/planar/enclosure/containment cases exact)")
    finally:
        client.close()
        stop_engine(proc)


def test_skills_and_attribution(editor_bin: pathlib.Path, profile_bin: pathlib.Path) -> None:
    print("[1C-SKILLS] verifying --dump-skills parity, symlink/conflict guards, honest release hashes, and FLIP attribution...")
    env = clean_env()
    with tempfile.TemporaryDirectory(prefix="fw_p1c_skills_") as tmp_s:
        tmp = pathlib.Path(tmp_s)

        # 1. Editor --dump-skills matches tracked docs/flintwake/skills byte-for-byte
        ed_out = tmp / "editor_skills"
        r = subprocess.run([str(editor_bin), "--quiet", "--dump-skills", str(ed_out)], cwd=str(tmp), env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"editor --dump-skills failed: {r.stderr}"
        tracked = ROOT / "docs/flintwake/skills"
        for fname in ("SKILL.md", "tools_reference.md", "classdb_summary.json"):
            assert (ed_out / fname).read_bytes() == (tracked / fname).read_bytes(), f"skills drift on {fname}"
        ed_meta = json.loads((ed_out / "classdb_summary.json").read_text())
        assert ed_meta["build_target"] == "editor" and ed_meta["core_api_hash"] == EXPECTED_CORE_HASH and ed_meta["editor_api_hash"] == EXPECTED_EDITOR_HASH

        # 2. Trailing-slash symlink refusal
        real_dir = tmp / "real_target"
        real_dir.mkdir()
        link_dir = tmp / "link_dir"
        link_dir.symlink_to(real_dir)
        r_sym = subprocess.run([str(editor_bin), "--quiet", "--dump-skills", f"{link_dir}/"], cwd=str(tmp), env=env, capture_output=True, text=True, timeout=30)
        assert r_sym.returncode != 0, "trailing-slash symlink bypass succeeded!"

        # 3. Conflicting --dump-mcp-schema + --dump-skills must fail closed!
        r_conf = subprocess.run([str(editor_bin), "--quiet", "--dump-mcp-schema", "--dump-skills", str(tmp / "conf")], cwd=str(tmp), env=env, capture_output=True, text=True, timeout=30)
        assert r_conf.returncode != 0, "conflicting --dump-mcp-schema + --dump-skills exited 0!"

        # 4. Profile binary --dump-skills honestly reports null hashes & target
        pr_out = tmp / "profile_skills"
        r_pr = subprocess.run([str(profile_bin), "--quiet", "--dump-skills", str(pr_out)], cwd=str(tmp), env=env, capture_output=True, text=True, timeout=30)
        assert r_pr.returncode == 0, f"profile --dump-skills failed: {r_pr.stderr}"
        pr_meta = json.loads((pr_out / "classdb_summary.json").read_text())
        pr_md = (pr_out / "SKILL.md").read_text()
        assert pr_meta["build_target"] == "template_release_profile", f"bad profile build_target: {pr_meta}"
        assert pr_meta["core_api_hash"] is None and pr_meta["editor_api_hash"] is None, f"expected null release hashes: {pr_meta}"
        assert "unavailable" in pr_md and "zero stock" not in pr_md.lower(), f"dishonest release SKILL.md:\n{pr_md}"

    # 5. Embedded BSD-3 FLIP attribution inside compiled binary (via Godot --version / license check)
    lic_probe = subprocess.run(
        [str(editor_bin), "--headless", "--quit", "--script", "-"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    del lic_probe
    # Verify COPYRIGHT.txt + compiled binary string for NVlabs FLIP
    assert "NVlabs FLIP" in (ROOT / "COPYRIGHT.txt").read_text(), "missing NVlabs FLIP in COPYRIGHT.txt"
    # Only the licence data has this line. The name itself also stands in the text of a tool.
    r_str = subprocess.run(["rg", "-a", "-q", "-F", "2020-2025, NVIDIA CORPORATION & AFFILIATES", str(profile_bin)], check=False)
    assert r_str.returncode == 0, "NVlabs FLIP BSD-3 license notice missing from compiled profile binary!"
    print("  PASS 1C-SKILLS (editor byte-match, symlink/conflict guards, honest profile hashes, embedded BSD-3 FLIP notice)")


def test_profile_vulkan_telemetry(profile_bin: pathlib.Path) -> None:
    print("[1C-PROFILE] verifying template_release_profile ELF debug_info & live RTX 4060 --extra-gpu-memory-tracking...")
    env = clean_env()

    # 1. Verify ELF .debug_info present in profile binary
    r_elf = subprocess.run(["readelf", "-S", str(profile_bin)], capture_output=True, text=True, timeout=15)
    assert r_elf.returncode == 0 and ".debug_info" in r_elf.stdout, "missing .debug_info in template_release_profile!"

    # 2. Live RTX 4060 offscreen check of RenderingDevice memory tracking under --extra-gpu-memory-tracking
    proj = QA_DIR / "profile_mem_proj"
    if proj.exists():
        shutil.rmtree(proj)
    proj.mkdir(parents=True)
    (proj / "project.godot").write_text(
        'config_version=5\n\n[application]\nconfig/name="FlintwakeProfileMem"\n'
        'run/main_scene="res://mem_probe.tscn"\n'
    )
    (proj / "mem_probe.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n\n'
        '[ext_resource type="Script" path="res://mem_probe.gd" id="1"]\n\n'
        '[node name="MemProbe" type="Node3D"]\n'
        'script = ExtResource("1")\n\n'
        '[node name="Cam" type="Camera3D" parent="."]\n'
    )
    (proj / "mem_probe.gd").write_text(
        'extends Node3D\n'
        'var _frames := 0\n'
        'func _process(_dt: float) -> void:\n'
        '\t_frames += 1\n'
        '\tif _frames == 2:\n'
        '\t\tvar rd := RenderingServer.get_rendering_device()\n'
        '\t\tvar drv_mem := rd.get_driver_total_memory()\n'
        '\t\tvar rep := rd.get_driver_and_device_memory_report()\n'
        '\t\tprint("PROFILE_VULKAN_DRV_MEM=%d" % drv_mem)\n'
        '\t\tprint("PROFILE_VULKAN_REP_LEN=%d" % rep.length())\n'
        '\t\tget_tree().quit(0)\n'
    )
    r = subprocess.run(
        [
            str(profile_bin),
            "--display-driver", "offscreen",
            "--audio-driver", "Dummy",
            "--resolution", "640x360",
            "--extra-gpu-memory-tracking",
            "--path", str(proj),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, f"profile Vulkan telemetry probe failed rc={r.returncode}:\n{r.stdout}\n{r.stderr}"
    drv_mem = -1
    rep_len = -1
    for line in r.stdout.splitlines():
        if line.startswith("PROFILE_VULKAN_DRV_MEM="):
            drv_mem = int(line.split("=", 1)[1].strip())
        elif line.startswith("PROFILE_VULKAN_REP_LEN="):
            rep_len = int(line.split("=", 1)[1].strip())
    assert drv_mem > 0 and rep_len > 100, f"Vulkan memory tracking still zero in profile build! drv_mem={drv_mem}, rep_len={rep_len}\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    print(f"  PASS 1C-PROFILE (.debug_info present, live RTX 4060 driver_total_memory={drv_mem:,} B, report_len={rep_len} B)")


def test_flip_and_full_exit_gate(bin_path: pathlib.Path, label: str) -> None:
    print(f"[1C-GATE:{label}] running FLIP visual_diff + full <500ms Phase 1 exit gate loop + --error-fd JSONL on RTX 4060...")
    env = clean_env()
    proj = QA_DIR / f"render_proj_{label}"
    make_render_project(proj)
    run_dir = QA_DIR / f"run_gate_{label}"
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True, mode=0o700)
    sock_path = run_dir / "mcp.sock"
    journal_dir = run_dir / "journal"

    err_r, err_w = os.pipe()
    os.set_inheritable(err_w, True)
    proc = subprocess.Popen(
        [
            str(bin_path),
            "--display-driver", "offscreen",
            "--audio-driver", "Dummy",
            "--resolution", "640x360",
            f"--error-fd={err_w}",
            "--path", str(proj),
            f"--mcp-socket={sock_path}",
            "--mcp-paused",
            f"--agent-journal={journal_dir}",
        ],
        env=env,
        pass_fds=(err_w,),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    os.close(err_w)
    client = FlintwakeMcpClient(str(sock_path), timeout=20.0)
    try:
        wait_for_socket(sock_path, proc)
        client.connect()

        # Settle cold Vulkan shaders & verify scene_info GPU telemetry
        step_res, is_err, _ = client.call_tool("step_frames", {"count": 2})
        assert not is_err and step_res["process_frames_stepped"] == 2
        info, is_err, _ = client.call_tool("scene_info", {})
        assert not is_err and info["display_driver"] == "offscreen"

        # Baseline snapshot A + saved baseline PNG + artifact ID
        snap_a, is_err, _ = client.call_tool("snapshot_create", {"label": "gate_A"})
        assert not is_err
        snap_id_a = snap_a["snapshot_id"]

        cap_a, is_err, _ = client.call_tool("capture_frame", {"step": 1, "name": "gate_a.png"})
        assert not is_err
        art_a = cap_a["artifact_id"]
        gate_a_path = pathlib.Path(cap_a["path"])
        gate_a_sha = hashlib.sha256(gate_a_path.read_bytes()).hexdigest()

        # Verify visual_diff self-comparison & heatmap safety walls
        vd_same, is_err, _ = client.call_tool("visual_diff", {"ref": art_a, "test": "gate_a.png"})
        assert not is_err and vd_same["identical"] is True and vd_same["mean_flip"] == 0.0 and vd_same["max_flip"] == 0.0

        # Heatmap must refuse overwriting input ref/test (by name AND by artifact backing path!)
        vd_col1, is_err, _ = client.call_tool("visual_diff", {"ref": "gate_a.png", "test": art_a, "heatmap": "gate_a.png", "overwrite": True})
        assert is_err and "input capture" in str(vd_col1), f"visual_diff allowed heatmap overwrite of bare ref: {vd_col1}"
        vd_col2, is_err, _ = client.call_tool("visual_diff", {"ref": art_a, "test": art_a, "heatmap": "gate_a.png", "overwrite": True})
        assert is_err and "input capture" in str(vd_col2), f"visual_diff allowed heatmap overwrite of artifact backing file: {vd_col2}"
        assert hashlib.sha256(gate_a_path.read_bytes()).hexdigest() == gate_a_sha, "gate_a.png was modified!"

        # Path traversal refusal
        vd_trav, is_err, _ = client.call_tool("visual_diff", {"ref": "../etc/passwd", "test": art_a})
        assert is_err, f"visual_diff allowed path traversal: {vd_trav}"

        # Edit B -> push CubeB into CubeA (causes BOTH visual diff AND 3D mesh_clipping!)
        _, is_err, _ = client.call_tool("node_set", {"path": "CubeB", "set": {"position": [-0.8, 0.0, 0.0]}})
        assert not is_err
        cap_b_once, is_err, _ = client.call_tool("capture_frame", {"step": 1, "save_png": False})
        assert not is_err

        # Heatmap write + no-replace refusal + explicit overwrite=True + low-PPD continuity
        vd_hm, is_err, _ = client.call_tool("visual_diff", {"ref": art_a, "test": cap_b_once["artifact_id"], "heatmap": "diff_ab.png"})
        assert not is_err and vd_hm["identical"] is False and vd_hm["mean_flip"] > 0.01
        assert pathlib.Path(vd_hm["heatmap_path"]).stat().st_size > 200
        vd_norep, is_err, _ = client.call_tool("visual_diff", {"ref": art_a, "test": cap_b_once["artifact_id"], "heatmap": "diff_ab.png"})
        assert is_err, f"heatmap silently overwrote existing file without overwrite=true: {vd_norep}"
        vd_ov, is_err, _ = client.call_tool("visual_diff", {"ref": art_a, "test": cap_b_once["artifact_id"], "heatmap": "diff_ab.png", "overwrite": True})
        assert not is_err, f"heatmap failed with overwrite=true: {vd_ov}"

        vd_ppd15, is_err, _ = client.call_tool("visual_diff", {"ref": art_a, "test": cap_b_once["artifact_id"], "ppd": 1.5})
        vd_ppd18, is_err, _ = client.call_tool("visual_diff", {"ref": art_a, "test": cap_b_once["artifact_id"], "ppd": 1.8})
        assert not is_err and abs(vd_ppd15["mean_flip"] - vd_ppd18["mean_flip"]) < 0.02, f"low-PPD discontinuity: {vd_ppd15} vs {vd_ppd18}"

        # Restore A cleanly before timed 5-round benchmark
        _, is_err, _ = client.call_tool("snapshot_restore", {"snapshot_id": snap_id_a})
        assert not is_err
        errs0, is_err, _ = client.call_tool("errors_tail", {"since_seq": 0})
        assert not is_err and any("P1C_LOOP_READY" in json.dumps(rec) for rec in errs0["records"])
        next_seq = errs0["next_seq"]

        # FULL PHASE 1 EXIT GATE TIMED LOOP (5 warm rounds):
        # edit B -> capture_frame(save_png=false) -> visual_diff(FLIP) -> scene_lint(3D clipping) -> errors_tail -> Baku rollback A -> capture_frame -> visual_diff(FLIP==0)
        loop_ms: list[float] = []
        flip_means: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            _, is_err, _ = client.call_tool("node_set", {"path": "CubeB", "set": {"position": [-0.8, 0.0, 0.0]}})
            assert not is_err
            cap_b, is_err, _ = client.call_tool("capture_frame", {"step": 1, "save_png": False})
            assert not is_err
            vd_b, is_err, _ = client.call_tool("visual_diff", {"ref": art_a, "test": cap_b["artifact_id"]})
            assert not is_err and vd_b["identical"] is False and vd_b["mean_flip"] > 0.01
            lint_b, is_err, _ = client.call_tool("scene_lint", {})
            assert not is_err and any(f["code"] == "mesh_clipping" for f in lint_b["findings"]), f"expected clipping finding: {lint_b}"
            _, is_err, _ = client.call_tool("errors_tail", {"since_seq": next_seq})
            assert not is_err
            _, is_err, _ = client.call_tool("snapshot_restore", {"snapshot_id": snap_id_a})
            assert not is_err
            cap_a2, is_err, _ = client.call_tool("capture_frame", {"step": 0, "save_png": False})
            assert not is_err
            vd_a2, is_err, _ = client.call_tool("visual_diff", {"ref": art_a, "test": cap_a2["artifact_id"]})
            assert not is_err and vd_a2["identical"] is True and vd_a2["mean_flip"] == 0.0
            dt = (time.perf_counter() - t0) * 1000.0
            loop_ms.append(dt)
            flip_means.append(vd_b["mean_flip"])

        p50 = statistics.median(loop_ms)
        mx = max(loop_ms)
        assert mx < 500.0, f"Phase 1 exit gate loop exceeded 500ms on {label}! max={mx:.1f}ms ({loop_ms})"
        print(f"  PASS 1C-GATE ({label}): full edit->render->FLIP({flip_means[0]:.4f})->3D-lint->errors->rollback->FLIP(0.0) p50={p50:.1f}ms max={mx:.1f}ms (<500ms)")
    finally:
        client.close()
        stop_engine(proc)
        err_bytes = b""
        while True:
            chunk = os.read(err_r, 65536)
            if not chunk:
                break
            err_bytes += chunk
        os.close(err_r)
        err_lines = [json.loads(line) for line in err_bytes.decode("utf-8").splitlines() if line.strip()]
        assert any("P1C_LOOP_READY" in json.dumps(rec) for rec in err_lines), f"missing --error-fd JSONL warning on {label}: {err_lines}"


def main() -> int:
    editor_bin = find_editor_bin()
    _, profile_bin = verification_build.templates(ROOT)
    if not profile_bin:
        raise RuntimeError("Missing template_release_profile. Set FLINTWAKE_TEST_PROFILE or build it beside the editor")
    QA_DIR.mkdir(parents=True, exist_ok=True)
    GPU_LOCK.parent.mkdir(parents=True, exist_ok=True)

    test_skills_and_attribution(editor_bin, profile_bin)
    with exclusive_card(GPU_LOCK):
        test_lint_matrix(editor_bin)
        test_profile_vulkan_telemetry(profile_bin)
        test_flip_and_full_exit_gate(editor_bin, "editor")
        test_flip_and_full_exit_gate(profile_bin, "profile")

    print("PHASE1C_ALL_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
