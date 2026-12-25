"""One-command Flintwake C# Forward+ game scaffolder (`forge new-game <slug>`).

Scaffolds a ready-to-verify Flintwake C# Forward+ project in `< 15s`:
  - `project.godot`, `<Pascal>.csproj` pinned to the selected Flintwake feed (`net10.0`)
  - `global.json`, XML-escaped isolated `NuGet.Config` (`<clear />` + local feed + local cache)
  - `.gdignore`d `local-data/`, `scenes/main.tscn`, `src/Main.cs`
  - data-driven `cameras.json` 360-degree rig, engine-compatible `flintwake_gdtape` `replay_smoke.json`
  - shell-safe `--isolated-xdg` offscreen launcher & `verify.sh` (`--validate-shaders` +
    FD-locked direct-PID `--error-fd` + strict `scene_lint`)
"""
from __future__ import annotations

import json
import math
import os
import pathlib
import re
import shlex
import subprocess
import time
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from ..package_feed import check_editor_feed, feed_version
from .orchestrator import REPO_ROOT

DEFAULT_FLINTWAKE_GODOTSHARP_VERSION = "4.8.0.1-flintwake.4"
SCAFFOLD_MARKER = ".flintwake_scaffold_game"
_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{1,47}$")
_RESERVED_NAMESPACES = frozenset({
    "system", "godot", "godotsharp", "godotsharpeditor", "godottools", "godotplugins",
    "void", "class", "namespace", "object", "string", "int", "main", "microsoft",
})


def _is_regular_marker(path: pathlib.Path) -> bool:
    return path.exists() and not path.is_symlink() and path.is_file()


def _check_no_symlink_under(dest: pathlib.Path, rel_path: str | pathlib.Path) -> pathlib.Path:
    """Walk every component from `dest` down to `rel_path` rejecting symlinks."""
    rel = pathlib.Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"Invalid scaffold relative path: {rel_path!r}")
    cur = dest
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Refusing symlink inside scaffold destination: {cur}")
    return cur


