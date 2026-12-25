"""A game may quit while C# background tasks still use the engine.

Runs headless. See csharp_project.py for how to test another build.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest
from csharp_project import BINARY, build, isolated_env, scene, write_project

MAIN_CS = """
using Godot;
using System;
using System.Threading.Tasks;

public partial class Main : Node
{
    private int _frames;

    public override void _Ready()
    {
        Action work = OS.GetCmdlineUserArgs()[0] switch
        {
            "meshes" => Meshes,
            "render-server" => AskRenderingServer,
            "blocked" => Block,
            "godot-thread" => StartGodotThread,
            "gdscript" => CallGDScript,
            "held-by-gdscript" => HandToGDScript,
            "shared-object" => UseSharedImage,
            "shared-array" => SortSharedArray,
            "lock" => WorkInsideLock,
            "lock-error" => KeepLock,
            _ => () => { },
        };
        for (int i = 0; i < 4; i++)
            Task.Run(() => Watch(work));
        if (OS.GetCmdlineUserArgs()[0] == "audio-effect")
            AudioServer.AddBusEffect(0, new Effect());
        if (OS.GetCmdlineUserArgs()[0] == "audio-effect-slow")
        {
            Listener.Slow = true;
            AudioServer.AddBusEffect(0, new Effect());
        }
    }

    private static volatile bool _quitting;

    // .NET keeps quiet about a task that throws, and a task that is over tests nothing.
    private static void Watch(Action work)
    {
        try { work(); }
        catch (Exception e) { if (!_quitting) Console.WriteLine($"TASK FAILED {e}"); }
        if (!_quitting) Console.WriteLine("TASK OVER");
    }

    public override void _Process(double delta)
    {
        if (++_frames != 30) return;
        _quitting = true;
        GD.Print("QUITTING");
        if (OS.GetCmdlineUserArgs()[0] == "finalizers") LeaveFinalizers();
        if (OS.GetCmdlineUserArgs()[0] == "lock-error")
        {
            GD.PushError("deliberate error before shutdown");
            GetTree().Quit(0);
        }
        else GetTree().Quit(7);
    }

    private static readonly System.Collections.Concurrent.ConcurrentBag<GodotThread> Threads = new();

    private static void StartGodotThread()
    {
        var thread = new GodotThread();
        Threads.Add(thread);
        thread.Start(Callable.From(Meshes));
    }

    private static void Meshes()
    {
        while (true)
        {
            var vertices = new Vector3[3000];
            for (int i = 0; i < vertices.Length; i++) vertices[i] = new Vector3(i % 7, i % 5, i % 3);
            var arrays = new Godot.Collections.Array();
            arrays.Resize((int)Mesh.ArrayType.Max);
            arrays[(int)Mesh.ArrayType.Vertex] = vertices;
            var mesh = new ArrayMesh();
            mesh.AddSurfaceFromArrays(Mesh.PrimitiveType.Triangles, arrays);
        }
    }

    private static void CallGDScript()
    {
        var script = GD.Load<GDScript>("res://counter.gd");
        while (true)
            if (((GodotObject)script.New()).Call("count", 200).AsInt32() != 200) throw new InvalidOperationException();
    }

    // GDScript frees these only when it finishes, after C# has let go of everything.
    private static void HandToGDScript()
    {
        var keeper = GD.Load<GDScript>("res://keeper.gd");
        for (int i = 0; i < 100; i++)
        {
            var kept = new Kept { Number = i, Next = new Kept() };
            keeper.Call("keep", kept, Callable.From(() => kept.Number), new Godot.Collections.Dictionary { ["kept"] = kept, ["mesh"] = new BoxMesh() });
        }
    }

    // At quit, C# frees what static fields hold. It must not do that while a task is still reading it.
    private static readonly Image Shared = Image.CreateEmpty(4096, 4096, false, Image.Format.Rgba8);
    private static void UseSharedImage()
    {
        while (true)
            if (Shared.GetUsedRect().Size != Vector2I.Zero) throw new InvalidOperationException();
    }

