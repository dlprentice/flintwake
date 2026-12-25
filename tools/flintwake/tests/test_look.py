"""look.py: the short door to the graphics card, and a look at a waiting game."""
import contextlib
import fcntl
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from csharp_project import BINARY, isolated_env

LOOK = pathlib.Path(__file__).resolve().parents[1] / "look.py"
sys.path.insert(0, str(LOOK.parent))
import look  # noqa: E402


@pytest.mark.parametrize("case", ["other-dll", "export", "missing", "addons", "gdignore", "props", "nanoseconds"])
def test_only_the_games_debug_assembly_can_prove_a_build_is_fresh(tmp_path, monkeypatch, capsys, case):
    game = tmp_path / "game"
    game.mkdir()
    (game / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Different"\n[dotnet]\nproject/assembly_name="Armour"\n')
    (game / "Launcher.csproj").touch()
    bin_dir = game / ".godot/mono/temp/bin"
    (bin_dir / "Debug").mkdir(parents=True)
    dll = bin_dir / "Debug/Armour.dll"
    changed = {"addons": "addons/Tracks.cs", "gdignore": "lib/Armour.cs", "props": "Directory.Build.props"}.get(case, "Main.cs")
    source = game / changed
    source.parent.mkdir(exist_ok=True)
    if case == "gdignore":
        (source.parent / ".gdignore").touch()
    source.touch()
    t = (int(time.time()) + 1) * 10**9
    if case != "missing":
        dll.touch()
        os.utime(dll, ns=(t, t))
    os.utime(source, ns=(t, t + (1 if case == "nanoseconds" else 10**9)))
    if case in ("other-dll", "export", "missing"):
        extra = bin_dir / ("ExportRelease/Armour.dll" if case == "export" else "Debug/GodotSharp.dll")
        extra.parent.mkdir(exist_ok=True)
        extra.touch()
        os.utime(extra, ns=(t, t + 2 * 10**9))
    monkeypatch.setattr(look, "HOME", tmp_path / "look")
    monkeypatch.setattr(sys, "argv", ["look.py", "start", "armour", str(game), "--engine", "editor", "--out", str(tmp_path / "out")])

    def stop_before_launch(*args):
        raise RuntimeError("would start the game")

    monkeypatch.setattr(look, "wait_for_memory", stop_before_launch)
    with pytest.raises(SystemExit) as error:
        look.main()
    assert error.value.code == 3
    message = capsys.readouterr().err
    assert "STALE" in message and "Armour.dll" in message
    if case == "missing":
        dll.touch()
    os.utime(dll, ns=(t, t + 3 * 10**9))
    with pytest.raises(RuntimeError, match="would start"):
        look.main()


@pytest.mark.parametrize("name, expected", [(" A:B/C ", "A-B-C"), ("GodotSharp", "GodotSharp_"), ("", "UnnamedProject")])
def test_editor_assembly_fallback_uses_the_engine_name_rules(tmp_path, name, expected):
    (tmp_path / "project.godot").write_text(
        f'config_version=5\n[application]\nconfig/name = "{name}" ; comment\nconfig/use_hidden_project_data_directory=false\n'
    )
    assert look.debug_assembly(tmp_path) == tmp_path / f"godot/mono/temp/bin/Debug/{expected}.dll"


class Parked:
    """Stands in for a game."""
    ended = False
    info = {"card": "nvidia"}

    def quit(self, at_once=False):
        self.ended = at_once


@pytest.fixture
def line(tmp_path, monkeypatch):
    monkeypatch.setattr(look, "CARD", tmp_path / "card")
    look.CARD.touch()

    @contextlib.contextmanager
    def hold(how):
        with open(look.CARD) as f:
            fcntl.flock(f, how)
            yield
    return hold


def test_a_look_goes_beside_shared_runs_without_the_line(line):
    begun = time.time()
    with open(f"{look.CARD}.gate", "a") as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)  # Somebody is first in line.
        with line(fcntl.LOCK_SH), line(fcntl.LOCK_SH), look.glance(Parked()):
            assert look.card_locks("READ") == 3
    assert time.time() - begun < 1
    assert look.card_locks("READ") == 0


