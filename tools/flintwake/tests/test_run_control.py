"""Stopping a run, reading its errors and recording it must be dependable for a script that starts the engine.

Runs headless, on Linux, except for films: those need a Vulkan driver. See csharp_project.py for how to test another build.
"""
from __future__ import annotations

import os
import re
import resource
import signal
import socket
import subprocess
import time

import pytest
from csharp_project import BINARY, isolated_env

STUCK = "extends Node\nfunc _process(_d):\n\tprint('STUCK')\n\twhile true:\n\t\tpass\n"
IDLE = "extends Node\nfunc _ready():\n\tprint('IDLE')\n"
SAVES = "extends Node\nfunc _ready():\n\tprint('READY')\nfunc _exit_tree():\n\tOS.delay_msec(3000)\n\tprint('SAVED')\n"
CHATTY = "extends Node\nfunc _ready():\n\tfor i in 500:\n\t\tprint('LINE %d ' % i + 'x'.repeat(1000))\n\tget_tree().quit()\n"


def project(tmp_path, script: str, node: str = "Node", settings: str = ""):
    game = tmp_path / "game"
    game.mkdir()
    (game / "project.godot").write_text(
        'config_version=5\n[application]\nconfig/name="Run"\nrun/main_scene="res://Main.tscn"\nrun/flush_stdout_on_print=true\n' + settings
    )
    (game / "Main.gd").write_text(script)
    (game / "Main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n[ext_resource type="Script" path="res://Main.gd" id="1"]\n'
        f'[node name="Main" type="{node}"]\nscript = ExtResource("1")\n'
    )
    return game


def start_with_bridge(tmp_path, script: str, ready: str) -> tuple[subprocess.Popen, str]:
    socket = str(tmp_path / "s")
    run = subprocess.Popen(
        [str(BINARY), "--headless", "--path", str(project(tmp_path, script)), f"--mcp-socket={socket}"],
        env=isolated_env(tmp_path), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
    )
    for line in run.stdout:
        if ready in line:
            return run, socket
    raise AssertionError(f"the engine exited with {run.wait()} before printing {ready!r}")


def test_one_stop_signal_ends_a_run_whose_script_never_returns(tmp_path):
    run, _ = start_with_bridge(tmp_path, STUCK, "STUCK")
    try:
        run.send_signal(signal.SIGTERM)
        assert run.wait(timeout=15) == -signal.SIGTERM
    finally:
        run.kill()


def test_a_second_stop_signal_ends_it_at_once(tmp_path):
    run, _ = start_with_bridge(tmp_path, STUCK, "STUCK")
    try:
        run.send_signal(signal.SIGTERM)
        time.sleep(1.5)
        assert run.poll() is None
        run.send_signal(signal.SIGINT)
        assert run.wait(timeout=2) == -signal.SIGINT
    finally:
        run.kill()


def test_a_healthy_run_exits_cleanly_even_when_the_signal_arrives_twice(tmp_path):
    run, socket = start_with_bridge(tmp_path, IDLE, "IDLE")
    try:
        time.sleep(0.5)
        for _ in range(3):  # `timeout` signals the process and then its group.
            run.send_signal(signal.SIGTERM)
            time.sleep(0.002)
        assert run.wait(timeout=15) == 0
        assert not os.path.exists(socket)
    finally:
        run.kill()


def test_a_second_stop_signal_does_not_cut_off_a_save(tmp_path):
    run, _ = start_with_bridge(tmp_path, SAVES, "READY")
    try:
        time.sleep(0.5)
        run.send_signal(signal.SIGINT)
        time.sleep(1.5)
        assert run.poll() is None, "it was gone before the second signal, so this proves nothing"
        run.send_signal(signal.SIGTERM)
        assert run.wait(timeout=15) == 0
        assert "SAVED" in run.stdout.read()
    finally:
        run.kill()


@pytest.mark.parametrize("kind", ["pipe", "socket"])  # Node and systemd give a program a socket as its stdout.
def test_the_error_stream_leaves_the_callers_output_alone(tmp_path, kind):
    """The caller passes a copy of its stdout as --error-fd and reads it late."""
    read_end, write_end = os.pipe() if kind == "pipe" else (end.detach() for end in socket.socketpair())
    copy = os.dup(write_end)
    run = subprocess.Popen(
        [str(BINARY), "--headless", "--path", str(project(tmp_path, CHATTY)), f"--error-fd={copy}"],
        env=isolated_env(tmp_path), stdout=write_end, stderr=subprocess.DEVNULL, pass_fds=(copy,),
    )
    try:
        os.close(copy)
        time.sleep(4)
        blocking = os.get_blocking(write_end)
        os.close(write_end)
        with os.fdopen(read_end, "rb") as pipe:
            output = pipe.read().decode(errors="replace")
        assert run.wait(timeout=30) == 0
        assert blocking
        assert sum(f"LINE {i} " in output for i in range(500)) == 500
        assert '"type":"run_summary"' in output
    finally:
        run.kill()


