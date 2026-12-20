---
name: flintwake-engine
description: Auto-generated Flintwake Engine agentic core skill (offscreen Vulkan, SimClock, --isolated-xdg, structured --error-fd, Unix-socket MCP, orbit_sweep, asset_reload, Baku rollback, replay_tape Time Machine, render_inspect GPU/pass inspector, --validate-shaders CLI, 3D UV/clipping lint, and NVlabs FLIP visual_diff). Regenerate with `--dump-skills <dir>`.
---

# Flintwake Engine - Live Agent Skill

> **Auto-generated from live binary introspection** (`--dump-skills`). Do not hand-edit; regenerate from the compiled Flintwake binary.

## Live Engine Identity

- **Build:** `4.8.stable.mono.flintwake` (`target=editor`)
- **Live ClassDB API Hashes:** `CORE=3328341454`, `EDITOR=4127424438`
- **Live ClassDB Inventory:** `1086` classes (`289` `Node`, `124` `Node3D`, `431` `Resource`)
- **MCP Tool Catalog:** `23/23` tools (`~2976/3000` est. tokens, `10416` bytes, schema SHA-256 `56181780980d93c3`)

## Flintwake Headless & Agentic CLI Flags

| Flag | Purpose |
|---|---|
| `--display-driver offscreen --audio-driver Dummy` | True headless Vulkan/Forward+ GPU rendering & Movie Maker with zero X11/Wayland/Hyprland windows. |
| `--sim-clock --fixed-fps <N>` | Deterministic simulation clock (`_ready()` at tick 0) with exact rational physics & audio sample accounting. |
| `--error-fd=<N>` | Streams structured JSONL engine/script errors, warnings, and backtraces to inherited FD `N` without polluting `stdout`. |
| `--isolated-xdg <dir>` | Isolates user config/data/cache dirs under `<dir>/{config,data,cache}` before engine initialization (zero collisions on `~/.cache/godot`; on Windows maps `APPDATA=config`, `LOCALAPPDATA=cache`, keeping `data/` for layout symmetry). |
| `--mcp-socket=<path> [--mcp-paused]` | Starts the Unix-domain JSON-RPC 2.0 MCP bridge (`0600`, same-UID peer auth). `--mcp-paused` gates stepping to `step_frames`/`capture_frame`/`render_pixel_probe`/`render_inspect` and enables step-aligned `replay_tape`. |
| `--agent-journal=<dir>` | Durable Baku transaction journal, scene snapshots, and confined PNG capture directory (`0700`). |
| `--dump-mcp-schema` | Prints the exact live `tools/list` JSON schema to `stdout` and exits (works with `--quiet`). |
| `--dump-skills <dir>` | Regenerates `SKILL.md`, `tools_reference.md`, and `classdb_summary.json` from live `ClassDB` + command registry. |
| `--validate-shaders [res://path]` | Headless `.gdshader` pre-validation (streams JSONL `shader_validation` to `--error-fd`, JSON summary to `stdout`, exits 1 on failure). |
| `--extra-gpu-memory-tracking` / `--gpu-profile` | Live Vulkan memory tracking (`editor` & `template_release_profile`) and per-pass GPU timing (all builds). |

## Recommended Deterministic Agent Loop (<500 ms Warm)

1. Launch offscreen with `--display-driver offscreen --audio-driver Dummy --resolution 640x360 --mcp-socket=<sock> --mcp-paused --agent-journal=<dir>` (unset `DISPLAY` and `WAYLAND_DISPLAY`).
2. Settle initial shaders (`step_frames`), record baseline with `snapshot_create` and `capture_frame(step=1, save_png=false)`.
3. Apply edits (`node_set` / `node_create` / `node_delete` / `asset_reload`), step & render (`capture_frame(step=1, save_png=false)` or `orbit_sweep`).
4. Validate objectively in-engine: `visual_diff(ref=cap_a, test=cap_b)` (NVlabs LDR-FLIP), `render_inspect(debug_draw=..., profile=true)` (draw calls, GPU/CPU pass timings, environment & lights), `scene_lint` (structural + 3D UV stretch + mesh clipping), and `errors_tail`.
5. Replay & compare with `replay_tape` (`bookmark` -> `record_start` -> `input_inject` -> `record_stop` -> `save` `.gdtape` -> edit scene/shaders -> `rewind` -> `play`), or keep/revert via `scene_save(force=true)` / `snapshot_restore`.
   - _Restore scope:_ `snapshot_restore` restores storage properties and post-step `RigidBody` transforms/velocities; `replay_tape` `rewind` additionally restores input baselines and `SimClock` physics phase. Because restores reload via stock `PackedScene`, non-unit mass/inertia recalculation, `_integrate_forces`, contact-monitor callbacks, newly-asleep residual velocity, and bodies added before their first physics tick may diverge from the recording starting on tick 1.

## Companion Reference Files

- [tools_reference.md](tools_reference.md) - Auto-generated exact schema for all MCP tools and Variant coercion rules.
- [classdb_summary.json](classdb_summary.json) - Live machine-readable `ClassDB` hashes, counts, and key 3D/server class summaries.
