"""Several threads may use the same resource, and .NET's finalizer thread is always one of them.

While only C# holds a resource, the engine lets .NET collect the C# object. While the engine holds it too, it must not. The engine used to swap a strong
.NET handle for a weak one and back, without a lock, so two threads could free one handle twice. .NET gives freed handles to other objects, which then
lost theirs: wrong casts, null, or a crash far away from the cause.
"""
from __future__ import annotations

import resource
import subprocess

import pytest
from csharp_project import BINARY, build, isolated_env, scene, write_project

MAIN = """
using Godot;
using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;

public partial class Shared : Resource { [Export] public int Mark; }

public partial class Main : Node
{
    private static int wrong;

    private static void Storm(GodotObject[] shared, int seed)
    {
        var random = new Random(seed);
        for (int i = 0; i < 150000; i++)
        {
            var one = shared[random.Next(shared.Length)];
            using var held = Variant.From(one); // The engine takes a reference, and gives it back.
            if (!ReferenceEquals(held.AsGodotObject(), one)) Interlocked.Increment(ref wrong);
            if (i % 64 == 0) using (var name = new StringName("n" + random.Next(1000))) GC.KeepAlive(name); // Needs a handle too.
        }
    }

    // Only the main thread, as in a game without tasks. What it drops is given back by .NET's finalizer thread.
    private static void Drop(GodotObject[] shared)
    {
        for (int round = 0; round < 400; round++)
        {
            foreach (var one in shared) Forget(one);
            GC.Collect(0, GCCollectionMode.Forced, true);
            for (int again = 0; again < 20; again++)
                foreach (var one in shared)
                    using (var held = Variant.From(one))
                        if (!ReferenceEquals(held.AsGodotObject(), one)) wrong++;
        }
        for (int i = 0; i < 3; i++) { GC.Collect(); GC.WaitForPendingFinalizers(); }
    }

    [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
    private static void Forget(GodotObject one) { Variant dropped = one; GC.KeepAlive(new StringName("n")); }

    // A resource that only its C# object holds is dropped, and asked for again by its path while the finalizer thread is letting go of it.
    // The engine's part survives. The fields of a C# class don't, and it can be missing for a moment: Godot makes a new C# object for it.
    private static void Reload(bool script)
    {
        const int Count = 200;
        for (int round = 0; round < 300; round++)
        {
            for (int i = 0; i < Count; i++)
            {
                try { if (!Ask(script, i)) wrong++; } catch (Exception e) { wrong++; if (wrong < 4) GD.PrintErr(e); }
            }
            GC.Collect(0, GCCollectionMode.Forced, true);
        }
        for (int i = 0; i < 3; i++) { GC.Collect(); GC.WaitForPendingFinalizers(); }
    }

    private static int again;

    [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
    private static bool Ask(bool script, int i)
    {
        string path = "res://kept/" + i + ".tres";
        Resource one = ResourceLoader.GetCachedRef(path);
        if (one == null)
        {
            one = script ? new Shared { Mark = i } : new Gradient { Offsets = new float[] { 0, i, 1000 } };
            one.TakeOverPath(path);
            return true;
        }
        again++;
        return one.ResourcePath == path && (one is Shared || ((Gradient)one).Offsets[1] == i);
    }

    // The same, but the engine takes it back and keeps it. Whoever comes first, C# must be able to use it afterwards.
    private void Keep(bool script)
    {
        const int Count = 200;
        var keeper = GetNode("Keeper");
        for (int round = 0; round < 300; round++)
        {
            for (int i = 0; i < Count; i++) Make(script, i);
            GC.Collect(0, GCCollectionMode.Forced, true);
            keeper.Call("take", Count);
            GC.WaitForPendingFinalizers();
            using var held = keeper.Get("held").AsGodotArray();
            again += held.Count;
            for (int i = 0; i < held.Count; i++)
                if (held[i].AsGodotObject() is not Resource one || script && one is not Shared) wrong++;
            keeper.Call("drop");
        }
    }

    [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
    private static void Make(bool script, int i)
    {
        Resource one = script ? new Shared { Mark = i } : new Gradient();
        one.TakeOverPath("res://kept/" + i + ".tres");
    }

    // The finalizer thread deletes the last object of a class, and with it the class's script, while the game makes a new one.
    private static void Renew<T>() where T : Resource, new()
    {
        var made = new List<ulong>();
        for (int i = 0; i < 6000; i++) { made.Add(New<T>()); GC.Collect(0, GCCollectionMode.Forced, true); made.Add(New<T>()); }
        CountLeft(made);
    }

    // What nobody holds any more must be gone, on both sides.
    private static void CountLeft(List<ulong> made)
    {
        for (int i = 0; i < 3; i++) { GC.Collect(); GC.WaitForPendingFinalizers(); }
        foreach (ulong id in made)
            if (IsInstanceIdValid(id)) wrong++;
    }

    [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
    private static ulong New<T>() where T : Resource, new()
    {
        var one = new T { ResourceName = "new" };
        return one.GetInstanceId();
    }

    // The game disposes a resource while the finalizer thread gives back the last other reference to it.
    private static void Close(bool script)
    {
        var made = new List<ulong>();
        for (int round = 0; round < 300; round++)
        {
            var shared = Enumerable.Range(0, 200).Select(i => script ? new Shared { Mark = i } : (GodotObject)new Gradient()).ToArray();
            foreach (var one in shared) { made.Add(one.GetInstanceId()); Forget(one); }
            GC.Collect(0, GCCollectionMode.Forced, true);
            foreach (var one in shared) one.Dispose();
        }
        CountLeft(made);
    }

    private sealed class Block { public static readonly ManualResetEventSlim Entered = new(), Go = new(); ~Block() { Entered.Set(); Go.Wait(20000); } }

    [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
    private static void MakeBlock() { new Block(); }

    [Signal] public delegate void StripEventHandler(Variant script);

    [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
    private ulong Lose()
    {
        var one = new Shared { Mark = 3 };
        Connect(SignalName.Strip, new Callable(one, "set_script")); // Holds no reference.
        return one.GetInstanceId();
    }

    // The engine removes the script of a resource whose C# object is collected, but not finalized yet. That finalizer must not take
    // the reference of the new C# object. The same happens to the resources of the editor when C# code is reloaded.
    private void Removed()
    {
        MakeBlock();
        for (int i = 0; i < 100 && !Block.Entered.IsSet; i++) { GC.Collect(); Thread.Sleep(20); }
        if (!Block.Entered.IsSet) wrong += 1000;
        var ids = Enumerable.Range(0, 200).Select(i => Lose()).ToArray();
        GC.Collect(0, GCCollectionMode.Forced, true);
        EmitSignal(SignalName.Strip, default(Variant)); // The finalizers wait, so nothing can delete the targets meanwhile.
        var held = ids.Select(id => InstanceFromId(id)).Where(one => one != null).ToArray();
        Block.Go.Set();
        Count(held);
        if (again != 200) wrong += 1000;
    }

    // As above, but the resource gets another C# script in between. While that one is removed, the finalizer of the first object runs:
    // it still has to drop its own reference, which nobody else does.
    private void Replaced()
    {
        MakeBlock();
        for (int i = 0; i < 100 && !Block.Entered.IsSet; i++) { GC.Collect(); Thread.Sleep(20); }
        if (!Block.Entered.IsSet) wrong += 1000;
        var ids = Enumerable.Range(0, 20).Select(i => Lose()).ToArray();
        GC.Collect(0, GCCollectionMode.Forced, true);
        EmitSignal(SignalName.Strip, default(Variant));
        EmitSignal(SignalName.Strip, GD.Load("res://Waits.cs"));
        if (Block.Go.IsSet) wrong += 1000;
        EmitSignal(SignalName.Strip, default(Variant));
        if (!Block.Go.IsSet) wrong += 1000;
        for (int i = 0; i < 4; i++) { GC.Collect(); GC.WaitForPendingFinalizers(); }
        again = ids.Length;
        wrong += ids.Count(id => IsInstanceIdValid(id));
    }

    public static void LetFinalizersRun() { Block.Go.Set(); GC.WaitForPendingFinalizers(); }

    // The same while the finalizers run.
    private void Removing()
    {
        var keeper = GetNode("Keeper");
        for (int round = 0; round < 300; round++)
        {
            for (int i = 0; i < 200; i++) Make(true, i);
            GC.Collect(0, GCCollectionMode.Forced, true);
            keeper.Call("strip", 200);
            GC.WaitForPendingFinalizers();
            Count(Held(keeper));
        }
    }

    [System.Runtime.CompilerServices.MethodImpl(System.Runtime.CompilerServices.MethodImplOptions.NoInlining)]
    private static GodotObject[] Held(Node keeper)
    {
        using var held = keeper.Get("held").AsGodotArray();
        var all = held.Select(one => one.AsGodotObject()).ToArray();
        keeper.Call("drop");
        return all;
    }

    // Only these C# objects still hold the resources.
    private static void Count(GodotObject[] held)
    {
        again += held.Length;
        for (int i = 0; i < 2; i++) { GC.Collect(); GC.WaitForPendingFinalizers(); }
        foreach (var one in held)
        {
            if (!IsInstanceValid(one) || ((RefCounted)one).GetReferenceCount() != 1) { wrong++; continue; }
            ulong id = one.GetInstanceId();
            one.Dispose();
            if (IsInstanceIdValid(id)) wrong++;
        }
    }

    public override void _Ready()
    {
        if (OS.GetCmdlineUserArgs().Any(word => word is "removed" or "replaced" or "removing"))
        {
            if (OS.GetCmdlineUserArgs().Contains("removed")) Removed();
            else if (OS.GetCmdlineUserArgs().Contains("replaced")) Replaced();
            else Removing();
            GD.Print("AGAIN ", again, " WRONG ", wrong);
            GetTree().Quit();
            return;
        }
        if (OS.GetCmdlineUserArgs().Contains("renew"))
        {
            if (OS.GetCmdlineUserArgs().Contains("engine")) Renew<Shared>(); // This class has no file of its own,
            else Renew<Alone>(); // and this one has.
            GD.Print("WRONG ", wrong);
            GetTree().Quit();
            return;
        }
        if (OS.GetCmdlineUserArgs().Contains("dispose"))
        {
            Close(OS.GetCmdlineUserArgs().Contains("script"));
            GD.Print("WRONG ", wrong);
            GetTree().Quit();
            return;
        }
        if (OS.GetCmdlineUserArgs().Contains("cache") || OS.GetCmdlineUserArgs().Contains("kept"))
        {
            if (OS.GetCmdlineUserArgs().Contains("cache")) Reload(OS.GetCmdlineUserArgs().Contains("script"));
            else Keep(OS.GetCmdlineUserArgs().Contains("script"));
            GD.Print("AGAIN ", again, " WRONG ", wrong);
            GetTree().Quit(wrong == 0 ? 0 : 3);
            return;
        }
        bool script = OS.GetCmdlineUserArgs().Contains("script"), drop = OS.GetCmdlineUserArgs().Contains("finalizer");
        var shared = Enumerable.Range(0, drop ? 300 : 3).Select(i => script ? new Shared { Mark = i } : (GodotObject)new Gradient()).ToArray();
        if (drop) Drop(shared);
        var threads = Enumerable.Range(0, drop ? 0 : 4).Select(i => new Thread(() => {
            try { Storm(shared, i); } catch (Exception e) { Interlocked.Increment(ref wrong); GD.PrintErr(e); }
        })).ToArray();
        foreach (var thread in threads) thread.Start();
        foreach (var thread in threads) thread.Join();
        GC.Collect(); GC.WaitForPendingFinalizers();
        foreach (var one in shared)
        {
            if (((RefCounted)one).GetReferenceCount() != 1) wrong++;
            one.Dispose();
        }
        GD.Print("WRONG ", wrong);
        GetTree().Quit(wrong == 0 ? 0 : 3);
    }
}
"""