def test_a_third_shared_run_does_not_wait(line):
    with line(fcntl.LOCK_SH), line(fcntl.LOCK_SH), look.card(True, seconds=1):
        assert look.card_locks("READ") == 3


@pytest.mark.parametrize("turn", ["shared", "timing", "glance"])
def test_the_first_user_also_takes_the_lock(line, turn):
    look.CARD.unlink()
    with look.glance(Parked()) if turn == "glance" else look.card(True, alone=turn == "timing"):
        assert look.CARD.exists() and look.card_locks("WRITE" if turn == "timing" else "READ") == 1


def test_a_look_waits_for_a_run_that_has_the_card_alone(line):
    seen = []
    with line(fcntl.LOCK_EX):
        code = f"import sys; sys.path.insert(0, {str(LOOK.parent)!r}); import look, pathlib, time; look.CARD = pathlib.Path({str(look.CARD)!r})\n" \
               "class P: info = {'card': 'nvidia'}\nwith look.glance(P()): print('in', flush=True)"
        other = subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE, text=True)
        time.sleep(1.5)
        assert look.card_locks("->", "READ") == 1
        seen.append(other.poll())
    assert other.communicate(timeout=10)[0] == "in\n"
    assert seen == [None]


def test_looks_let_somebody_through_who_wants_the_card_alone(line, monkeypatch):
    """Without the distance, one look after another keeps the card shared, and the other one waits forever."""
    monkeypatch.setattr(look, "GAP", 3.0)
    turns = []

    def alone():
        with open(look.CARD) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            turns.append(time.time())

    with line(fcntl.LOCK_SH):
        other = threading.Thread(target=alone)
        other.start()
        while not look.card_locks("->", "WRITE"):
            time.sleep(0.02)
        with look.glance(Parked()):
            pass
        begun = time.time()
        with look.glance(Parked()):  # Joins only after the distance, because somebody waits.
            assert time.time() - begun > 2.5
    other.join(5)
    assert turns