def test_a_closed_error_stream_does_not_change_the_exit_code(tmp_path):
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        done = subprocess.run(
            [str(BINARY), f"--error-fd={write_end}", "--version"],
            env=isolated_env(tmp_path), capture_output=True, text=True, pass_fds=(write_end,), timeout=30,
        )
    finally:
        os.close(write_end)
    assert done.returncode == 0 and done.stdout.strip(), done


@pytest.mark.parametrize("movie", ["missing/folder/out.avi", "out.avi", "out.unknown"])
def test_a_recording_with_no_frames_is_a_failure(tmp_path, movie):
    """The first can't be created. The second can, but --headless draws nothing to record. Nothing can write the third."""
    done = subprocess.run(
        [str(BINARY), "--headless", "--path", str(project(tmp_path, IDLE)), "--fixed-fps", "30", "--quit-after", "5",
         "--write-movie", str(tmp_path / movie)],
        env=isolated_env(tmp_path), capture_output=True, text=True, errors="replace", timeout=60,
    )
    assert done.returncode == 1, done.stdout + done.stderr


def test_a_shorter_take_leaves_no_pictures_of_the_one_before(tmp_path):
    game, env = project(tmp_path, IDLE), isolated_env(tmp_path)
    for frames in (10, 5):
        done = subprocess.run(
            [str(BINARY), "--display-driver", "offscreen", "--audio-driver", "Dummy", "--path", str(game), "--fixed-fps", "30", "--quit-after", str(frames),
             "--write-movie", str(tmp_path / "out.png")],
            env=env, capture_output=True, text=True, errors="replace", timeout=300,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        assert sorted(f.name for f in tmp_path.glob("out*.png")) == [f"out{i:08d}.png" for i in range(frames)]


NOISE = """extends ColorRect
func _ready():
\tsize = Vector2(320, 180)
\tmaterial = ShaderMaterial.new()
\tmaterial.shader = Shader.new()
\tmaterial.shader.code = "shader_type canvas_item; void fragment() { COLOR = vec4(fract(sin(dot(floor(FRAGCOORD.xy) + TIME, vec2(12.9, 78.2))) * 43758.5)); COLOR.a = 1.0; }"
"""


@pytest.mark.parametrize("full", [False, True], ids=["enough", "full"])
@pytest.mark.parametrize("movie", ["out.avi", "out.ogv", "out.png"])
def test_a_film_that_the_disk_cuts_off_is_a_failure(tmp_path, movie, full):
    game = project(tmp_path, NOISE, "ColorRect", "[display]\nwindow/size/viewport_width=320\nwindow/size/viewport_height=180\n")
    with (tmp_path / "log").open("w+") as log:
        run = subprocess.Popen(
            [str(BINARY), "--display-driver", "offscreen", "--audio-driver", "Dummy", "--path", str(game), "--fixed-fps", "30", "--quit-after", "150",
             "--write-movie", str(tmp_path / movie)],
            env=isolated_env(tmp_path), stdout=log, stderr=subprocess.STDOUT,
            restore_signals=False,  # So that a write beyond the limit fails instead of ending the engine.
        )
        try:
            growing = tmp_path / movie.replace(".png", ".wav")
            while full and run.poll() is None:
                if growing.exists() and growing.stat().st_size > 50_000:
                    resource.prlimit(run.pid, resource.RLIMIT_FSIZE, (growing.stat().st_size + 50_000, resource.RLIM_INFINITY))
                    break
                time.sleep(0.005)
            code = run.wait(timeout=300)
        finally:
            run.kill()
        log.seek(0)
        said = log.read()
    if full:
        assert code == 1 and "INCOMPLETE movie" in said and "Done recording" not in said, (code, said[-1500:])
        assert re.search(r"Its last \d+ of 1\d\d frames \(\d+\.\d seconds\) are missing", said), said[-1500:]
    else:
        assert code == 0 and "Done recording" in said and "INCOMPLETE" not in said, (code, said[-1500:])


BROKEN_SHADER = "var s = Shader.new(); s.code = 'shader_type spatial; void fragment() { ALBEDO = nothing; }'; s.get_rid()"


@pytest.mark.parametrize("body, option, own_code, code", [
    ("push_error('one')", True, 0, 1),
    ("push_error('one')", False, 0, 0),
    ("[].front().no_such_method()", True, 0, 1),
    (BROKEN_SHADER, True, 0, 1),
    ("push_warning('one')", True, 0, 0),
    ("push_error('one')", True, 3, 3),
], ids=["error", "error-without-the-option", "script-error", "shader-error", "warning", "own-exit-code"])
def test_recorded_errors_can_fail_the_run(tmp_path, body, option, own_code, code):
    script = f"extends Node\nfunc _ready():\n\t{body}\nfunc _process(_d):\n\tget_tree().quit({own_code})\n"
    done = subprocess.run(
        [str(BINARY), "--headless", "--path", str(project(tmp_path, script)), *["--fail-on-error"] * option],
        env=isolated_env(tmp_path), capture_output=True, text=True, errors="replace", timeout=60,
    )
    assert done.returncode == code, done.stdout + done.stderr
    assert ("errors were recorded" in done.stderr) == (code == 1)


RANDOM = """extends Node
func _ready():
\tvar numbers := [randi(), RandomNumberGenerator.new().randi(), RandomNumberGenerator.new().randi(), [1, 2, 3, 4, 5, 6, 7, 8].pick_random()]
\trandomize()
\tprint("NUMBERS ", numbers, randi())
\tget_tree().quit()
"""


def test_a_simulated_clock_gives_the_same_random_numbers_each_time(tmp_path):
    game, env = project(tmp_path, RANDOM), isolated_env(tmp_path)

    def numbers(*options: str) -> str:
        done = subprocess.run([str(BINARY), "--headless", "--path", str(game), *options], env=env, capture_output=True, text=True, timeout=60)
        return next(line for line in done.stdout.splitlines() if line.startswith("NUMBERS"))

    first = numbers("--sim-clock")
    assert numbers("--sim-clock") == first == numbers("--random-seed", "0")
    assert numbers("--sim-clock", "--random-seed", "7") == numbers("--random-seed", "7") != first
    assert numbers() != numbers()


@pytest.mark.parametrize("option, code", [([], 0), (["--fail-on-error"], 1)], ids=["without-the-option", "with-it"])
def test_an_export_with_a_broken_script_can_fail(tmp_path, option, code):
    game = project(tmp_path, "extends Node\nfunc _ready():\n\tnonsense(\n")
    (game / "export_presets.cfg").write_text(
        '[preset.0]\nname="Linux"\nplatform="Linux"\nrunnable=true\nexport_filter="all_resources"\nexport_path="game.pck"\n[preset.0.options]\n'
    )
    done = subprocess.run(
        [str(BINARY), "--headless", "--path", str(game), *option, "--export-pack", "Linux", str(tmp_path / "game.pck")],
        env=isolated_env(tmp_path), capture_output=True, text=True, errors="replace", timeout=120,
    )
    assert (tmp_path / "game.pck").exists() and done.returncode == code, done.stdout + done.stderr


def test_a_project_copy_of_a_killed_run_is_removed_by_the_next_one(tmp_path):
    game = project(tmp_path, "extends Node\nfunc _ready():\n\tprint('READY')\n")
    copies = tmp_path / "copies"
    older = copies / "flintwake-nowrite-AbCdEf"  # Builds up to .4 don't lock their copies, so nobody knows whether one is in use.
    older.mkdir(parents=True)
    command = [str(BINARY), "--headless", "--path", str(game), "--no-write-project"]
    env = isolated_env(tmp_path) | {"TMPDIR": str(copies)}

    def start() -> tuple[subprocess.Popen[str], set]:
        before = set(copies.glob("flintwake-nowrite*"))
        run = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        assert any("READY" in line for line in run.stdout)
        return run, set(copies.glob("flintwake-nowrite*")) - before

    killed, abandoned = start()
    killed.kill()
    killed.wait(20)
    assert len(abandoned) == 1 and abandoned <= set(copies.iterdir())
    running, in_use = start()
    try:
        assert not abandoned & set(copies.iterdir()), "the copy of the killed run is still there"
        subprocess.run([*command, "--quit"], env=env, capture_output=True, timeout=60, check=True)
        assert set(copies.glob("flintwake-nowrite*")) == in_use | {older}
    finally:
        running.kill()
        running.wait(20)
