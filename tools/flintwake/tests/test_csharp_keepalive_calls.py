"""A C# object must stay alive while native code still reads it, and must go afterwards.

The engine is replaced by a table of made-up native functions. They collect garbage in the middle of the call, so a
missing GC.KeepAlive shows every time and not once in a million calls. They also count what was made and freed.

Needs no picture and starts no engine. See csharp_project.py for how to test another build.
"""
from __future__ import annotations

import subprocess
import xml.sax.saxutils

import pytest
from csharp_project import DOTNET_10, NUPKGS, engine_sdk, isolated_env

PROGRAM_CS = """
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using Godot;
using Godot.NativeInterop;

public static unsafe class Program
{
    // Every native object is a number. The table remembers which ones are freed.
    private static readonly bool[] Freed = new bool[1 << 22];
    private static int _made, _gone;
    private static int _twice, _read;
    private static bool _collect, _lost;

    private static nint Make() => Interlocked.Increment(ref _made);

    private static void Free(nint id)
    {
        if (id == 0) return;
        if (Freed[id]) Interlocked.Increment(ref _twice);
        Freed[id] = true;
        Interlocked.Increment(ref _gone);
    }

    private static void Read(nint id)
    {
        if (!_collect) return;
        _read++;
        GC.Collect();
        GC.WaitForPendingFinalizers();
        _lost |= Freed[id];
    }

    private struct Pair { public nint A, B; }

    [UnmanagedCallersOnly] private static void Offsets(ulong* a, ulong* b, ulong* c, ulong* d) { *a = 0; *b = 8; *c = 16; *d = 32; }
    [UnmanagedCallersOnly] private static byte Yes() => 1;
    [UnmanagedCallersOnly] private static void Nothing(nint* self) { }
    [UnmanagedCallersOnly] private static void StringNew(nint* self, char* text) => *self = 0;
    [UnmanagedCallersOnly] private static void NameNew(nint* self, nint* text) => *self = Make();
    [UnmanagedCallersOnly] private static void NameFree(nint* self) { Free(*self); *self = 0; }
    [UnmanagedCallersOnly] private static void NameText(nint* text, nint* self) { *text = 0; Read(*self); }
    [UnmanagedCallersOnly] private static void NameCopy(nint* self, nint* name) { Read(*name); *self = Make(); }
    [UnmanagedCallersOnly] private static long Await(nint source, nint* signal, nint target, nint awaiter)
    {
        GCHandle.FromIntPtr(awaiter).Free();
        Read(source);
        Read(target);
        return 0;
    }
    [UnmanagedCallersOnly] private static void WeakNew(nint self, nint* reference) { Read(self); *reference = 0; }
    [UnmanagedCallersOnly] private static nint Method(nint* type, nint* name, ulong hash) => 1;
    [UnmanagedCallersOnly] private static nint Construct(nint constructor) => Make();
    [UnmanagedCallersOnly] private static nint Constructor(nint* name) => 1;
    [UnmanagedCallersOnly] private static void Tie(nint handle, nint self, nint* name, byte counted) { }
    [UnmanagedCallersOnly] private static byte ObjectFree(nint self, nint handle, byte finalizer) { Free(self); return 1; }
    [UnmanagedCallersOnly] private static void ObjectText(nint self, nint* text) { *text = 0; Read(self); }
    [UnmanagedCallersOnly] private static Pair BytesNew(byte* data, int length) => default;
    [UnmanagedCallersOnly] private static void VariantNew(nint* self, nint* bytes) { *(int*)self = (int)Variant.Type.PackedByteArray; self[1] = Make(); }
    [UnmanagedCallersOnly] private static Pair VariantBytes(nint* self) { Read(self[1]); return default; }
    [UnmanagedCallersOnly] private static void VariantFree(nint* self) { Free(self[1]); self[1] = 0; }

    private static void Start()
    {
        var table = new Dictionary<string, nint>
        {
            ["initialize_marshaling_information"] = (nint)(delegate* unmanaged<ulong*, ulong*, ulong*, ulong*, void>)&Offsets,
            ["dotnet_module_is_initialized"] = (nint)(delegate* unmanaged<byte>)&Yes,
            ["string_new_with_utf16_chars"] = (nint)(delegate* unmanaged<nint*, char*, void>)&StringNew,
            ["string_destroy"] = (nint)(delegate* unmanaged<nint*, void>)&Nothing,
            ["string_name_new_from_string"] = (nint)(delegate* unmanaged<nint*, nint*, void>)&NameNew,
            ["string_name_destroy"] = (nint)(delegate* unmanaged<nint*, void>)&NameFree,
            ["string_name_new_copy"] = (nint)(delegate* unmanaged<nint*, nint*, void>)&NameCopy,
            ["internal_signal_awaiter_connect"] = (nint)(delegate* unmanaged<nint, nint*, nint, nint, long>)&Await,
            ["weakref"] = (nint)(delegate* unmanaged<nint, nint*, void>)&WeakNew,
            ["string_name_as_string"] = (nint)(delegate* unmanaged<nint*, nint*, void>)&NameText,
            ["method_bind_get_method_with_compatibility"] = (nint)(delegate* unmanaged<nint*, nint*, ulong, nint>)&Method,
            ["get_class_constructor"] = (nint)(delegate* unmanaged<nint*, nint>)&Constructor,
            ["internal_construct"] = (nint)(delegate* unmanaged<nint, nint>)&Construct,
            ["internal_tie_native_managed_to_unmanaged"] = (nint)(delegate* unmanaged<nint, nint, nint*, byte, void>)&Tie,
            ["internal_refcounted_disposed"] = (nint)(delegate* unmanaged<nint, nint, byte, byte>)&ObjectFree,
            ["object_to_string"] = (nint)(delegate* unmanaged<nint, nint*, void>)&ObjectText,
            ["packed_byte_array_new_mem_copy"] = (nint)(delegate* unmanaged<byte*, int, Pair>)&BytesNew,
            ["packed_byte_array_destroy"] = (nint)(delegate* unmanaged<nint*, void>)&Nothing,
            ["variant_new_packed_byte_array"] = (nint)(delegate* unmanaged<nint*, nint*, void>)&VariantNew,
            ["variant_as_packed_byte_array"] = (nint)(delegate* unmanaged<nint*, Pair>)&VariantBytes,
            ["variant_destroy"] = (nint)(delegate* unmanaged<nint*, void>)&VariantFree,
        };
        var fields = typeof(NativeFuncs).GetNestedType("UnmanagedCallbacks", BindingFlags.NonPublic)!
            .GetFields(BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic).OrderBy(f => f.MetadataToken).ToArray();
        var native = (nint*)NativeMemory.AllocZeroed((nuint)fields.Length, (nuint)sizeof(nint));
        int known = 0;
        for (int i = 0; i < fields.Length; i++)
            if (table.TryGetValue(fields[i].Name.Replace("godotsharp_", ""), out native[i])) known++;
        if (known != table.Count) throw new InvalidOperationException($"{known} of {table.Count} native functions exist");
        NativeFuncs.Initialize((nint)native, fields.Length * sizeof(nint));
        Marshaling.Initialize();
    }

    private class Holder { public Variant Value = Bytes(); }

    [MethodImpl(MethodImplOptions.NoInlining)] private static Variant Bytes() => Variant.From(new byte[3]);
    [MethodImpl(MethodImplOptions.NoInlining)] private static Holder Held() => new();
    [MethodImpl(MethodImplOptions.NoInlining)] private static Variant[] List() => [Bytes()];
    [MethodImpl(MethodImplOptions.NoInlining)] private static StringName Name() => new("x");
    [MethodImpl(MethodImplOptions.NoInlining)] private static RefCounted Counted() => new();

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static object Once(string mode) => mode switch
    {
        "string-name" => Name().ToString(),
        "object" => Counted().ToString(),
        "variant-in-a-field" => Held().Value.AsByteArray(),
        "variant-in-a-list" => List()[0].AsByteArray(),
        "variant-as-type" => List()[0].As<byte[]>(),
        "signal-awaiter" => new SignalAwaiter(Counted(), Name(), Counted()),
        "weak-reference" => GodotObject.WeakRef(Counted()) ?? (object)"none",
        _ => throw new ArgumentException(mode),
    };

    public static void Main(string[] args)
    {
        Start();
        Once(args[0]);
        _collect = true;
        int lost = 0;
        for (int i = 0; i < 20; i++)
        {
            _lost = false;
            Once(args[0]);
            if (_lost) lost++;
        }
        _collect = false;
        long[] memory = new long[2], alive = new long[2]; // The names of the classes stay, so only what a round adds counts.
        for (int round = 0; round < 2; round++)
        {
            for (int i = 0; i < 200_000; i++) Once(args[0]);
            for (int i = 0; i < 3; i++) { GC.Collect(); GC.WaitForPendingFinalizers(); }
            memory[round] = GC.GetTotalMemory(true) / 1024;
            alive[round] = _made - _gone;
        }
        Console.WriteLine($"LOST {lost} MORE {alive[1] - alive[0]} GROWN {memory[1] - memory[0]} KB TWICE {_twice} READ {_read}");
    }
}
"""


