"""Builds a small C# project against one Flintwake build, for the tests in this folder.

Defaults to this checkout's editor build. Set FLINTWAKE_TEST_BINARY and FLINTWAKE_TEST_NUPKGS to test another one.
Needs internet for the .NET reference packs, and leaves about 150 MB in the folder it's given.
"""
from __future__ import annotations

import os
import pathlib
import json
import subprocess
import sys
import xml.sax.saxutils

ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from tools.flintwake.package_feed import check_editor_feed, feed_version  # noqa: E402

BINARY = pathlib.Path(os.environ.get("FLINTWAKE_TEST_BINARY", ROOT / "bin/godot.linuxbsd.editor.x86_64.llvm.mono"))
NUPKGS = pathlib.Path(os.environ.get("FLINTWAKE_TEST_NUPKGS", BINARY.parent / "GodotSharp/Tools/nupkgs"))
DOTNET_10 = json.dumps({"sdk": {"version": "10.0.100", "rollForward": "latestFeature", "allowPrerelease": False}})


def isolated_env(work: pathlib.Path) -> dict[str, str]:
    """No desktop, and every settings, save and cache folder inside `work`."""
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "DOTNET_CLI_HOME", "NUGET_PACKAGES"):
        env[var] = str(work / "home" / var.lower())
        os.makedirs(env[var])
    return env | {"DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1", "MSBUILDDISABLENODEREUSE": "1"}


def scene(name: str, base: str) -> str:
    return (
        f'[gd_scene load_steps=2 format=3]\n[ext_resource type="Script" path="res://{name}.cs" id="1"]\n'
        f'[node name="{name}" type="{base}"]\nscript = ExtResource("1")\n'
    )


def engine_sdk() -> str:
    """The single package set verified against the editor being tested."""
    version = feed_version(NUPKGS)
    check_editor_feed(BINARY, NUPKGS, version)
    return version


def write_project(game: pathlib.Path, name: str, files: dict[str, str], sdk: str = "") -> None:
    """Writes the project files, plus `files`. The project starts with Main.tscn."""
    feed = xml.sax.saxutils.quoteattr(str(NUPKGS))
    game.mkdir()
    files = {"global.json": DOTNET_10} | files | {
        "project.godot": f'config_version=5\n[application]\nconfig/name="{name}"\nrun/main_scene="res://Main.tscn"\n'
        f'run/flush_stdout_on_print=true\n[dotnet]\nproject/assembly_name="{name}"\n',
        f"{name}.csproj": f'<Project Sdk="Godot.NET.Sdk/{sdk or engine_sdk()}"><PropertyGroup><TargetFramework>net10.0</TargetFramework>'
        "<EnableDynamicLoading>true</EnableDynamicLoading></PropertyGroup></Project>\n",
        "nuget.config": f'<configuration><packageSources><clear/><add key="local" value={feed}/>'
        '<add key="nuget" value="https://api.nuget.org/v3/index.json"/></packageSources></configuration>\n',
    }
    for file, text in files.items():
        (game / file).parent.mkdir(parents=True, exist_ok=True)
        (game / file).write_text(text)


def build(game: pathlib.Path, env: dict[str, str], *options: str) -> None:
    built = subprocess.run(
        ["dotnet", "build", "-c", "Debug", "--nologo", "-v", "q", "-p:UseSharedCompilation=false", *options],
        cwd=game, env=env, capture_output=True, text=True, timeout=300,
    )
    assert built.returncode == 0, built.stdout + built.stderr