    private static readonly Godot.Collections.Array Numbers = new();
    private static void SortSharedArray()
    {
        lock (Numbers)
        {
            for (int i = 0; i < 300000; i++) Numbers.Add(i * 7919 % 300007);
            while (true) { Numbers.Shuffle(); Numbers.Sort(); }
        }
    }

    // A thread that is stopped at quit may own something that the closing game waits for.
    private static readonly Guarded Watched = new();
    private static void KeepLock()
    {
        // Disposal needs this lock. Hold it across the call gate closing.
        lock (Guarded.Lock)
            while (true) { Watched.GetInstanceId(); System.Threading.Thread.Sleep(1); }
    }

    private static void WorkInsideLock()
    {
        while (true)
            lock (Guarded.Lock) Watched.GetInstanceId().Equals(new BoxMesh().GetMeshArrays().Count);
    }

    // The garbage collector finds these only at quit. Their finalizers use the engine, on a thread of .NET.
    private sealed class Named
    {
        public StringName Name;
        ~Named() => GD.Print("FINALIZED ", Name.ToString()); // Empty if the name was finalized first.
    }

    [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
    private static void LeaveFinalizers()
    {
        for (int i = 0; i < 20; i++) GC.KeepAlive(new Named { Name = "kept_" + i });
    }

    private static void AskRenderingServer()
    {
        var mesh = new BoxMesh();
        while (true)
            if (mesh.GetMeshArrays().Count == 0) throw new InvalidOperationException();
    }

    public override void _ExitTree()
    {
        if (Listener.Calls > 0) GD.Print("MIXED");
        Listener.Quitting = true;
    }

    private static void Block() => new Godot.Semaphore().Wait();
}
"""

EFFECT_CS = """
using Godot;

[GlobalClass]
public partial class Effect : AudioEffect
{
    public override AudioEffectInstance _Instantiate() => new Listener();
}
"""

LISTENER_CS = """
using Godot;

// The mixer asks this on the audio thread, for as long as there is an audio thread.
[GlobalClass]
public partial class Listener : AudioEffectInstance
{
    public static volatile int Calls;
    public static volatile bool Slow, Quitting;

