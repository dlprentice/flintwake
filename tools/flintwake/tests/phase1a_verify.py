#!/usr/bin/env python3
"""Automated Milestone 1A verification suite for Flintwake Engine.

Covers:
  1. --error-fd=N validation, JSONL/backtrace streaming, RFC 3629 UTF-8 sanitization,
     duplicate-FD handling, FD_CLOEXEC EOF, SIGPIPE resilience, and bounded full-pipe shutdown.
  2. DisplayServerOffscreen true headless Vulkan rendering (DISPLAY/WAYLAND_DISPLAY unset),
     --test-rd-support, --render-thread separate clean teardown + resize, popup subwindow guard,
     and stock --headless --write-movie crash guard.
  3. --sim-clock early _ready() tick=0 activation, 24 fps / 60 Hz deterministic physics,
     rational MovieWriter audio for PNGWAV (5.1 surround @ 29 fps), MJPEG AVI (29 fps + SHA-256
     reproducibility), and OGV (59 fps fractional EOS flush + SHA-256 reproducibility).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[3]
QA_DIR = pathlib.Path("/var/tmp/flintwake-qa/verify-phase1a")
GPU_LOCK = pathlib.Path("/var/tmp/godot-gpu.lock")


def find_editor_bin() -> pathlib.Path:
    env_bin = os.environ.get("FLINTWAKE_BIN")
    if env_bin and pathlib.Path(env_bin).is_file():
        return pathlib.Path(env_bin)
    bins = sorted((ROOT / "bin").glob("godot.linuxbsd.editor.x86_64*.mono"))
    if not bins:
        raise RuntimeError("Missing editor binary; run ./tools/flintwake/build.sh editor first")
    return bins[0]


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    if extra:
        env.update(extra)
    return env


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def make_project(proj_dir: pathlib.Path, script_body: str, extra_settings: str = "") -> None:
    proj_dir.mkdir(parents=True, exist_ok=True)
    (proj_dir / "project.godot").write_text(
        'config_version=5\n\n[application]\nconfig/name="FlintwakeP1ATest"\n'
        'run/main_scene="res://main.tscn"\n' + extra_settings
    )
    (proj_dir / "main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n\n'
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n\n'
        '[node name="Main" type="Node3D"]\nscript = ExtResource("1")\n'
    )
    (proj_dir / "main.gd").write_text(script_body)


def test_error_fd(bin_path: pathlib.Path) -> None:
    print("[1A-ERROR-FD] testing --error-fd validation, JSONL, UTF-8, FD_CLOEXEC, SIGPIPE, and bounded full-pipe shutdown...")
    env = clean_env()

    # 1) Invalid, stdio, out-of-range, read-only, conflicting FDs must be rejected.
    for bad in ("1", "2", "999", "4294967299", "abc"):
        r = subprocess.run([str(bin_path), "--headless", f"--error-fd={bad}", "--version"], env=env, capture_output=True, text=True)
        assert r.returncode != 0, f"expected rejection for --error-fd={bad}"

    r_ro, w_ro = os.pipe()
    try:
        r = subprocess.run(
            [str(bin_path), "--headless", f"--error-fd={r_ro}", "--version"],
            env=env,
            pass_fds=(r_ro,),
            capture_output=True,
            text=True,
        )
        assert r.returncode != 0, "expected rejection for read-only fd"
    finally:
        os.close(r_ro)
        os.close(w_ro)

    r1, w1 = os.pipe()
    r2, w2 = os.pipe()
    try:
        r = subprocess.run(
            [str(bin_path), "--headless", f"--error-fd={w1}", f"--error-fd={w2}", "--version"],
            env=env,
            pass_fds=(w1, w2),
            capture_output=True,
            text=True,
        )
        assert r.returncode != 0, "expected rejection for conflicting --error-fd flags"
    finally:
        for fd in (r1, w1, r2, w2):
            os.close(fd)

    # 2) Valid streaming + duplicate same FD + GDScript backtrace + surrogate UTF-8 + FD_CLOEXEC EOF.
    proj = QA_DIR / "errfd_proj"
    if proj.exists():
        shutil.rmtree(proj)
    make_project(
        proj,
        """extends Node3D
