"""Importing or opening a C# project must not change which engine it's pinned to, unless the pin is for another Godot version.

Runs headless. See csharp_project.py for how to test another build.
"""
from __future__ import annotations

import subprocess

import pytest
from csharp_project import BINARY, engine_sdk, isolated_env, scene, write_project

MAIN_CS = "using Godot;\npublic partial class Main : Node { }\n"


@pytest.mark.parametrize("pin, kept", [
    ("4.8.0", True), ("4.8.0.1-flintwake.1", True), (None, True), ("4.7.0", False), ("4.8.0-rc.1", False),
])
def test_import_keeps_a_pin_for_the_same_godot_version(tmp_path, pin, kept):
    game = tmp_path / "game"
    write_project(game, "Pin", {"Main.cs": MAIN_CS, "Main.tscn": scene("Main", "Node")}, sdk=pin or engine_sdk())
    csproj = game / "Pin.csproj"
    before = csproj.read_text()
    done = subprocess.run(
        [str(BINARY), "--headless", "--path", str(game), "--import"],
        env=isolated_env(tmp_path), capture_output=True, text=True, errors="replace", timeout=120,
    )
    log = done.stdout + done.stderr
    assert done.returncode == 0, log
    if kept:
        assert csproj.read_text() == before, log
        assert not list(game.glob("*.old*")), log
        assert ("keeps its pinned" in log) == (pin is not None), log
    else:
        assert f"Godot.NET.Sdk/{engine_sdk()}" in csproj.read_text(), log
