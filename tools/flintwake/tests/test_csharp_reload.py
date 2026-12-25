"""The editor must load new C# code after a rebuild, without a restart, even if a script was broken before. Runs headless.

See csharp_project.py for how to test another build. Pass --basetemp to keep the 150 MB project off a RAM disk.
"""
from __future__ import annotations

import contextlib
import subprocess
import time

from csharp_project import BINARY, build, isolated_env, scene, write_project

MAIN_CS = """
using Godot;

[Tool]
public partial class Main : Node
{
    [Export] public int Speed { get => _speed; set { _speed = value; GD.Print($"BUILD_ONE got speed {value}"); } }
    private int _speed = 1;
    private double _t;
    public Main() { /* CONSTRUCTOR */ }
    public override void _Process(double delta)
    {
        _t += delta;
        if (_t > 0.2) { _t = 0; GD.Print($"tick BUILD_ONE speed {Speed}"); }
    }
}
"""
BROKEN_CS = MAIN_CS.replace("/* CONSTRUCTOR */", 'throw new System.InvalidOperationException("broken on purpose");')


@contextlib.contextmanager
def editor_with(tmp_path, first_code: str, settings: str = "", **files: str):
    """Opens a scene in the editor. Gives back `rebuild(code)` and `wait_for(text, seconds)`."""
    env = isolated_env(tmp_path)
    game = tmp_path / "game"
    write_project(game, "Reload", {"Main.cs": first_code, "Main.tscn": scene("Main", "Node") + "Speed = 7\n"} | files)
    with (game / "project.godot").open("a") as file:
        file.write(settings)
    build(game, env)

    log_path = tmp_path / "editor.log"
    with log_path.open("w") as out:
        editor = subprocess.Popen(
            [str(BINARY), "--headless", "--editor", "--path", str(game), "res://Main.tscn"],
            env=env, stdout=out, stderr=subprocess.STDOUT,
        )

    def wait_for(text: str, seconds: float) -> str:
        deadline = time.monotonic() + seconds
        while text not in (log := log_path.read_text(errors="replace")):
            assert editor.poll() is None, f"the editor exited with {editor.returncode} before {text!r}\n{log}"
            assert time.monotonic() < deadline, f"no {text!r} within {seconds} s\n{log}"
            time.sleep(0.2)
        return log

    def rebuild(code: str) -> None:
        (game / "Main.cs").write_text(code)
        build(game, env)

    try:
        yield rebuild, wait_for
    finally:
        editor.kill()
        editor.wait()


def test_editor_runs_the_new_code_after_a_rebuild(tmp_path):
    with editor_with(tmp_path, MAIN_CS) as (rebuild, wait_for):
        wait_for("tick BUILD_ONE speed 7", 60)
        rebuild(MAIN_CS.replace("BUILD_ONE", "BUILD_TWO"))
        log = wait_for("tick BUILD_TWO speed 7", 30)
        assert "Failed to unload assemblies" not in log, log


def test_a_constructor_that_starts_to_throw_can_be_repaired(tmp_path):
    with editor_with(tmp_path, MAIN_CS) as (rebuild, wait_for):
        wait_for("tick BUILD_ONE speed 7", 60)
        rebuild(BROKEN_CS)
        wait_for("broken on purpose", 30)
        rebuild(MAIN_CS.replace("BUILD_ONE", "BUILD_TWO"))
        wait_for("tick BUILD_TWO speed 7", 30)


def test_a_constructor_that_throws_in_two_builds_can_be_repaired(tmp_path):
    with editor_with(tmp_path, MAIN_CS) as (rebuild, wait_for):
        wait_for("tick BUILD_ONE speed 7", 60)
        rebuild(BROKEN_CS)
        wait_for("broken on purpose", 30)
        rebuild(BROKEN_CS.replace("broken on purpose", "still broken"))
        wait_for("still broken", 30)
        rebuild(MAIN_CS.replace("BUILD_ONE", "BUILD_TWO"))
        wait_for("tick BUILD_TWO speed 7", 30)


SAVER_GD = """@tool
extends EditorPlugin
var saved := 0
func _process(_delta: float) -> void:
\tif FileAccess.file_exists("res://save_now"):
\t\tDirAccess.remove_absolute("res://save_now")
\t\tsaved += 1
\t\tprint("saved %d: %s" % [saved, error_string(EditorInterface.save_scene())])
"""


def test_a_scene_saved_between_broken_builds_keeps_its_values(tmp_path):
    game = tmp_path / "game"
    addon = {"addons/saver/saver.gd": SAVER_GD, "addons/saver/plugin.cfg": '[plugin]\n\nname="Saver"\ndescription=""\nauthor=""\nversion="1"\nscript="saver.gd"\n'}
    plugins = '\n[editor_plugins]\n\nenabled=PackedStringArray("res://addons/saver/plugin.cfg")\n'
    with editor_with(tmp_path, MAIN_CS, plugins, **addon) as (rebuild, wait_for):
        def save(count):  # "OK" only says that a scene was open. The mark shows whether the file was written.
            with (game / "Main.tscn").open("a") as file:
                file.write("\n; not saved again\n")
            (game / "save_now").touch()
            wait_for(f"saved {count}: OK", 30)
            text = (game / "Main.tscn").read_text()
            assert "not saved again" not in text and "\nSpeed = 7\n" in text, text
        wait_for("tick BUILD_ONE speed 7", 60)
        rebuild(BROKEN_CS)
        wait_for("broken on purpose", 30)
        save(1)
        rebuild(BROKEN_CS.replace("broken on purpose", "still broken"))
        wait_for("still broken", 30)
        save(2)
        rebuild(MAIN_CS.replace("BUILD_ONE", "BUILD_TWO"))
        wait_for("tick BUILD_TWO speed 7", 30)
        save(3)


def test_a_scene_opened_with_a_throwing_constructor_can_be_repaired(tmp_path):
    with editor_with(tmp_path, BROKEN_CS) as (rebuild, wait_for):
        wait_for("broken on purpose", 60)
        rebuild(MAIN_CS.replace("BUILD_ONE", "BUILD_TWO"))
        # Godot only calls _Process on a node that had it when it entered the tree, so look for the saved value instead.
        wait_for("BUILD_TWO got speed 7", 30)
