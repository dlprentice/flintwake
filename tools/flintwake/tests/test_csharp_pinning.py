"""The pointers passed across a GodotSharp call must stay valid during a compacting GC.

Use the selected binary's real bindings with a tiny stand-in for the native
callback table in a separate process. A callback only compares addresses. It
never reads or writes through a pointer that the collector may have moved.
"""
from __future__ import annotations

import subprocess
from xml.sax.saxutils import escape

import pytest
from csharp_project import BINARY, DOTNET_10, build, isolated_env, scene, write_project

PROGRAM = """
using System;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using Godot.NativeInterop;

static unsafe class Program
{
    private static byte[] source, dest, control;
    private static int movedRef, movedIn, movedOut, movedControl, calls;

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void Allocate()
    {
        // Leave holes before and between the handles.
        GC.Collect(2, GCCollectionMode.Forced, true, true);
        var a = new byte[32000];
        source = new byte[128];
        var b = new byte[32000];
        dest = new byte[128];
        var c = new byte[32000];
        control = new byte[128];
        GC.KeepAlive(a);
        GC.KeepAlive(b);
        GC.KeepAlive(c);
    }

    private static nuint Address(byte[] bytes) => (nuint)Unsafe.AsPointer(ref bytes[0]);

    private static void Compare(nuint from, nuint to, bool copy)
    {
        nuint first = Address(source), second = Address(dest), other = Address(control);
        GC.Collect(2, GCCollectionMode.Forced, true, true);
        if (first == from && first != Address(source))
        {
            if (copy) movedIn++;
            else movedRef++;
        }
        if (copy && second == to && second != Address(dest)) movedOut++;
        if (other != Address(control)) movedControl++;
        calls++;
    }

    [UnmanagedCallersOnly]
    private static void Destroy(godot_array* value) => Compare((nuint)value, 0, false);

    [UnmanagedCallersOnly]
    private static void Copy(godot_array* to, godot_array* from) => Compare((nuint)from, (nuint)to, true);

    public static int Main()
    {
        Type table = typeof(NativeFuncs).GetNestedType("UnmanagedCallbacks", BindingFlags.NonPublic);
        int size = Marshal.SizeOf(table);
        byte* callbacks = stackalloc byte[size];
        new Span<byte>(callbacks, size).Clear();
        *(delegate* unmanaged<godot_array*, void>*)(callbacks + Marshal.OffsetOf(table, "godotsharp_array_destroy")) = &Destroy;
        *(delegate* unmanaged<godot_array*, godot_array*, void>*)(callbacks + Marshal.OffsetOf(table, "godotsharp_array_new_copy")) = &Copy;
        NativeFuncs.Initialize((nint)callbacks, size);
        for (int i = 0; i < 8; i++)
        {
            Allocate();
            NativeFuncs.godotsharp_array_destroy(ref Unsafe.As<byte, godot_array>(ref source[0]));
            Allocate();
            NativeFuncs.godotsharp_array_new_copy(out Unsafe.As<byte, godot_array>(ref dest[0]), in Unsafe.As<byte, godot_array>(ref source[0]));
        }
        Console.WriteLine($"calls={calls} moved_control={movedControl} stale_ref={movedRef} stale_in={movedIn} stale_out={movedOut}");
        return calls != 16 || movedControl == 0 ? 2 : movedRef + movedIn + movedOut == 0 ? 0 : 1;
    }
}
"""


