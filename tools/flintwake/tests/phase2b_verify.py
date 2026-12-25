#!/usr/bin/env python3
"""Reproducible Milestone 2B verification suite for Flintwake Engine.

Covers:
  2B-1: C# pre-shutdown finalizer drain, --lifetime=strict, scoped zero-alloc optional collections,
        idempotent Dispose, Array<T>/Dictionary<K,V> IDisposable ownership, LatestMinor runtimeconfig,
        and 5x live Offscreen Vulkan finalizer exit stress.
  2B-2: AudioStreamPlaybackResampled & Ogg Vorbis EOF preservation (24 WAV impulse cases + 2 Ogg cases),
        AudioStreamGenerator regression, and bit-deterministic offline AudioCaptureTap WAV capture
        (pcm16 + rational f32 @ 59fps/44.1kHz, zero PipeWire/PulseAudio).
  2B-3: Hermetic --no-write-project on chmod a-w read-only project tree, --export-templates-dir override
        (fail-closed on missing), zero IDE MessagingServer SocketException spam, headless OS.alert
        suppression (fake zenity trap), virtual input_inject focus/resize/gamepad over Unix-socket MCP,
        and in-engine --test-dotnet <dll> runner (pass/fail/empty/skip/allow-skip + TRX + live Vulkan).
"""

import hashlib
import json
import math
import os
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import wave
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from contextlib import nullcontext

from csharp_project import BINARY, DOTNET_10, NUPKGS, engine_sdk
from gpu_queue import exclusive_card

ROOT = Path(__file__).resolve().parents[3]
BIN = BINARY
QA_BASE = Path(os.environ.get("FLINTWAKE_TEST_QA", "/var/tmp/flintwake-qa")) / "verify-phase2b"
GPU_LOCK = Path("/var/tmp/godot-gpu.lock")


def clean_env(extra=None):
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("DISPLAY", "WAYLAND_DISPLAY", "FLINTWAKE_LIFETIME_STRICT", "PULSE_SERVER", "PIPEWIRE_REMOTE")
    }
    if extra:
        env.update(extra)
    return env


def run_with_error_fd(args, env=None, use_gpu=False, timeout=90, cwd=None):
    # The engine writes without blocking. A pipe read only after exit can
    # discard the most important events at the end of a noisy test.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as events:
        fd = events.fileno()
        cmd = [str(BIN), f"--error-fd={fd}"] + list(args)
        with exclusive_card(GPU_LOCK) if use_gpu else nullcontext():
            p = subprocess.run(
                cmd,
                pass_fds=(fd,),
                env=env if env is not None else clean_env(),
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=cwd,
            )
        events.seek(0)
        recs = [json.loads(line) for line in events if line.strip()]
    return p, recs


def make_tiny_png(path: Path, width: int = 8, height: int = 8):
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            row.extend([40 + x * 20, 120 + y * 10, 200, 255])
        rows.append(bytes(row))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b"")
    path.write_bytes(png)


