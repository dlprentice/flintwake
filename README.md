<p align="center">
  <img src="docs/flintwake/assets/flintwake_hero.png" width="100%" alt="Flintwake Engine hero banner">
</p>

<h1 align="center">Flintwake Engine</h1>

<p align="center">
  <strong>Agentic-native, MIT-licensed, AAA-capable fork of Godot 4.8-stable</strong><br>
  Zero AI Amnesia &middot; True Offscreen Vulkan &middot; Deterministic Replay &middot; Clean-Room Core
</p>

<p align="center">
  <a href="LICENSE.txt"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/base-Godot%204.8--stable-478cbf.svg" alt="Godot 4.8-stable fork">
  <img src="https://img.shields.io/badge/API-Zero%20AI%20Amnesia-2ea44f.svg" alt="Zero AI Amnesia">
  <img src="https://img.shields.io/badge/Vulkan-1.4%20Linux%20%26%20Win11%20MSVC-f59e0b.svg" alt="Linux and Windows 11 Vulkan 1.4 verified">
</p>

---

**Flintwake Engine** keeps stock Godot 4.8-stable scene formats (`.tscn`/`.tres`), node APIs, and C# signatures 100% intact while adding a production-hardened, deterministic, headless Vulkan engineering loop built for both human developers and coding agents.

Every addition lives in internal engine fixes, strictly additive namespaces/modules (`modules/agent_bridge`), or opt-in rendering features—verified against exact upstream ClassDB hashes (`CORE=232671167`, `EDITOR=4127424438`).

## What Flintwake Adds (Strictly Additive, Zero Breaking API Changes)

| Capability | Summary |
|---|---|
| **Native Offscreen Vulkan** | `--display-driver offscreen --audio-driver Dummy` runs real Forward+/Vulkan rendering and Movie Maker with zero X11/Wayland/display server windows. |
| **23-Tool Agentic MCP + Baku Time Machine** | One C++ typed command registry drives CLI and Unix-socket JSON-RPC 2.0 MCP (`<= 23` tools, under 3,000 estimated tokens): `orbit_sweep` (incl. `SubViewport`), `asset_reload`, `visual_diff` (BSD-3 `NVlabs/flip`), 3D UV & mesh-clipping `scene_lint`, `render_inspect`, `render_pixel_probe`, `diag_viewports`, `replay_tape` (`.gdtape`), and Baku durable snapshots/rollback (`p50 = 74.6 ms` incremental loop on RTX 4060). |
| **Deterministic `SimClock` & `AudioCaptureTap`** | `--sim-clock --fixed-fps <N>` provides exact rational physics/audio sample accounting (`_ready()` at tick `0`) and the same random numbers in every run (`--random-seed <N>` for others); `--audio-driver Capture --audio-out=<wav>` records deterministic offline PCM WAVs without PipeWire or audio hardware (`OS.has_feature("flintwake_audio_capture")`). |
| **Structured Error Pipe & Shader Pre-Check** | `--error-fd=<N>` streams monotonic JSONL diagnostics + a terminal `run_summary` without polluting `stdout`; `--fail-on-error` exits with code 1 if an engine, script or shader error was recorded; headless `--validate-shaders [res://path]` validates `.gdshader` graphs and `#include` DAGs offline. |
| **Hermetic Isolation & Non-Blocking Headless** | `--no-write-project`, `--isolated-xdg <dir>`, `--export-templates-dir`, and headless `OS::alert` / IDE-server suppression keep CI and agent runs symlink-safe with zero writes to source checkouts or shared user caches. |
| **Dynamic `VK_EXT_memory_budget` Adaptive VRAM** | Per-heap dynamic residency targeting ~80–85% of live `heapBudget` (hysteresis, deferred-free accounting, OOM recovery, missing-extension fallback—no hardcoded 6 GiB lockouts), plus fail-closed `--gpu-validation=sync` and `--pso-telemetry`. |
| **MIT AMD FSR 3.1.4 Native GLSL** | Pure MIT native GLSL integration from `FidelityFX-SDK v1.1.4` plus the dynamic `FWUpscalerV1` Tier-1 upscaler loader interface (zero proprietary binaries committed). |
| **Opt-In `Apex` GPU-Driven Cluster-LOD** | Clean-room meshlet DAG renderer (`clusterlod.h`, MIT) built on hardened `RD::{buffer,texture}_get_data_async()`. Default-OFF (`FLIP = 0.0`); opt-in achieves `41.20x` draw-call and `3.77x` zero-estimation whole-route triangle reductions with `0` sync hazards on RTX 4060 & Intel ANV. *(Frozen / on-demand until adopted by a game milestone.)* |
| **C# Runtime & Finalizer Hardening** | Native `bindings_generator.cpp` `GC.KeepAlive` fix, pre-shutdown finalizer drain, `--lifetime=strict`, alias-safe `Array<T>`/`Dictionary<K,V>` `Dispose()`, synchronous scene-swap audio playback drain, and `LatestMinor` runtime config (each build brings the NuGet feed of its own version). |
| **Modular Tier-2 Offline Forge** | Pure Python stdlib CLI (`tools/flintwake/forge/`) with zero engine build prerequisite: swappable audio/visual/PBR adapters (incl. `Comfy-Tatami` OpenGL `+Y` normal pipeline & EXR `"R"` height), SQLite provenance memory, secret-redacting semantic diff linter, persistent Blender daemon, and `forge new-game` / `hunt-defects`. |

