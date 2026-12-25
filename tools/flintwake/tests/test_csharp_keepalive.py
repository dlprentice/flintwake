"""A C# collection, path or variant must stay alive until the native call that uses it returns.

Each case drops its last reference in the call itself while another thread keeps collecting garbage. An engine that
frees the value too early crashes, or returns a wrong result.

Runs headless. See csharp_project.py for how to test another build.
"""
from __future__ import annotations

import subprocess

import pytest
from csharp_project import BINARY, build, isolated_env, scene, write_project

MAIN_CS = """
using Godot;
using Godot.Collections;
using System;
using System.Runtime.CompilerServices;
using System.Threading;

public partial class Main : Node
{
    private static volatile bool _stop;
    private static readonly string Text = new string('x', 200);

    public override void _Ready()
    {
        string mode = OS.GetCmdlineUserArgs()[0];
        var collector = new Thread(() => { while (!_stop) { GC.Collect(); GC.WaitForPendingFinalizers(); } });
        collector.Start();
        ulong end = Time.GetTicksMsec() + 8000;
        int runs = 0, wrong = 0;
        for (; Time.GetTicksMsec() < end; runs++)
            if (!Once(mode)) wrong++;
        _stop = true;
        collector.Join();
        GD.Print($"RUNS {runs} WRONG {wrong}");
        GetTree().Quit();
    }

    private static bool Once(string mode) => mode switch
    {
        "array" => List().Duplicate(true).Count == 3000,
        "typed-array" => TypedList().Duplicate(true).Count == 3000,
        "dictionary" => Map().Duplicate(true).Count == 1500,
        "equal" => List().RecursiveEqual(List()),
        "merge" => Merged() == 1500,
        "node-path" => Path().GetConcatenatedNames().Length == 200 * 64 + 63,
        "variant" => Variant.From(List()).AsGodotArray().Count == 3000,
        "variant-of-variant" => Variant.From<Variant>(Variant.From(List().Duplicate(true))).AsGodotArray().Count == 3000,
        _ => throw new ArgumentException(mode),
    };

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static Godot.Collections.Array List()
    {
        var list = new Godot.Collections.Array();
        list.Resize(3000);
        list.Fill(Text);
        return list;
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static Array<string> TypedList()
    {
        var list = new Array<string>();
        list.Resize(3000);
        list.Fill(Text);
        return list;
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static Dictionary Map()
    {
        var map = new Dictionary();
        for (int i = 0; i < 1500; i++) map[i] = Text;
        return map;
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static int Merged()
    {
        var map = new Dictionary();
        map.Merge(Map());
        return map.Count;
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static NodePath Path()
    {
        var names = new string[64];
        System.Array.Fill(names, Text);
        return new NodePath(string.Join('/', names));
    }
}
"""


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    work = tmp_path_factory.mktemp("keepalive")
    # Optimised code from the start. Unoptimised code keeps every local alive to the end of its method.
    env = isolated_env(work) | {"DOTNET_TieredCompilation": "0"}
    game = work / "game"
    write_project(game, "KeepAlive", {"Main.cs": MAIN_CS, "Main.tscn": scene("Main", "Node")})
    build(game, env, "-p:Optimize=true")
    return game, env


@pytest.mark.parametrize(
    "mode", ["array", "typed-array", "dictionary", "equal", "merge", "node-path", "variant", "variant-of-variant"])
def test_a_value_outlives_the_call_that_uses_it(built, mode):
    game, env = built
    done = subprocess.run(
        [str(BINARY), "--headless", "--path", str(game), "--", mode],
        env=env, capture_output=True, text=True, errors="replace", timeout=120)
    log = done.stdout + done.stderr
    assert done.returncode == 0 and "WRONG 0" in log, f"exit {done.returncode}\n{log[-3000:]}"
