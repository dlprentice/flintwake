"""The forge command must not pass off a placeholder as real work, replace other people's files, or leave a rented machine running."""
from __future__ import annotations

import fcntl
import http.server
import json
import math
import os
import pathlib
import re
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import threading
import time
import zipfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from tools.flintwake.forge import orchestrator  # noqa: E402
from tools.flintwake.forge.provenance import sidecar_path_for  # noqa: E402
from tools.flintwake.forge.providers import AssetValidationError, BudgetConfig, BudgetLedger, ForgeError  # noqa: E402
from tools.flintwake.forge.providers.audio import ElevenLabsAudioProvider, GeminiFlashTTSProvider, Lyria4AudioProvider, validate_audio_file  # noqa: E402
from tools.flintwake.forge.providers.pbr import encode_png_gray8, encode_png_rgb8  # noqa: E402
from tools.flintwake.forge.providers.visual import AstraMaxVisualProvider, KimodoMotionAdapter, NanoBanana3VisualProvider, encode_png_gray16  # noqa: E402
from tools.flintwake.forge.qa_gate import SemanticDiffLinter  # noqa: E402
from tools.flintwake.forge.scaffold import scaffold_new_game  # noqa: E402

VERSION = "4.8.0.1-flintwake.5-candidate.2"


def make_feed(folder, version=VERSION):
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("GodotSharp", "GodotSharpEditor", "Godot.NET.Sdk", "Godot.SourceGenerators"):
        with zipfile.ZipFile(folder / f"{name}.{version}.nupkg", "w") as package:
            package.writestr(f"{name}.nuspec", f"<package><metadata><id>{name}</id><version>{version}</version></metadata></package>")
    return folder


def test_scaffold_uses_the_selected_feed_for_every_package(tmp_path, monkeypatch):
    monkeypatch.setenv("FLINTWAKE_NUGET_FEED", str(tmp_path / "wrong"))
    feed = make_feed(tmp_path / "candidate/local-data/nupkgs")
    editor = tmp_path / "candidate/bin/godot.linuxbsd.editor.x86_64.llvm.mono"
    editor.parent.mkdir()
    editor.touch()
    (editor.parent / "GodotSharp/Tools").mkdir(parents=True)
    (editor.parent / "GodotSharp/Tools/nupkgs").symlink_to(feed)
    game = tmp_path / "game"
    reply = scaffold_new_game("river", game, nuget_feed=feed)
    assert reply["godot_sharp_version"] == VERSION and reply["nuget_feed"] == str(feed)
    assert (game / "River.csproj").read_text().count(VERSION) == 3
    assert str(editor) in (game / "verify.sh").read_text()
    assert str(feed) in (game / "NuGet.Config").read_text()


@pytest.mark.parametrize("fault", ["absent", "incomplete", "mixed", "renamed", "wrong-editor", "different-bytes"])
def test_scaffold_never_substitutes_another_build(tmp_path, monkeypatch, fault):
    feed = tmp_path / "bad"
    if fault != "absent":
        make_feed(feed)
    if fault == "incomplete":
        (feed / f"Godot.SourceGenerators.{VERSION}.nupkg").unlink()
    if fault == "mixed":
        make_feed(feed, "4.8.0.1-flintwake.4")
    if fault == "renamed":
        (feed / f"GodotSharpEditor.{VERSION}.nupkg").write_bytes((feed / f"GodotSharp.{VERSION}.nupkg").read_bytes())
    editor = None
    if fault in ("wrong-editor", "different-bytes"):
        editor = tmp_path / "other/bin/godot"
        sibling = make_feed(editor.parent / "GodotSharp/Tools/nupkgs", "4.8.0.1-flintwake.4" if fault == "wrong-editor" else VERSION)
        if fault == "different-bytes":
            with zipfile.ZipFile(sibling / f"GodotSharp.{VERSION}.nupkg", "a") as package:
                package.writestr("lib/net10.0/GodotSharp.dll", b"other build")
        editor.touch()
    monkeypatch.setenv("FLINTWAKE_NUGET_FEED", str(feed))
    game = tmp_path / "game"
    with pytest.raises((ValueError, FileNotFoundError)):
        scaffold_new_game("river", game, editor_bin=editor)
    assert not game.exists()