PROPERTY_PROGRAM = """
using System;
using System.Collections.Generic;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using Godot.NativeInterop;
using Property = Godot.Bridge.PropertyInfo;

public partial class PropertyCheck : Godot.Node
{
    public override void _Ready() => GetTree().Quit(Program.Run());
}

static unsafe class Program
{
    // Mirror the unmanaged property list ABI. Never dereference a stale pointer.
    [StructLayout(LayoutKind.Sequential)]
    struct Entry
    {
        public nint Name, HintString;
        public int Type, Hint, Usage;
        public nuint ClassName;
        public godot_bool Exported;
    }

    static Godot.StringName klass;
    static int count, callbacks, moves, stale, malformed;

    public static List<Property> GetGodotPropertyList()
    {
        var result = new List<Property>(count);
        GC.Collect(2, GCCollectionMode.Forced, true, true);
        var hole = new byte[32000];
        klass = new Godot.StringName("Node");
        for (int i = 0; i < count; i++)
            result.Add(new Property { Name = klass, HintString = "", ClassName = i % 2 == 0 ? klass : null });
        GC.KeepAlive(hole);
        return result;
    }

    [UnmanagedCallersOnly]
    static void Inspect(nint script, godot_string* name, void* entries, int length)
    {
        callbacks++;
        if (length != count || entries == null) { malformed++; return; }
        nuint before = Unsafe.As<Godot.StringName, nuint>(ref klass);
        GC.Collect(2, GCCollectionMode.Forced, true, true);
        bool moved = before != Unsafe.As<Godot.StringName, nuint>(ref klass);
        if (moved) moves++;
        for (int i = 0; i < count; i++)
        {
            nuint ptr = ((Entry*)entries)[i].ClassName;
            if ((i % 2 == 0) != (ptr != 0)) malformed++;
            // A borrowed address into the old managed object cannot be used by C++.
            if (moved && ptr >= before && ptr < before + 64) stale++;
        }
    }

    public static int Run()
    {
        var method = typeof(Godot.Bridge.ScriptManagerBridge).GetMethod("GetPropertyInfoListForType",
            BindingFlags.NonPublic | BindingFlags.Static);
        var send = (delegate* managed<Type, nint, delegate* unmanaged<nint, godot_string*, void*, int, void>, void>)
            method.MethodHandle.GetFunctionPointer();
        foreach (int length in new[] { 2, 32, 65 })
        {
            count = length;
            send(typeof(Program), 0, &Inspect);
            klass.Dispose();
        }
        Console.WriteLine($"callbacks={callbacks} moves={moves} stale={stale} malformed={malformed}");
        return callbacks != 3 || moves == 0 || malformed != 0 ? 2 : stale != 0 ? 1 : 0;
    }
}
"""


def run_probe(tmp_path, api, source):
    assembly = BINARY.parent / "GodotSharp" / "Api" / api / "GodotSharp.dll"
    assert assembly.is_file(), assembly
    env = isolated_env(tmp_path)
    (tmp_path / "global.json").write_text(DOTNET_10)
    (tmp_path / "NuGet.Config").write_text("<configuration><packageSources><clear/></packageSources></configuration>")
    (tmp_path / "Pin.csproj").write_text(f"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <OutputType>Exe</OutputType>
    <AllowUnsafeBlocks>true</AllowUnsafeBlocks>
    <Optimize>true</Optimize>
  </PropertyGroup>
  <ItemGroup><Reference Include="GodotSharp"><HintPath>{escape(str(assembly))}</HintPath></Reference></ItemGroup>
</Project>
""")
    (tmp_path / "Program.cs").write_text(source)
    build(tmp_path, env)
    done = subprocess.run(["dotnet", "bin/Debug/net10.0/Pin.dll"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


@pytest.mark.parametrize("api", ["Debug", "Release"])
def test_managed_handles_do_not_move_during_native_calls(tmp_path, api):
    assert "calls=16" in run_probe(tmp_path, api, PROGRAM)


def test_class_names_survive_collection_in_a_property_list(tmp_path):
    # Type-name formatting queries Engine.IsEditorHint(). Use a running engine here.
    game = tmp_path / "game"
    env = isolated_env(tmp_path)
    write_project(game, "PropertyCheck", {
        "PropertyCheck.cs": PROPERTY_PROGRAM,
        "Main.tscn": scene("PropertyCheck", "Node"),
    })
    build(game, env, "-p:AllowUnsafeBlocks=true", "-p:Optimize=true")
    done = subprocess.run([str(BINARY), "--headless", "--path", str(game)], env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "callbacks=3" in done.stdout, done.stdout + done.stderr
