"""A C# game whose .NET files are missing or damaged says so and ends with exit code 1. It used to crash after the message.

Needs an export template (`build.sh template_release`): beside the editor, or named in FLINTWAKE_TEST_TEMPLATE.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess

import pytest
from csharp_project import BINARY, isolated_env

TEMPLATE = pathlib.Path(os.environ.get("FLINTWAKE_TEST_TEMPLATE", BINARY.with_name("godot.linuxbsd.template_release.x86_64.llvm.mono")))
PROJECT = 'config_version=5\n_custom_features="dotnet"\n[application]\nconfig/name="Missing"\nrun/main_scene="res://main.tscn"\n[dotnet]\nproject/assembly_name="Missing"\n'
PACK_GD = """extends SceneTree
func _initialize():
	var pack := PCKPacker.new()
	pack.pck_start("game.pck")
	for file in ["project.godot", "main.tscn", "Main.cs"]:
		pack.add_file("res://" + file, "res://" + file)
	pack.flush()
	quit()
"""


@pytest.mark.skipif(not TEMPLATE.exists(), reason=f"no export template at {TEMPLATE}")
@pytest.mark.parametrize("folder, message", [("absent", "Assemblies not found"), ("empty", "Failed to load hostfxr"),
                                            ("host-only", "Failed to initialize .NET")])
def test_a_game_without_its_dotnet_files_ends_with_a_message(tmp_path, folder, message):
    source = tmp_path / "source"
    source.mkdir()
    (source / "project.godot").write_text(PROJECT)
    (source / "main.tscn").write_text('[gd_scene load_steps=2 format=3]\n[ext_resource type="Script" path="res://Main.cs" id="1"]\n[node name="Main" type="Node"]\nscript = ExtResource("1")\n')
    (source / "Main.cs").write_text("public partial class Main : Godot.Node { }\n")
    (source / "pack.gd").write_text(PACK_GD)
    env = isolated_env(tmp_path)
    subprocess.run([str(BINARY), "--headless", "--path", str(source), "--script", "pack.gd"], env=env, capture_output=True, timeout=120)
    game = tmp_path / "game"
    game.mkdir()
    shutil.move(source / "game.pck", game / "Missing.pck")
    shutil.copy2(TEMPLATE, game / "Missing")
    assemblies = game / "data_Missing_linuxbsd_x86_64"
    if folder != "absent":
        assemblies.mkdir()
    if folder == "host-only":
        # The loader itself works, but the assembly it needs to start the game is missing.
        dotnet = shutil.which("dotnet")
        assert dotnet, "Requires the same .NET 10 SDK used to build the editor"
        host = pathlib.Path(dotnet).resolve().parent / "host/fxr"
        shutil.copy2(next(host.glob("10.*/libhostfxr.so")), assemblies)
    events = tmp_path / "exit.jsonl"
    with events.open("wb") as stream:
        run = subprocess.run(["bash", "-c", 'ulimit -c 0; exec "$0" "$@"', str(game / "Missing"), "--headless", "--quit-after", "5", f"--error-fd={stream.fileno()}"],
                             env=env, capture_output=True, text=True, timeout=120, pass_fds=(stream.fileno(),))
    output = run.stdout + run.stderr
    assert message in output, output
    assert run.returncode == 1, output
    assert "Program crashed" not in output and "handle_crash" not in output, output
    rows = [json.loads(line) for line in events.read_text().splitlines()]
    assert rows and rows[-1]["type"] == "run_summary", rows
    assert rows[-1]["exit_code"] == 1 and not rows[-1]["clean_shutdown"] and rows[-1]["errors"] > 0, rows
    assert any(row.get("function") == "_end_without_dotnet" and message in row.get("error", "") for row in rows), rows