FORGE = [sys.executable, "-m", "tools.flintwake.forge", "forge"]
# Stands in for the Colab command: it writes down each call, and `exec` takes a long time.
COLAB = """#!/usr/bin/env python3
import pathlib, sys, time
log = pathlib.Path(__file__).with_name("calls")
command = next(a for a in sys.argv[3:] if not a.startswith("-"))
with log.open("a") as f:
    f.write(command + "\\n")
if command == "exec":
    time.sleep(8)
    with log.open("a") as f:
        f.write("exec went on\\n")
"""


def environment(**extra: str) -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != "FLINTWAKE_FORGE_OFFLINE"} | extra


def asset(out: pathlib.Path, *options: str, **extra: str) -> subprocess.CompletedProcess[str]:
    command = [*FORGE, "asset", "--kind", "texture", "--prompt", "moss", "--out", str(out), *options]
    return subprocess.run(command, cwd=ROOT, env=environment(**extra), capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("extra", [{}, {"FLINTWAKE_FORGE_OFFLINE": "1"}], ids=["without-online", "offline-variable"])
def test_a_named_provider_never_gives_a_placeholder(tmp_path, extra):
    done = asset(tmp_path / "moss.png", "--provider", "nano_banana_3", "--allow-paid", *(["--online"] if extra else []), **extra)
    assert done.returncode == 1 and "nano_banana_3 needs" in done.stderr, done
    assert not list(tmp_path.iterdir())


def test_a_placeholder_is_still_made_when_asked_for(tmp_path):
    for provider in ("offline", "auto"):
        out = tmp_path / f"{provider}.png"
        assert asset(out, "--provider", provider).returncode == 0 and out.stat().st_size > 0


def test_only_an_unchanged_file_of_its_own_is_replaced(tmp_path):
    out = tmp_path / "moss.png"
    by_hand = encode_png_rgb8(4, 4, bytes(48))
    out.write_bytes(by_hand)
    done = asset(out)
    assert done.returncode == 1 and "--overwrite" in done.stderr and out.read_bytes() == by_hand, done
    assert asset(out, "--overwrite").returncode == 0 and out.read_bytes() != by_hand
    assert asset(out, "--seed", "7").returncode == 0
    out.write_bytes(by_hand)
    assert asset(out).returncode == 1 and out.read_bytes() == by_hand


@pytest.mark.parametrize("again", [[], ["--online"], ["--online", "--provider", "nano_banana_3", "--allow-paid"]], ids=["placeholder", "online", "same-provider"])
def test_real_work_is_only_replaced_on_request(tmp_path, again):
    """A second paid run costs again and never gives the same picture. It must stop before it asks the provider."""
    out = tmp_path / "moss.png"
    assert asset(out).returncode == 0
    record = sidecar_path_for(out)
    record.write_text(record.read_text().replace("offline_mock_visual", "nano_banana_3"))
    real = out.read_bytes()
    done = asset(out, "--seed", "7", *again)
    assert done.returncode == 1 and "was made by nano_banana_3" in done.stderr and "--overwrite" in done.stderr and out.read_bytes() == real, done
    assert asset(out, "--seed", "7", "--overwrite").returncode == 0 and out.read_bytes() != real


@pytest.mark.parametrize("again", [[], ["--online"]], ids=["placeholder", "online"])
def test_real_maps_are_only_replaced_on_request(tmp_path, again):
    picture, out = tmp_path / "plate.png", tmp_path / "out"
    picture.write_bytes(encode_png_rgb8(32, 32, bytes([90, 110, 80] * 1024)))

    def pbr(*options):
        command = [*FORGE, "pbr", "--input", str(picture), "--out-dir", str(out), *options]
        return subprocess.run(command, cwd=ROOT, env=environment(), capture_output=True, text=True, timeout=60)
    assert pbr().returncode == 0
    record = sidecar_path_for(out / "plate_basecolor.png")
    text = record.read_text()
    assert "offline_mock" in text
    record.write_text(re.sub(r'"offline_mock\w*"', '"comfy_tatami_pbr"', text))
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    done = pbr(*again)
    assert done.returncode == 1 and "was made by comfy_tatami_pbr" in done.stderr and {p.name: p.read_bytes() for p in out.iterdir()} == before, done
    assert pbr("--overwrite").returncode == 0


@pytest.mark.parametrize("name", ["basecolor.png", "height.png", "height.exr", "orm.png"])
def test_maps_made_by_hand_are_not_replaced(tmp_path, name):
    picture, out = tmp_path / "plate.png", tmp_path / "out"
    picture.write_bytes(encode_png_rgb8(32, 32, bytes([90, 110, 80] * 1024)))

    def pbr(*options):
        command = [*FORGE, "pbr", "--input", str(picture), "--out-dir", str(out), "--pack-orm", *options]
        return subprocess.run(command, cwd=ROOT, env=environment(), capture_output=True, text=True, timeout=60)

    def files():
        return {p.name: p.read_bytes() for p in out.iterdir()}
    out.mkdir()
    (out / f"plate_{name}").write_bytes(b"by hand")
    done = pbr()
    assert done.returncode == 1 and "--overwrite" in done.stderr and files() == {f"plate_{name}": b"by hand"}, done
    assert pbr("--overwrite").returncode == 0 and pbr().returncode == 0  # The second run replaces only its own files.
    (out / f"plate_{name}").write_bytes(b"by hand")
    before = files()
    assert pbr().returncode == 1 and files() == before


@pytest.mark.parametrize("name", ["main.gd", "project.godot", "art/moss.png", "real art/moss.png"])
def test_a_second_slice_keeps_what_was_changed(tmp_path, name):
    spec, out = tmp_path / "slice.json", tmp_path / "out"
    spec.write_text(json.dumps({"name": "Moss", "assets": [{"id": "moss", "kind": "texture", "path": "art/moss.png", "prompt": "moss"}]}))

    def run(*options):
        return subprocess.run([*FORGE, "slice", str(spec), "--out-dir", str(out), *options], cwd=ROOT, env=environment(), capture_output=True, text=True, timeout=60)

    def files():
        return {p.name: p.read_bytes() for p in out.rglob("*") if p.is_file() and p.suffix in (".gd", ".godot", ".tscn", ".png")}
    assert run().returncode == 0
    first = files()
    assert run().returncode == 0 and files() == first  # Its own files are no obstacle.
    if name.startswith("real "):
        record = sidecar_path_for(out / "art/moss.png")
        record.write_text(record.read_text().replace("offline_mock_visual", "nano_banana_3"))
    else:
        with (out / name).open("ab") as file:
            file.write(b"# by hand")
    changed = files()
    done = run()
    assert done.returncode == 1 and name.removeprefix("real ") in done.stderr and "--overwrite-project" in done.stderr and files() == changed, done
    assert run("--overwrite-project").returncode == 0


def test_a_sound_that_was_cut_off_is_not_published(tmp_path, monkeypatch):
    class Answer(http.server.BaseHTTPRequestHandler):
        missing = 0

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "audio/pcm")
            self.send_header("Content-Length", str(88200 + self.missing))
            self.end_headers()
            self.wfile.write(struct.pack("<h", 9000) * 44100)

        def log_message(self, *_args):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    key = tmp_path / "key"
    key.write_text("sk_not_a_real_key_12345678\n")
    monkeypatch.setenv("FLINTWAKE_FORGE_OFFLINE", "0")
    monkeypatch.setenv("FLINTWAKE_ELEVENLABS_KEY_FILE", str(key))
    budget = BudgetLedger(BudgetConfig(max_usd=1.0, max_requests=5, allow_paid_api=True, offline_only=False))
    provider = ElevenLabsAudioProvider(budget=budget, api_base=f"http://127.0.0.1:{server.server_port}/v1", allow_http_localhost=True)
    out = tmp_path / "clink.wav"
    try:
        provider.generate_sfx("clink", out, project_root=tmp_path, duration_sec=0.5)
        whole = out.read_bytes()
        Answer.missing = 88200
        with pytest.raises(ForgeError, match="cut off"):
            provider.generate_sfx("clink again", out, project_root=tmp_path, duration_sec=1.0)
    finally:
        server.shutdown()
        server.server_close()
    assert out.read_bytes() == whole