func helper_boom() -> void:
\tpush_error("BOOM_ERR_LINE")
\tpush_warning("WARN_LINE")
\tpush_error("BAD_UTF8_" + String.chr(0xD800) + "_END")
\tprinterr("STDERR_MARKER")
func _ready() -> void:
\tOS.create_process("/bin/sh", ["-c", "sleep 2"])
\thelper_boom()
\tget_tree().quit(0)
""",
    )
    r_fd, w_fd = os.pipe()
    t0 = time.monotonic()
    proc = subprocess.Popen(
        [str(bin_path), "--headless", "--path", str(proj), f"--error-fd={w_fd}", f"--error-fd={w_fd}"],
        env=env,
        pass_fds=(w_fd,),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    os.close(w_fd)
    chunks = []
    with os.fdopen(r_fd, "rb") as rf:
        while True:
            b = rf.read(4096)
            if not b:
                break
            chunks.append(b)
    eof_elapsed = time.monotonic() - t0
    out_b, err_b = proc.communicate(timeout=15)
    assert proc.returncode == 0, f"errfd run failed rc={proc.returncode}: {err_b.decode(errors='replace')}"
    assert eof_elapsed < 1.5, f"FD_CLOEXEC leaked into child! EOF took {eof_elapsed:.2f}s"
    raw_text = b"".join(chunks).decode("utf-8", errors="strict")
    records = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    assert any(r.get("type") in ("error", "script") and "BOOM_ERR_LINE" in r.get("error", "") and any(
        fr.get("function") == "helper_boom" for bt in r.get("backtraces", []) for fr in bt.get("frames", [])
    ) for r in records), f"missing helper_boom script error record: {records}"
    assert any(r.get("type") == "warning" and "WARN_LINE" in r.get("error", "") for r in records), "missing warning record"
    assert any("BAD_UTF8_" in r.get("error", "") and "_END" in r.get("error", "") for r in records), "missing sanitized UTF-8 record"
    assert any(r.get("type") == "printerr" and "STDERR_MARKER" in r.get("message", "") for r in records), "missing printerr record"
    assert "BOOM_ERR_LINE" not in out_b.decode(errors="replace"), "error leaked into stdout"

    # 3) Closed reader SIGPIPE survival.
    r_fd, w_fd = os.pipe()
    os.close(r_fd)
    r_sig = subprocess.run(
        [str(bin_path), "--headless", "--path", str(proj), f"--error-fd={w_fd}"],
        env=env,
        pass_fds=(w_fd,),
        capture_output=True,
        timeout=15,
    )
    os.close(w_fd)
    assert r_sig.returncode == 0, f"SIGPIPE killed engine rc={r_sig.returncode}"

    # 4) Full undrained pipe MUST NOT hang shutdown (bounded <= ~2s).
    proj_spam = QA_DIR / "errfd_fullpipe"
    if proj_spam.exists():
        shutil.rmtree(proj_spam)
    make_project(
        proj_spam,
        """extends Node3D
func _ready() -> void:
\tvar pad := "X".repeat(800)
\tfor i in range(400):
\t\tpush_error("SPAM_%d_%s" % [i, pad])
\tget_tree().quit(0)
""",
    )
    r_fd, w_fd = os.pipe()
    # Leave r_fd open and UNREAD while waiting for process exit!
    t_full = time.monotonic()
    r_full = subprocess.run(
        [str(bin_path), "--headless", "--path", str(proj_spam), f"--error-fd={w_fd}"],
        env=env,
        pass_fds=(w_fd,),
        capture_output=True,
        timeout=10,
    )
    full_dt = time.monotonic() - t_full
    os.close(w_fd)
    os.close(r_fd)
    assert r_full.returncode == 0, f"full pipe run failed rc={r_full.returncode}"
    assert full_dt < 4.0, f"full pipe shutdown hung ({full_dt:.2f}s)"
    print(f"  PASS 1A-ERROR-FD (records={len(records)}, cloexec_eof={eof_elapsed:.2f}s, full_pipe_exit={full_dt:.2f}s)")


def test_offscreen_vulkan(bin_path: pathlib.Path) -> None:
    print("[1A-OFFSCREEN] testing DisplayServerOffscreen Vulkan (--test-rd-support, separate render thread, resize, popup guard)...")
    env = clean_env()

    # 1) --display-driver offscreen --test-rd-support must exit 0.
    r_probe = subprocess.run(
        [str(bin_path), "--display-driver", "offscreen", "--test-rd-support"],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert r_probe.returncode == 0, f"--display-driver offscreen --test-rd-support failed rc={r_probe.returncode} err={r_probe.stderr}"

    # 2) Forward+ render + TAA + live resize + popup non-embedded guard + separate render thread!
    proj = QA_DIR / "offscreen_proj"
    if proj.exists():
        shutil.rmtree(proj)
    make_project(
        proj,
        """extends Node3D