def make_tree_readonly(root: Path):
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        dp = Path(dirpath)
        for f in filenames:
            fp = dp / f
            os.chmod(fp, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        os.chmod(dp, stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)


def make_tree_writable(root: Path):
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        dp = Path(dirpath)
        os.chmod(dp, 0o755)
        for f in filenames:
            os.chmod(dp / f, 0o644)


def snapshot_tree(root: Path):
    snap = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        st = p.lstat()
        if p.is_file():
            h = hashlib.sha256(p.read_bytes()).hexdigest()
            snap[rel] = ("file", st.st_size, int(st.st_mtime_ns), h)
        elif p.is_dir():
            snap[rel] = ("dir", 0, int(st.st_mtime_ns), "")
    return snap


# ---------------------------------------------------------------------------
# 2B-1: C# lifetime, pre-shutdown finalizer drain, zero-alloc collections
# ---------------------------------------------------------------------------
def build_csharp(project: Path):
    (project.parent / "global.json").write_text(DOTNET_10)
    env = clean_env({
        "NUGET_PACKAGES": str(QA_BASE / "packages"), "NUGET_HTTP_CACHE_PATH": str(QA_BASE / "http"),
        "DOTNET_CLI_HOME": str(QA_BASE / "dotnet"), "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "MSBUILDDISABLENODEREUSE": "1",
    })
    subprocess.run(["dotnet", "build", str(project), "-c", "Debug", "--nologo", "-v:q", "-p:UseSharedCompilation=false"],
                   cwd=project.parent, env=env, check=True)


def verify_2b1():
    sdk = engine_sdk()
    for cfg in ("Debug", "Release"):
        rc = json.loads((BIN.parent / f"GodotSharp/Api/{cfg}/GodotPlugins.runtimeconfig.json").read_text())
        assert rc["runtimeOptions"]["rollForward"] == "LatestMinor", f"{cfg}: {rc}"

    p, recs = run_with_error_fd(["--lifetime=oops", "--version"])
    assert p.returncode != 0, f"expected non-zero for --lifetime=oops, got {p.returncode}"
    assert any(r.get("type") == "run_summary" and r.get("exit_code") != 0 for r in recs), recs

    work = QA_BASE / "2b1_csharp"
    work.mkdir(parents=True, exist_ok=True)
    (work / "project.godot").write_text(
        'config_version=5\n\n[application]\nconfig/name="Flintwake2B1"\nrun/main_scene="res://Main.tscn"\n'
        'config/features=PackedStringArray("4.8", "C#", "Forward Plus")\n\n[dotnet]\nproject/assembly_name="Flintwake2B1"\n'
    )
    (work / "Main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n\n[ext_resource type="Script" path="res://Main.cs" id="1"]\n\n'
        '[node name="Main" type="Node"]\nscript = ExtResource("1")\n'
    )
    (work / "NuGet.Config").write_text(
        f'<?xml version="1.0" encoding="utf-8"?>\n<configuration><packageSources><clear />'
        f'<add key="flintwake-local" value="{NUPKGS}" /></packageSources></configuration>\n'
    )
    (work / "Flintwake2B1.csproj").write_text(
        f'''<Project Sdk="Godot.NET.Sdk/{sdk}">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <EnableDynamicLoading>true</EnableDynamicLoading>
    <DisableImplicitGodotSharpReferences>true</DisableImplicitGodotSharpReferences>
  </PropertyGroup>
  <ItemGroup>
    <PackageReference Include="GodotSharp" Version="{sdk}" />
    <PackageReference Include="GodotSharpEditor" Version="{sdk}" Condition=" '$(Configuration)' == 'Debug' " />
  </ItemGroup>
</Project>
'''
    )
    (work / "Main.cs").write_text(
        '''using System;
using System.Collections.Generic;
using System.Runtime.CompilerServices;
using Godot;

public partial class Main : Node
{
    private static readonly List<object> _keepLeaky = new();

    public override void _Ready()
    {
        string mode = System.Environment.GetEnvironmentVariable("FW_2B1_MODE") ?? "clean";
        if (mode == "clean")
        {
            RunIdempotentAndOwnershipTests();
            RunZeroAllocDefaultCollectionTest();
            GD.Print("FW_2B1_CLEAN_OK");
        }
        else if (mode == "exit_stress")
        {
            RunExitFinalizerStorm(keepAlive: false);
            GD.Print("FW_2B1_EXIT_STRESS_OK");
        }
        else if (mode == "strict_leak")
        {
            RunExitFinalizerStorm(keepAlive: true);
            GD.Print("FW_2B1_STRICT_LEAK_OK");
        }
        GetTree().Quit(0);
    }

    private static void RunIdempotentAndOwnershipTests()
    {
        var arr = new Godot.Collections.Array { 1, 2, 3 };
        arr.Dispose(); arr.Dispose();
        var dict = new Godot.Collections.Dictionary { ["a"] = 1 };
        dict.Dispose(); dict.Dispose();
        var sn = new StringName("flintwake_idempotent");
        sn.Dispose(); sn.Dispose();
        var np = new NodePath("Root/Child:prop");
        np.Dispose(); np.Dispose();
        var mesh = new ArrayMesh();
        mesh.Dispose(); mesh.Dispose();

        using (var ownedArr = new Godot.Collections.Array<int> { 10, 20 })
        {
            if (ownedArr.Count != 2) throw new InvalidOperationException("ownedArr");
            ownedArr.Dispose();
        }
        using (var untyped = new Godot.Collections.Array())
        {
            using (var view = new Godot.Collections.Array<int>(untyped)) { view.Add(42); }
            if (untyped.Count != 1 || untyped[0].AsInt32() != 42)
                throw new InvalidOperationException("borrowed Array<T> disposed untyped");
        }
        using (var ownedDict = new Godot.Collections.Dictionary<string, int> { ["k"] = 7 })
        {
            if (ownedDict["k"] != 7) throw new InvalidOperationException("ownedDict");
            ownedDict.Dispose();
        }
        using (var untypedDict = new Godot.Collections.Dictionary())
        {
            using (var viewDict = new Godot.Collections.Dictionary<string, int>(untypedDict)) { viewDict["x"] = 99; }
            if (untypedDict.Count != 1 || untypedDict["x"].AsInt32() != 99)
                throw new InvalidOperationException("borrowed Dictionary<K,V> disposed untyped");
        }

        // Council P1-1: explicit cast to untyped must have independent lifetime while sharing storage,
        // and accessing a disposed wrapper must throw ObjectDisposedException instead of crashing C++.
        {
            var typedArr = new Godot.Collections.Array<int> { 7 };
            using var aliasedRaw = (Godot.Collections.Array)typedArr;
            typedArr.Add(8);
            if (aliasedRaw.Count != 2 || aliasedRaw[1].AsInt32() != 8)
                throw new InvalidOperationException("explicit Array cast did not share storage");
            typedArr.Dispose();
            aliasedRaw.Add(9);
            if (aliasedRaw.Count != 3 || aliasedRaw[2].AsInt32() != 9)
                throw new InvalidOperationException("aliased raw Array broken after typed Dispose");
            bool threw = false;
            try { _ = typedArr.Count; } catch (ObjectDisposedException) { threw = true; }
            if (!threw) throw new InvalidOperationException("disposed Array<T> did not throw ObjectDisposedException");
        }
        {
            var typedDict = new Godot.Collections.Dictionary<string, int> { ["a"] = 1 };
            using var aliasedRaw = (Godot.Collections.Dictionary)typedDict;
            typedDict["b"] = 2;
            if (aliasedRaw.Count != 2 || aliasedRaw["b"].AsInt32() != 2)
                throw new InvalidOperationException("explicit Dictionary cast did not share storage");
            typedDict.Dispose();
            aliasedRaw["c"] = 3;
            if (aliasedRaw.Count != 3 || aliasedRaw["c"].AsInt32() != 3)
                throw new InvalidOperationException("aliased raw Dictionary broken after typed Dispose");
            bool threw = false;
            try { _ = typedDict.Count; } catch (ObjectDisposedException) { threw = true; }
            if (!threw) throw new InvalidOperationException("disposed Dictionary<K,V> did not throw ObjectDisposedException");
        }
        // Council Adv #4: generated typed-collection return (Node.GetChildren) owns its native array.
        {
            var probe = new Node();
            try
            {
                var kids = probe.GetChildren();
                kids.Dispose();
                bool threw = false;
                try { _ = kids.Count; } catch (ObjectDisposedException) { threw = true; }
                if (!threw) throw new InvalidOperationException("Node.GetChildren() did not deterministically dispose");
            }
            finally
            {
                probe.Free();
                probe.Dispose();
            }
        }
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void RunZeroAllocDefaultCollectionTest()
    {
        using var mesh = new ArrayMesh();
        using var arrays = new Godot.Collections.Array();
        arrays.Resize((int)Mesh.ArrayType.Max);
        arrays[(int)Mesh.ArrayType.Vertex] = new Vector3[] {
            new Vector3(0, 0, 0), new Vector3(1, 0, 0), new Vector3(0, 1, 0)
        };
        for (int i = 0; i < 8; i++)
        {
            mesh.ClearSurfaces();
            mesh.AddSurfaceFromArrays(Mesh.PrimitiveType.Triangles, arrays);
        }
        long before = GC.GetAllocatedBytesForCurrentThread();
        for (int i = 0; i < 500; i++)
        {
            mesh.ClearSurfaces();
            mesh.AddSurfaceFromArrays(Mesh.PrimitiveType.Triangles, arrays);
        }
        long delta = GC.GetAllocatedBytesForCurrentThread() - before;
        GD.Print($"FW_2B1_ALLOC_DELTA={delta}");
        if (delta != 0) throw new InvalidOperationException($"alloc delta={delta}");
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void AllocateStormBatch(bool keepAlive)
    {
        var verts = new Vector3[] { new(0, 0, 0), new(1, 0, 0), new(0, 1, 0) };
        for (int i = 0; i < 60; i++)
        {
            var mesh = new ArrayMesh();
            var arrays = new Godot.Collections.Array();
            arrays.Resize((int)Mesh.ArrayType.Max);
            arrays[(int)Mesh.ArrayType.Vertex] = verts;
            mesh.AddSurfaceFromArrays(Mesh.PrimitiveType.Triangles, arrays);
            var st = new SurfaceTool();
            st.Begin(Mesh.PrimitiveType.Triangles);
            st.AddVertex(new Vector3(0, 0, 0));
            st.AddVertex(new Vector3(1, 0, 0));
            st.AddVertex(new Vector3(0, 1, 0));
            var stMesh = st.Commit();
            var img = Image.CreateEmpty(16, 16, false, Image.Format.Rgba8);
            var tex = ImageTexture.CreateFromImage(img);
            var shader = new Shader { Code = "shader_type spatial; void fragment() { ALBEDO = vec3(1.0); }" };
            var mat = new ShaderMaterial { Shader = shader };
            var dict = new Godot.Collections.Dictionary { ["k"] = i };
            var typedArr = new Godot.Collections.Array<Image> { img };
            var sn = new StringName($"storm_{i}");
            var np = new NodePath($"Storm/N{i}:x");
            if (keepAlive)
            {
                _keepLeaky.Add(mesh); _keepLeaky.Add(st); _keepLeaky.Add(stMesh);
                _keepLeaky.Add(tex); _keepLeaky.Add(shader); _keepLeaky.Add(mat);
                _keepLeaky.Add(dict); _keepLeaky.Add(typedArr); _keepLeaky.Add(sn); _keepLeaky.Add(np);
            }
        }
    }

    private static void RunExitFinalizerStorm(bool keepAlive)
    {
        AllocateStormBatch(keepAlive);
        if (!keepAlive)
            GC.Collect(GC.MaxGeneration, GCCollectionMode.Forced, blocking: false);
    }
}
'''
    )
    build_csharp(work / "Flintwake2B1.csproj")

    p, recs = run_with_error_fd(["--headless", "--lifetime=strict", "--path", str(work)], env=clean_env({"FW_2B1_MODE": "clean"}))
    assert p.returncode == 0 and "FW_2B1_CLEAN_OK" in p.stdout and "FW_2B1_ALLOC_DELTA=0" in p.stdout, (p.returncode, p.stdout, p.stderr)
    summary = [r for r in recs if r.get("type") == "run_summary"][-1]
    assert summary["errors"] == 0 and summary["warnings"] == 0, recs

    p, recs = run_with_error_fd(["--headless", "--lifetime=strict", "--path", str(work)], env=clean_env({"FW_2B1_MODE": "strict_leak"}))
    assert p.returncode == 0, (p.returncode, p.stderr)
    warns = [r for r in recs if r.get("level") == "warning" and "FLINTWAKE_LIFETIME_STRICT" in (r.get("error", "") + r.get("message", ""))]
    assert warns, recs
    wmsg = warns[0].get("error", "") + warns[0].get("message", "")
    for token in ("ArrayMesh:", "ImageTexture:", "Shader:", "Dictionary:", "Array:", "NodePath:"):
        assert token in wmsg, f"missing {token} in {wmsg}"

    for i in range(5):
        p, recs = run_with_error_fd(
            ["--display-driver", "offscreen", "--rendering-driver", "vulkan", "--audio-driver", "Dummy", "--path", str(work)],
            env=clean_env({"FW_2B1_MODE": "exit_stress"}),
            use_gpu=True,
        )
        assert p.returncode == 0 and "FW_2B1_EXIT_STRESS_OK" in p.stdout, (i, p.returncode, p.stderr)
        late = [r for r in recs if r.get("type") == "csharp_late_finalizer"]
        summary = [r for r in recs if r.get("type") == "run_summary"][-1]
        assert not late and summary["errors"] == 0 and summary["clean_shutdown"] is True, (i, recs)

    print("PASS 2B-1 csharp_lifetime: LatestMinor + zero-alloc(0B) + strict clean/leak + 5/5 offscreen Vulkan finalizer-storm")


# ---------------------------------------------------------------------------
# 2B-2: AudioCaptureTap + shared resampler / Vorbis EOF + generator
# ---------------------------------------------------------------------------
def verify_2b2():
    work = QA_BASE / "2b2_audio"
    work.mkdir(parents=True, exist_ok=True)
    for bad_args, desc in [
        (["--headless", "--audio-driver", "Capture", "--quit"], "Capture without --audio-out"),
        (["--headless", "--audio-out", str(work / "x.wav"), "--write-movie", str(work / "m.avi"), "--quit"], "audio-out + write-movie"),
        (["--headless", "--audio-out", str(work / "x.wav"), "--audio-out-format=oops", "--quit"], "bad format"),
        (["--headless", "--audio-out", str(work / "x.wav"), "--audio-out-rate=100", "--quit"], "bad rate"),
    ]:
        p = subprocess.run([str(BIN)] + bad_args, env=clean_env(), capture_output=True, text=True)
        assert p.returncode != 0, f"expected non-zero for {desc}"

    for n_frames in (256, 513):
        wav_in = work / f"src_{n_frames}.wav"
        ogg_out = work / f"tail_{n_frames}.ogg"
        with wave.open(str(wav_in), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(44100)
            buf = []
            for i in range(n_frames):
                if i >= n_frames - 24:
                    val = 28000 if i == n_frames - 1 else int(26000 * math.sin(2.0 * math.pi * 1500.0 * (i - (n_frames - 24)) / 44100.0))
                else:
                    val = 0
                buf.append(struct.pack("<h", val))
            wf.writeframes(b"".join(buf))
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(wav_in), "-c:a", "libvorbis", "-q:a", "8", str(ogg_out)], check=True)

    (work / "project.godot").write_text('config_version=5\n\n[application]\nconfig/name="Flintwake2B2"\nrun/main_scene="res://Main.tscn"\n')
    (work / "Main.tscn").write_text('[gd_scene load_steps=2 format=3]\n\n[ext_resource type="Script" path="res://Main.gd" id="1"]\n\n[node name="Main" type="Node"]\nscript = ExtResource("1")\n')
    (work / "Main.gd").write_text(
        '''extends Node

var _gen_pb: AudioStreamGeneratorPlayback

func _ready() -> void:
	var mode := OS.get_environment("FW_2B2_MODE")
	if mode == "resampler":
		if not _test_wav_eof() or not _test_ogg_eof():
			get_tree().quit(11)
			return
		print("FW_2B2_RESAMPLER_PASS")
		get_tree().quit(0)
	elif mode == "capture_tone":
		var wav := AudioStreamWAV.new()
		wav.format = AudioStreamWAV.FORMAT_16_BITS
		wav.mix_rate = 48000
		wav.stereo = false
		var n := 96000
		var bytes := PackedByteArray()
		bytes.resize(n * 2)
		for i in range(n):
			bytes.encode_s16(i * 2, int(round(0.5 * 32767.0 * sin(TAU * 440.0 * float(i) / 48000.0))))
		wav.data = bytes
		var player := AudioStreamPlayer.new()
		player.stream = wav
		add_child(player)
		player.play()
	elif mode == "capture_generator":
		var gen := AudioStreamGenerator.new()
		gen.mix_rate = 48000.0
		gen.buffer_length = 0.5
		var player := AudioStreamPlayer.new()
		player.stream = gen
		add_child(player)
		player.play()
		_gen_pb = player.get_stream_playback() as AudioStreamGeneratorPlayback
		for i in range(12000):
			var v := 0.4 * sin(TAU * 660.0 * float(i) / 48000.0)
			_gen_pb.push_frame(Vector2(v, v))
	elif mode == "capture_impulse_eof":
		var n := int(OS.get_environment("FW_IMPULSE_N"))
		var player := AudioStreamPlayer.new()
		player.stream = _make_impulse_wav(n, 48000)
		add_child(player)
		player.play()
	elif mode == "quit_zero":
		print("SHOULD_NOT_RUN_ON_CAPTURE_FAIL")
		get_tree().quit(0)

func _make_impulse_wav(n_frames: int, rate: int) -> AudioStreamWAV:
	var wav := AudioStreamWAV.new()
	wav.format = AudioStreamWAV.FORMAT_16_BITS
	wav.mix_rate = rate
	wav.stereo = false
	var bytes := PackedByteArray()
	bytes.resize(n_frames * 2)
	if n_frames > 0:
		bytes.encode_s16((n_frames - 1) * 2, 29490)
	wav.data = bytes
	return wav

func _test_wav_eof() -> bool:
	var mix_rate := int(round(AudioServer.get_mix_rate()))
	var empty_pb := _make_impulse_wav(0, mix_rate).instantiate_playback()
	empty_pb.start(0.0)
	if empty_pb.mix_audio(1.0, 64).size() != 0:
		push_error("EMPTY_WAV_NONZERO")
		return false
	for cfg in [[mix_rate, 1.0, 0.85], [44100, 1.0, 0.50], [48000, 1.5, 0.25]]:
		for n in [1, 50, 126, 127, 128, 129, 256, 513]:
			var pb := _make_impulse_wav(n, cfg[0]).instantiate_playback()
			pb.start(0.0)
			var out := pb.mix_audio(cfg[1], 2048)
			var peak := 0.0
			for i in range(out.size()):
				peak = maxf(peak, absf(out[i].x))
			if peak < cfg[2]:
				push_error("WAV_EOF_DROP n=%d rate=%d pitch=%.2f peak=%.4f" % [n, cfg[0], cfg[1], peak])
				return false
			if cfg[0] == mix_rate and is_equal_approx(cfg[1], 1.0) and out.size() != n + 2:
				push_error("WAV_EOF_LEN n=%d got=%d" % [n, out.size()])
				return false
			if pb.mix_audio(cfg[1], 64).size() != 0:
				push_error("WAV_EOF_TAIL n=%d" % n)
				return false
	if not _test_generator_start_reset():
		return false
	return true

func _test_generator_start_reset() -> bool:
	var gen := AudioStreamGenerator.new()
	gen.mix_rate = 48000.0
	var pb := gen.instantiate_playback() as AudioStreamGeneratorPlayback
	for i in range(64):
		pb.push_frame(Vector2(0.5, 0.5))
	pb.start(0.0)
	if pb.get_skips() != 0 or pb.get_playback_position() != 0.0:
		push_error("GEN_START_COUNTERS skips=%d pos=%.4f" % [pb.get_skips(), pb.get_playback_position()])
		return false
	var _m := pb.mix_audio(1.0, 256)
	pb.stop()
	pb.start(0.0)
	if pb.get_playback_position() != 0.0 or pb.get_skips() != 0:
		push_error("GEN_RESTART_COUNTERS skips=%d pos=%.4f" % [pb.get_skips(), pb.get_playback_position()])
		return false
	return true

func _test_ogg_eof() -> bool:
	for fname in ["tail_256.ogg", "tail_513.ogg"]:
		var ogg := AudioStreamOggVorbis.load_from_file(ProjectSettings.globalize_path("res://" + fname))
		if ogg == null:
			push_error("OGG_LOAD_FAIL " + fname)
			return false
		var pb := ogg.instantiate_playback()
		pb.start(0.0)
		var out := pb.mix_audio(1.0, 2048)
		var peak := 0.0
		for i in range(out.size()):
			peak = maxf(peak, absf(out[i].x))
		if peak < 0.25 or out.size() < 200 or pb.mix_audio(1.0, 64).size() != 0:
			push_error("OGG_EOF_FAIL %s peak=%.4f len=%d" % [fname, peak, out.size()])
			return false
	return true
'''
    )

    p, recs = run_with_error_fd(["--headless", "--path", str(work)], env=clean_env({"FW_2B2_MODE": "resampler"}))
    assert p.returncode == 0 and "FW_2B2_RESAMPLER_PASS" in p.stdout, (p.returncode, p.stdout, p.stderr)
    summary = [r for r in recs if r.get("type") == "run_summary"][-1]
    assert summary["errors"] == 0 and summary["warnings"] == 0, recs

    w1, w2 = work / "cap1.wav", work / "cap2.wav"
    p1, r1 = run_with_error_fd(["--headless", "--path", str(work), "--audio-driver", "Capture", "--audio-out", str(w1), "--audio-out-rate=48000", "--fixed-fps", "60", "--quit-after", "30"], env=clean_env({"FW_2B2_MODE": "capture_tone"}))
    p2, _ = run_with_error_fd(["--headless", "--path", str(work), "--audio-driver", "Capture", "--audio-out", str(w2), "--audio-out-rate=48000", "--fixed-fps", "60", "--quit-after", "30"], env=clean_env({"FW_2B2_MODE": "capture_tone"}))
    assert p1.returncode == 0 and p2.returncode == 0
    h1, h2 = hashlib.sha256(w1.read_bytes()).hexdigest(), hashlib.sha256(w2.read_bytes()).hexdigest()
    assert h1 == h2, (h1, h2)
    with wave.open(str(w1), "rb") as wf:
        assert wf.getnchannels() == 2 and wf.getsampwidth() == 2 and wf.getframerate() == 48000 and wf.getnframes() == 24000
        vals = struct.unpack(f"<{wf.getnframes() * 2}h", wf.readframes(wf.getnframes()))
        left = [v / 32768.0 for v in vals[0::2]]
        peak = max(abs(x) for x in left)
        rms = math.sqrt(sum(x * x for x in left) / len(left))
        assert peak > 0.45 and rms > 0.25
    assert any(r.get("type") == "audio_capture" and r.get("frames_written") == 24000 for r in r1), r1

    w3 = work / "cap_f32_59.wav"
    p3, _ = run_with_error_fd(["--headless", "--path", str(work), "--audio-out", str(w3), "--audio-out-rate=44100", "--audio-out-format=f32", "--fixed-fps", "59", "--quit-after", "59"], env=clean_env({"FW_2B2_MODE": "capture_tone"}))
    assert p3.returncode == 0
    raw3 = w3.read_bytes()
    assert raw3[:4] == b"RIFF" and raw3[8:12] == b"WAVE"
    riff_sz = struct.unpack("<I", raw3[4:8])[0]
    assert riff_sz == len(raw3) - 8
    chunks = {}
    off = 12
    while off + 8 <= len(raw3):
        cid = raw3[off:off + 4]
        csz = struct.unpack("<I", raw3[off + 4:off + 8])[0]
        chunks[cid] = raw3[off + 8:off + 8 + csz]
        off += 8 + csz + (csz & 1)
    assert b"fmt " in chunks and b"fact" in chunks and b"data" in chunks, chunks.keys()
    audio_fmt, ch, rate, _, _, bps, cb_sz = struct.unpack("<HHIIHHH", chunks[b"fmt "][:18])
    fact_samples = struct.unpack("<I", chunks[b"fact"][:4])[0]
    assert audio_fmt == 3 and ch == 2 and rate == 44100 and bps == 32 and cb_sz == 0 and fact_samples == 44100 and len(chunks[b"data"]) == 44100 * 8

    w4 = work / "cap_gen.wav"
    p4, r4 = run_with_error_fd(["--headless", "--path", str(work), "--audio-out", str(w4), "--audio-out-rate=48000", "--fixed-fps", "60", "--quit-after", "15"], env=clean_env({"FW_2B2_MODE": "capture_generator"}))
    assert p4.returncode == 0
    cap4 = [r for r in r4 if r.get("type") == "audio_capture"][0]
    assert cap4["frames_written"] == 12000 and cap4["peak_abs"] > 0.35 and cap4["rms"] > 0.20 and cap4["ok"] is True, cap4

    # Council P0/P1-2: unwritable --audio-out must fail closed (never enter loop / quit(0)!)
    blocked = work / "nope.wav"
    blocked.mkdir(exist_ok=True)  # Not a folder without write access: that doesn't stop root.
    p_bad, _ = run_with_error_fd(
        ["--headless", "--path", str(work), "--audio-out", str(blocked), "--audio-out-rate=48000"],
        env=clean_env({"FW_2B2_MODE": "quit_zero"}),
    )
    assert p_bad.returncode != 0, f"unwritable --audio-out exited 0!\nstdout={p_bad.stdout}\nstderr={p_bad.stderr}"
    assert "SHOULD_NOT_RUN_ON_CAPTURE_FAIL" not in p_bad.stdout, "Main::start() entered run loop after capture begin failure!"

    # Council P1-4: End-to-end AudioStreamPlayer -> AudioServer -> --audio-out impulse across 512/64 lookahead boundaries!
    for n_imp in (446, 447, 500, 509, 510):
        w_imp = work / f"imp_{n_imp}.wav"
        p_imp, r_imp = run_with_error_fd(
            ["--headless", "--path", str(work), "--audio-out", str(w_imp), "--audio-out-rate=48000", "--fixed-fps", "60", "--quit-after", "4"],
            env=clean_env({"FW_2B2_MODE": "capture_impulse_eof", "FW_IMPULSE_N": str(n_imp)}),
        )
        assert p_imp.returncode == 0
        cap_imp = [r for r in r_imp if r.get("type") == "audio_capture"][0]
        assert cap_imp["peak_abs"] > 0.50, f"AudioServer dropped EOF lookahead impulse for n={n_imp}: {cap_imp}"

    print(f"PASS 2B-2 audio_capture_and_eof: 24/24 WAV + 2/2 Ogg + 5/5 AudioServer EOF lookahead + Capture sha256={h1[:16]} + f32+fact@59fps + fail-closed open")


