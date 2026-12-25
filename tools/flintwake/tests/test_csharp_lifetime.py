"""--lifetime=strict must report objects that are still referenced at exit, and nothing else.

Runs headless. See csharp_project.py for how to test another build.
"""
from __future__ import annotations

import pathlib
import subprocess
import sys
import tempfile
import time

import pytest
from csharp_project import BINARY, build, isolated_env, scene, write_project

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from agent_cli import FlintwakeMcpClient  # noqa: E402

MAIN_CS = """
using Godot;
using System.Collections.Generic;

public partial class Main : Node
{
    private static readonly List<Image> Kept = new();

    public override void _Ready()
    {
        for (int i = 0; i < 25; i++)
        {
            var image = new Image();
            if (System.Environment.GetEnvironmentVariable("KEEP") == "1") Kept.Add(image);
        }
        for (int i = 0; System.Environment.GetEnvironmentVariable("CALL") == "1" && i < 200; i++)
        {
            string text = $"nobody has the method {i}";
            using var name = new StringName(text);
            new Callable(this, name).Call();
            if (name.ToString() != text) GD.Print("LOST ", text);
        }
        for (int i = 0; System.Environment.GetEnvironmentVariable("CALL") == "2" && i < 3000; i++) Call(""); // The name has more than 1000 other owners.
        System.GC.Collect(); System.GC.WaitForPendingFinalizers();
        GD.Print("NAME ", MethodName.Call.ToString());
        GetTree().Quit();
    }
}
"""
WARNING = "FLINTWAKE_LIFETIME_STRICT undisposed"


def run(game, env, *args: str) -> str:
    done = subprocess.run(
        [str(BINARY), "--headless", "--lifetime=strict", "--path", str(game), *args],
        env=env, capture_output=True, text=True, errors="replace", timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout + done.stderr


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    work = tmp_path_factory.mktemp("lifetime")
    env = isolated_env(work)
    game = work / "game"
    write_project(game, "Lifetime", {"Main.cs": MAIN_CS, "Main.tscn": scene("Main", "Node")})
    build(game, env)
    return game, env


def test_garbage_is_not_reported(built):
    game, env = built
    assert WARNING not in run(game, env)


def test_objects_still_in_a_static_list_are_reported(built):
    game, env = built
    log = run(game, env | {"KEEP": "1"})
    assert WARNING in log and "alive_refcounted=25" in log and "Image:25" in log, log


def test_a_call_that_fails_does_not_free_the_name_of_the_method(built):
    game, env = built
    log = run(game, env | {"CALL": "1"})
    assert log.count("nobody has the method") >= 200 and "LOST" not in log and "BUG" not in log, log[-3000:]


def test_a_failed_call_without_a_name_does_not_free_the_name_of_the_engines_own_method(built):
    game, env = built
    log = run(game, env | {"CALL": "2"})
    assert log.count("Invalid call. Nonexistent function 'call'") >= 3000 and "NAME call" in log and "BUG" not in log, log[-3000:]


def test_the_editors_own_objects_are_not_reported(built):
    game, env = built
    assert "alive_refcounted=0" in (log := run(game, env, "--import")) or WARNING not in log, log


def test_scene_save_checks_a_property_from_a_base_class(tmp_path):
    base = "using Godot;\npublic partial class Base : Node\n{\n    int power = 1;\n    [Export] public int Power { get => power; set { if (IsNodeReady()) power = value; } }\n}\n"
    env = isolated_env(tmp_path)
    write_project(tmp_path / "game", "Save", {"Base.cs": base, "Main.cs": "public partial class Main : Base { }\n", "Main.tscn": scene("Main", "Node")})
    build(tmp_path / "game", env)
    with tempfile.TemporaryDirectory() as short, (tmp_path / "log").open("w") as log:  # The path of a socket can't be long.
        address = pathlib.Path(short) / "s"
        engine = subprocess.Popen([str(BINARY), "--headless", "--path", str(tmp_path / "game"), f"--mcp-socket={address}", f"--agent-journal={tmp_path / 'journal'}", "--mcp-paused"],
                                  env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 60
            while not address.exists():
                assert engine.poll() is None and time.monotonic() < deadline, (tmp_path / "log").read_text()
                time.sleep(0.05)
            client = FlintwakeMcpClient(str(address))
            client.connect()
            client.call_tool("step_frames", {"count": 1})
            reply, error, _ = client.call_tool("node_set", {"path": "/root/Main", "set": {"Power": 9}})
            assert not error and reply["applied"]["Power"] == 9, reply
            reply, error, _ = client.call_tool("scene_save", {})  # In the copy that is written the node isn't ready, so it keeps 1.
            assert error and "force" in reply["error"], reply
        finally:
            engine.kill()
            engine.wait()