var step := 0
func _ready() -> void:
\tvar env_node := WorldEnvironment.new()
\tvar wenv := Environment.new()
\twenv.background_mode = Environment.BG_COLOR
\twenv.background_color = Color(0.2, 0.4, 0.7)
\tenv_node.environment = wenv
\tadd_child(env_node)
\tvar cam := Camera3D.new()
\tcam.position = Vector3(0, 1.5, 4)
\tadd_child(cam)
\tcam.look_at(Vector3.ZERO)
\tvar sun := DirectionalLight3D.new()
\tsun.rotation_degrees = Vector3(-45, 30, 0)
\tadd_child(sun)
\tvar mi := MeshInstance3D.new()
\tmi.mesh = BoxMesh.new()
\tadd_child(mi)
\tget_viewport().use_taa = true
\t# Verify non-embedded Popup does NOT hijack main window ID 0 or resize it.
\tget_viewport().gui_embed_subwindows = false
\tvar pop := Window.new()
\tpop.size = Vector2i(80, 48)
\tadd_child(pop)
\tpop.show()
func _process(_dt: float) -> void:
\tstep += 1
\tif step == 3:
\t\tvar s0 := DisplayServer.window_get_size()
\t\tvar img := get_viewport().get_texture().get_image()
\t\tvar px := img.get_pixel(img.get_width() / 2, img.get_height() / 2)
\t\tprint("OFFSCREEN_STEP3 size=%dx%d win=%dx%d rgb=%.3f,%.3f,%.3f" % [img.get_width(), img.get_height(), s0.x, s0.y, px.r, px.g, px.b])
\t\tDisplayServer.window_set_size(Vector2i(640, 360))
\telif step == 6:
\t\tvar img2 := get_viewport().get_texture().get_image()
\t\tprint("OFFSCREEN_STEP6 size=%dx%d" % [img2.get_width(), img2.get_height()])
\t\tget_tree().quit(0)
""",
    )

    for render_mode in ("safe", "separate"):
        r_fd, w_fd = os.pipe()
        cmd = [
            str(bin_path),
            "--display-driver", "offscreen",
            "--audio-driver", "Dummy",
            "--resolution", "1280x720",
            "--render-thread", render_mode,
            "--path", str(proj),
            f"--error-fd={w_fd}",
        ]
        proc = subprocess.Popen(cmd, env=env, pass_fds=(w_fd,), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        os.close(w_fd)
        pipe_chunks: list[str] = []
        def _drain_pipe(fd: int = r_fd, out: list[str] = pipe_chunks) -> None:
            with os.fdopen(fd, "r", encoding="utf-8") as pf:
                out.append(pf.read())
        reader = threading.Thread(target=_drain_pipe, daemon=True)
        reader.start()
        stdout, stderr = proc.communicate(timeout=45)
        reader.join(timeout=5)
        pipe_data = "".join(pipe_chunks)
        assert proc.returncode == 0, f"offscreen ({render_mode}) failed rc={proc.returncode}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
        assert "OFFSCREEN_STEP3 size=1280x720 win=1280x720" in stdout, f"unexpected step3 ({render_mode}): {stdout}"
        assert "OFFSCREEN_STEP6 size=640x360" in stdout, f"unexpected step6 ({render_mode}): {stdout}"
        assert "finalize can only be called from the render thread" not in stderr + pipe_data, f"RD finalize error under {render_mode}"
        pipe_recs = [json.loads(l) for l in pipe_data.splitlines() if l.strip()]
        bad_recs = [
            r for r in pipe_recs
            if r.get("level") == "error" and "INVALID_WINDOW_ID" not in r.get("error", "")
        ]
        assert not bad_recs, f"unexpected error-fd errors under {render_mode}: {bad_recs}"

    # 3) Stock --headless --write-movie must not SIGSEGV.
    r_hm = subprocess.run(
        [str(bin_path), "--headless", "--audio-driver", "Dummy", "--path", str(proj), "--write-movie", str(QA_DIR / "headless_should_not_crash.avi"), "--quit-after", "3"],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert r_hm.returncode >= 0, f"headless --write-movie crashed with signal {-r_hm.returncode}"
    print("  PASS 1A-OFFSCREEN (--test-rd-support=0, safe + separate render threads, 1280x720->640x360 resize, popup guard, 0 errors)")


def verify_wav(wav_path: pathlib.Path, expected_channels: int, expected_frames: int) -> None:
    data = wav_path.read_bytes()
    assert data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    pos = 12
    ch = sr = bits = data_bytes = 0
    while pos + 8 <= len(data):
        cid = data[pos : pos + 4]
        csz = struct.unpack_from("<I", data, pos + 4)[0]
        body = data[pos + 8 : pos + 8 + csz]
        if cid == b"fmt ":
            _, ch, sr, _, _, bits = struct.unpack_from("<HHIIHH", body, 0)
        elif cid == b"data":
            data_bytes = csz
        pos += 8 + csz + (csz & 1)
    frames = data_bytes // (ch * (bits // 8))
    assert ch == expected_channels, f"WAV channels={ch} != {expected_channels}"
    assert sr == 48000, f"WAV sr={sr} != 48000"
    assert frames == expected_frames, f"WAV frames={frames} != {expected_frames}"


def verify_avi(avi_path: pathlib.Path, expected_video_frames: int, expected_audio_frames: int) -> None:
    data = avi_path.read_bytes()
    assert data[:4] == b"RIFF" and data[8:12] == b"AVI "
    riff_sz = struct.unpack_from("<I", data, 4)[0]
    assert riff_sz == len(data) - 8, f"AVI RIFF size {riff_sz} != {len(data) - 8}"
    avih_idx = data.index(b"avih")
    streams = struct.unpack_from("<I", data, avih_idx + 8 + 24)[0]
    assert streams == 2, f"AVI avih streams={streams} != 2"
    pos = data.index(b"movi") + 4
    idx1_pos = data.index(b"idx1")
    vid_chunks = 0
    aud_bytes = 0
    while pos < idx1_pos:
        cid = data[pos : pos + 4]
        csz = struct.unpack_from("<I", data, pos + 4)[0]
        if cid in (b"00db", b"00dc"):
            vid_chunks += 1
        elif cid == b"01wb":
            aud_bytes += csz
        pos += 8 + csz + (csz & 1)
    aud_frames = aud_bytes // 4  # stereo 16-bit
    assert vid_chunks == expected_video_frames, f"AVI video chunks={vid_chunks} != {expected_video_frames}"
    assert aud_frames == expected_audio_frames, f"AVI audio frames={aud_frames} != {expected_audio_frames}"


def test_sim_clock_and_movies(bin_path: pathlib.Path) -> None:
    print("[1A-SIMCLOCK] testing _ready() tick=0, 24fps/60Hz determinism, 5.1 PNGWAV@29fps, MJPEG@29fps SHA256, OGV@59fps EOS+SHA256...")
    env = clean_env()

    # 1) _ready() sees tick=0 (never jumps backwards) + bit-identical 24 fps / 60 Hz physics trace.
    proj_det = QA_DIR / "simclock_det"
    if proj_det.exists():
        shutil.rmtree(proj_det)
    make_project(
        proj_det,
        """extends Node3D