# ---------------------------------------------------------------------------
# 2B-3: Hermetic export, headless hygiene, virtual input, --test-dotnet
# ---------------------------------------------------------------------------
def verify_2b3_hermetic_and_hygiene():
    work = QA_BASE / "2b3_hermetic"
    work.mkdir(parents=True, exist_ok=True)

    # A. Missing --export-templates-dir must fail closed
    p = subprocess.run([str(BIN), "--headless", "--export-templates-dir", str(work / "does_not_exist"), "--quit"], env=clean_env(), capture_output=True, text=True)
    assert p.returncode != 0, "expected non-zero for missing --export-templates-dir"

    # B. Headless OS.alert suppression (fake zenity trap on PATH)
    fake_bin = work / "fake_bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    sentinel = work / "zenity_invoked.sentinel"
    for prog in ("zenity", "kdialog", "Xdialog", "xmessage"):
        sh = fake_bin / prog
        sh.write_text(f"#!/bin/sh\ntouch '{sentinel}'\nexit 0\n")
        os.chmod(sh, 0o755)

    alert_proj = work / "alert_proj"
    alert_proj.mkdir(parents=True, exist_ok=True)
    (alert_proj / "project.godot").write_text('config_version=5\n\n[application]\nconfig/name="AlertTest"\nrun/main_scene="res://Main.tscn"\n')
    (alert_proj / "Main.tscn").write_text('[gd_scene load_steps=2 format=3]\n\n[ext_resource type="Script" path="res://Main.gd" id="1"]\n\n[node name="Main" type="Node"]\nscript = ExtResource("1")\n')
    (alert_proj / "Main.gd").write_text('extends Node\nfunc _ready():\n\tOS.alert("headless alert body", "headless title")\n\tget_tree().quit(0)\n')
    env_alert = clean_env({"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"})
    p, recs = run_with_error_fd(["--headless", "--path", str(alert_proj)], env=env_alert)
    assert p.returncode == 0, (p.returncode, p.stderr)
    assert not sentinel.exists(), "GUI alert binary (zenity/kdialog) was invoked during headless run!"
    assert any(r.get("type") == "os_alert" and r.get("title") == "headless title" for r in recs), recs

    # Council P1-11: Early startup alert (no main scene) with DISPLAY inherited and NO --error-fd still suppresses zenity!
    no_main_proj = work / "no_main_proj"
    no_main_proj.mkdir(parents=True, exist_ok=True)
    (no_main_proj / "project.godot").write_text('config_version=5\n\n[application]\nconfig/name="NoMain"\n')
    env_early_alert = clean_env({"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}", "DISPLAY": ":99"})
    p_early = subprocess.run([str(BIN), "--headless", "--path", str(no_main_proj)], env=env_early_alert, capture_output=True, text=True, timeout=30)
    assert p_early.returncode != 0
    assert not sentinel.exists(), "Early-startup alert invoked zenity when DISPLAY was inherited without --error-fd!"

    # C. --no-write-project + --export-templates-dir on chmod a-w READ-ONLY project tree!
    ro_proj = work / "ro_proj"
    if ro_proj.exists():
        make_tree_writable(ro_proj)
        shutil.rmtree(ro_proj)
    ro_proj.mkdir(parents=True)
    (ro_proj / "project.godot").write_text(
        'config_version=5\n\n[application]\nconfig/name="HermeticRO"\nrun/main_scene="res://Main.tscn"\n'
    )
    (ro_proj / "Main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n\n[ext_resource type="Script" path="res://Main.gd" id="1"]\n\n'
        '[node name="Main" type="Node"]\nscript = ExtResource("1")\n'
    )
    (ro_proj / "Main.gd").write_text('extends Node\nfunc _ready():\n\tprint("HERMETIC_OK")\n\tget_tree().quit(0)\n')
    make_tiny_png(ro_proj / "tex.png")
    (ro_proj / "export_presets.cfg").write_text(
        '[preset.0]\n\nname="Linux"\nplatform="Linux"\nrunnable=true\nadvanced_options=false\ndedicated_server=false\n'
        'custom_features=""\nexport_filter="all_resources"\ninclude_filter=""\nexclude_filter=""\nexport_path=""\n'
        'patches=PackedStringArray()\nencryption_include_filters=""\nencryption_exclude_filters=""\n'
        'seed=0\nencrypt_pck=false\nencrypt_directory=false\nscript_export_mode=2\n\n[preset.0.options]\n\n'
        'binary_format/architecture="x86_64"\n'
    )

    # Custom templates dir (empty dir works for --export-pack; also verify missing template fails closed on --export-release!)
    tpl_dir = work / "custom_templates"
    tpl_dir.mkdir(parents=True, exist_ok=True)
    stage_tmp = work / "stage_tmp"
    stage_tmp.mkdir(parents=True, exist_ok=True)
    out_pck = work / "exported" / "hermetic.pck"
    out_pck.parent.mkdir(parents=True, exist_ok=True)

    make_tree_readonly(ro_proj)
    before_snap = snapshot_tree(ro_proj)
    try:
        env_exp = clean_env({"TMPDIR": str(stage_tmp)})
        p, recs = run_with_error_fd(
            [
                "--headless",
                "--path", str(ro_proj),
                "--no-write-project",
                "--export-templates-dir", str(tpl_dir),
                "--export-pack", "Linux", str(out_pck),
            ],
            env=env_exp,
            timeout=90,
        )
        assert p.returncode == 0, f"hermetic export-pack failed rc={p.returncode}\nstdout={p.stdout}\nstderr={p.stderr}"
        assert out_pck.exists() and out_pck.stat().st_size > 256, "exported pck missing/empty"
        after_snap = snapshot_tree(ro_proj)
        assert before_snap == after_snap, f"READ-ONLY project tree was mutated!\nbefore={before_snap}\nafter={after_snap}"
        combined = p.stdout + "\n" + p.stderr
        assert "SocketException" not in combined and "MessagingServer" not in combined, f"IDE server spam detected:\n{combined}"
        assert any(r.get("type") == "export_summary" and r.get("ok") is True for r in recs), recs
        leftovers = list(stage_tmp.glob("flintwake-nowrite-*"))
        assert not leftovers, f"leftover staging dirs: {leftovers}"

        # Fail-closed check: --export-release with empty custom --export-templates-dir MUST fail (never fall back to user home templates!)
        p_fail, _ = run_with_error_fd(
            [
                "--headless",
                "--path", str(ro_proj),
                "--no-write-project",
                "--export-templates-dir", str(tpl_dir),
                "--export-release", "Linux", str(work / "exported" / "fail.x86_64"),
            ],
            env=env_exp,
            timeout=90,
        )
        assert p_fail.returncode != 0, "expected --export-release to fail closed when custom --export-templates-dir lacks binary templates"

        # Council P1-2 (Opus Pro): Refuse --no-write-project with interactive --editor mode
        p_ed = subprocess.run(
            [str(BIN), "--headless", "--editor", "--path", str(ro_proj), "--no-write-project", "--quit"],
            env=env_exp,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert p_ed.returncode != 0, "expected --no-write-project to refuse interactive --editor mode"
    finally:
        make_tree_writable(ro_proj)

    # Council P1-6/13: Refuse TMPDIR inside project (prevents recursive self-copy) AND refuse escaping symlinks!
    sym_proj = work / "sym_proj"
    sym_proj.mkdir(parents=True, exist_ok=True)
    (sym_proj / "project.godot").write_text('config_version=5\n\n[application]\nconfig/name="SymTest"\n')
    inside_tmp = sym_proj / "tmp"
    inside_tmp.mkdir(exist_ok=True)
    p_self = subprocess.run(
        [str(BIN), "--headless", "--path", str(sym_proj), "--no-write-project", "--import"],
        env=clean_env({"TMPDIR": str(inside_tmp)}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p_self.returncode != 0, "expected --no-write-project to refuse TMPDIR inside source project"

    outside_target = work / "outside_secret.txt"
    outside_target.write_text("DO_NOT_TOUCH")
    (sym_proj / "escape_link.txt").symlink_to(outside_target)
    p_sym = subprocess.run(
        [str(BIN), "--headless", "--path", str(sym_proj), "--no-write-project", "--import"],
        env=clean_env({"TMPDIR": str(stage_tmp)}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p_sym.returncode != 0, "expected --no-write-project to refuse symlink escaping project root"
    assert outside_target.read_text() == "DO_NOT_TOUCH"
    assert not list(stage_tmp.glob("flintwake-nowrite-*")), "failed staging left behind dir!"

    print("PASS 2B-3a hermetic_export_and_hygiene: RO chmod a-w 0 mutations + mkdtemp + refuse -e/self-TMPDIR/escape-symlink + early-alert + 0 SocketException")


@exclusive_card(GPU_LOCK)
def verify_2b3_virtual_input_mcp():
    work = QA_BASE / "2b3_input_mcp"
    work.mkdir(parents=True, exist_ok=True)
    os.chmod(work, 0o700)
    sock_path = work / "mcp.sock"
    journal_dir = work / "journal"
    log_file = work / "events.jsonl"

    (work / "project.godot").write_text('config_version=5\n\n[application]\nconfig/name="InputTest"\nrun/main_scene="res://Main.tscn"\n')
    (work / "Main.tscn").write_text('[gd_scene load_steps=2 format=3]\n\n[ext_resource type="Script" path="res://Main.gd" id="1"]\n\n[node name="Main" type="Node"]\nscript = ExtResource("1")\n')
    (work / "Main.gd").write_text(
        f'''extends Node

var _log_path := "{log_file}"

func _log(ev: Dictionary) -> void:
	var f := FileAccess.open(_log_path, FileAccess.READ_WRITE)
	if f == null:
		f = FileAccess.open(_log_path, FileAccess.WRITE)
	else:
		f.seek_end()
	f.store_line(JSON.stringify(ev))
	f.close()

func _ready() -> void:
	Input.joy_connection_changed.connect(func(dev: int, conn: bool):
		_log({{"ev": "joy_conn", "device": dev, "connected": conn}})
	)

func _notification(what: int) -> void:
	if what == NOTIFICATION_APPLICATION_FOCUS_OUT:
		_log({{"ev": "focus_out", "focused": DisplayServer.window_is_focused()}})
	elif what == NOTIFICATION_APPLICATION_FOCUS_IN:
		_log({{"ev": "focus_in", "focused": DisplayServer.window_is_focused()}})

func _input(event: InputEvent) -> void:
	if event is InputEventJoypadButton:
		_log({{"ev": "joy_btn", "device": event.device, "button": event.button_index, "pressed": event.pressed}})
	elif event is InputEventJoypadMotion:
		_log({{"ev": "joy_axis", "device": event.device, "axis": event.axis, "value": snappedf(event.axis_value, 0.01)}})
'''
    )

    proc = subprocess.Popen(
        [
            str(BIN),
            "--display-driver", "offscreen",
            "--rendering-driver", "vulkan",
            "--audio-driver", "Dummy",
            "--path", str(work),
            "--mcp-socket", str(sock_path),
            "--mcp-paused",
            "--agent-journal", str(journal_dir),
        ],
        env=clean_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )

    try:
        deadline = time.time() + 20.0
        while not sock_path.exists() and time.time() < deadline:
            assert proc.poll() is None, f"MCP server exited early: {proc.stderr.read()}"
            time.sleep(0.05)
        assert sock_path.exists(), "MCP socket did not appear"

        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10.0)
        s.connect(str(sock_path))
        rf = s.makefile("r", encoding="utf-8")

        req_id = 0
        def rpc(method, params=None):
            nonlocal req_id
            req_id += 1
            msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                msg["params"] = params
            s.sendall((json.dumps(msg) + "\n").encode("utf-8"))
            line = rf.readline()
            assert line, "EOF on MCP socket"
            resp = json.loads(line)
            assert "error" not in resp, resp
            return resp["result"]

        def call_tool(name, args=None):
            res = rpc("tools/call", {"name": name, "arguments": args or {}})
            assert not res.get("isError"), res
            return json.loads(res["content"][0]["text"])

        rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "2b-test", "version": "1"}})
        tools_list = rpc("tools/list")["tools"]
        tool_names = {t["name"] for t in tools_list}
        assert 17 <= len(tools_list) <= 23, f"expected 17..23 tools, got {len(tools_list)}"
        assert {"scene_info", "step_frames", "input_inject"}.issubset(tool_names), tool_names

        call_tool("step_frames", {"count": 1})
        fo = call_tool("input_inject", {"kind": "focus_out"})
        assert fo["focused"] is False, fo
        fi = call_tool("input_inject", {"kind": "focus_in"})
        assert fi["focused"] is True, fi

        rz = call_tool("input_inject", {"kind": "window_resize", "position": [800, 600]})
        assert rz["width"] == 800 and rz["height"] == 600, rz
        call_tool("step_frames", {"count": 1})
        info = call_tool("scene_info")
        assert info["viewport_size"] == [800, 600], info

        call_tool("input_inject", {"kind": "gamepad", "action": "connect", "device": 2})
        call_tool("input_inject", {"kind": "gamepad", "action": "button", "device": 2, "button": 0, "pressed": True})
        call_tool("input_inject", {"kind": "gamepad", "action": "axis", "device": 2, "axis": 0, "value": 0.75})
        call_tool("input_inject", {"kind": "gamepad", "action": "disconnect", "device": 2})
        call_tool("step_frames", {"count": 2})

        # Council P2: reject out-of-range JoyAxis (>= 10) and huge float resize dimensions before int64 cast!
        bad_axis = rpc("tools/call", {"name": "input_inject", "arguments": {"kind": "gamepad", "action": "axis", "device": 2, "axis": 10, "value": 0.5}})
        assert bad_axis.get("isError") is True, bad_axis
        bad_rz = rpc("tools/call", {"name": "input_inject", "arguments": {"kind": "window_resize", "position": [1e20, 600]}})
        assert bad_rz.get("isError") is True, bad_rz

        s.close()
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()

    events = [json.loads(l) for l in log_file.read_text().splitlines() if l.strip()]
    evs = [e["ev"] for e in events]
    for required in ("focus_out", "focus_in", "joy_conn", "joy_btn", "joy_axis"):
        assert required in evs, f"missing {required} in {events}"
    assert any(e["ev"] == "joy_axis" and e["device"] == 2 and abs(e["value"] - 0.75) < 0.02 for e in events), events
    assert any(e["ev"] == "joy_conn" and e["device"] == 2 and e["connected"] is True for e in events), events
    assert any(e["ev"] == "joy_conn" and e["device"] == 2 and e["connected"] is False for e in events), events
    print(f"PASS 2B-3b virtual_input_mcp: focus_out/in + window_resize(800x600) + gamepad(connect/btn/axis/disconnect), {len(tools_list)}/23 tools")


def verify_2b3_test_dotnet():
    work = QA_BASE / "2b3_test_dotnet"
    work.mkdir(parents=True, exist_ok=True)
    (work / "NuGet.Config").write_text(
        f'<?xml version="1.0" encoding="utf-8"?>\n<configuration><packageSources><clear />'
        f'<add key="flintwake-local" value="{NUPKGS}" /></packageSources></configuration>\n'
    )
    (work / "FlintwakeDotnetTests.csproj").write_text(
        f'''<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <EnableDynamicLoading>true</EnableDynamicLoading>
  </PropertyGroup>
  <ItemGroup>
    <PackageReference Include="GodotSharp" Version="{engine_sdk()}" />
  </ItemGroup>
</Project>
'''
    )
    (work / "SampleTests.cs").write_text(
        '''using System;
using System.Threading.Tasks;
using Godot;

[AttributeUsage(AttributeTargets.Method)]
public sealed class FactAttribute : Attribute { public string? Skip { get; set; } }
[AttributeUsage(AttributeTargets.Method)]
public sealed class TheoryAttribute : Attribute { }
[AttributeUsage(AttributeTargets.Method, AllowMultiple = true)]
public sealed class InlineDataAttribute : Attribute { public object[] Data { get; } public InlineDataAttribute(params object[] data) => Data = data; }

public abstract class BaseInheritedSuite
{
    [Fact]
    public void InheritedBaseFact() { }
}

public sealed class PassingSuite : BaseInheritedSuite, IDisposable
{
    private readonly Node _scratch = new();

    [Fact]
    public void OffscreenEngineAndSceneTreeLive(SceneTree tree)
    {
        if (tree == null || tree.Root == null)
            throw new InvalidOperationException("SceneTree not injected");
        if (DisplayServer.GetName() != "offscreen")
            throw new InvalidOperationException($"Expected offscreen display driver, got {DisplayServer.GetName()}");
        using var mesh = new ArrayMesh();
        using var arrays = new Godot.Collections.Array();
        arrays.Resize((int)Mesh.ArrayType.Max);
        arrays[(int)Mesh.ArrayType.Vertex] = new Vector3[] { Vector3.Zero, Vector3.Right, Vector3.Up };
        mesh.AddSurfaceFromArrays(Mesh.PrimitiveType.Triangles, arrays);
        if (mesh.GetSurfaceCount() != 1)
            throw new InvalidOperationException("Surface not added");
    }

    // Council P1-12: async test awaiting real SceneTree ProcessFrame must NOT deadlock main thread!
    [Fact]
    public async Task AsyncAwaitsRealEngineFrame(SceneTree tree)
    {
        ulong f0 = Engine.GetProcessFrames();
        await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
        await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
        await Task.Yield();
        ulong f1 = Engine.GetProcessFrames();
        if (f1 <= f0)
            throw new InvalidOperationException($"Engine frame did not advance: {f0} -> {f1}");
    }

    [Fact]
    public async ValueTask AsyncValueTaskWorks(SceneTree tree)
    {
        await tree.ToSignal(tree, SceneTree.SignalName.ProcessFrame);
    }

    [Theory]
    [InlineData(2, 3, 5)]
    [InlineData(10, -4, 6)]
    public void TheoryParameterized(int a, int b, int expected)
    {
        if (a + b != expected)
            throw new InvalidOperationException($"{a} + {b} != {expected}");
    }

    public void Dispose()
    {
        _scratch.Free();
        _scratch.Dispose();
    }
}

public sealed class ThrowingDisposeSuite : IDisposable
{
    [Fact]
    public void BodyPassesButDisposeThrows() { }

    public void Dispose() => throw new InvalidOperationException("dispose_boom");
}

public sealed class EdgeSuite
{
    [Fact]
    public void IntentionalFailWithEsc() => throw new InvalidOperationException("boom_expected_\x1b[31mred\x1b[0m");

    [Fact]
    public ValueTask FailingValueTask() => ValueTask.FromException(new InvalidOperationException("vt_boom"));

    [Fact]
    public async void UnsupportedAsyncVoid() => await Task.Yield();

    [Fact(Skip = "intentional skip")]
    public void SkippedCase() { }
}
'''
    )
    build_csharp(work / "FlintwakeDotnetTests.csproj")
    dll = work / "bin/Debug/net10.0/FlintwakeDotnetTests.dll"
    trx = work / "results.trx"
    assert dll.exists(), f"test dll missing: {dll}"

    # 1. Passing suite on REAL DisplayServerOffscreen (Vulkan) + --lifetime=strict + async frame await + ValueTask + inherited + TRX!
    p, recs = run_with_error_fd(
        [
            "--display-driver", "offscreen",
            "--rendering-driver", "vulkan",
            "--audio-driver", "Dummy",
            "--lifetime=strict",
            "--test-dotnet", str(dll),
            "--test-filter", "PassingSuite",
            "--test-trx", str(trx),
        ],
        use_gpu=True,
    )
    assert p.returncode == 0, f"passing test-dotnet failed rc={p.returncode}\nstdout={p.stdout}\nstderr={p.stderr}\nrecs={recs}"
    assert trx.exists(), "TRX not written"
    root_xml = ET.fromstring(trx.read_text())
    ns = {"t": "http://microsoft.com/schemas/VisualStudio/TeamTest/2010"}
    res_summary = root_xml.find("t:ResultSummary", ns)
    counters = root_xml.find("t:ResultSummary/t:Counters", ns)
    assert res_summary is not None and res_summary.attrib["outcome"] == "Completed"
    assert counters is not None and counters.attrib["total"] == "6" and counters.attrib["passed"] == "6" and counters.attrib["failed"] == "0", ET.tostring(root_xml, encoding="unicode")
    assert any(r.get("type") == "dotnet_test_summary" and r.get("exit_code") == 0 for r in recs), recs
    summary = [r for r in recs if r.get("type") == "run_summary"][-1]
    assert summary["errors"] == 0 and summary["warnings"] == 0, recs

    # 2. Failure with ESC control char in message still produces valid sanitized XML TRX + rc=1
    trx_fail = work / "fail_esc.trx"
    p_fail, _ = run_with_error_fd(["--headless", "--test-dotnet", str(dll), "--test-filter", "IntentionalFailWithEsc", "--test-trx", str(trx_fail)])
    assert p_fail.returncode == 1, f"expected rc=1 for failure, got {p_fail.returncode}"
    assert trx_fail.exists() and ET.fromstring(trx_fail.read_text()) is not None

    # 2b. Failing ValueTask, async void, and throwing Dispose all fail closed (rc=1)!
    for bad_filter in ("FailingValueTask", "UnsupportedAsyncVoid", "ThrowingDisposeSuite"):
        p_b, _ = run_with_error_fd(["--headless", "--test-dotnet", str(dll), "--test-filter", bad_filter])
        assert p_b.returncode == 1, f"expected rc=1 for {bad_filter}, got {p_b.returncode}\nstdout={p_b.stdout}\nstderr={p_b.stderr}"

    # 3. Empty fail-closed exit code 2
    p_empty, _ = run_with_error_fd(["--headless", "--test-dotnet", str(dll), "--test-filter", "NoSuchTestExists"])
    assert p_empty.returncode == 2, f"expected rc=2 for empty, got {p_empty.returncode}"

    # 4. Skipped fail-closed exit code 3
    p_skip, _ = run_with_error_fd(["--headless", "--test-dotnet", str(dll), "--test-filter", "SkippedCase"])
    assert p_skip.returncode == 3, f"expected rc=3 for skipped, got {p_skip.returncode}"

    # 5. --test-allow-skip overrides exit code to 0 AND agrees with TRX outcome="Completed"
    trx_skip = work / "allow_skip.trx"
    p_allow, _ = run_with_error_fd(["--headless", "--test-dotnet", str(dll), "--test-filter", "SkippedCase", "--test-allow-skip", "--test-trx", str(trx_skip)])
    assert p_allow.returncode == 0, f"expected rc=0 with --test-allow-skip, got {p_allow.returncode}"
    skip_xml = ET.fromstring(trx_skip.read_text())
    assert skip_xml.find("t:ResultSummary", ns).attrib["outcome"] == "Completed"

    print("PASS 2B-3c test_dotnet: offscreen Vulkan + async ProcessFrame + ValueTask + inherited + TRX(6/6+ESC+allow-skip) + strict(0w) + fail-closed")


def main():
    if not BIN.is_file():
        sys.exit(f"missing editor binary: {BIN}")
    if QA_BASE.exists():
        make_tree_writable(QA_BASE)
        shutil.rmtree(QA_BASE)
    QA_BASE.mkdir(parents=True)

    verify_2b1()
    verify_2b2()
    verify_2b3_hermetic_and_hygiene()
    verify_2b3_virtual_input_mcp()
    verify_2b3_test_dotnet()
    print("PHASE2B_ALL_PASS")


if __name__ == "__main__":
    main()