    public override bool _ProcessSilence()
    {
        Calls++;
        if (Slow && Quitting && Calls % 8 == 0) // Once in each mix of 8 steps, so that it is still in C# when the engine closes that.
            for (int i = 0; i < 1500; i++)
            {
                Engine.GetProcessFrames();
                System.Threading.Thread.Sleep(1);
            }
        return Engine.GetProcessFrames() == ulong.MaxValue;
    }
}
"""


KEPT_CS = """
using Godot;

public partial class Kept : RefCounted
{
    public int Number;
    public Kept Next;
}
"""

GUARDED_CS = """
using Godot;

public partial class Guarded : RefCounted
{
    public static readonly object Lock = new();
    protected override void Dispose(bool disposing)
    {
        lock (Lock) base.Dispose(disposing);
    }
}
"""

KEEPER_GD = """
extends RefCounted
static var kept := []
static var lock := Mutex.new()
static func keep(object: RefCounted, callable: Callable, more: Dictionary) -> void:
    lock.lock()
    kept.append([object, callable, more])
    lock.unlock()
"""

COUNTER_GD = """
extends RefCounted
func count(n: int) -> int:
    var list := []
    for i in n: list.append(str(i))
    return list.size()
"""


@pytest.fixture(scope="module")
def game(tmp_path_factory):
    work = tmp_path_factory.mktemp("quit")
    env = isolated_env(work)
    write_project(work / "game", "Quit", {"Main.cs": MAIN_CS, "Effect.cs": EFFECT_CS, "Listener.cs": LISTENER_CS, "Kept.cs": KEPT_CS, "Guarded.cs": GUARDED_CS, "keeper.gd": KEEPER_GD, "counter.gd": COUNTER_GD, "Main.tscn": scene("Main", "Node")})
    build(work / "game", env, "-p:Optimize=true")
    return work / "game", env


def quit_while(game, mode: str, *options: str) -> tuple[subprocess.CompletedProcess[str], dict]:
    folder, env = game
    events = folder.parent / "events.jsonl"
    with events.open("wb") as out:
        done = subprocess.run(
            [str(BINARY), "--headless", "--audio-driver", "Dummy", f"--error-fd={out.fileno()}", "--path", str(folder), *options, "--", mode],
            env=env, capture_output=True, text=True, errors="replace", timeout=60, pass_fds=(out.fileno(),),
        )
    lines = [json.loads(line) for line in events.read_text(errors="replace").splitlines()]
    return done, next((line for line in lines if line["type"] == "csharp_shutdown_drain"), {})


@pytest.mark.parametrize("attempt", range(5))
@pytest.mark.parametrize("mode", ["idle", "meshes", "render-server", "godot-thread", "gdscript", "held-by-gdscript", "shared-object", "shared-array"])
def test_quitting_with_tasks_that_use_the_engine(game, mode, attempt):
    done, drain = quit_while(game, mode)
    assert "QUITTING" in done.stdout and done.returncode == 7, f"exit {done.returncode}\n{done.stdout}{done.stderr[-3000:]}"
    assert drain["interop_drained"] is True, drain
    assert "TASK FAILED" not in done.stdout and ("TASK OVER" in done.stdout) == (mode in ("idle", "godot-thread", "held-by-gdscript")), done.stdout
    if mode in ("idle", "held-by-gdscript"):  # The other tasks are stopped in the middle of their work, with objects in their hands.
        assert "ERROR" not in done.stderr and "leaked" not in done.stderr.lower(), done.stderr[-3000:]


def test_quitting_with_a_task_that_never_returns_from_the_engine(game):
    done, drain = quit_while(game, "blocked")
    assert "QUITTING" in done.stdout and done.returncode == 7, f"exit {done.returncode}\n{done.stdout}{done.stderr[-3000:]}"
    assert drain["interop_drained"] is False and "still inside an engine call" in done.stderr, done.stderr[-3000:]
    log = next(game[0].parent.rglob("godot.log")).read_text()
    assert "QUITTING" in log and "still inside an engine call" in log, log
    assert "still inside an engine call" in (game[0].parent / "events.jsonl").read_text()


def test_quitting_with_a_stopped_task_that_holds_a_lock(game):
    """The game may need a moment, but it has to close, and with its own exit code."""
    for _ in range(3):
        done, _ = quit_while(game, "lock")
        assert "QUITTING" in done.stdout and done.returncode == 7, f"exit {done.returncode}\n{done.stdout}{done.stderr[-3000:]}"


@pytest.mark.parametrize("extensions", [1, 2])
def test_the_watchdog_allows_slow_cleanup_that_is_making_progress(game, tmp_path, extensions):
    # Two native cleanup stages take six seconds together. Each makes progress
    # within the five seconds allowed for one step, even with a held C# task.
    import shutil

    env = isolated_env(tmp_path)
    env["FLINTWAKE_DRAIN_BUDGET_MS"] = "0"
    root = shutil.copytree(game[0], tmp_path / "game")
    subprocess.run([str(BINARY), "--headless", "--dump-gdextension-interface"], env=env, cwd=root, check=True, timeout=30)
    (root / "cleanup.c").write_text(r"""
#include "gdextension_interface.h"
#include <stdio.h>
#include <unistd.h>
static void start(void *data, GDExtensionInitializationLevel level) {}
static void stop(void *data, GDExtensionInitializationLevel level) {
    if (level == GDEXTENSION_INITIALIZATION_SCENE || (EXTENSIONS == 1 && level == GDEXTENSION_INITIALIZATION_SERVERS)) {
        usleep(3000000);
        printf("CLEANUP STAGE %d\n", level);
        fflush(stdout);
    }
}
GDExtensionBool cleanup_init(GDExtensionInterfaceGetProcAddress api, GDExtensionClassLibraryPtr lib, GDExtensionInitialization *init) {
    init->minimum_initialization_level = GDEXTENSION_INITIALIZATION_SERVERS;
    init->initialize = start;
    init->deinitialize = stop;
    return 1;
}
""")
    for i in range(extensions):
        subprocess.run(["cc", "-shared", "-fPIC", f"-DEXTENSIONS={extensions}", "cleanup.c", "-o", f"cleanup{i}.so"],
                       cwd=root, env=env, check=True, timeout=30)
        (root / f"cleanup{i}.gdextension").write_text(f"""[configuration]
entry_symbol = "cleanup_init"
compatibility_minimum = "4.8"
[libraries]
linux.x86_64 = "res://cleanup{i}.so"
""")
    (root / ".godot/extension_list.cfg").write_text("".join(f"res://cleanup{i}.gdextension\n" for i in range(extensions)))
    done, drain = quit_while((root, env), "meshes")
    assert done.returncode == 7 and drain.get("interop_drained") and drain["held_threads"] > 0, (drain, done.stderr[-1000:])
    assert done.stdout.count("CLEANUP STAGE") == 2 and "could not close by itself" not in done.stderr, done.stdout + done.stderr[-1000:]
    summary = json.loads((tmp_path / "events.jsonl").read_text().splitlines()[-1])
    assert summary["type"] == "run_summary" and summary["clean_shutdown"] and summary["exit_code"] == 7, summary


def test_the_quit_watchdog_honors_fail_on_error(game):
    done, _ = quit_while(game, "lock-error", "--fail-on-error")
    assert "deliberate error before shutdown" in done.stderr and "could not close by itself" in done.stderr, done.stderr[-3000:]
    assert done.returncode == 1, done.stderr[-3000:]
    events = [json.loads(line) for line in (game[0].parent / "events.jsonl").read_text().splitlines()]
    assert [row["type"] for row in events].count("run_summary") == 1, events[-2:]
    summary = events[-1]
    assert summary["type"] == "run_summary" and summary["clean_shutdown"] is False, summary
    assert summary["exit_code"] == 1 and summary["errors"] > 0 and summary["frame"] >= 30, summary
    assert summary["reason"] == "csharp_watchdog", summary
    sequence = [row["eseq"] for row in events if "eseq" in row]
    assert sequence and sequence == sorted(set(sequence)), sequence


def test_the_quit_watchdog_cannot_wait_forever_for_a_reader(game):
    folder, env = game
    reader, writer = os.pipe()
    try:
        os.set_blocking(writer, False)
        with pytest.raises(BlockingIOError):
            while True:
                os.write(writer, b"x" * 4096)
        done = subprocess.run(
            [str(BINARY), "--headless", "--audio-driver", "Dummy", f"--error-fd={writer}",
             "--fail-on-error", "--path", str(folder), "--", "lock-error"],
            env=env, capture_output=True, text=True, errors="replace", timeout=18, pass_fds=(writer,),
        )
    finally:
        os.close(reader)
        os.close(writer)
    assert "could not close by itself" in done.stderr and done.returncode == 1, done.stderr[-3000:]


def test_finalizers_may_use_the_engine_while_the_game_quits(game):
    done, drain = quit_while(game, "finalizers")
    assert done.returncode == 7 and drain["interop_drained"] is True, (done.stderr[-3000:], drain)
    assert done.stdout.count("FINALIZED") == 20, done.stdout


@pytest.mark.parametrize("attempt", range(3))
def test_quitting_while_the_audio_thread_runs_csharp(game, attempt):
    done, drain = quit_while(game, "audio-effect")
    assert "MIXED" in done.stdout and done.returncode == 7, f"exit {done.returncode}\n{done.stdout}{done.stderr[-3000:]}"
    assert drain["interop_drained"] is True, drain


@pytest.mark.parametrize("attempt", range(3))
def test_quitting_while_the_audio_thread_stays_in_csharp(game, attempt):
    """The audio thread ends long after C#. Between two engine calls nobody sees that it still runs C#."""
    fast = game[0] / "override.cfg"
    fast.write_text("[audio]\ndriver/mix_rate=10000000\n")  # The dummy driver pauses 0.4 ms between two mixes, not 93.
    try:
        done, drain = quit_while(game, "audio-effect-slow")
    finally:
        fast.unlink()
    assert "MIXED" in done.stdout and done.returncode == 7, f"exit {done.returncode}\n{done.stdout}{done.stderr[-3000:]}"
    assert drain["interop_drained"] is True, drain