@pytest.fixture(scope="module")
def program(tmp_path_factory):
    work = tmp_path_factory.mktemp("keepalive-calls")
    env = isolated_env(work) | {"DOTNET_TieredCompilation": "0"}
    code = work / "code"
    code.mkdir()
    feed = xml.sax.saxutils.quoteattr(str(NUPKGS))
    files = {
        "global.json": DOTNET_10,
        "Program.cs": PROGRAM_CS,
        "nuget.config": f'<configuration><packageSources><clear/><add key="local" value={feed}/>'
        '<add key="nuget" value="https://api.nuget.org/v3/index.json"/></packageSources></configuration>\n',
        "calls.csproj": '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType>'
        "<TargetFramework>net10.0</TargetFramework><AllowUnsafeBlocks>true</AllowUnsafeBlocks>"
        "<ImplicitUsings>enable</ImplicitUsings><InvariantGlobalization>true</InvariantGlobalization></PropertyGroup>"
        f'<ItemGroup><PackageReference Include="GodotSharp" Version="{engine_sdk()}"/></ItemGroup></Project>\n',
    }
    for name, text in files.items():
        (code / name).write_text(text)
    built = subprocess.run(["dotnet", "build", "-c", "Release", "--nologo", "-v", "q", "-o", "out"], cwd=code, env=env,
                           capture_output=True, text=True, timeout=300)
    assert built.returncode == 0, built.stdout + built.stderr
    return code / "out/calls.dll", env


@pytest.mark.parametrize("mode", ["string-name", "object", "variant-in-a-field", "variant-in-a-list", "variant-as-type",
                                  "signal-awaiter", "weak-reference"])
def test_the_object_stays_for_the_call_and_goes_afterwards(program, mode):
    dll, env = program
    done = subprocess.run(["dotnet", str(dll), mode], env=env, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout + done.stderr
    _, lost, _, more, _, grown, _, _, twice, _, read = done.stdout.split()
    assert int(twice) == 0 and int(read) >= 20, f"freed twice: {twice}, looked at during a call: {read}"
    assert int(lost) == 0, f"freed during {lost} of 20 calls"
    # The smallest C# object has 24 bytes: one left behind per call would be 4,700 KB.
    assert int(more) <= 2 and int(grown) < 2000, f"never freed: {more} objects, {grown} KB more after 200,000 calls"
