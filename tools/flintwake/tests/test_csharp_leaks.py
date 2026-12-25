"""Searching, filling or picking from a typed C# array must not leave native memory behind.

Each case makes the same call 2,000 times with a text of 20,000 characters. A call that forgets its temporary value leaves
80 KB behind every time.

Runs headless. See csharp_project.py for how to test another build.
"""
from __future__ import annotations

import re
import subprocess

import pytest
from csharp_project import BINARY, build, isolated_env, scene, write_project

CALLS = {
    "Fill": "list.Fill(new string('x', 20000))",
    "IndexOf": "list.IndexOf(text)",
    "IndexOf from": "list.IndexOf(text, 0)",
    "LastIndexOf": "list.LastIndexOf(text)",
    "LastIndexOf from": "list.LastIndexOf(text, 1)",
}
# These return a value of the array. Its text is shared and not copied, so count who still holds the picked object.
PICKS = {"Max": "one.Max()", "Min": "one.Min()", "PickRandom": "one.PickRandom()"}

MAIN_CS = """
using Godot;
using Godot.Collections;
using System;

public partial class Main : Node
{
    public override void _Ready()
    {
        string text = new string('x', 20000);
        var list = new Array<string> { text, "a" };
#CALLS#
        var held = new RefCounted();
        var one = new Array<RefCounted> { held };
#PICKS#
        GetTree().Quit();
    }

    private static void Memory(string name, Action call)
    {
        call();
        ulong before = OS.GetStaticMemoryUsage();
        for (int i = 0; i < 2000; i++) call();
        GC.Collect(); // A Variant argument is released by its finalizer.
        GC.WaitForPendingFinalizers();
        GD.Print($"{name}: {((long)OS.GetStaticMemoryUsage() - (long)before) / 1024} KB");
    }
}
""".replace("#CALLS#", "\n".join(f'        Memory("{name}", () => {call});' for name, call in CALLS.items())).replace(
    "#PICKS#", "\n".join(
        f'        {{ int before = held.GetReferenceCount(); for (int i = 0; i < 50; i++) {call};'
        f' GD.Print($"{name}: {{held.GetReferenceCount() - before}} holders"); }}' for name, call in PICKS.items()))


@pytest.fixture(scope="module")
def log(tmp_path_factory):
    work = tmp_path_factory.mktemp("leaks")
    env = isolated_env(work)
    game = work / "game"
    write_project(game, "Leaks", {"Main.cs": MAIN_CS, "Main.tscn": scene("Main", "Node")})
    build(game, env)
    done = subprocess.run(
        [str(BINARY), "--headless", "--path", str(game)], env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


@pytest.mark.parametrize("name", CALLS)
def test_a_call_leaves_no_memory_behind(log, name):
    assert int(re.search(rf"^{name}: (-?\d+) KB", log, re.M)[1]) < 1000


@pytest.mark.parametrize("name", PICKS)
def test_a_picked_object_can_be_freed(log, name):
    assert int(re.search(rf"^{name}: (-?\d+) holders", log, re.M)[1]) == 0