@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGINT])
def test_a_stopped_run_stops_the_rented_machine(tmp_path, sent):
    colab = tmp_path / "colab"
    colab.write_text(COLAB)
    colab.chmod(0o755)
    picture = tmp_path / "plate.png"
    picture.write_bytes(encode_png_rgb8(32, 32, bytes([90, 110, 80] * 1024)))
    command = [*FORGE, "pbr", "--input", str(picture), "--out-dir", str(tmp_path / "out"), "--provider", "comfy_tatami",
               "--backend", "colab", "--online", "--allow-external"]
    run = subprocess.Popen(command, cwd=ROOT, env=environment(PATH=f"{tmp_path}:{os.environ['PATH']}"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    calls = tmp_path / "calls"
    deadline = time.monotonic() + 30
    while not (calls.exists() and "exec" in calls.read_text()):
        assert run.poll() is None and time.monotonic() < deadline, run.communicate()[0]
        time.sleep(0.05)
    run.send_signal(sent)
    output = run.communicate(timeout=30)[0]
    time.sleep(8.5)  # Long enough for a forgotten `exec` to show itself.
    assert calls.read_text().split("\n")[:-1] == ["new", "upload", "exec", "stop"], (calls.read_text(), output)
    assert run.returncode == (143 if sent == signal.SIGTERM else -signal.SIGINT), output


# Stands in for a Colab machine that gives finished maps and then can't be stopped.
STUCK = """#!/usr/bin/env python3
import pathlib, shutil, sys
args = sys.argv[3:]
here = pathlib.Path(__file__).parent
if args[0] == "download":
    shutil.copy(here / "maps.tar", args[-1])
sys.exit(args[0] == "stop")
"""


def test_finished_maps_are_kept_if_the_machine_cannot_be_stopped(tmp_path):
    colab = tmp_path / "colab"
    colab.write_text(STUCK)
    colab.chmod(0o755)
    side = 64
    rows = [bytes([128 + (x * 8 + y * 4) % 32 for x in range(side)]) for y in range(side)]
    maps = tmp_path / "maps"
    maps.mkdir()
    (maps / "basecolor.png").write_bytes(encode_png_rgb8(side, side, b"".join(bytes([v, v, v]) for row in rows for v in row)))
    (maps / "normal.png").write_bytes(encode_png_rgb8(side, side, bytes([128, 128, 255]) * side * side))
    for name in ("roughness", "ao"):
        (maps / f"{name}.png").write_bytes(encode_png_gray8(side, side, b"".join(rows)))
    (maps / "height.png").write_bytes(encode_png_gray16(side, side, [32768 + int(9000 * math.sin(x * math.tau / side) * math.cos(y * math.tau / side)) for y in range(side) for x in range(side)]))
    with tarfile.open(tmp_path / "maps.tar", "w") as archive:
        for path in sorted(maps.iterdir()):
            archive.add(path, path.name)
    picture = tmp_path / "plate.png"
    picture.write_bytes((maps / "basecolor.png").read_bytes())
    command = [*FORGE, "pbr", "--input", str(picture), "--out-dir", str(tmp_path / "out"), "--provider", "comfy_tatami",
               "--backend", "colab", "--online", "--allow-external", "--keep-edges", "--material-class", "painted_metal"]
    run = subprocess.run(command, cwd=ROOT, env=environment(PATH=f"{tmp_path}:{os.environ['PATH']}"), capture_output=True, text=True, timeout=60)
    assert run.returncode == 1 and "Failed to stop Colab session" in run.stderr and (tmp_path / "out").is_dir(), run.stderr + run.stdout
    assert {"plate_basecolor.png", "plate_normal.png", "plate_height.png"} <= {p.name for p in (tmp_path / "out").iterdir()}, run


def a_run(tmp_path, monkeypatch, starter):
    """A start over the card's lock, not begun yet. The stand-in engine writes down that it runs, if the gate is free."""
    lock, said = tmp_path / "card.lock", tmp_path / "said"
    engine = tmp_path / "engine"
    engine.write_text(f"#!/bin/bash\nflock -n {lock}.gate echo the gate is free > {said}\n")
    engine.chmod(0o755)
    monkeypatch.setattr(orchestrator, "NVIDIA_GPU_LOCK", lock)
    game = tmp_path / "game"
    if starter == "session":
        game.mkdir()

        def start():
            try:
                orchestrator.FlintwakeSession(game, editor_bin=engine, run_dir=tmp_path / "run", timeout=3).start()
            except Exception:
                pass  # This engine ends at once.
    else:
        scaffold_new_game("moss", game, build_check=False)

        def start():
            subprocess.run([game / "scripts/launch_offscreen.sh"], env=os.environ | {"FLINTWAKE_BIN": str(engine), "FLINTWAKE_GPU_LOCK": str(lock)}, timeout=30)
    return lock, said, threading.Thread(target=start)


@pytest.mark.parametrize("starter", ["generated script", "session"])
def test_a_run_waits_in_line_for_the_card(tmp_path, monkeypatch, starter):
    """Whoever waits for the card holds the gate. A run that takes only the lock of the card would overtake them."""
    lock, said, run = a_run(tmp_path, monkeypatch, starter)
    with open(f"{lock}.gate", "a") as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        run.start()
        time.sleep(1.5)
        assert not said.exists(), "it didn't wait"
    run.join(30)
    assert said.read_text() == "the gate is free\n"


def fake_card(tmp_path, monkeypatch, free: int):
    """A stand-in nvidia-smi; the returned file says how many MB are free on the card."""
    said = tmp_path / "free"
    said.write_text(str(free))
    (tmp_path / "nvidia-smi").write_text(f"#!/bin/sh\ncat {said}\n")
    (tmp_path / "nvidia-smi").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    return said


@pytest.mark.parametrize("starter", ["generated script", "session"])
def test_a_run_shares_the_card_once_there_is_room(tmp_path, monkeypatch, starter):
    free = fake_card(tmp_path, monkeypatch, 1400)
    lock, said, run = a_run(tmp_path, monkeypatch, starter)
    with open(lock, "a") as neighbour:
        fcntl.flock(neighbour, fcntl.LOCK_SH)
        run.start()
        time.sleep(1.5)
        assert not said.exists(), "it started on a full card"
        free.write_text("1600")
        run.join(10)
        assert said.exists(), "it waited for a neighbour who only shares the card"
    run.join(30)


def test_two_checks_of_one_new_game_take_turns(tmp_path):
    """They write the same error log, and the shared card no longer keeps them apart."""
    game, said = tmp_path / "game", tmp_path / "said"
    scaffold_new_game("moss", game, build_check=False)
    left = tmp_path / "left"  # A real `dotnet build` leaves build servers running; they must not keep the turn.
    for name, more in (("dotnet", f"sleep 30 >/dev/null 2>&1 &\necho $! > {left}\n"), ("engine", "")):
        (tmp_path / name).write_text(f"#!/bin/sh\necho {name} >> {said}\n{more}exit 1\n")
        (tmp_path / name).chmod(0o755)
    env = os.environ | {"FLINTWAKE_BIN": str(tmp_path / "engine"), "FLINTWAKE_GPU_LOCK": str(tmp_path / "card"), "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    other = os.open(game / "local-data/qa", os.O_RDONLY)  # Another check of this game is under way.
    try:
        fcntl.flock(other, fcntl.LOCK_EX)
        check = subprocess.Popen(["bash", str(game / "verify.sh")], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)
        assert not said.exists(), "it didn't wait"
    finally:
        os.close(other)
    try:
        check.wait(30)
        assert said.read_text() == "dotnet\n"
        other = os.open(game / "local-data/qa", os.O_RDONLY)
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # The next check gets its turn at once.
        finally:
            os.close(other)
    finally:
        os.kill(int(left.read_text()), signal.SIGKILL)


@pytest.fixture
def running_game(tmp_path):
    """Stands in for the socket of a running game: it answers every call and writes down which tools were called."""
    calls, path = [], tmp_path / "s"
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    server.listen()
    answer = {"snapshot_id": "s1", "render_valid": True, "pixel_sha256": "a" * 64, "artifact_id": "a1", "identical": True, "mean_flip": 0.0, "max_flip": 0.0}

    def serve():
        connection, _ = server.accept()
        with connection, connection.makefile("rw") as stream:
            for line in stream:
                message = json.loads(line)
                if "id" not in message:
                    continue
                if message["method"] == "tools/call":
                    calls.append(message["params"]["name"])
                reply = {"jsonrpc": "2.0", "id": message["id"], "result": {"content": [{"type": "text", "text": json.dumps(answer)}]}}
                print(json.dumps(reply), file=stream, flush=True)
    threading.Thread(target=serve, daemon=True).start()
    yield path, calls
    server.close()


def replay(game: pathlib.Path, intents: list[dict], *options: str) -> subprocess.CompletedProcess[str]:
    script = game.with_name("script.jsonl")
    script.write_text("".join(json.dumps(intent) + "\n" for intent in intents))
    command = [sys.executable, "-m", "tools.flintwake.forge", "director", "replay", str(script), "--socket", str(game), *options]
    return subprocess.run(command, cwd=ROOT, env=environment(), capture_output=True, text=True, timeout=60)


def test_a_replay_makes_every_call_of_its_script(running_game):
    game, calls = running_game
    moves = [{"tool": "node_set", "arguments": {"path": "Hero", "set": {"position": [x, 0, 0]}}} for x in range(25)]
    done = replay(game, moves, "--allow-mutations")
    assert done.returncode == 0 and calls.count("node_set") == 25, (done.stdout, done.stderr, calls)


def test_a_replay_that_leaves_a_call_out_fails(running_game):
    game, calls = running_game
    done = replay(game, [{"tool": "node_set", "arguments": {"path": "Hero", "set": {"position": [1, 0, 0]}}}])  # Read-only.
    assert done.returncode == 1 and "read_only_mode_blocks_mutation" in done.stdout and "node_set" not in calls, (done.stdout, done.stderr, calls)


def test_a_read_only_replay_takes_pictures(running_game):
    game, calls = running_game
    done = replay(game, [{"tool": "capture_frame", "arguments": {"name": "now"}}], "--strict")
    assert done.returncode == 0 and "capture_frame" in calls, (done.stdout, done.stderr, calls)


def git(repo: pathlib.Path, *words: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *words], check=True, capture_output=True)


def lint(repo: pathlib.Path) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "tools.flintwake.forge", "--json", "semantic-lint", "--repo-root", str(repo)]
    return subprocess.run(command, cwd=ROOT, env=environment(), capture_output=True, text=True, timeout=60)


def test_the_lint_looks_at_files_that_were_never_added(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("ignored.sh\n")
    git(tmp_path, "add", ".gitignore")
    git(tmp_path, "commit", "-qm", "start")
    (tmp_path / "ignored.sh").write_text("pkill -f engine\n")
    assert lint(tmp_path).returncode == 0
    (tmp_path / "new tool.sh").write_text("pkill -f engine\n")
    done = lint(tmp_path)
    assert done.returncode == 1 and json.loads(done.stdout)["files_touched"] == ["new tool.sh"], done.stdout


RANDOM = "4f9a1c07e2b85d36"  # Put into the lines at run time, so that this file holds nothing that looks like a key.


def secrets_in(path: str, *lines: str) -> int:
    added = "".join(f"+{line}\n" for line in lines)
    diff = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n{added}"
    return sum(f["rule_id"] == "secret_hygiene_violation" for f in SemanticDiffLinter(offline=True).lint_diff(diff)["findings"])


@pytest.mark.parametrize("path, lines", [
    (".env", ["ELEVENLABS_API_KEY=" + RANDOM]),
    ("deploy.sh", ['curl -H "Authorization: Bearer ' + RANDOM + '"']),
    ("docs/flintwake/SETUP.md", ['api_key: "' + RANDOM + '"']),
    ("AGENTS.md", ["The token is sk_" + RANDOM]),
    ("tools/flintwake/check_hygiene.py", ["KEY = 'AIza" + RANDOM + RANDOM + "'"]),
    ("tools/flintwake/forge/qa_gate.py", ["-----BEGIN " + "PRIVATE KEY-----", RANDOM * 4]),
    ("tools/flintwake/client.py", ['key = "sk_live_' + RANDOM + '"']),
], ids=["unquoted", "bearer", "document", "token-in-guide", "token-in-checker", "private-key-in-linter", "prefixed-token-in-code"])
def test_the_lint_fails_on_what_looks_like_a_real_secret(path, lines):
    assert secrets_in(path, *lines)


@pytest.mark.parametrize("line", [
    "api_key = read_key()", "api_key = os.environ.get_value2(name)", "access_token = oauth2_access_token_from_cache",
    "api_key = loadApiKeyV2FromDisk", "password = self.config2.passwords[0]", "API_KEY=test_key_placeholder_1234567890",
    'curl -H "Authorization: Bearer $TOKEN_2"', "Put `Authorization: Bearer <token>` into the header; a key starts with sk_ or AIza.",
    "api_key = loadHTTP2AuthToken", "api_key = self.read_k_v2_value", "access_token = b64_encoded_value", "api_key = getAConfigValue2", 'bone = "sk_spine_upper_01_l"',
    "The bone is called sk_spine_upper_01_l.",
])
def test_ordinary_code_is_no_secret(line):
    assert not secrets_in("tools/flintwake/client.py", line) and not secrets_in("docs/flintwake/SETUP.md", line)


def test_a_long_name_does_not_stall_the_lint():
    started = time.monotonic()
    secrets_in("tools/flintwake/client.py", "api_key = " + "a" * 36 + "1x1x")
    assert time.monotonic() - started < 2


def check_provenance(folder: pathlib.Path) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "tools.flintwake.forge", "--json", "provenance", "check", str(folder), "--strict"]
    return subprocess.run(command, cwd=ROOT, env=environment(), capture_output=True, text=True, timeout=60)


def test_a_linked_motion_file_does_not_pass_the_strict_check(tmp_path):
    (tmp_path / "game").mkdir()
    (tmp_path / "clip.motion.json").write_text("{}")
    (tmp_path / "game/idle.motion.json").symlink_to(tmp_path / "clip.motion.json")
    done = check_provenance(tmp_path / "game")
    assert done.returncode == 1 and "idle.motion.json" in done.stdout, done.stdout + done.stderr


@pytest.mark.parametrize("record", [".provenance.json", "..provenance.json", "...provenance.json"])  # For no name, "." and "..".
def test_a_record_without_an_asset_name_is_reported(tmp_path, record):
    (tmp_path / record).write_text("{}")
    (tmp_path / "moss.png").write_bytes(b"x")
    done = check_provenance(tmp_path)
    assert done.returncode == 1 and done.stdout, done.stderr
    assert json.loads(done.stdout)["missing_sidecars"] == ["moss.png"], done.stdout  # The rest is still checked.


@pytest.mark.parametrize("option", ["height_map_path", "inputs"])
def test_a_changed_input_outside_the_project_is_not_answered_with_the_old_asset(tmp_path, option):
    outside, project = tmp_path / "shape.png", tmp_path / "game"
    outside.write_bytes(b"first")
    value = [str(outside)] if option == "inputs" else str(outside)
    spec = {"assets": [{"id": "moss", "kind": "texture", "path": "art/moss.png", "prompt": "moss", "options": {option: value}}]}

    def build():
        return orchestrator.ForgeOrchestrator().build_assets(spec, project, overwrite_project=True)
    build()
    assert build()["dedup_hits"] == 1
    outside.write_bytes(b"second")
    assert build()["dedup_hits"] == 0


class CountingBudget(BudgetLedger):
    """Stands in for the budget: counts what a provider wants to reserve or pay for, and lets nothing start."""

    def __init__(self):
        super().__init__(BudgetConfig(allow_paid_api=True, offline_only=False))
        self.calls = 0

    def reserve(self, *args, **kwargs):
        self.calls += 1
        raise RuntimeError("reserved")


def asked(tmp_path, monkeypatch, provider, ask) -> tuple[CountingBudget, BaseException]:
    key = tmp_path / "key"
    key.write_text("sk_not_a_real_key_12345678\n")
    monkeypatch.setenv("FLINTWAKE_ELEVENLABS_KEY_FILE", str(key))
    monkeypatch.setenv("FLINTWAKE_FORGE_OFFLINE", "0")
    budget = CountingBudget()
    with pytest.raises((RuntimeError, ForgeError)) as raised:
        ask(provider(budget=budget), tmp_path)
    return budget, raised.value


SECRET = "The password: swordfish"


@pytest.mark.parametrize("provider, ask", [
    (Lyria4AudioProvider, lambda p, d: p.generate_music("rain", d / "rain.gd")),
    (Lyria4AudioProvider, lambda p, d: p.generate_music("rain", d / "rain.gd", dry_run=True)),
    (NanoBanana3VisualProvider, lambda p, d: p.generate("mesh", "rock", d / "rock.glb")),
    (NanoBanana3VisualProvider, lambda p, d: p.generate("mesh", "rock", d / "rock.png", dry_run=True)),
    (NanoBanana3VisualProvider, lambda p, d: p.generate("svg", "rock", d / "rock.png")),
    (AstraMaxVisualProvider, lambda p, d: p.generate("shader", "water", d / "water.gd")),
    (ElevenLabsAudioProvider, lambda p, d: p.generate_voice(SECRET, d / "a.wav")),
    (ElevenLabsAudioProvider, lambda p, d: p.generate_sfx(SECRET, d / "a.wav")),
    (ElevenLabsAudioProvider, lambda p, d: p.generate_music(SECRET, d / "a.wav", stems={"intro": "soft"})),
    (GeminiFlashTTSProvider, lambda p, d: p.generate_voice(SECRET, d / "a.wav")),
    (Lyria4AudioProvider, lambda p, d: p.generate_music(SECRET, d / "a.wav")),
    (NanoBanana3VisualProvider, lambda p, d: p.generate("texture", SECRET, d / "a.png")),
    (AstraMaxVisualProvider, lambda p, d: p.generate("shader", SECRET, d / "a.gdshader")),
    (KimodoMotionAdapter, lambda p, d: p.generate("motion_clip", SECRET, d / "a.json")),
], ids=["lyria-ending", "lyria-ending-dry", "mesh-as-mesh", "mesh-as-picture", "svg-as-picture", "shader-ending",
        "voice", "sfx", "music", "tts", "lyria", "picture", "astra", "external"])
def test_what_could_only_be_thrown_away_is_refused_before_it_is_paid(tmp_path, monkeypatch, provider, ask):
    budget, error = asked(tmp_path, monkeypatch, provider, ask)
    assert isinstance(error, AssetValidationError) and budget.calls == 0, error


def test_an_ordinary_request_reaches_the_budget(tmp_path, monkeypatch):
    budget, _ = asked(tmp_path, monkeypatch, NanoBanana3VisualProvider, lambda p, d: p.generate("texture", "moss", d / "moss.png"))
    assert budget.calls == 1


def ogg_page(number: int, granule: int, body: bytes) -> bytes:
    return b"OggS\0\0" + struct.pack("<qIIIB", granule, 1, number, 0, 1) + bytes([len(body)]) + body


@pytest.mark.parametrize("pages", [2, 5000])
def test_a_cut_off_ogg_file_does_not_pass(tmp_path, pages):
    whole = ogg_page(0, 0, b"\x01vorbis" + bytes(23)) + b"".join(ogg_page(n, 100 * n, bytes(40)) for n in range(1, pages))
    path = tmp_path / "a.ogg"
    path.write_bytes(whole)
    assert validate_audio_file(path).ok
    for tail in (ogg_page(pages, 100 * pages, bytes(40))[:20], b"O"):
        path.write_bytes(whole + tail)
        assert not validate_audio_file(path).ok, len(tail)