## Quick Start

### Zero AI Amnesia (Stock Godot 4.8 Compatibility)

Existing Godot 4.8 `.tscn`/`.tres` projects, GDScript, and C# codebases run unchanged on Flintwake. Stock export templates stay isolated: pass `--isolated-xdg` and `--export-templates-dir` when testing alongside an existing Godot 4.8 installation, and verify that stripped `template_release` exports keep `0/8` forbidden `agent_bridge` markers.

### Headless Offscreen Verification, Skills & Shader Lint

```bash
# The socket needs a folder that only you can open
run=$(mktemp -d /var/tmp/flintwake-run.XXXXXX)

# Unset DISPLAY/WAYLAND_DISPLAY for true headless Vulkan rendering
env -u DISPLAY -u WAYLAND_DISPLAY \
  ./bin/godot.linuxbsd.editor.x86_64.llvm.mono \
  --display-driver offscreen --audio-driver Dummy \
  --isolated-xdg "$run/xdg" --no-write-project \
  --sim-clock --fixed-fps 60 --error-fd=9 \
  --mcp-socket="$run/mcp.sock" --mcp-paused \
  --path /path/to/godot/project 9>"$run/errors.jsonl"

# Pre-validate all project shaders headlessly (exits 1 on error)
./bin/godot.linuxbsd.editor.x86_64.llvm.mono --quiet --validate-shaders --path /path/to/godot/project

# Regenerate live ClassDB + MCP tool skill files directly from the binary
./bin/godot.linuxbsd.editor.x86_64.llvm.mono --quiet --dump-skills docs/flintwake/skills

# Run repository hygiene, clean-room allowlist, MCP budget, skills freshness & rebase dry-run
python3 tools/flintwake/check_hygiene.py --require-binary
```

See [docs/flintwake/skills/SKILL.md](docs/flintwake/skills/SKILL.md) for the live auto-generated tool loop, CLI flags, and restore scope notes.

## Build From Source

> **Version & packaging stability:** Build with `BUILD_NAME=flintwake`. `version.py` intentionally keeps `short_name = "godot"` and `status = "stable"` so config directories, export templates, and `Godot.NET.Sdk` stay compatible.

### Linux (`x86_64`, LLVM/Clang + `mold`/`lld`, .NET 10)

```bash
# Builds editor (with doctests), stripped template_release, and profiled template_release_profile
./tools/flintwake/build.sh editor
./tools/flintwake/build.sh template_release
./tools/flintwake/build.sh template_release_profile

# Regenerate C# glue & pack isolated NuGet feed. Use a number that has never been released: one number, one build.
./tools/flintwake/build.sh glue
./tools/flintwake/build.sh assemblies local-data/nupkgs 4.8.0.1-flintwake.5-dev

# Run C++ doctest suite
./tools/flintwake/build.sh tests
```

Note: `build.sh` stores SCons temp files in `/var/tmp/flintwake-build` and defaults to `FLINTWAKE_JOBS=14`. Use `use_static_cpp=no` (already set for `editor` and `template_release_profile`) so `VK_LAYER_KHRONOS_validation` works cleanly with `--gpu-validation=sync`. Compiling C++ requires > 8 GiB RAM during linking.

### Windows 11 (`x86_64`, MSVC + Win11 SDK + .NET 10)