KEEPER = """extends Node
var held := []
func take(count: int) -> void:
	for i in count:
		var one := ResourceLoader.get_cached_ref("res://kept/%d.tres" % i)
		if one: held.append(one)
func strip(count: int) -> void:
	take(count)
	for one in held:
		one.set_script(null)
func drop() -> void:
	held.clear()
"""
WAITS = """public partial class Waits : Godot.Resource
{
    protected override void Dispose(bool disposing) { if (disposing) Main.LetFinalizersRun(); base.Dispose(disposing); }
}
"""
MAIN_SCENE = scene("Main", "Node").replace(
    "[node name", '[ext_resource type="Script" path="res://keeper.gd" id="2"]\n[node name', 1) + '[node name="Keeper" type="Node" parent="."]\nscript = ExtResource("2")\n'


@pytest.fixture(scope="module")
def game(tmp_path_factory):
    work = tmp_path_factory.mktemp("shared")
    env = isolated_env(work)
    write_project(work / "game", "SharedRefs", {"Main.cs": MAIN, "Alone.cs": "public partial class Alone : Godot.Resource { }\n", "Waits.cs": WAITS, "keeper.gd": KEEPER, "Main.tscn": MAIN_SCENE})
    build(work / "game", env)
    return work / "game", env


@pytest.mark.parametrize("kind,who", [
    ("engine", "cache"),  # Not with a script: then the finalizer is always done first, and nothing comes back. "kept" covers that.
    *((kind, who) for kind in ("engine", "script") for who in ("dispose", "finalizer", "kept", "renew", "threads")),
    ("script", "removed"), ("script", "replaced"),
    pytest.param("script", "removing", marks=pytest.mark.xfail(raises=AssertionError, strict=False, reason="known fault, planned for .6: the finalizer still uses the script "
                 "instance that the engine is deleting (list-for-6: disposal of C# objects)")),
])
def test_threads_share_a_resource(game, kind, who):
    folder, env = game
    run = subprocess.run([str(BINARY), "--headless", "--path", str(folder), "--", kind, who], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, errors="replace", timeout=300, preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, (0, 0)))
    assert run.returncode == 0 and "WRONG 0" in run.stdout and "ERROR" not in run.stdout, (run.returncode, run.stdout[-2500:])
    assert "AGAIN 0 " not in run.stdout, "no object came back, so nothing was tested"
