using System;
using System.IO;
using System.Runtime.CompilerServices;
using System.Security.Cryptography;
using System.Threading;
using Godot;

public partial class Main : Node
{
    private volatile bool _stopGc;
    private int _sinkCalls;
    private int _vararg0Calls;
    private int _vararg10Calls;
    private int _vararg11Calls;
    private int _signalCalls;
    private int _deferredCalls;
    private int _expectedDeferred;

    [Signal]
    public delegate void StressPingEventHandler(Godot.Collections.Array payload);

    public int Sink(Godot.Collections.Array payload)
    {
        if (payload == null || payload.Count != 64)
            throw new InvalidOperationException($"Sink received corrupted array count={payload?.Count}");
        _sinkCalls++;
        return payload.Count;
    }

    public int Sink0()
    {
        _vararg0Calls++;
        return 0;
    }

    public int Sink10(Variant a0, Variant a1, Variant a2, Variant a3, Variant a4, Variant a5, Variant a6, Variant a7, Variant a8, Variant a9)
    {
        var arr = a9.AsGodotArray();
        if (arr == null || arr.Count != 8)
            throw new InvalidOperationException($"Sink10 corrupted arg9 count={arr?.Count}");
        _vararg10Calls++;
        return arr.Count;
    }

    public int Sink11(Variant a0, Variant a1, Variant a2, Variant a3, Variant a4, Variant a5, Variant a6, Variant a7, Variant a8, Variant a9, Variant a10)
    {
        var arr = a10.AsGodotArray();
        if (arr == null || arr.Count != 8)
            throw new InvalidOperationException($"Sink11 corrupted arg10 count={arr?.Count}");
        _vararg11Calls++;
        return arr.Count;
    }

    public void SinkDeferred(Godot.Collections.Array payload)
    {
        if (payload == null || payload.Count != 16)
            throw new InvalidOperationException($"SinkDeferred corrupted count={payload?.Count}");
        _deferredCalls++;
    }

    private int _waitFrames;

    public override void _Ready()
    {
        var asmLoc = typeof(GodotObject).Assembly.Location;
        var asmSha = string.IsNullOrEmpty(asmLoc) || !File.Exists(asmLoc)
            ? "unknown"
            : Convert.ToHexString(SHA256.HashData(File.ReadAllBytes(asmLoc))).ToLowerInvariant()[..16];
        GD.Print($"FLINTWAKE_CS_ASM path={asmLoc} sha256_16={asmSha}");

        Connect(SignalName.StressPing, Callable.From<Godot.Collections.Array>(arr =>
        {
            if (arr == null || arr.Count != 32)
                throw new InvalidOperationException($"Signal received corrupted array count={arr?.Count}");
            _signalCalls++;
        }));

        int iterations = 3000;
        if (int.TryParse(System.Environment.GetEnvironmentVariable("FLINTWAKE_GC_ITERS"), out int envIters) && envIters > 0)
            iterations = envIters;

        var gcThread = new Thread(() =>
        {
            while (!_stopGc)
            {
                GC.Collect(GC.MaxGeneration, GCCollectionMode.Forced, blocking: false);
                GC.WaitForPendingFinalizers();
                Thread.Yield();
            }
        })
        { IsBackground = true };
        gcThread.Start();

        try
        {
            var verts = new Vector3[1800];
            for (int v = 0; v < verts.Length; v++)
                verts[v] = new Vector3(v * 0.01f, (v % 3) * 0.1f, 0.0f);

            using var dstImg = Image.CreateEmpty(64, 64, false, Image.Format.Rgba8);
            int jsonCheckOk = 0;

            for (int i = 0; i < iterations; i++)
            {
                // 1. Inline Array + null optional Array/Dictionary defaults -> AddSurfaceFromArrays
                RunInlineArrayMesh(verts);

                // 2. Inline Dictionary -> static Json.Stringify
                var json = RunInlineDictionary(i);
                if (json.Contains("\"k31\""))
                    jsonCheckOk++;

                // 3. Inline StringName & NodePath
                RunInlineNames(this, i);

                // 4. Inline RefCounted Image -> GodotObject.GetPtr
                RunInlineImageBlit(dstImg);

                // 5. Inline Variant + generic Array<T>/Dictionary<K,V> (VariantUtils)
                RunInlineVariantAndGenerics(this, i);

                // 6. Inline params Variant[] at 0/1/10/11 args + EmitSignal + Callable.Call + CallDeferred
                RunInlineVarArgs(this, i);
                if (i % 10 == 0)
                {
                    RunInlineDeferred(this, i);
                    _expectedDeferred++;
                }
            }

            if (jsonCheckOk != iterations || _sinkCalls != iterations * 2 || _signalCalls != iterations
                || _vararg0Calls != iterations || _vararg10Calls != iterations || _vararg11Calls != iterations)
            {
                throw new InvalidOperationException(
                    $"Callback mismatch: json={jsonCheckOk} sink={_sinkCalls} sig={_signalCalls} v0={_vararg0Calls} v10={_vararg10Calls} v11={_vararg11Calls}");
            }

            GD.Print($"FLINTWAKE_CS_SYNC_OK iters={iterations} json={jsonCheckOk} sink={_sinkCalls} sig={_signalCalls} v0={_vararg0Calls} v10={_vararg10Calls} v11={_vararg11Calls}");
        }
        finally
        {
            _stopGc = true;
            gcThread.Join(2000);
        }
    }