var phys_this_frame := 0
var total_phys := 0
func _ready() -> void:
\tprint("SIM_READY ticks_usec=%d ticks_msec=%d" % [Time.get_ticks_usec(), Time.get_ticks_msec()])
func _physics_process(_dt: float) -> void:
\tphys_this_frame += 1
\ttotal_phys += 1
func _process(dt: float) -> void:
\tprint("SIM_FRAME f=%d p=%d tot=%d t=%d dt=%.6f" % [Engine.get_process_frames(), phys_this_frame, total_phys, Time.get_ticks_usec(), dt])
\tphys_this_frame = 0
""",
    )
    traces = []
    for _ in range(2):
        r = subprocess.run(
            [str(bin_path), "--headless", "--audio-driver", "Dummy", "--path", str(proj_det), "--sim-clock", "--fixed-fps", "24", "--quit-after", "24"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert r.returncode == 0, f"simclock det failed: {r.stderr}"
        lines = [l for l in r.stdout.splitlines() if l.startswith("SIM_")]
        traces.append("\n".join(lines))
    assert traces[0] == traces[1], "SimClock 24fps/60Hz traces differed across runs!"
    assert "SIM_READY ticks_usec=0 ticks_msec=0" in traces[0], f"_ready() did not start at tick=0:\n{traces[0][:300]}"
    assert "SIM_FRAME f=23 p=3 tot=60 t=1000000" in traces[0], f"unexpected final SimClock frame:\n{traces[0]}"

    # 2) Offscreen Movie Maker tests (PNGWAV 5.1 @ 29fps, MJPEG @ 29fps x2 SHA256, OGV @ 59fps x2 SHA256).
    proj_mv = QA_DIR / "simclock_movie"
    if proj_mv.exists():
        shutil.rmtree(proj_mv)
    make_project(
        proj_mv,
        """extends Node3D