def _write_scaffold_text(dest: pathlib.Path, rel_path: str, content: str, *, mode: int | None = None) -> pathlib.Path:
    target = _check_no_symlink_under(dest, rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    if mode is not None:
        os.chmod(target, mode)
    return target


def _slug_to_pascal(slug: str) -> str:
    parts = [p for p in re.split(r"[-_]+", slug) if p]
    out = "".join(p[:1].upper() + p[1:] for p in parts)
    if not out or not out[0].isalpha():
        return f"Game{out}"
    if out.lower() in _RESERVED_NAMESPACES:
        return f"{out}Game"
    return out


def find_local_nuget_feed(explicit: pathlib.Path | None = None) -> pathlib.Path:
    """An explicit selection is binding. Only auto-discover the current game release."""
    env_feed = os.environ.get("FLINTWAKE_NUGET_FEED", "").strip()
    if explicit is not None or env_feed:
        return (explicit if explicit is not None else pathlib.Path(env_feed)).resolve()
    release = pathlib.Path("release") / DEFAULT_FLINTWAKE_GODOTSHARP_VERSION / "local-data" / "nupkgs"
    candidates = [REPO_ROOT / release, REPO_ROOT / "local-data" / "nupkgs"]
    if len(REPO_ROOT.parents) > 1 and REPO_ROOT.parent.name == ".worktrees":
        candidates += [REPO_ROOT.parents[1] / release, REPO_ROOT.parents[1] / "local-data" / "nupkgs"]
    for cand in candidates:
        if cand.is_dir() and (cand / f"GodotSharp.{DEFAULT_FLINTWAKE_GODOTSHARP_VERSION}.nupkg").is_file():
            return cand.resolve()
    raise FileNotFoundError(
        f"Local Flintwake NuGet feed with GodotSharp.{DEFAULT_FLINTWAKE_GODOTSHARP_VERSION}.nupkg not found; "
        f"set FLINTWAKE_NUGET_FEED or pass --nuget-feed (checked {[str(c) for c in candidates]})"
    )


def _find_installed_dotnet_sdk() -> str:
    try:
        out = subprocess.check_output(["dotnet", "--list-sdks"], text=True, stderr=subprocess.DEVNULL, timeout=10)
        versions = [line.split()[0] for line in out.splitlines() if line.strip()]
        v10 = [v for v in versions if v.startswith("10.0.")]
        if v10:
            return sorted(v10)[-1]
        if versions:
            return sorted(versions)[-1]
    except Exception:
        pass
    return "10.0.403"


def _build_360_camera_rig(radius: float = 7.0, eye_height: float = 2.2) -> dict[str, Any]:
    poses = []
    for i in range(8):
        deg = i * 45
        rad = math.radians(deg)
        poses.append({
            "name": f"orbit_{deg:03d}",
            "pos": [round(math.sin(rad) * radius, 3), eye_height, round(math.cos(rad) * radius, 3)],
            "look_at": [0.0, 0.75, 0.0],
            "fov": 58.0,
        })
    poses.append({"name": "overview_high", "pos": [0.0, 9.0, 9.0], "look_at": [0.0, 0.0, 0.0], "fov": 54.0})
    poses.append({"name": "hero_closeup", "pos": [1.8, 1.4, 2.4], "look_at": [0.0, 0.75, 0.0], "fov": 45.0})
    return {"rig": "orbit_360_v1", "poses": poses}


def scaffold_new_game(
    slug: str,
    target_dir: pathlib.Path,
    *,
    nuget_feed: pathlib.Path | None = None,
    editor_bin: pathlib.Path | None = None,
    overwrite: bool = False,
    build_check: bool = False,
) -> dict[str, Any]:
    """Scaffold a ready-to-verify Flintwake C# Forward+ game project."""
    t0 = time.monotonic()
    if not _SLUG_RE.fullmatch(slug):
        raise ValueError(f"Invalid game slug {slug!r}; expected lowercase ^[a-z][a-z0-9_-]{{1,47}}$")
    if target_dir.is_symlink():
        raise ValueError(f"Refusing symlink target_dir: {target_dir}")
    dest = target_dir.resolve()
    existed_nonempty = dest.exists() and any(dest.iterdir())
    if existed_nonempty:
        if not overwrite or not _is_regular_marker(dest / SCAFFOLD_MARKER):
            raise FileExistsError(
                f"Target directory {dest} is non-empty (pass overwrite=True only on an existing scaffold with regular {SCAFFOLD_MARKER})"
            )

    if editor_bin and nuget_feed is None and not os.environ.get("FLINTWAKE_NUGET_FEED", "").strip():
        nuget_feed = editor_bin.resolve().parent / "GodotSharp/Tools/nupkgs"
    feed_dir = find_local_nuget_feed(nuget_feed)
    version = feed_version(feed_dir)
    sdk_ver = _find_installed_dotnet_sdk()
    pascal = _slug_to_pascal(slug)
    # The editor that came with the packages, so both carry the same version.
    bin_dir = feed_dir.parent.parent.parent if feed_dir.parent.name == "Tools" else feed_dir.parent.parent / "bin"
    program = editor_bin.resolve() if editor_bin else bin_dir / "godot.linuxbsd.editor.x86_64.llvm.mono"
    if editor_bin or program.is_file():
        check_editor_feed(program, feed_dir, version)
    bin_hint = str(program)
    bin_hint_sh = shlex.quote(bin_hint)
    feed_dir_xml = xml_escape(str(feed_dir), {'"': "&quot;", "'": "&apos;"})

    # Preflight EVERY generated target file and subdirectory for symlinks before the first write!
    for sub in (
        "scenes",
        "src",
        "scripts",
        "local-data",
        "local-data/xdg",
        "local-data/xdg/config",
        "local-data/xdg/data",
        "local-data/xdg/cache",
        "local-data/nuget-packages",
        "local-data/nuget-http-cache",
        "local-data/qa",
    ):
        _check_no_symlink_under(dest, sub)
    for rel_file in (
        "local-data/.gdignore",
        SCAFFOLD_MARKER,
        ".gitignore",
        "project.godot",
        f"{pascal}.csproj",
        "global.json",
        "NuGet.Config",
        "src/Main.cs",
        "scenes/main.tscn",
        "cameras.json",
        "replay_smoke.json",
        "scripts/launch_offscreen.sh",
        "verify.sh",
    ):
        _check_no_symlink_under(dest, rel_file)

    for sub in (
        "scenes",
        "src",
        "scripts",
        "local-data/xdg/config",
        "local-data/xdg/data",
        "local-data/xdg/cache",
        "local-data/nuget-packages",
        "local-data/nuget-http-cache",
        "local-data/qa",
    ):
        sub_p = _check_no_symlink_under(dest, sub)
        sub_p.mkdir(parents=True, exist_ok=True)
    if existed_nonempty and not _is_regular_marker(dest / SCAFFOLD_MARKER):
        raise FileExistsError(f"Scaffold marker vanished or became symlink before write: {dest}")
    _write_scaffold_text(dest, "local-data/.gdignore", "")
    _write_scaffold_text(dest, SCAFFOLD_MARKER, f"{slug}\n")
    _write_scaffold_text(dest, ".gitignore", "local-data/\n.godot/\nbin/\nobj/\n.mono/\n*.user\n")

    project_godot = f"""config_version=5

[application]
config/name="{pascal}"
run/main_scene="res://scenes/main.tscn"
config/features=PackedStringArray("4.8", "C#", "Forward Plus")

[display]
window/size/viewport_width=1280
window/size/viewport_height=720

[dotnet]
project/assembly_name="{pascal}"

[rendering]
renderer/rendering_method="forward_plus"
"""
    _write_scaffold_text(dest, "project.godot", project_godot)

    csproj = f"""<Project Sdk="Godot.NET.Sdk/{version}">
  <PropertyGroup>
    <TargetFramework>net10.0</TargetFramework>
    <EnableDynamicLoading>true</EnableDynamicLoading>
    <Nullable>enable</Nullable>
    <DisableImplicitGodotSharpReferences>true</DisableImplicitGodotSharpReferences>
    <RestorePackagesPath>$(MSBuildProjectDirectory)/local-data/nuget-packages</RestorePackagesPath>
  </PropertyGroup>
  <ItemGroup>
    <PackageReference Include="GodotSharp" Version="{version}" />
    <PackageReference Include="GodotSharpEditor" Version="{version}" Condition=" '$(Configuration)' == 'Debug' " />
  </ItemGroup>
</Project>
"""
    _write_scaffold_text(dest, f"{pascal}.csproj", csproj)

    global_json = {
        "sdk": {
            "version": sdk_ver,
            "rollForward": "latestMinor",
            "allowPrerelease": False,
        }
    }
    _write_scaffold_text(dest, "global.json", json.dumps(global_json, indent=2) + "\n")

    nuget_cfg = f"""<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <config>
    <add key="globalPackagesFolder" value="local-data/nuget-packages" />
  </config>
  <packageSources>
    <clear />
    <add key="flintwake-local" value="{feed_dir_xml}" />
  </packageSources>
  <packageSourceMapping>
    <packageSource key="flintwake-local">
      <package pattern="Godot.*" />
      <package pattern="GodotSharp*" />
    </packageSource>
  </packageSourceMapping>
</configuration>
"""
    _write_scaffold_text(dest, "NuGet.Config", nuget_cfg)

    main_cs = f"""using Godot;

namespace {pascal};

public partial class Main : Node3D
{{
    private MeshInstance3D? _hero;
    private double _elapsed;

    public override void _Ready()
    {{
        _hero = GetNodeOrNull<MeshInstance3D>("HeroMonolith");
        GD.Print("{pascal} ready (Flintwake Forward+ C#).");
    }}

    public override void _PhysicsProcess(double delta)
    {{
        _elapsed += delta;
        if (_hero is not null)
        {{
            _hero.Rotation = new Vector3(0f, (float)(_elapsed * 0.45), 0f);
        }}
    }}
}}
"""
    _write_scaffold_text(dest, "src/Main.cs", main_cs)

    main_tscn = """[gd_scene load_steps=7 format=3]

[ext_resource type="Script" path="res://src/Main.cs" id="1_main"]

[sub_resource type="ProceduralSkyMaterial" id="sky_mat"]
sky_top_color = Color(0.26, 0.38, 0.56, 1)
sky_horizon_color = Color(0.64, 0.70, 0.76, 1)

[sub_resource type="Sky" id="sky"]
sky_material = SubResource("sky_mat")

[sub_resource type="Environment" id="env"]
background_mode = 2
sky = SubResource("sky")
tonemap_mode = 3

[sub_resource type="PlaneMesh" id="ground_mesh"]
size = Vector2(16, 16)

[sub_resource type="BoxMesh" id="hero_mesh"]
size = Vector3(1.1, 1.5, 1.1)

[node name="Main" type="Node3D"]
script = ExtResource("1_main")

[node name="WorldEnvironment" type="WorldEnvironment" parent="."]
environment = SubResource("env")

[node name="Sun" type="DirectionalLight3D" parent="."]
transform = Transform3D(0.866, -0.25, 0.433, 0, 0.866, 0.5, -0.5, -0.433, 0.75, 0, 6, 0)
shadow_enabled = true

[node name="Ground" type="MeshInstance3D" parent="."]
mesh = SubResource("ground_mesh")

[node name="HeroMonolith" type="MeshInstance3D" parent="."]
transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0.76, 0)
mesh = SubResource("hero_mesh")

[node name="Camera3D" type="Camera3D" parent="."]
transform = Transform3D(1, 0, 0, 0, 0.94, 0.34, 0, -0.34, 0.94, 0, 2.5, 5.5)
current = true
fov = 58.0
"""
    _write_scaffold_text(dest, "scenes/main.tscn", main_tscn)

    _write_scaffold_text(dest, "cameras.json", json.dumps(_build_360_camera_rig(), indent=2) + "\n")

    # Exact Flintwake `flintwake_gdtape` v1 schema (modules/agent_bridge/agent_replay.cpp).
    # Stage via agent_journal `replay_tape` import path or place under `<journal>/tapes/smoke.gdtape`.
    replay_smoke = {
        "format": "flintwake_gdtape",
        "version": 1,
        "tape_id": f"{slug}_smoke",
        "scene_file_path": "res://scenes/main.tscn",
        "duration_steps": 10,
        "fixed_fps": 60,
        "physics_ticks_per_second": 60,
        "recorded_physics_steps": 10,
        "initial_window_size": [640, 360],
        "events": [],
    }
    _write_scaffold_text(dest, "replay_smoke.json", json.dumps(replay_smoke, indent=2) + "\n")

    launch_sh = """#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEFAULT_BIN=__BIN_HINT__
FLINTWAKE_BIN="${FLINTWAKE_BIN:-$DEFAULT_BIN}"
XDG_DIR="$ROOT/local-data/xdg"
for p in "$ROOT/local-data" "$XDG_DIR" "$XDG_DIR/config" "$XDG_DIR/data" "$XDG_DIR/cache"; do
  if [[ -L "$p" ]]; then
    echo "ERROR: refusing symlink runtime path: $p" >&2
    exit 1
  fi
done
mkdir -p "$XDG_DIR/config" "$XDG_DIR/data" "$XDG_DIR/cache"
chmod 700 "$XDG_DIR" "$XDG_DIR/config" "$XDG_DIR/data" "$XDG_DIR/cache"
unset DISPLAY WAYLAND_DISPLAY
GPU_LOCK="${FLINTWAKE_GPU_LOCK:-/var/tmp/godot-gpu.lock}"
# The card is shared: start when 1.5 GB of it and 4 GB of system memory are free. Only for a timing take it alone (flock 9, without -s).
until awk '$1 == "MemAvailable:" { exit $2 < 4194304 }' /proc/meminfo &&
  { nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits 2>/dev/null || true; } | awk 'NR == 1 { mb = $1 } END { exit mb != "" && mb < 1536 }'; do
  sleep 3
done
exec 8>"$GPU_LOCK.gate" 9>"$GPU_LOCK"
flock 8 # Whoever waits for the card holds the gate, so nobody overtakes.
flock -s 9
exec 8>&-
exec "$FLINTWAKE_BIN" \\
  --path "$ROOT" \\
  --display-driver offscreen \\
  --audio-driver Dummy \\
  --isolated-xdg "$XDG_DIR" \\
  "$@"
""".replace("__BIN_HINT__", bin_hint_sh)
    launch_path = _write_scaffold_text(dest, "scripts/launch_offscreen.sh", launch_sh, mode=0o755)

    verify_sh = """#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
DEFAULT_BIN=__BIN_HINT__
CSPROJ_NAME=__CSPROJ__
FLINTWAKE_BIN="${FLINTWAKE_BIN:-$DEFAULT_BIN}"
if [[ ! -x "$FLINTWAKE_BIN" ]]; then
  echo "ERROR: FLINTWAKE_BIN not executable: $FLINTWAKE_BIN" >&2
  exit 1
fi
XDG_DIR="$ROOT/local-data/xdg"
QA_DIR="$ROOT/local-data/qa"
export NUGET_PACKAGES="$ROOT/local-data/nuget-packages"
export NUGET_HTTP_CACHE_PATH="$ROOT/local-data/nuget-http-cache"
ERR_LOG="$QA_DIR/error_fd.jsonl"
for p in "$ROOT/local-data" "$XDG_DIR" "$XDG_DIR/config" "$XDG_DIR/data" "$XDG_DIR/cache" "$QA_DIR" "$NUGET_PACKAGES" "$NUGET_HTTP_CACHE_PATH" "$ERR_LOG"; do
  if [[ -L "$p" ]]; then
    echo "ERROR: refusing symlink runtime path: $p" >&2
    exit 1
  fi
done
mkdir -p "$XDG_DIR/config" "$XDG_DIR/data" "$XDG_DIR/cache" "$QA_DIR" "$NUGET_PACKAGES" "$NUGET_HTTP_CACHE_PATH"
chmod 700 "$XDG_DIR" "$XDG_DIR/config" "$XDG_DIR/data" "$XDG_DIR/cache" "$QA_DIR"
unset DISPLAY WAYLAND_DISPLAY
exec 7<"$QA_DIR"
flock 7 # One check of this game at a time: they share the build and the error log.

# 1. C# build (isolated local NuGet feed & cache).
export DOTNET_CLI_TELEMETRY_OPTOUT=1
dotnet build "$ROOT/$CSPROJ_NAME" --configfile "$ROOT/NuGet.Config" --nologo 7>&- # Its build servers stay; the turn must not.

# 2. Headless shader validation.
"$FLINTWAKE_BIN" --path "$ROOT" --headless --isolated-xdg "$XDG_DIR" --validate-shaders

# 3. Offscreen Forward+ smoke + --error-fd + live MCP step & strict scene_lint.
GPU_LOCK="${FLINTWAKE_GPU_LOCK:-/var/tmp/godot-gpu.lock}"
# The card is shared: start when 1.5 GB of it and 4 GB of system memory are free. Only for a timing take it alone (flock 9, without -s).
until awk '$1 == "MemAvailable:" { exit $2 < 4194304 }' /proc/meminfo &&
  { nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits 2>/dev/null || true; } | awk 'NR == 1 { mb = $1 } END { exit mb != "" && mb < 1536 }'; do
  sleep 3
done
exec 8>"$GPU_LOCK.gate" 9>"$GPU_LOCK"
flock 8 # Whoever waits for the card holds the gate, so nobody overtakes.
flock -s 9
exec 8>&-
if [[ -L "$ERR_LOG" ]]; then
  echo "ERROR: refusing symlink runtime artifact: $ERR_LOG" >&2
  exit 1
fi
if [[ -e "$ERR_LOG" ]]; then unlink -- "$ERR_LOG"; fi
exec 3>"$ERR_LOG"
# Linux pathname sockets cannot fit arbitrary project paths. Only the private
# socket is temporary, the diagnostic log stays in the project.
SOCK_DIR="$(mktemp -d /tmp/flintwake-verify.XXXXXXXX)"
SOCK="$SOCK_DIR/mcp.sock"
trap 'rmdir -- "$SOCK_DIR"' EXIT
"$FLINTWAKE_BIN" \\
  --path "$ROOT" \\
  --display-driver offscreen \\
  --audio-driver Dummy \\
  --isolated-xdg "$XDG_DIR" \\
  --sim-clock --fixed-fps 60 --resolution 640x360 \\
  --error-fd=3 --mcp-socket="$SOCK" --mcp-paused >/dev/null 2>&1 &
ENG_PID=$!
stop_engine_bounded() {
  local pid="$1"
  local max_wait="${2:-20}"
  if [[ -z "$pid" ]]; then return 0; fi
  kill -TERM "$pid" 2>/dev/null || true
  local ticks=$(( max_wait * 10 ))
  for _ in $(seq 1 "$ticks"); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.1
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -KILL "$pid" 2>/dev/null || true
  fi
  local rc=0
  wait "$pid" 2>/dev/null || rc=$?
  return "$rc"
}
cleanup() {
  if [[ -n "${ENG_PID:-}" ]]; then
    stop_engine_bounded "$ENG_PID" 3 || true
  fi
  if [[ -S "$SOCK" ]]; then unlink -- "$SOCK"; fi
  rmdir -- "$SOCK_DIR"
  exec 3>&- 2>/dev/null || true
  exec 9>&- 2>/dev/null || true
}
trap cleanup EXIT

python3 - "$SOCK" "$ENG_PID" <<'PY'
import json, os, pathlib, socket, sys, time
sock_path, pid = pathlib.Path(sys.argv[1]), int(sys.argv[2])
def _pid_dead(p):
    stat_file = pathlib.Path(f"/proc/{p}/stat")
    if stat_file.exists():
        try:
            txt = stat_file.read_text(encoding="utf-8", errors="replace")
            state = txt.rsplit(")", 1)[1].split()[0]
            return state in ("Z", "X", "x")
        except Exception:
            pass
    try:
        os.kill(p, 0)
        return False
    except ProcessLookupError:
        return True
deadline = time.monotonic() + 25.0
while time.monotonic() < deadline and not sock_path.exists():
    if _pid_dead(pid):
        raise SystemExit("ERROR: Flintwake exited before opening MCP socket")
    time.sleep(0.05)
if not sock_path.exists():
    raise SystemExit("ERROR: MCP socket did not open within 25s")
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(15.0)
s.connect(str(sock_path))
buf = b""
def rpc(obj):
    global buf
    s.sendall((json.dumps(obj) + "\\n").encode())
    if "id" not in obj:
        return {}
    while b"\\n" not in buf:
        chunk = s.recv(65536)
        if not chunk:
            raise SystemExit("ERROR: unexpected EOF from Flintwake MCP socket")
        buf += chunk
    line, buf = buf.split(b"\\n", 1)
    resp = json.loads(line.decode())
    if resp.get("id") != obj["id"]:
        raise SystemExit(f"ERROR: mismatched JSON-RPC id: {resp.get('id')} != {obj['id']}")
    if "error" in resp:
        raise SystemExit(f"ERROR: JSON-RPC error: {resp['error']}")
    return resp
def parse_tool_json(resp, label):
    res = resp.get("result")
    if not isinstance(res, dict) or res.get("isError"):
        raise SystemExit(f"ERROR: {label} failed: {resp}")
    content = res.get("content")
    if not isinstance(content, list) or not content or content[0].get("type") != "text":
        raise SystemExit(f"ERROR: {label} returned empty/non-text content: {resp}")
    payload = json.loads(content[0]["text"])
    if not isinstance(payload, dict):
        raise SystemExit(f"ERROR: {label} payload not an object")
    return payload
rpc({"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"scaffold-verify","version":"0.1"}}})
rpc({"jsonrpc":"2.0","method":"notifications/initialized","params":{}})
st = parse_tool_json(rpc({"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"step_frames","arguments":{"count":2}}}), "step_frames")
stepped = st.get("process_frames_stepped")
if isinstance(stepped, bool) or stepped != 2:
    raise SystemExit(f"ERROR: unexpected step_frames result: {st}")
lint = parse_tool_json(rpc({"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"scene_lint","arguments":{}}}), "scene_lint")
s.close()
if lint.get("geometry_lint_enabled") is not True:
    raise SystemExit(f"ERROR: scene_lint geometry disabled: {lint}")
if lint.get("budget_truncated") or lint.get("truncated"):
    raise SystemExit(f"ERROR: scene_lint truncated: {lint}")
if int(lint.get("invalid_triangles", 0) or 0) > 0:
    raise SystemExit(f"ERROR: invalid triangles: {lint}")
findings = lint.get("findings")
if not isinstance(findings, list):
    raise SystemExit(f"ERROR: scene_lint missing findings list: {lint}")
HARD_VETO_CODES = {"uv_missing", "uv_non_finite", "uv_degenerate", "uv_stretch", "mesh_clipping", "empty_mesh_instance", "degenerate_scale"}
bad = [
    f for f in findings
    if not isinstance(f, dict)
    or not f
    or not isinstance(f.get("code"), str) or not f["code"].strip()
    or not isinstance(f.get("severity"), str) or not f["severity"].strip()
    or f["severity"].strip().lower() in ("error", "provider_error")
    or f["code"].strip().lower() in HARD_VETO_CODES
]
if bad:
    raise SystemExit(f"ERROR: scene_lint hard veto findings: {bad}")
print("scene_lint OK")
PY

ENG_RC=0
stop_engine_bounded "$ENG_PID" 20 || ENG_RC=$?
ENG_PID=""
exec 3>&-
if [[ "$ENG_RC" -ne 0 ]]; then
  echo "ERROR: Flintwake exited with rc=$ENG_RC" >&2
  exit "$ENG_RC"
fi

# Keep FD-7 lock held through error-fd verification so concurrent runs never clobber ERR_LOG.
python3 - "$ERR_LOG" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
if not p.is_file():
    raise SystemExit("ERROR: missing error-fd log")
lines = [ln for ln in p.read_text().splitlines() if ln.strip()]
if not lines:
    raise SystemExit("ERROR: empty error-fd log")
recs = [json.loads(ln) for ln in lines]
errs = [r for r in recs if r.get("level") == "error" or r.get("type") in ("error", "shader", "script")]
if errs:
    print(f"ERROR: {len(errs)} error-fd records found", errs[:3], file=sys.stderr)
    raise SystemExit(1)
sum_idxs = [i for i, r in enumerate(recs) if r.get("type") == "run_summary"]
if len(sum_idxs) != 1 or sum_idxs[0] != len(recs) - 1:
    print(f"ERROR: invalid terminal run_summary ordering: {sum_idxs} / {len(recs)}", file=sys.stderr)
    raise SystemExit(1)
vk_hazards = [r for r in recs if r.get("type") == "vk_validation" and (r.get("severity") == "error" or r.get("is_sync_hazard"))]
if vk_hazards:
    print(f"ERROR: {len(vk_hazards)} Vulkan sync/validation errors found", vk_hazards[:3], file=sys.stderr)
    raise SystemExit(1)
sm = recs[sum_idxs[0]]
def _zero_int(d, k):
    v = d.get(k)
    return not isinstance(v, bool) and isinstance(v, int) and v == 0
if (
    sm.get("clean_shutdown") is not True
    or ("render_valid" in sm and sm["render_valid"] is not True)
    or not _zero_int(sm, "exit_code")
    or not _zero_int(sm, "errors")
    or not _zero_int(sm, "shader_errors")
    or not _zero_int(sm, "script_errors")
    or not _zero_int(sm, "dropped_errors")
    or not _zero_int(sm, "dropped_telemetry")
):
    print(f"ERROR: invalid terminal run_summary: {sm}", file=sys.stderr)
    raise SystemExit(1)
print(f"error-fd clean ({len(recs)} records)")
PY
trap - EXIT
cleanup
echo "SCAFFOLD_VERIFY_PASS"
""".replace("__BIN_HINT__", bin_hint_sh).replace("__CSPROJ__", shlex.quote(f"{pascal}.csproj"))
    verify_path = _write_scaffold_text(dest, "verify.sh", verify_sh, mode=0o755)

    build_result: dict[str, Any] | None = None
    if build_check:
        env = os.environ.copy()
        env["DOTNET_CLI_TELEMETRY_OPTOUT"] = "1"
        env["DOTNET_NOLOGO"] = "1"
        env["NUGET_PACKAGES"] = str(dest / "local-data" / "nuget-packages")
        env["NUGET_HTTP_CACHE_PATH"] = str(dest / "local-data" / "nuget-http-cache")
        r = subprocess.run(
            ["dotnet", "build", str(dest / f"{pascal}.csproj"), "--configfile", str(dest / "NuGet.Config"), "--nologo"],
            cwd=str(dest),
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        build_result = {
            "ok": r.returncode == 0,
            "returncode": r.returncode,
            "stdout_tail": r.stdout[-1200:],
            "stderr_tail": r.stderr[-1200:],
        }

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return {
        "ok": True if build_result is None else bool(build_result["ok"]),
        "slug": slug,
        "assembly_name": pascal,
        "project_dir": str(dest),
        "godot_sharp_version": version,
        "nuget_feed": str(feed_dir),
        "dotnet_sdk": sdk_ver,
        "elapsed_ms": elapsed_ms,
        "build_check": build_result,
    }
