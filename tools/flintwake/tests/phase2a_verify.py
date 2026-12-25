#!/usr/bin/env python3
"""Automated Milestone 2A verification suite for Flintwake Engine.

Verifies:
  1. Flintwake .5 API hashes & zero Ffx/FSR3 dynamic exports.
  2. ErrorPipe fd-only telemetry lane (zero errors_tail eviction), authoritative run_summary,
     and broken-shader certification (capture_frame.render_valid == False on broken shader).
  3. Live VK_EXT_memory_budget adaptive residency on RTX 4060, single-discount VMA fallback
     (FLINTWAKE_DISABLE_VK_MEMORY_BUDGET=1), and live VRAM usage tracking.
  4. Vulkan --gpu-validation=sync fail-closed without layers, --flintwake-syncval-canary firing
     SYNC-HAZARD-READ-AFTER-WRITE, clean Forward+ render + --pso-telemetry + scene_info.pso.
  5. RenderingServer.force_draw() pre-draw SceneTree transform flush.
  6. MIT AMD FSR 3.1.4 native GLSL + FWUpscalerV1 Tier-1 loader (live compute plugin, mid-stream
     fallback, symlink rejection) on the RTX 4060, and on Intel Mesa ANV where intel_chip.py allows it, under
     --gpu-validation=sync.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

import intel_chip

from gpu_queue import exclusive_card
from test_api_compatibility import EXPECTED_CORE_HASH, EXPECTED_EDITOR_HASH
from phase1b_verify import (
    FlintwakeMcpClient,
    GPU_LOCK,
    ROOT,
    clean_env,
    find_editor_bin,
    make_3d_project,
    stop_engine,
    wait_for_socket,
)

QA_DIR = pathlib.Path("/var/tmp/flintwake-qa/verify-phase2a")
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


def test_api_hashes_and_symbols(editor: pathlib.Path) -> None:
    print("[2A-1] Checking Flintwake .5 API hashes and dynamic symbol hygiene...", flush=True)
    work = QA_DIR / "api-hashes"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    r = subprocess.run(
        [str(editor), "--headless", "--dump-extension-api"],
        cwd=work,
        env=clean_env(),
        text=True,
        capture_output=True,
        timeout=60,
        check=True,
    )
    api = json.loads((work / "extension_api.json").read_text())
    # Verify via dump-extension-api header or stdout/native_structures? Wait: also verify via
    # --verbose --headless --quit which logs Core/Editor API hash? No, let's check both stdout
    # and the classdb/api hash printed by Godot or scripts. Let's check exact header fields.
    assert api["header"]["version_major"] == 4 and api["header"]["version_minor"] == 8, api["header"]
    # Also run --dump-gdextension-interface? No, verify CORE/EDITOR hashes via --test or C# / python check
    # Actually Godot prints CORE API HASH / EDITOR API HASH in stdout when running with --headless --dump-extension-api? Let's check!
    combined = r.stdout + "\n" + r.stderr
    core_m = re.search(r"CORE API HASH:\s*(\d+)", combined)
    editor_m = re.search(r"EDITOR API HASH:\s*(\d+)", combined)
    if not core_m or not editor_m:
        # Godot prints hashes on --dump-extension-api only with --verbose, or on startup with --verbose.
        r2 = subprocess.run(
            [str(editor), "--headless", "--verbose", "--quit"],
            cwd=work,
            env=clean_env(),
            text=True,
            capture_output=True,
            timeout=60,
            check=True,
        )
        combined = r2.stdout + "\n" + r2.stderr
        core_m = re.search(r"CORE API HASH:\s*(\d+)", combined)
        editor_m = re.search(r"EDITOR API HASH:\s*(\d+)", combined)
    assert core_m and core_m.group(1) == EXPECTED_CORE_HASH, f"Unexpected CORE API HASH: {core_m}"
    assert editor_m and editor_m.group(1) == EXPECTED_EDITOR_HASH, f"Unexpected EDITOR API HASH: {editor_m}"

    nm = subprocess.run(["nm", "-D", str(editor)], text=True, capture_output=True, check=True)
    leaked = [
        line for line in nm.stdout.splitlines()
        if re.search(r"\b(ffx[A-Z_]|fsr3|flintwake_upscaler)", line, re.IGNORECASE)
    ]
    assert not leaked, f"Unexpected dynamic symbol exports: {leaked[:10]}"
    print(f"  PASS: CORE={core_m.group(1)}, EDITOR={editor_m.group(1)}, 0 Ffx/FSR3 dynamic exports", flush=True)


def test_error_pipe_shader_cert_and_vram(editor: pathlib.Path) -> None:
    print("[2A-2] Testing ErrorPipe telemetry lane, shader-error certification, VRAM budget & PSO telemetry...", flush=True)
    work = QA_DIR / "vram-mcp"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    sock_dir = work / "sock"
    sock_dir.mkdir(mode=0o700)
    proj = work / "proj"
    make_3d_project(proj)
    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "var _textures: Array = []\n"
        "func _ready() -> void:\n"
        "\tif OS.get_environment('FW_ALLOC_VRAM') == '1':\n"
        "\t\tfor i in range(6):\n"
        "\t\t\tvar img := Image.create_empty(2048, 2048, false, Image.FORMAT_RGBA8)\n"
        "\t\t\timg.fill(Color(0.2, 0.4, 0.6, 1.0))\n"
        "\t\t\t_textures.append(ImageTexture.create_from_image(img))\n"
    )

    with exclusive_card(GPU_LOCK):

        # 1) Clean RTX 4060 run with VK_EXT_memory_budget + --gpu-validation=sync + --pso-telemetry
        sock1 = sock_dir / "clean.sock"
        ev1 = work / "clean.jsonl"
        env1 = layers_env(clean_env())
        env1["FW_ALLOC_VRAM"] = "1"
        with ev1.open("w") as f1:
            proc = subprocess.Popen(
                [
                    str(editor),
                    "--path", str(proj),
                    "--display-driver", "offscreen",
                    "--audio-driver", "Dummy",
                    "--gpu-validation=sync",
                    "--pso-telemetry",
                    f"--error-fd={f1.fileno()}",
                    f"--mcp-socket={sock1}",
                ],
                env=env1,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                pass_fds=(f1.fileno(),),
            )
            cli = None
            try:
                wait_for_socket(sock1, proc)
                cli = FlintwakeMcpClient(str(sock1))
                cli.connect()
                info = call_ok(cli, "scene_info")
                assert "RTX 4060" in info.get("gpu_device", ""), info
                vram = info["vram"]
                assert vram["source"] == "vk_ext_memory_budget", vram
                assert vram["is_uma"] is False, vram
                p_idx = vram["primary_heap_index"]
                p_heap = next(h for h in vram["heaps"] if h["index"] == p_idx)
                assert p_heap["device_local"] is True, p_heap
                assert p_heap["size_bytes"] >= 7 * (1 << 30), p_heap
                assert p_heap["budget_bytes"] > 0, p_heap
                assert p_heap["usage_bytes"] >= 60 * (1 << 20), p_heap
                assert vram["target_stream_budget_mb"] > 0, vram
                pso = info["pso"]
                assert pso["enabled"] is True and (pso["graphics_count"] + pso["compute_count"]) > 0, pso
                cap = call_ok(cli, "capture_frame", {"path": str(work / "clean.png")})
                assert cap["render_valid"] is True and cap["shader_error_count"] == 0, cap
                err_tail = call_ok(cli, "errors_tail", {"limit": 50})
                assert err_tail["count"] == 0, err_tail
            finally:
                if cli is not None:
                    cli.close()
                stop_engine(proc, expect_clean_sigterm=True)

        recs1 = [json.loads(line) for line in ev1.read_text().splitlines() if line.strip()]
        assert any(r["type"] == "vk_validation_layers" and r["sync"] for r in recs1), recs1[:5]
        bad_vk = [r for r in recs1 if r["type"] == "vk_validation" and (r.get("severity") == "error" or r.get("is_sync_hazard"))]
        assert not bad_vk, bad_vk
        pso_evs = [r for r in recs1 if r["type"] == "pipeline_compile"]
        assert len(pso_evs) > 50 and any("driver_ns" in r and "spirv_hash" in r for r in pso_evs), len(pso_evs)
        assert all(re.fullmatch(r"[0-9a-f]{16}", r["spirv_hash"]) for r in pso_evs), [r["spirv_hash"] for r in pso_evs if not re.fullmatch(r"[0-9a-f]{16}", r["spirv_hash"])][:5]
        eseqs = [r["eseq"] for r in recs1 if "eseq" in r]
        assert eseqs == sorted(eseqs) and len(eseqs) == len(set(eseqs)), "Non-monotonic eseq detected"
        sum1 = [r for r in recs1 if r["type"] == "run_summary"]
        assert len(sum1) == 1 and sum1[0]["clean_shutdown"] is True and sum1[0]["errors"] == 0 and sum1[0]["dropped_telemetry"] == 0 and sum1[0]["frame"] > 0, sum1
        assert recs1[-1]["type"] == "run_summary", recs1[-1]
        print(
            f"  PASS clean RTX 4060: source={vram['source']}, budget={p_heap['budget_bytes'] / (1<<30):.2f} GiB, "
            f"usage={p_heap['usage_bytes'] / (1<<20):.1f} MiB, pso_events={len(pso_evs)}, 0 sync hazards",
            flush=True,
        )

        # 2) Fallback test: FLINTWAKE_DISABLE_VK_MEMORY_BUDGET=1 -> single-discount vma_estimate (exact 80%)
        sock2 = sock_dir / "fallback.sock"
        ev2 = work / "fallback.jsonl"
        env2 = clean_env()
        env2["FLINTWAKE_DISABLE_VK_MEMORY_BUDGET"] = "1"
        with ev2.open("w") as f2:
            proc = subprocess.Popen(
                [
                    str(editor),
                    "--path", str(proj),
                    "--display-driver", "offscreen",
                    "--audio-driver", "Dummy",
                    f"--error-fd={f2.fileno()}",
                    f"--mcp-socket={sock2}",
                ],
                env=env2,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                pass_fds=(f2.fileno(),),
            )
            cli = None
            try:
                wait_for_socket(sock2, proc)
                cli = FlintwakeMcpClient(str(sock2))
                cli.connect()
                vram2 = call_ok(cli, "scene_info")["vram"]
                assert vram2["source"] == "vma_estimate", vram2
                p_heap2 = next(h for h in vram2["heaps"] if h["index"] == vram2["primary_heap_index"])
                expected_eff = int(p_heap2["size_bytes"] * 0.80)
                assert abs(vram2["effective_budget_bytes"] - expected_eff) <= 4096, (vram2, expected_eff)
            finally:
                if cli is not None:
                    cli.close()
                stop_engine(proc, expect_clean_sigterm=True)
        print(f"  PASS VMA fallback: source={vram2['source']}, effective={vram2['effective_budget_bytes'] / (1<<30):.2f} GiB (exact 80%)", flush=True)

        # 3) Broken-shader certification test: exit 0 STILL marks capture_frame.render_valid == False & run_summary.shader_errors >= 1
        bad_proj = work / "bad_shader_proj"
        make_3d_project(bad_proj)
        (bad_proj / "main.gd").write_text(
            "extends Node3D\n"
            "func _ready() -> void:\n"
            "\tvar s := Shader.new()\n"
            "\ts.code = 'shader_type spatial; void fragment() { mat3 m = -mat3(1.0); ALBEDO = m[0]; }'\n"
            "\tvar m := ShaderMaterial.new()\n"
            "\tm.shader = s\n"
            "\tvar mi := MeshInstance3D.new()\n"
            "\tmi.mesh = BoxMesh.new()\n"
            "\tmi.material_override = m\n"
            "\tadd_child(mi)\n"
        )
        sock3 = sock_dir / "bad_shader.sock"
        ev3 = work / "bad_shader.jsonl"
        with ev3.open("w") as f3:
            proc = subprocess.Popen(
                [
                    str(editor),
                    "--path", str(bad_proj),
                    "--display-driver", "offscreen",
                    "--audio-driver", "Dummy",
                    f"--error-fd={f3.fileno()}",
                    f"--mcp-socket={sock3}",
                ],
                env=clean_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                pass_fds=(f3.fileno(),),
            )
            cli = None
            try:
                wait_for_socket(sock3, proc)
                cli = FlintwakeMcpClient(str(sock3))
                cli.connect()
                cap3 = call_ok(cli, "capture_frame", {"path": str(work / "bad_shader.png")})
                assert cap3["render_valid"] is False, cap3
                assert cap3["shader_error_count"] >= 1, cap3
            finally:
                if cli is not None:
                    cli.close()
                stop_engine(proc, expect_clean_sigterm=True)
        recs3 = [json.loads(line) for line in ev3.read_text().splitlines() if line.strip()]
        sum3 = [r for r in recs3 if r["type"] == "run_summary"]
        assert len(sum3) == 1 and sum3[0]["shader_errors"] >= 1 and sum3[0]["exit_code"] == 0, sum3
        print(f"  PASS broken-shader cert: render_valid=False, shader_error_count={cap3['shader_error_count']}, run_summary.shader_errors={sum3[0]['shader_errors']}", flush=True)


def test_syncval_gates_and_force_draw(editor: pathlib.Path) -> None:
    print("[2A-3] Testing --gpu-validation=sync fail-closed, syncval canary, and force_draw transform flush...", flush=True)
    work = QA_DIR / "syncval-forcedraw"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    proj = work / "proj"
    proj.mkdir()
    (proj / "project.godot").write_text('config_version=5\n[application]\nconfig/name="FDTest"\nrun/main_scene="res://main.tscn"\n')
    (proj / "main.tscn").write_text(
        '[gd_scene load_steps=3 format=3]\n'
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n'
        '[sub_resource type="StandardMaterial3D" id="m"]\nshading_mode = 0\nalbedo_color = Color(0, 1, 0, 1)\n'
        '[sub_resource type="BoxMesh" id="b"]\nmaterial = SubResource("m")\nsize = Vector3(2, 2, 2)\n'
        '[node name="Root" type="Node3D"]\nscript = ExtResource("1")\n'
        '[node name="Cam" type="Camera3D" parent="."]\ntransform = Transform3D(1,0,0,0,1,0,0,0,1,0,0,3)\n'
        '[node name="Box" type="MeshInstance3D" parent="."]\ntransform = Transform3D(1,0,0,0,1,0,0,0,1,10,0,0)\nmesh = SubResource("b")\n'
    )
    (proj / "main.gd").write_text(
        "extends Node3D\n"
        "func _ready() -> void:\n"
        "\t$Box.position = Vector3.ZERO\n"
        "\tRenderingServer.force_draw(true, 0.0)\n"
        "\tvar img := get_viewport().get_texture().get_image()\n"
        "\tvar c := img.get_pixel(img.get_width() / 2, img.get_height() / 2)\n"
        "\tprint('FORCE_DRAW_PIXEL=', c.r, ',', c.g, ',', c.b)\n"
        "\tget_tree().quit(0 if (c.g > 0.5 and c.r < 0.2 and c.b < 0.2) else 7)\n"
    )

    with exclusive_card(GPU_LOCK):

        # 1) Fail-closed when validation layers unavailable
        env_no_layers = clean_env()
        env_no_layers["VK_LAYER_PATH"] = "/nonexistent-flintwake-vk-layers"
        env_no_layers.pop("VK_ADD_LAYER_PATH", None)
        r_fail = subprocess.run(
            [str(editor), "--path", str(proj), "--display-driver", "offscreen", "--audio-driver", "Dummy", "--gpu-validation=sync", "--quit-after", "2"],
            env=env_no_layers,
            text=True,
            capture_output=True,
            timeout=45,
        )
        assert r_fail.returncode != 0, f"Expected fail-closed non-zero exit without layers, got rc=0\n{r_fail.stdout}\n{r_fail.stderr}"
        print(f"  PASS fail-closed without VK_LAYER_KHRONOS_validation (rc={r_fail.returncode})", flush=True)

        # 1b) Invalid CLI arg (--pso-telemetry=oops) must exit non-zero AND report exit_code=1 in run_summary
        bad_cli_ev = work / "bad_cli.jsonl"
        with bad_cli_ev.open("w") as fb:
            r_bad_cli = subprocess.run(
                [str(editor), "--headless", f"--error-fd={fb.fileno()}", "--pso-telemetry=oops", "--version"],
                env=clean_env(),
                text=True,
                capture_output=True,
                pass_fds=(fb.fileno(),),
                timeout=30,
            )
        assert r_bad_cli.returncode != 0, f"Expected non-zero exit for --pso-telemetry=oops, got {r_bad_cli.returncode}"
        bad_cli_recs = [json.loads(line) for line in bad_cli_ev.read_text().splitlines() if line.strip()]
        bad_sum = [r for r in bad_cli_recs if r["type"] == "run_summary"]
        assert len(bad_sum) == 1 and bad_sum[0]["exit_code"] == 1 and bad_sum[0]["clean_shutdown"] is False, bad_sum
        print("  PASS --pso-telemetry=oops fail-closed + accurate run_summary exit_code=1", flush=True)

        # 2) Syncval negative-control canary fires SYNC-HAZARD-READ-AFTER-WRITE
        canary_ev = work / "canary.jsonl"
        with canary_ev.open("w") as fc:
            r_can = subprocess.run(
                [
                    str(editor), "--path", str(proj),
                    "--display-driver", "offscreen", "--audio-driver", "Dummy",
                    "--gpu-validation=sync", "--flintwake-syncval-canary",
                    f"--error-fd={fc.fileno()}",
                    "--quit-after", "2",
                ],
                env=layers_env(clean_env()),
                text=True,
                capture_output=True,
                pass_fds=(fc.fileno(),),
                timeout=60,
            )
        can_recs = [json.loads(line) for line in canary_ev.read_text().splitlines() if line.strip()]
        hazards = [
            r for r in can_recs
            if r["type"] == "vk_validation"
            and r.get("is_sync_hazard") is True
            and "SYNC-HAZARD-READ-AFTER-WRITE" in str(r.get("message_id_name", ""))
        ]
        assert hazards, f"Canary failed to trigger SYNC-HAZARD-READ-AFTER-WRITE (rc={r_can.returncode}): {can_recs}"
        print(f"  PASS syncval canary fired {hazards[0]['message_id_name']} (rc={r_can.returncode})", flush=True)

        # 3) force_draw transform flush (box moved x=10->0 in _ready immediately renders green)
        r_fd = subprocess.run(
            [str(editor), "--path", str(proj), "--display-driver", "offscreen", "--audio-driver", "Dummy"],
            env=clean_env(),
            text=True,
            capture_output=True,
            timeout=45,
        )
        assert r_fd.returncode == 0 and "FORCE_DRAW_PIXEL=" in r_fd.stdout, f"force_draw failed rc={r_fd.returncode}\n{r_fd.stdout}\n{r_fd.stderr}"
        pix_line = next(l for l in r_fd.stdout.splitlines() if "FORCE_DRAW_PIXEL=" in l)
        print(f"  PASS force_draw transform flush ({pix_line.strip()})", flush=True)


def test_temporal_upscalers() -> bool:
    """Returns whether the Intel chip was tested too."""
    print("[2A-4] Running MIT FSR 3.1.4 + FWUpscalerV1 suite (RTX 4060, then Intel ANV)...", flush=True)
    script = ROOT / "tools/flintwake/tests/temporal_upscaler_verify.py"
    subprocess.run([sys.executable, str(script), "--require-device", "RTX 4060"], check=True)
    if intel_chip.skipped("2A-4 on Intel ANV"):
        return False
    subprocess.run([sys.executable, str(script), "--require-device", "Intel"], env={**os.environ, "VK_DRIVER_FILES": str(intel_chip.DRIVER)}, check=True)
    return True


def main() -> int:
    editor = find_editor_bin().resolve()
    QA_DIR.mkdir(parents=True, exist_ok=True)
    test_api_hashes_and_symbols(editor)
    test_error_pipe_shader_cert_and_vram(editor)
    test_syncval_gates_and_force_draw(editor)
    intel = test_temporal_upscalers()
    print("PHASE2A_ALL_PASS" + ("" if intel else " (Intel chip SKIPPED, not tested)"), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