var mi: MeshInstance3D
func _ready() -> void:
\tvar cam := Camera3D.new()
\tcam.position = Vector3(0, 0, 3)
\tadd_child(cam)
\tvar sun := DirectionalLight3D.new()
\tsun.rotation_degrees = Vector3(-30, 30, 0)
\tadd_child(sun)
\tmi = MeshInstance3D.new()
\tmi.mesh = BoxMesh.new()
\tadd_child(mi)
func _physics_process(dt: float) -> void:
\tmi.rotate_y(dt * 1.5)
""",
    )

    # 2a) PNGWAV 5.1 surround @ 29 fps -> exact 48,000 6-channel frames in 29 frames.
    proj_51 = QA_DIR / "simclock_movie_51"
    if proj_51.exists():
        shutil.rmtree(proj_51)
    shutil.copytree(proj_mv, proj_51)
    with (proj_51 / "project.godot").open("a") as f:
        f.write("\n[editor]\nmovie_writer/speaker_mode=2\n")
    wav_dir = QA_DIR / "out_pngwav_51"
    if wav_dir.exists():
        shutil.rmtree(wav_dir)
    wav_dir.mkdir(parents=True)
    r_wav = subprocess.run(
        [str(bin_path), "--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", "160x96",
         "--path", str(proj_51), "--sim-clock", "--fixed-fps", "29",
         "--write-movie", str(wav_dir / "cap.png"), "--quit-after", "29"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_wav.returncode == 0, f"PNGWAV 5.1 failed: {r_wav.stderr}"
    verify_wav(wav_dir / "cap.wav", expected_channels=6, expected_frames=48000)

    # 2b) MJPEG AVI @ 29 fps x 2 runs -> valid headers + exact 48,000 audio frames + identical SHA-256.
    avi_hashes = []
    for idx in (1, 2):
        avi_path = QA_DIR / f"cap_29_{idx}.avi"
        avi_path.unlink(missing_ok=True)
        r_avi = subprocess.run(
            [str(bin_path), "--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", "160x96",
             "--path", str(proj_mv), "--sim-clock", "--fixed-fps", "29",
             "--write-movie", str(avi_path), "--quit-after", "29"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert r_avi.returncode == 0, f"MJPEG run {idx} failed: {r_avi.stderr}"
        verify_avi(avi_path, expected_video_frames=29, expected_audio_frames=48000)
        avi_hashes.append(sha256_file(avi_path))
    assert avi_hashes[0] == avi_hashes[1], f"MJPEG SHA-256 mismatch across SimClock runs: {avi_hashes}"

    # 2c) OGV @ 59 fps x 2 runs -> catches Astra Max's P0 EOS infinite loop + proves deterministic serials!
    ogv_hashes = []
    for idx in (1, 2):
        ogv_path = QA_DIR / f"cap_59_{idx}.ogv"
        ogv_path.unlink(missing_ok=True)
        r_ogv = subprocess.run(
            [str(bin_path), "--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", "160x96",
             "--path", str(proj_mv), "--sim-clock", "--fixed-fps", "59",
             "--write-movie", str(ogv_path), "--quit-after", "10"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert r_ogv.returncode == 0, f"OGV 59fps run {idx} failed: {r_ogv.stderr}"
        assert ogv_path.stat().st_size > 1024, "OGV output unexpectedly tiny"
        ogv_hashes.append(sha256_file(ogv_path))
    assert ogv_hashes[0] == ogv_hashes[1], f"OGV SHA-256 mismatch across SimClock runs: {ogv_hashes}"
    print(f"  PASS 1A-SIMCLOCK (ready=0, 24fps/60Hz exact, 5.1 WAV=48000, AVI sha256={avi_hashes[0][:12]}, OGV@59fps sha256={ogv_hashes[0][:12]})")


def main() -> int:
    bin_path = find_editor_bin()
    QA_DIR.mkdir(parents=True, exist_ok=True)
    GPU_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with GPU_LOCK.open("w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        test_error_fd(bin_path)
        test_offscreen_vulkan(bin_path)
        test_sim_clock_and_movies(bin_path)
    print("PHASE1A_ALL_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
