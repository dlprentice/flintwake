---
name: flintwake-engine
description: Auto-generated Flintwake Engine agentic core skill (offscreen Vulkan, SimClock, --isolated-xdg, structured --error-fd, Unix-socket MCP, orbit_sweep, asset_reload, Baku rollback, replay_tape Time Machine, render_inspect GPU/pass inspector, --validate-shaders CLI, 3D UV/clipping lint, and NVlabs FLIP visual_diff). Regenerate with `--dump-skills <dir>`.
---

# Flintwake Engine - Live Agent Skill

> **Auto-generated from live binary introspection** (`--dump-skills`). Do not hand-edit; regenerate from the compiled Flintwake binary.

## Live Engine Identity

- **Build:** `4.8.stable.mono.flintwake` (`target=editor`)
- **Live ClassDB API Hashes:** `CORE=232671167`, `EDITOR=4127424438`
- **Live ClassDB Inventory:** `1086` classes (`289` `Node`, `124` `Node3D`, `431` `Resource`)
- **MCP Tool Catalog:** `23/23` tools (`~2998/3000` est. tokens, `10490` bytes, schema SHA-256 `f475526cef83d4e7`)

## Flintwake Headless & Agentic CLI Flags

| Flag | Purpose |
|---|---|
| `--display-driver offscreen --audio-driver Dummy` | True headless Vulkan/Forward+ GPU rendering & Movie Maker with zero X11/Wayland/Hyprland windows. |
| `--sim-clock --fixed-fps <N>` | Deterministic simulation clock (`_ready()` at tick 0) with exact rational physics & audio sample accounting, and the same random numbers in every run (`--random-seed <N>` for others). |
| `--error-fd=<N>` | Streams structured JSONL engine/script errors, warnings, and backtraces to inherited FD `N` without polluting `stdout`. |
| `--fail-on-error` | Exits with code 1 if any engine, script or shader error was recorded (warnings don't count) and the project didn't set an exit code itself. |
| `--gpu <name>` | Uses the GPU whose name contains this text (`nvidia`, `llvmpipe`) and refuses to start without it, instead of drawing on another card. |
| `--isolated-xdg <dir>` | Isolates user config/data/cache dirs under `<dir>/{config,data,cache}` before engine initialization (zero collisions on `~/.cache/godot`; on Windows maps `APPDATA=config`, `LOCALAPPDATA=cache`, keeping `data/` for layout symmetry). |
| `--mcp-socket=<path> [--mcp-paused]` | Starts the Unix-domain JSON-RPC 2.0 MCP bridge (`0600`, same-UID peer auth). `--mcp-paused` gates stepping to `step_frames`/`capture_frame`/`render_pixel_probe`/`render_inspect` and enables step-aligned `replay_tape`. |
| `--agent-journal=<dir>` | Durable Baku transaction journal, scene snapshots, and confined PNG capture directory (`0700`). |
| `--dump-mcp-schema` | Prints the exact live `tools/list` JSON schema to `stdout` and exits (works with `--quiet`). |
| `--dump-skills <dir>` | Regenerates `SKILL.md`, `tools_reference.md`, and `classdb_summary.json` from live `ClassDB` + command registry. |
| `--validate-shaders [res://path]` | Headless check of `.gdshader` files and of shaders inside `.tscn`/`.tres` files, for the running renderer (streams JSONL `shader_validation` to `--error-fd`, JSON summary to `stdout`, exits 1 on failure). |
| `--extra-gpu-memory-tracking` / `--gpu-profile` | Live Vulkan memory tracking (`editor` & `template_release_profile`) and per-pass GPU timing (all builds). |

## Start Here

- **Working on the look of a game:** `tools/flintwake/look.py` keeps the game waiting at one moment, shows a changed shader, texture or model beside the old one within seconds, and names the node and shader behind a pixel. It runs no snapshot, `visual_diff` or `scene_lint`; ask for those with `look.py say` (guide: `docs/flintwake/LOOK.md`).
- **Judging a film of a game:** `tools/flintwake/review.py` measures flashing, repeated pictures, gaps and loudness, and prepares film and sound so that a model really sees and hears them (`docs/flintwake/REVIEW.md`).
- **Models, materials and light:** `docs/flintwake/MODELS_AND_MATERIALS.md` and `docs/flintwake/LIGHTING.md`, with worked examples.
- **A graphics card shared with other agents:** take turns as your project's guide says, build and import before your turn, and check that the log line `Using Device` names the card you meant.

## Recommended Deterministic Agent Loop (<500 ms Warm)

1. Launch offscreen with `--display-driver offscreen --audio-driver Dummy --resolution 640x360 --mcp-socket=<sock> --mcp-paused --agent-journal=<dir>` (unset `DISPLAY` and `WAYLAND_DISPLAY`).
2. Settle initial shaders (`step_frames`), record baseline with `snapshot_create` and `capture_frame(step=1, save_png=false)`.
3. Apply edits (`node_set` / `node_create` / `node_delete` / `asset_reload`), step & render (`capture_frame(step=1, save_png=false)` or `orbit_sweep`).
4. Validate objectively in-engine: `visual_diff(ref=cap_a, test=cap_b)` (NVlabs LDR-FLIP), `render_inspect(debug_draw=..., profile=true)` (draw calls, GPU/CPU pass timings, environment & lights), `scene_lint` (structural + 3D UV stretch + mesh clipping), and `errors_tail`.
5. Replay & compare with `replay_tape` (`bookmark` -> `record_start` -> `input_inject` -> `record_stop` -> `save` `.gdtape` -> edit scene/shaders -> `rewind` -> `play`), or keep/revert via `scene_save` / `snapshot_restore`.
   - If another writer changed the scene, use `scene_save` with a **new path** and compare the files before merging. `force=true` can overwrite their changes or discard edits that cannot be saved.
   - After a shader change, check `render_valid` on both the reload and the next capture. Repair every rejected shader and render again before comparing pictures. After `scene_load`, `snapshot_restore` or a rewind it doesn't see broken shaders of autoloads: look at `errors_tail` from the start of the game.
   - `scene_save` names what a file doesn't get, except for two cases to check yourself: shared parts of a scene that a script changes after `scene_load` are saved as edits, and what a setter writes into a resource with a file of its own is saved nowhere.
   - _Restore scope:_ `snapshot_restore` restores storage properties and post-step `RigidBody` transforms/velocities; `replay_tape` `rewind` additionally restores input baselines and `SimClock` physics phase. Because restores reload via stock `PackedScene`, non-unit mass/inertia recalculation, `_integrate_forces`, contact-monitor callbacks, newly-asleep residual velocity, and bodies added before their first physics tick may diverge from the recording starting on tick 1.

## Companion Reference Files

- [tools_reference.md](tools_reference.md) - Auto-generated exact schema for all MCP tools and Variant coercion rules.
- [classdb_summary.json](classdb_summary.json) - Live machine-readable `ClassDB` hashes, counts, and key 3D/server class summaries.