def test_only_one_look_at_a_time(line):
    order = []

    def second():
        with open(f"{look.CARD}.look", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            order.append("second")

    with look.glance(Parked()):
        other = threading.Thread(target=second)
        other.start()
        time.sleep(0.3)
        order.append("first")
    other.join(5)
    assert order == ["first", "second"]


def test_a_long_look_cannot_draw_during_somebody_elses_timing(line, monkeypatch):
    monkeypatch.setattr(look, "LONGEST", 0.5)
    monkeypatch.setattr(look, "GRACE", 1.0)
    with look.glance(Parked()):
        time.sleep(0.8)
        assert look.card_locks("READ") == 1  # The renderer is still using the card.
    game = Parked()
    with pytest.raises(SystemExit), look.glance(game):
        time.sleep(5)
    assert game.ended and look.card_locks("READ") == 0


def test_the_card_is_free_again_after_an_error(line):
    with pytest.raises(ValueError), look.glance(Parked()):
        raise ValueError
    assert look.card_locks("READ") == 0


@pytest.fixture
def parked(tmp_path, monkeypatch):
    frame = tmp_path / "capture.png"
    Image.new("RGB", (128, 72)).save(frame)
    answers = {"capture_frame": {"path": str(frame), "render_valid": True}, "errors_tail": {}, "scene_info": {},
               "render_pixel_probe": {"viewport_size": [128, 72], "pixel_rgba8": [56, 56, 56, 255], "hits": [], "render_valid": False}}
    game = SimpleNamespace(info={"card": "software", "out": str(tmp_path), "undrawn": False, "receipt": {}},
                           ask=lambda tool, **kw: answers.get(tool, {}), save=lambda: None)
    monkeypatch.setattr(look, "Game", lambda name: SimpleNamespace(open=lambda: game))
    options = SimpleNamespace(name="g", paths=["res://tank.glb"], label="after", view=None, around=None, old=None,
                              settle=2, width=128, x=5, y=7, behind=0)
    return options, game, answers


def test_the_idle_guard_cannot_end_a_command_that_is_still_waiting(tmp_path, monkeypatch):
    monkeypatch.setattr(look, "HOME", tmp_path / "games")
    game = look.Game("g")
    game.dir.mkdir(parents=True)
    game.info = {"pid": 1, "born": "fake", "idle": 10}
    now, ended = [1], []
    monkeypatch.setattr(look.time, "time", lambda: now[0])
    monkeypatch.setattr(look.Game, "alive", lambda self: True)
    monkeypatch.setattr(look.Game, "quit", lambda self: ended.append(self.name))
    game.save()

    def check_guard():
        once = iter([None])
        monkeypatch.setattr(look.time, "sleep", lambda _: next(once))
        with contextlib.suppress(StopIteration):
            look.guard(SimpleNamespace(name="g"))

    def long_command(_):
        now[0] += 700  # A command waiting for the graphics card can wait up to 1500 s.
        check_guard()
        assert not ended

    monkeypatch.setattr(look, "step", long_command)
    monkeypatch.setattr(sys, "argv", ["look.py", "step", "g", "10"])
    look.main()
    check_guard()
    assert not ended
    now[0] += 601
    check_guard()
    assert ended == ["g"]


@pytest.mark.parametrize("reply, reason", [
    ({"not_applied": [{"node": "Hull/Turret", "reason": "moved by game"}], "not_applied_count": 3}, "Hull/Turret"),
    ({"mutated": False, "updated_resources": 0, "updated_nodes": 0}, "no live"),
    ({"render_valid": False}, "invalid"),
])
def test_a_reload_that_did_not_take_effect_does_not_claim_success(parked, reply, reason, tmp_path, capsys):
    options, game, answers = parked
    answers["asset_reload"] = {"reloaded": options.paths, "updated_resources": 1, "render_valid": True, "mutated": True} | reply
    with pytest.raises(SystemExit, match="1"):
        look.reload(options)
    out = capsys.readouterr()
    assert reason in (out.out + out.err) and "new: " not in out.out
    assert not game.info.get("reloaded")
    with pytest.raises(SystemExit, match="1"):
        look.sheet(options)
    receipt = json.loads((tmp_path / "after.json").read_text())
    assert receipt["reload_issues"][0]["paths"] == options.paths and not receipt["reloaded"]
    if "not_applied" in reply:
        assert receipt["reload_issues"][0]["not_applied_count"] == 3


def test_a_bad_picture_is_saved_for_diagnosis_and_cannot_be_mistaken_for_a_good_one(parked, tmp_path):
    options, game, answers = parked
    answers["capture_frame"]["render_valid"] = False
    with pytest.raises(SystemExit, match="1"):
        look.sheet(options)
    receipt = json.loads((tmp_path / "after.json").read_text())
    assert not receipt["render_valid"] and (tmp_path / "after.png").exists()
    assert "last" not in game.info
    with pytest.raises(SystemExit, match="1"):
        look.pixel(options)


def test_each_sheet_only_reports_new_errors(parked, tmp_path):
    options, game, answers = parked
    ask = game.ask

    def collect(tool, **arguments):
        if tool == "errors_tail":
            new = [{"seq": 41, "message": "once"}] if arguments["since_seq"] <= 41 else []
            return {"next_seq": 42, "records": new, "count": len(new)}
        return ask(tool, **arguments)

    game.ask = collect
    for label, count in (("first", 1), ("second", 0)):
        options.label = label
        Image.new("RGB", (128, 72)).save(tmp_path / "capture.png")
        look.sheet(options)
        assert json.loads((tmp_path / f"{label}.json").read_text())["new_errors"] == count


def test_two_starts_do_not_both_take_the_last_place(tmp_path, monkeypatch):
    """One game waits already. Both new starts see room at first; only one of them may have it."""
    (tmp_path / "project.godot").write_text("config_version=5\n")
    engine, go = tmp_path / "engine", tmp_path / "go"
    engine.write_text("#!/bin/sh\nexec sleep 90\n")
    engine.chmod(0o755)
    monkeypatch.setattr(look, "HOME", tmp_path / "flintwake-look")
    waiting = look.Game("a")  # This test stands in for its process.
    waiting.dir.mkdir(parents=True)
    waiting.info = {"pid": os.getpid(), "born": pathlib.Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]}
    waiting.save()
    start = f"""
import pathlib, subprocess, sys, time
sys.path.insert(0, {str(LOOK.parent)!r})
import look

def both_have_seen_room(*_):
    pathlib.Path({str(tmp_path)!r}, "seen-" + sys.argv[2]).touch()
    while not pathlib.Path({str(go)!r}).exists():
        time.sleep(0.02)

class Popen(subprocess.Popen):
    def __init__(self, command, *args, **options):
        if command[0] == {str(engine)!r}:
            time.sleep(1)  # Between the look for room and the note that the place is taken.
        super().__init__(command, *args, **options)

look.wait_for_memory, look.subprocess.Popen = both_have_seen_room, Popen
look.main()
"""
    starts = [subprocess.Popen([sys.executable, "-B", "-c", start, "start", name, str(tmp_path), "--engine", str(engine), "--software", "--out", str(tmp_path / name)],
                               env=os.environ | {"XDG_RUNTIME_DIR": str(tmp_path)}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for name in "bc"]
    try:
        end = time.monotonic() + 30
        while not all((tmp_path / f"seen-{name}").exists() for name in "bc"):
            assert time.monotonic() < end
            time.sleep(0.02)
        go.touch()
        while all(run.poll() is None for run in starts):
            assert time.monotonic() < end, "both took a place"
            time.sleep(0.05)
        assert sorted(run.poll() or 0 for run in starts) == [0, 75]  # The other one goes on loading.
        assert len(list(look.HOME.glob("*/game.json"))) == 2
    finally:
        for run in starts:
            run.kill()
            run.wait()
        for note in look.HOME.glob("[bc]/game.json"):
            with contextlib.suppress(ProcessLookupError):
                os.kill(json.loads(note.read_text())["pid"], signal.SIGKILL)


def test_a_game_is_not_started_on_a_full_card(tmp_path, monkeypatch, capsys):
    (tmp_path / "project.godot").write_text("config_version=5\n")
    (tmp_path / "nvidia-smi").write_text("#!/bin/sh\necho 1400\n")
    (tmp_path / "nvidia-smi").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(look, "HOME", tmp_path / "games")
    monkeypatch.setattr(look, "CARD", tmp_path / "card")
    monkeypatch.setattr(look, "NVIDIA", str(tmp_path / "project.godot"))  # Any file: there is a card to draw on.
    monkeypatch.setattr(sys, "argv", ["look.py", "start", "c", str(tmp_path), "--engine", "/usr/bin/true", "--memory", "0", "--patience", "1", "--out", str(tmp_path / "out")])
    with pytest.raises(SystemExit) as error:
        look.main()
    assert error.value.code == 75 and "on the card" in capsys.readouterr().err


def test_a_start_does_not_wait_without_end_for_another_start(tmp_path):
    (tmp_path / "project.godot").write_text("config_version=5\n")
    with open(tmp_path / "flintwake-look-starting", "a") as other:  # Another start hangs while it takes its place.
        fcntl.flock(other, fcntl.LOCK_EX)
        run = subprocess.run([sys.executable, "-B", str(LOOK), "start", "c", str(tmp_path), "--engine", "/usr/bin/true", "--software", "--memory", "0", "--patience", "1",
                              "--out", str(tmp_path / "out")], env=os.environ | {"XDG_RUNTIME_DIR": str(tmp_path)}, capture_output=True, text=True, timeout=30)
    assert run.returncode == 75, run.stderr


def test_a_start_reads_its_engine_before_it_makes_others_wait(tmp_path, monkeypatch):
    (tmp_path / "project.godot").write_text("config_version=5\n")
    monkeypatch.setattr(look, "HOME", tmp_path / "games")
    monkeypatch.setattr(sys, "argv", ["look.py", "start", "c", str(tmp_path), "--engine", "/usr/bin/true", "--software", "--memory", "0", "--out", str(tmp_path / "out")])

    def read_engine(path):
        with open(look.HOME.with_name(look.HOME.name + "-starting"), "a") as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # Raises if this start holds it meanwhile.
        raise RuntimeError("read")

    monkeypatch.setattr(look, "checksum", read_engine)
    with pytest.raises(RuntimeError, match="read"):
        look.main()


def test_a_start_that_is_killed_while_the_game_loads_leaves_no_game_behind(tmp_path):
    (tmp_path / "project.godot").write_text("config_version=5\n")
    engine = tmp_path / "engine"
    engine.write_text("#!/bin/sh\nexec sleep 90\n")  # Loads and loads.
    engine.chmod(0o755)
    (tmp_path / "run").mkdir(mode=0o700)
    words = ["start", "g", tmp_path, "--engine", engine, "--software", "--memory", 0, "--idle", 0.01, "--out", tmp_path / "out"]
    start = subprocess.Popen([sys.executable, "-B", str(LOOK), *map(str, words)], env=os.environ | {"XDG_RUNTIME_DIR": str(tmp_path / "run")})
    record = tmp_path / "run/flintwake-look/g/game.json"
    deadline = time.monotonic() + 30
    while not record.exists():
        assert start.poll() is None and time.monotonic() < deadline
        time.sleep(0.05)
    game = json.loads(record.read_text())["pid"]
    start.kill()
    start.wait()
    deadline = time.monotonic() + 40  # The guard looks every 20 s.
    while record.exists() and time.monotonic() < deadline:
        time.sleep(0.5)
    while pathlib.Path(f"/proc/{game}").exists() and time.monotonic() < deadline:
        time.sleep(0.5)
    if record.exists() or pathlib.Path(f"/proc/{game}").exists():
        os.kill(game, signal.SIGKILL)
        pytest.fail("nothing ended the game")


MAIN = """extends Node3D
func _ready() -> void:
	print("SIZE ", OS.get_cmdline_user_args())
	var cube := MeshInstance3D.new()
	cube.name = "Cube"
	cube.mesh = BoxMesh.new()
	cube.material_override = ShaderMaterial.new()
	cube.material_override.shader = load("res://paint.gdshader")
	add_child(cube)
	var eye := Camera3D.new()
	eye.position.z = 2
	add_child(eye)
	var far := Node3D.new()  # A moved and turned parent.
	far.name = "Far"
	far.position = Vector3(50, 0, 0)
	far.rotation_degrees.y = 90
	add_child(far)
	var ball := MeshInstance3D.new()
	ball.name = "Ball"
	ball.mesh = SphereMesh.new()
	ball.position = Vector3(0, 0, 10)
	far.add_child(ball)
"""


def test_look_at_a_waiting_game(tmp_path):
    game = tmp_path / "game"
    game.mkdir()
    (game / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Look"\nrun/main_scene="res://main.tscn"\n')
    (game / "main.tscn").write_text('[gd_scene load_steps=2 format=3]\n[ext_resource type="Script" path="res://main.gd" id="1"]\n[node name="Main" type="Node3D"]\nscript = ExtResource("1")\n')
    (game / "main.gd").write_text(MAIN)
    paint = "shader_type spatial;\nrender_mode unshaded;\nvoid fragment() { ALBEDO = vec3(%s); }\n"
    (game / "paint.gdshader").write_text(paint % "1.0, 0.0, 0.0")
    run = tmp_path / "run"
    run.mkdir(mode=0o700)
    env = isolated_env(tmp_path) | {"XDG_RUNTIME_DIR": str(run), "PYTHONDONTWRITEBYTECODE": "1", "FLINTWAKE_ENGINE": str(BINARY)}

    def tool(*words, code=0):
        done = subprocess.run([sys.executable, str(LOOK), *map(str, words)], env=env, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=300)
        assert done.returncode == code, done.stdout
        return done.stdout

    try:
        assert "stands at step 5" in tool("start", "g", game, "--software", "--size", "160x90", "--memory", 1, "--to", 5, "--", "--rooms")
        assert '--rooms' in (tmp_path / "look-g/game.log").read_text()
        answer = tool("sheet", "g", "twice", "--view", "side:2,0,0>0,0,0@60", "--around", "Cube", "--radius", 2)
        assert "side-2" in answer and len(list((tmp_path / "look-g/twice").glob("side*.png"))) == 2
        tool("sheet", "g", "far", "--around", "Far/Ball", "--radius", 3)
        for picture in (tmp_path / "look-g/far").glob("*.png"):  # The ball is in the middle of each view.
            image = Image.open(picture).convert("RGB")
            assert image.getpixel((80, 45)) != image.getpixel((2, 2)), picture
        tool("sheet", "g", "red", "--view", "game", "--view", "side:2,0,0>0,0,0@60")
        answer = tool("pixel", "g", 80, 45)
        assert "#ff0000" in answer and "Main/Cube" in answer and "paint.gdshader" in answer
        assert "No node with a mesh" in tool("pixel", "g", 2, 2)
        (game / "paint.gdshader").write_text(paint % "0.0, 0.0, 1.0")
        assert "new: res://paint.gdshader" in tool("reload", "g", "res://paint.gdshader")
        answer = tool("sheet", "g", "blue")
        assert "game: " in answer and "side: " in answer and "% of the picture changed" in answer and ": 0.0 %" not in answer
        receipt = json.loads((tmp_path / "look-g/blue.json").read_text())
        assert receipt["before"] == "red" and receipt["reloaded"] == ["res://paint.gdshader"] and receipt["engine_sha256"]
        assert receipt["render_valid"] and not receipt["reload_issues"]
        (game / "unused.gdshader").write_text(paint % "0.0, 1.0, 0.0")
        answer = tool("reload", "g", "res://paint.gdshader", "res://unused.gdshader", code=1)
        assert "new: res://paint.gdshader" in answer and "new: res://unused.gdshader" not in answer and "no live" in answer
        tool("sheet", "g", "partial", code=1)
        receipt = json.loads((tmp_path / "look-g/partial.json").read_text())
        assert receipt["reloaded"] == ["res://paint.gdshader"] and receipt["reload_issues"][0]["paths"] == ["res://unused.gdshader"]
        (game / "paint.gdshader").write_text("shader_type spatial; void fragment() { ALBEDO = nonsense; }")
        assert "nonsense" in tool("reload", "g", "res://paint.gdshader", code=1)
        assert "already" in tool("sheet", "g", "blue", code=1)
    finally:
        tool("stop", "g")
    assert "isn't running" in tool("sheet", "g", "late", code=1)
    (game / "paint.gdshader").write_text(paint % "0.0, 0.0, 1.0")
    try:  # Steps without pictures, and still the right picture afterwards.
        assert "stands at step 500" in tool("start", "g", game, "--software", "--size", "160x90", "--memory", 1, "--to", 500, "--skip-drawing", "--out", "undrawn")
        assert "#0000ff" in tool("pixel", "g", 80, 45)
        tool("sheet", "g", "late")
        assert Image.open(tmp_path / "undrawn/late/game.png").convert("RGB").getpixel((80, 45)) == (0, 0, 255)
        assert "step 500" in tool("pixel", "g", 80, 45, "--view", "side:2,0,0>0,0,0@60")
    finally:
        tool("stop", "g")
    (game / "main.gd").write_text(MAIN + "func _process(_delta: float) -> void:\n\tif Engine.get_process_frames() > 20:\n\t\tprint(\"BYE\")\n\t\tget_tree().quit()\n")
    answer = tool("start", "h", game, "--software", "--size", "160x90", "--memory", 1, "--to", 60, code=4)
    assert "ended by itself" in answer and "BYE" in answer and "Traceback" not in answer
    assert not list((run / "flintwake-look").iterdir())
