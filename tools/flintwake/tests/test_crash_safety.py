"""Two inherited Godot crash bugs, tested headless with a real C# project.

1. A C# field initializer that throws while the engine creates a node must not crash the game later.
2. A crash on a thread that runs C# must leave a backtrace, even though .NET gives it a 16 KiB signal stack.

See csharp_project.py for how to test another build. The crash cases crash on purpose, with core dumps kept to one byte.
Pass --basetemp to keep the 150 MB project off a RAM disk.
"""
from __future__ import annotations

import re
import resource
import subprocess

import pytest
from csharp_project import BINARY, build, isolated_env, scene, write_project

MAIN_CS = """
using Godot;
using System;
using System.Runtime.InteropServices;
using System.Threading.Tasks;

public partial class Main : Node
{
    [DllImport("libc")] private static extern IntPtr memset(IntPtr p, int c, nuint n);
    private string _mode = "";
    private int _frame;

    public override void _Ready() => _mode = OS.GetCmdlineUserArgs()[0];

    private static void Crash() => memset((IntPtr)16, 1, 64);

    public override void _Process(double delta)
    {
        _frame++;
        if (_mode.StartsWith("crash-"))
        {
            if (_frame != 5) return;
            GD.Print("CRASHING");
            if (_mode == "crash-main") Crash();
            else if (_mode == "crash-dotnet") Task.Run(Crash).Wait();
            else WorkerThreadPool.AddTask(Callable.From(Crash));
            return;
        }
        string[] parts = _mode.Split(':'); // "<scene>:<free|quit>"
        if (_frame == 5) AddChild(GD.Load<PackedScene>($"res://{parts[0]}.tscn").Instantiate());
        if (_frame == 10 && parts[1] == "free") GetChild(0).Free();
        if (_frame == 15 && parts[1] == "free")
            for (int i = 0; i < 3; i++) { GC.Collect(); GC.WaitForPendingFinalizers(); }
        if (_frame == 20) { GD.Print("SURVIVED"); GetTree().Quit(); }
    }
}
"""
NODE_CS = {
    "Healthy": "public partial class Healthy : Node3D { }",
    "FieldThrows": "public partial class FieldThrows : Node3D { private readonly int _x = Boom(); "
    'private static int Boom() => throw new System.InvalidOperationException("boom-field"); }',
    "BodyThrows": "public partial class BodyThrows : Node3D { "
    'public BodyThrows() { throw new System.InvalidOperationException("boom-body"); } }',
    "BodyDisposes": "public partial class BodyDisposes : Node3D { "
    'public BodyDisposes() { Dispose(); throw new System.InvalidOperationException("boom-disposed"); } }',
    "ResourceHolder": "public partial class ResourceHolder : Node3D { public override void _Ready() { "
    'for (int i = 0; i < 20; i++) GD.Load<CSharpScript>("res://BadResource.cs").New(); } }',
    "BadResource": "public partial class BadResource : Resource { private readonly int _x = Boom(); "
    'private static int Boom() => throw new System.InvalidOperationException("boom-resource"); }',
}
SCENES = ("Healthy", "FieldThrows", "BodyThrows", "BodyDisposes", "ResourceHolder")


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    work = tmp_path_factory.mktemp("crash_safety")
    env = isolated_env(work)
    game = work / "game"
    files = {"Main.cs": MAIN_CS, "Main.tscn": scene("Main", "Node")}
    files |= {f"{name}.cs": "using Godot;\n" + body + "\n" for name, body in NODE_CS.items()}
    files |= {f"{name}.tscn": scene(name, "Node3D") for name in SCENES}
    write_project(game, "CrashSafety", files)
    build(game, env)

    def run(mode: str):
        # A 1-byte limit stops Linux from handing a full core dump to systemd-coredump. A caller's lower limit stays.
        hard = resource.getrlimit(resource.RLIMIT_CORE)[1]
        limit = 0 if hard == 0 else 1
        done = subprocess.run(
            [str(BINARY), "--path", str(game), "--headless", "--audio-driver", "Dummy", "--fixed-fps", "60",
             "--quit-after", "400", "--", mode],
            env=env, capture_output=True, text=True, errors="replace", timeout=60,
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, (limit, limit)),
        )
        return done.returncode, done.stdout + done.stderr

    return run


@pytest.mark.parametrize("ending", ["free", "quit"])
@pytest.mark.parametrize("node, error", [
    ("Healthy", None), ("FieldThrows", "boom-field"), ("BodyThrows", "boom-body"),
    ("BodyDisposes", "boom-disposed"), ("ResourceHolder", "boom-resource"),
])
def test_failed_construction_does_not_crash_later(project, node, error, ending):
    # Whether freed memory is still readable varies, so one lucky run proves nothing.
    for attempt in range(5):
        code, log = project(f"{node}:{ending}")
        if error:
            assert error in log, f"attempt {attempt}: the constructor error was not reported\n{log}"
        assert "SURVIVED" in log, f"attempt {attempt}: died in play, exit {code}\n{log}"
        assert code == 0, f"attempt {attempt}: died at quit, exit {code}\n{log}"


@pytest.mark.parametrize("mode", ["crash-main", "crash-dotnet", "crash-engine"])
def test_crash_on_a_csharp_thread_leaves_a_backtrace(project, mode):
    code, log = project(mode)
    assert "CRASHING" in log and code != 0, f"the test did not crash, exit {code}\n{log}"
    assert re.search(r"^Crashed with SIGSEGV in .*Godot Engine v4", log, re.M), f"no signal or version, exit {code}\n{log}"
    frames = re.findall(r"^(\S+)\(.*\+(0x[0-9a-f]+)\)\s?\[0x[0-9a-f]+\]$", log, re.M)
    # libc's signal trampoline comes first and is always there. The deliberate fault, in libc's memset, must follow it.
    pairs = zip(frames, frames[1:])
    assert any("libc.so" in a[0] and "libc.so" in b[0] and a[1] != b[1] for a, b in pairs), f"crash location missing, exit {code}\n{log}"