Verified with MSVC `19.44.35230`, Windows 11 SDK `10.0.26100.0`, and `.NET 10.0.405`:

```powershell
$env:BUILD_NAME = "flintwake"
scons platform=windows arch=x86_64 module_mono_enabled=yes debug_symbols=no target=editor tests=yes
.\bin\godot.windows.editor.x86_64.mono.exe --headless --generate-mono-glue .\modules\mono\glue
scons platform=windows arch=x86_64 module_mono_enabled=yes debug_symbols=no target=template_release production=yes
scons platform=windows arch=x86_64 module_mono_enabled=yes target=template_release production=yes release_profile=yes debug_symbols=yes disable_path_overrides=no extra_suffix=profile object_prefix=profile_

# Build isolated Flintwake C# NuGet feed
python modules\mono\build_scripts\build_assemblies.py `
  --godot-output-dir=bin --godot-platform=windows `
  --push-nupkgs-local=local-data\nupkgs --precision=single `
  --package-version=4.8.0.1-flintwake.5-dev
```

### Offline Forge (Zero Engine Build Prerequisite)

```bash
# Run offline zero-API-key, zero-GPU Forge verification suite
./tools/flintwake/verify_phase3.sh offline

# CLI entrypoint (pure Python stdlib)
python3 -m tools.flintwake.forge --help
```

Set `FLINTWAKE_ELEVENLABS_KEY_FILE` (or provide the key under `${XDG_CONFIG_HOME:-~/.config}/flintwake/elevenlabs-api-key`) when enabling the optional live ElevenLabs audio adapter.

## Verification Scope & Honest Limitations

- **Verified GPUs & Platforms:** Linux `x86_64` (**NVIDIA RTX 4060 Laptop**, **Intel ANV / Raptor Lake-U**, **`llvmpipe`**) and Windows 11 `x86_64` MSVC (**Intel Raptor Lake-U Vulkan `1.4.323`**). **AMD RADV** is not locally present or tested.
- **Frozen / On-Demand Features:** `Apex` cluster-LOD renderer, `director.py` live Director sidecar, `kimodo.cpp`, and `Steam Audio` (optional Tier-1 GDExtension) are frozen on-demand until adopted by a game milestone.
- **Restore Scope:** `snapshot_restore` and `replay_tape rewind` reload via stock `PackedScene`; non-unit mass/inertia recalculation, `_integrate_forces`, contact-monitor callbacks, newly-asleep residual velocity, and unstepped bodies may diverge starting on tick 1.

## Documentation Map

| Document | Contents |
|---|---|
| [docs/flintwake/PLAN.md](docs/flintwake/PLAN.md) | Canonical architecture, 4-tier clean-room license quarantine, Phases 0–4 roadmap & exit gates |
| [docs/flintwake/STATUS.md](docs/flintwake/STATUS.md) | Live status, completed checklists, active watchlist & platform verification summary |
| [docs/flintwake/PROOFS.md](docs/flintwake/PROOFS.md) | Reproducible before/after proofs, binary SHA-256s, syncval/FLIP/WAV/MSVC verification ledger |
| [docs/flintwake/TECH_RADAR.md](docs/flintwake/TECH_RADAR.md) | Verified OSS/research radar and Tier 0–3 license quarantine matrix |
| [docs/flintwake/skills/SKILL.md](docs/flintwake/skills/SKILL.md) | Auto-generated agent skill generated from `--dump-skills` |
| [docs/flintwake/assets/PROVENANCE.md](docs/flintwake/assets/PROVENANCE.md) | Hero banner provenance, dimensions, SHA-256 & MIT rights |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Flintwake contribution rules, MIT clean-room policy & Zero AI Amnesia |

## License & Attribution

Flintwake Engine is distributed under the **[MIT License](LICENSE.txt)** as a derivative of **Godot Engine `4.8-stable`** (`upstream-4.8-stable` = `6b1d9928daae3867beddb1110a99468b4b09cf34`). All upstream Godot copyright notices and third-party open-source attributions are preserved in **[LICENSE.txt](LICENSE.txt)**, **[COPYRIGHT.txt](COPYRIGHT.txt)**, and **[AUTHORS.md](AUTHORS.md)**.

No proprietary SDK binaries, GPL code, or model weights are statically linked or committed into Tier-0 core. See [docs/flintwake/TECH_RADAR.md](docs/flintwake/TECH_RADAR.md) for the full clean-room quarantine rules.