    public override void _Process(double delta)
    {
        _waitFrames++;
        if (_waitFrames >= 3)
        {
            if (_deferredCalls != _expectedDeferred)
            {
                GD.PrintErr($"FLINTWAKE_CS_DEFERRED_MISMATCH got={_deferredCalls} expected={_expectedDeferred}");
                GetTree().Quit(2);
                return;
            }
            GD.Print($"FLINTWAKE_CS_PASS deferred={_deferredCalls}/{_expectedDeferred}");
            GetTree().Quit(0);
        }
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void RunInlineArrayMesh(Vector3[] verts)
    {
        using var mesh = new ArrayMesh();
        var arr = new Godot.Collections.Array();
        arr.Resize((int)Mesh.ArrayType.Max);
        arr[(int)Mesh.ArrayType.Vertex] = verts;
        mesh.AddSurfaceFromArrays(Mesh.PrimitiveType.Triangles, arr);
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static string RunInlineDictionary(int seed)
    {
        var dict = new Godot.Collections.Dictionary();
        for (int k = 0; k < 32; k++)
            dict[$"k{k}"] = $"val_{seed}_{k}_padding_data_for_native_work";
        return Json.Stringify(dict);
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void RunInlineNames(Node node, int i)
    {
        _ = node.HasMeta(new StringName($"meta_{i % 16}"));
        _ = node.HasNode(new NodePath($"Missing_{i % 16}/Child"));
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void RunInlineImageBlit(Image dst)
    {
        dst.BlitRect(Image.CreateEmpty(64, 64, false, Image.Format.Rgba8), new Rect2I(0, 0, 64, 64), Vector2I.Zero);
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void RunInlineVariantAndGenerics(Node node, int i)
    {
        var a = new Godot.Collections.Array { i, i + 1, "payload", i * 2 };
        node.SetMeta(new StringName("vkey"), Variant.From(a));
        var ga = new Godot.Collections.Array<int> { i, i + 1, i + 2 };
        node.SetMeta(new StringName("gakey"), Variant.From(ga));
        var gd = new Godot.Collections.Dictionary<string, int> { ["x"] = i };
        node.SetMeta(new StringName("gdkey"), Variant.From(gd));
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void RunInlineVarArgs(Main self, int i)
    {
        _ = self.Call(new StringName(nameof(Sink0)));

        var big = new Godot.Collections.Array();
        for (int j = 0; j < 64; j++) big.Add(i + j);
        _ = self.Call(new StringName(nameof(Sink)), big);

        var sigArr = new Godot.Collections.Array();
        for (int j = 0; j < 32; j++) sigArr.Add(j);
        self.EmitSignal(SignalName.StressPing, sigArr);

        var cArr = new Godot.Collections.Array();
        for (int j = 0; j < 64; j++) cArr.Add(j);
        new Callable(self, new StringName(nameof(Sink))).Call(cArr);

        var a10 = new Godot.Collections.Array();
        for (int j = 0; j < 8; j++) a10.Add(j);
        _ = self.Call(new StringName(nameof(Sink10)), 0, 1, 2, 3, 4, 5, 6, 7, 8, a10);

        var a11 = new Godot.Collections.Array();
        for (int j = 0; j < 8; j++) a11.Add(j);
        _ = self.Call(new StringName(nameof(Sink11)), 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, a11);
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void RunInlineDeferred(Main self, int i)
    {
        var dArr = new Godot.Collections.Array();
        for (int j = 0; j < 16; j++) dArr.Add(i + j);
        new Callable(self, new StringName(nameof(SinkDeferred))).CallDeferred(dArr);
    }
}
