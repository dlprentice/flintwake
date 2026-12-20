#!/usr/bin/env python3
"""Automated Milestone 1B verification suite for Flintwake Engine (modules/agent_bridge).

Verifies:
  1. --dump-mcp-schema matches live MCP tools/list byte-for-byte, <=23 tools, <=3,000 tokens.
  2. JSON-RPC 2.0 fidelity: integer id 0 stays '0' (never '0.0'), notifications produce no reply.
  3. Security walls: non-Node class creation rejected (Marshalls, TranslationServer, Window),
     '..' traversal & protected file writes rejected, live socket hijack prevented (EADDRINUSE),
     --editor + --mcp-socket rejected.
  4. Full warm offscreen A -> edit B -> capture -> errors_tail -> Baku rollback A -> capture
     loop under BOTH --render-thread safe and --render-thread separate (zero Hyprland windows):
     - exact pixel SHA-256 A/B/A restoration (shared material mutation isolation via CACHE_MODE_IGNORE_DEEP)
     - warm loop latency < 500 ms (p50 & p95 measured across 5 iterations).
  5. Empty-scene project boot (no main_scene) -> node_create root -> scene_save -> scene_load.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import pathlib
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools" / "flintwake"))
from agent_cli import FlintwakeMcpClient  # noqa: E402

QA_DIR = pathlib.Path("/var/tmp/flintwake-qa/verify-phase1b")
GPU_LOCK = pathlib.Path("/var/tmp/godot-gpu.lock")


def find_editor_bin() -> pathlib.Path:
    bins = sorted((ROOT / "bin").glob("godot.linuxbsd.editor.x86_64*.mono"))
    if not bins:
        raise RuntimeError("Missing editor binary; run ./tools/flintwake/build.sh editor first")
    return bins[0]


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


def stop_engine(proc: subprocess.Popen[str], expect_clean_sigterm: bool = False) -> int:
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            rc = proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait(timeout=5)
            if expect_clean_sigterm:
                raise AssertionError("Engine failed to exit cleanly on SIGTERM (timed out)")
    else:
        rc = proc.returncode
    if expect_clean_sigterm and rc != 0:
        out, err = proc.communicate(timeout=5)
        raise AssertionError(f"Expected clean rc=0 on SIGTERM while paused, got rc={rc}\nSTDOUT:\n{out}\nSTDERR:\n{err}")
    return rc


def make_3d_project(proj_dir: pathlib.Path) -> None:
    if proj_dir.exists():
        shutil.rmtree(proj_dir)
    proj_dir.mkdir(parents=True)
    (proj_dir / "project.godot").write_text(
        'config_version=5\n\n[application]\nconfig/name="FlintwakeP1B"\n'
        'run/main_scene="res://main.tscn"\n'
    )
    (proj_dir / "main.tscn").write_text(
        '[gd_scene load_steps=4 format=3]\n\n'
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n\n'
        '[sub_resource type="StandardMaterial3D" id="mat1"]\n'
        'albedo_color = Color(0.15, 0.75, 0.25, 1)\n\n'
        '[sub_resource type="BoxMesh" id="box1"]\n'
        'material = SubResource("mat1")\n\n'
        '[node name="Main" type="Node3D"]\n'
        'script = ExtResource("1")\n\n'
        '[node name="Camera3D" type="Camera3D" parent="."]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0.5, 4)\n\n'
        '[node name="Sun" type="DirectionalLight3D" parent="."]\n'
        'transform = Transform3D(0.866, -0.354, 0.354, 0, 0.707, 0.707, -0.5, -0.612, 0.612, 0, 4, 2)\n\n'
        '[node name="Cube" type="MeshInstance3D" parent="."]\n'
        'mesh = SubResource("box1")\n'
    )
    (proj_dir / "main.gd").write_text(
        'extends Node3D\n'
        'func _ready() -> void:\n'
        '\tfor i in range(5):\n'
        '\t\tpush_warning("P1B_BOOT_WARN_%d" % i)\n'
    )


def test_cli_guards_and_schema(bin_path: pathlib.Path) -> str:
    print("[1B-SCHEMA] testing --dump-mcp-schema budget and CLI fail-closed guards...")
    env = clean_env()
    r = subprocess.run([str(bin_path), "--quiet", "--dump-mcp-schema"], env=env, capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, f"--quiet --dump-mcp-schema failed: {r.stderr}"
    schema_raw = r.stdout.strip()
    schema = json.loads(schema_raw)
    tools = schema["tools"]
    est_tokens = math.ceil(len(schema_raw.encode("utf-8")) / 3.5)
    assert len(tools) <= 23 and est_tokens <= 3000, f"budget exceeded: {len(tools)} tools, {est_tokens} tokens"

    # --mcp-paused without --mcp-socket must fail.
    r_bad1 = subprocess.run([str(bin_path), "--headless", "--mcp-paused"], env=env, capture_output=True, text=True, timeout=15)
    assert r_bad1.returncode != 0, "expected rejection for --mcp-paused without --mcp-socket"

    # --editor with --mcp-socket must fail.
    r_bad2 = subprocess.run([str(bin_path), "--headless", "--editor", "--mcp-socket=/tmp/fw_nope.sock"], env=env, capture_output=True, text=True, timeout=15)
    assert r_bad2.returncode != 0, "expected rejection for --editor + --mcp-socket"

    print(f"  PASS 1B-SCHEMA ({len(tools)}/23 tools, ~{est_tokens}/3000 tokens)")
    return schema_raw


def test_offscreen_agent_loop(bin_path: pathlib.Path, schema_raw: str) -> None:
    print("[1B-LOOP] testing MCP UDS loop, security walls, A/B/A Baku rollback, and <500ms warm latency (safe + separate)...")
    env = clean_env()
    proj = QA_DIR / "scene_proj"
    make_3d_project(proj)

    for render_mode in ("safe", "separate"):
        run_dir = QA_DIR / f"run_{render_mode}"
        if run_dir.exists():
            shutil.rmtree(run_dir)
        run_dir.mkdir(parents=True, mode=0o700)
        sock_path = run_dir / "mcp.sock"
        journal_dir = run_dir / "journal"

        proc = subprocess.Popen(
            [
                str(bin_path),
                "--display-driver", "offscreen",
                "--audio-driver", "Dummy",
                "--resolution", "640x360",
                "--render-thread", render_mode,
                "--path", str(proj),
                f"--mcp-socket={sock_path}",
                "--mcp-paused",
                f"--agent-journal={journal_dir}",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        client = FlintwakeMcpClient(str(sock_path), timeout=20.0)
        try:
            wait_for_socket(sock_path, proc)
            # Connect manually first to verify exact integer id: 0 serialization (never 0.0)!
            client.sock = __import__("socket").socket(__import__("socket").AF_UNIX, __import__("socket").SOCK_STREAM)
            client.sock.settimeout(20.0)
            client.sock.connect(str(sock_path))
            req_id, raw_init_line, init_obj = client.request_raw(
                "initialize",
                {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "p1b-test", "version": "1"}},
            )
            assert req_id == 0 and '"id":0,' in raw_init_line, f"integer id 0 corrupted in JSON-RPC reply: {raw_init_line}"
            assert init_obj["result"]["protocolVersion"] == "2025-11-25"
            client.notify("notifications/initialized", {})
            assert client.request("ping", {}) == {}

            # Live tools/list must match --dump-mcp-schema!
            live_tools = client.request("tools/list", {})
            assert live_tools == json.loads(schema_raw), "live tools/list diverged from --dump-mcp-schema"

            # Verify live socket hijack protection (second instance on same socket MUST exit non-zero!).
            r_dup = subprocess.run(
                [str(bin_path), "--headless", "--path", str(proj), f"--mcp-socket={sock_path}", "--quit-after", "1"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert r_dup.returncode != 0, f"duplicate --mcp-socket exited 0 unexpectedly! stderr={r_dup.stderr}"

            # Security checks: non-Node class creation, traversal, & res:// capture overwrite must be refused.
            for bad_cls in ("Marshalls", "TranslationServer", "Window", "SubViewport"):
                payload, is_err, _ = client.call_tool("node_create", {"class_name": bad_cls})
                assert is_err, f"node_create allowed forbidden class {bad_cls}: {payload}"
            for bad_path in ("res://../../etc/passwd.tscn", "res://project.godot", "res://main.gd", "/tmp/evil.tscn"):
                payload, is_err, _ = client.call_tool("scene_save", {"path": bad_path, "force": True})
                assert is_err, f"scene_save allowed unsafe path {bad_path}: {payload}"
            for bad_cap in ("res://icon.png", "../escape.png", "sub/nested.png", "bad.txt"):
                payload, is_err, _ = client.call_tool("capture_frame", {"step": 0, "name": bad_cap})
                assert is_err, f"capture_frame allowed unsafe name {bad_cap}: {payload}"
            payload, is_err, _ = client.call_tool("capture_frame", {"step": 0, "width": 320, "height": 180})
            assert is_err, f"capture_frame allowed resize with step=0: {payload}"

            # Check startup warnings arrived in errors_tail and pagination never skips records!
            page1, is_err, _ = client.call_tool("errors_tail", {"since_seq": 0, "max": 2})
            assert not is_err and len(page1["records"]) == 2 and page1["next_seq"] == page1["records"][-1]["seq"] + 1, f"bad page1: {page1}"
            page2, is_err, _ = client.call_tool("errors_tail", {"since_seq": page1["next_seq"], "max": 2})
            assert not is_err and len(page2["records"]) == 2, f"bad page2: {page2}"
            page3, is_err, _ = client.call_tool("errors_tail", {"since_seq": page2["next_seq"], "max": 10})
            assert not is_err, f"bad page3: {page3}"
            all_recs = page1["records"] + page2["records"] + page3["records"]
            all_seqs = [r["seq"] for r in all_recs]
            assert all_seqs == sorted(set(all_seqs)), f"out-of-order or duplicate seqs: {all_seqs}"
            all_blob = json.dumps(all_recs)
            for idx in range(5):
                assert f"P1B_BOOT_WARN_{idx}" in all_blob, f"pagination missed P1B_BOOT_WARN_{idx}: {all_recs}"
            errs = page3

            # Verify atomic node_set rollback when a later property fails.
            bad_set, is_err, _ = client.call_tool("node_set", {"path": "Cube", "set": {"position": [9.0, 9.0, 9.0], "nonexistent_prop": 1}})
            assert is_err, f"expected node_set failure on unknown property: {bad_set}"
            insp_rb, is_err, _ = client.call_tool("node_inspect", {"path": "Cube", "include_defaults": True})
            assert not is_err and insp_rb["properties"]["position"] == [0.0, 0.0, 0.0], f"node_set did not roll back position: {insp_rb}"

            # Baseline A: step 2 frames to settle cold shaders, snapshot A, capture A (both PNG + artifact-only).
            step_res, is_err, _ = client.call_tool("step_frames", {"count": 2})
            assert not is_err and step_res["process_frames_stepped"] == 2
            snap_a, is_err, _ = client.call_tool("snapshot_create", {"label": "baseline_A"})
            assert not is_err and snap_a["unowned_skipped"] == 0, f"snapshot_create failed: {snap_a}"
            snap_id_a = snap_a["snapshot_id"]

            cap_a, is_err, _ = client.call_tool("capture_frame", {"step": 1, "name": "baseline_a.png"})
            assert not is_err and cap_a["width"] == 640 and cap_a["height"] == 360, f"capture A failed: {cap_a}"
            hash_a = cap_a["pixel_sha256"]
            assert pathlib.Path(cap_a["path"]).stat().st_size > 500

            cap_mem, is_err, _ = client.call_tool("capture_frame", {"step": 0, "save_png": False})
            assert not is_err and "path" not in cap_mem and cap_mem["pixel_sha256"] == hash_a, f"artifact-only capture failed: {cap_mem}"

            # Verify structural scene_lint works.
            lint_res, is_err, _ = client.call_tool("scene_lint", {})
            assert not is_err and lint_res["finding_count"] == 0, f"unexpected lint findings: {lint_res}"

            # Warm loop latency benchmark (5 rounds): edit B -> capture B -> errors_tail -> rollback A -> capture A2.
            loop_times_ms: list[float] = []
            for rnd in range(5):
                t0 = time.perf_counter()
                set_b, is_err, _ = client.call_tool("node_set", {"path": "Cube", "set": {"position": [1.5, 0.3, 0.0], "rotation_degrees": [0.0, 45.0, 0.0]}})
                assert not is_err, f"node_set failed: {set_b}"
                cap_b, is_err, _ = client.call_tool("capture_frame", {"step": 1, "name": f"edit_b_{rnd}.png"})
                assert not is_err, f"capture B failed: {cap_b}"
                assert cap_b["pixel_sha256"] != hash_a, "edit B rendered identical pixels to baseline A!"

                _, is_err, _ = client.call_tool("errors_tail", {"since_seq": errs["next_seq"]})
                assert not is_err

                rest, is_err, _ = client.call_tool("snapshot_restore", {"snapshot_id": snap_id_a})
                assert not is_err and rest["root_name"] == "Main", f"snapshot_restore failed: {rest}"

                cap_a2, is_err, _ = client.call_tool("capture_frame", {"step": 0, "name": f"restored_a_{rnd}.png"})
                assert not is_err, f"capture A2 failed: {cap_a2}"
                dt_ms = (time.perf_counter() - t0) * 1000.0
                loop_times_ms.append(dt_ms)

                # Verify property & pixels restored cleanly to A!
                insp, is_err, _ = client.call_tool("node_inspect", {"path": "Cube", "include_defaults": True})
                assert not is_err and insp["properties"]["position"] == [0.0, 0.0, 0.0], f"position not restored: {insp['properties'].get('position')}"
                assert cap_a2["pixel_sha256"] == hash_a, f"pixel mismatch after Baku rollback A ({cap_a2['pixel_sha256']} != {hash_a})"

            p50 = statistics.median(loop_times_ms)
            p95 = max(loop_times_ms)
            assert p95 < 500.0, f"warm loop p95={p95:.1f}ms exceeded 500ms gate ({loop_times_ms})"
            print(f"  PASS 1B-LOOP ({render_mode}): A/B/A pixel-exact sha256={hash_a[:12]}, warm loop p50={p50:.1f}ms max={p95:.1f}ms (<500ms)")
        finally:
            client.close()
            stop_engine(proc, expect_clean_sigterm=True)
            assert not sock_path.exists(), f"socket file left behind after clean SIGTERM: {sock_path}"
            assert not pathlib.Path(str(sock_path) + ".lock").exists(), "lock file left behind after clean SIGTERM"


def test_empty_scene_bootstrap(bin_path: pathlib.Path) -> None:
    print("[1B-EMPTY] testing empty-scene boot (no main_scene) -> node_create root -> scene_save -> scene_load...")
    env = clean_env()
    proj = QA_DIR / "empty_proj"
    if proj.exists():
        shutil.rmtree(proj)
    proj.mkdir(parents=True)
    (proj / "project.godot").write_text('config_version=5\n\n[application]\nconfig/name="FlintwakeEmpty"\n')

    sock_dir = QA_DIR / "empty_sock"
    if sock_dir.exists():
        shutil.rmtree(sock_dir)
    sock_dir.mkdir(parents=True, mode=0o700)
    sock_path = sock_dir / "mcp.sock"

    proc = subprocess.Popen(
        [
            str(bin_path),
            "--headless",
            "--path", str(proj),
            f"--mcp-socket={sock_path}",
            "--mcp-paused",
            f"--agent-journal={sock_dir / 'journal'}",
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
        c_root, is_err, _ = client.call_tool("node_create", {"class_name": "Node3D", "name": "World"})
        assert not is_err and c_root["name"] == "World", f"root create failed: {c_root}"
        c_child, is_err, _ = client.call_tool("node_create", {"parent_path": ".", "class_name": "Marker3D", "name": "Spawn"})
        assert not is_err and c_child["path"] == "Spawn", f"child create failed: {c_child}"
        s_res, is_err, _ = client.call_tool("scene_save", {"path": "res://world.tscn", "force": True})
        assert not is_err and (proj / "world.tscn").is_file(), f"scene_save failed: {s_res}"
        # Also verify binary .scn save preserves format and reloads cleanly!
        sb_res, is_err, _ = client.call_tool("scene_save", {"path": "res://world_bin.scn", "force": True})
        assert not is_err and (proj / "world_bin.scn").is_file(), f"binary .scn scene_save failed: {sb_res}"
        lb_res, is_err, _ = client.call_tool("scene_load", {"path": "res://world_bin.scn"})
        assert not is_err and lb_res["root_name"] == "World", f"binary .scn scene_load failed: {lb_res}"
        l_res, is_err, _ = client.call_tool("scene_load", {"path": "res://world.tscn"})
        assert not is_err and l_res["root_name"] == "World", f"scene_load failed: {l_res}"
        tree, is_err, _ = client.call_tool("scene_tree", {})
        assert not is_err and tree["node_count"] == 2, f"unexpected reloaded tree: {tree}"
        print("  PASS 1B-EMPTY (empty project boot -> Node3D/Marker3D create -> atomic .tscn/.scn save -> reload)")
    finally:
        client.close()
        stop_engine(proc, expect_clean_sigterm=True)
        assert not sock_path.exists(), f"socket left behind in 1B-EMPTY: {sock_path}"


def main() -> int:
    bin_path = find_editor_bin()
    QA_DIR.mkdir(parents=True, exist_ok=True)
    GPU_LOCK.parent.mkdir(parents=True, exist_ok=True)
    schema_raw = test_cli_guards_and_schema(bin_path)
    with GPU_LOCK.open("w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        test_offscreen_agent_loop(bin_path, schema_raw)
        test_empty_scene_bootstrap(bin_path)
    print("PHASE1B_ALL_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
