# Flintwake Engine: agent guide

Flintwake is an MIT-licensed fork of Godot 4.8-stable (tag `upstream-4.8-stable`), built for work by agents and for
demanding games. Read any ancestor `AGENTS.md` files above this Git root first.
[STATUS.md](docs/flintwake/STATUS.md) says which version is current, what is next and what is open. On `main`
it describes the published version; for current work read it on the newest `flintwake.*` branch.

## Rules

1. **Stock Godot stays compatible.** Existing 4.x scene formats, node APIs and C# signatures keep working. Inside that
   promise, change whatever is needed, the core included, and fix a fault where its cause is. New features go into
   `Flintwake.*`, a module of their own or behind an option. Keep core changes small, so that later Godot versions can
   still be merged.
2. **Clean licences.** Only MIT, Apache-2.0 and BSD-3 source enters this repository. Never commit proprietary binaries
   (NVIDIA Streamline/NGX/NRD/RTXDI/RTXGI/RTXNTC, AMD FSR 4, Intel XeSS), GPL code or model weights. Details:
   [TECH_RADAR.md](docs/flintwake/TECH_RADAR.md).
3. **Slowness and bloat are bugs.** No fixed ceiling for graphics memory: follow the live budget of each heap
   (`VK_EXT_memory_budget`, about 80 to 85 % of it), from 8 GB cards upwards.
4. **One fix or feature per commit, with proof.** A fix comes with a test that fails without it. The commit message says
   what failed before and what passes now; [PROOFS.md](docs/flintwake/PROOFS.md) gets one short row (fault, test,
   result). A fix without a failing test waits on an `unproven/` branch.
5. **Review.** At most one round per change; for a small fix its test is enough. Risky changes (memory, threads,
   rendering core, C# glue) and a version that games will use get two independent reviewers on the same diff, one of
   them trying to break it. A further round only after fixing a blocking fault.
6. **Releases.** One number, one build: a version number is never built twice, and a finished build is read-only.
   Nothing is published without the owner's approval.
7. **Upstream and CI.** Pushing to `upstream` stays disabled. Never send AI-written issues or pull requests, or
   Flintwake's own bugs, to `godotengine/godot`. GitHub Actions stay off; the one workflow starts only by hand.
8. **Names.** Build with `BUILD_NAME=flintwake`. Don't edit `short_name` or `status` in `version.py`: configuration
   folders, export templates and the .NET SDK depend on them.

## Documents

Open these when the task touches them: [PLAN.md](docs/flintwake/PLAN.md) (architecture and licence tiers),
[TECH_RADAR.md](docs/flintwake/TECH_RADAR.md) (outside code and tools), [PROOFS.md](docs/flintwake/PROOFS.md) (what was
proven, and how). Keep STATUS.md short enough to read at every start; finished work moves out of it, because Git and
PROOFS.md keep it. No diaries and no second plan. `python3 tools/flintwake/check_hygiene.py` checks licences, names and
document lengths.

## Build and run (Linux)

- **Build:** `./tools/flintwake/build.sh [editor|template_release|template_release_profile|glue|assemblies|tests]`, on a
  workstation or a cloud machine. Use at most 16 jobs on a desktop that someone is using (`FLINTWAKE_JOBS`). Linking runs
  out of memory on machines with less than 8 GiB; those are fine for headless tests.
- **No windows:** unset `DISPLAY` and `WAYLAND_DISPLAY`. Draw with `--display-driver offscreen --audio-driver Dummy`; use
  `--headless` when no picture is needed.
- **Graphics card:** share it. Draw under `flock -s /var/tmp/godot-gpu.lock` while at least 1.5 GB of graphics memory (`nvidia-smi`) and
  4 GB of system memory are free. Only timings take the lock alone (`FLINTWAKE_TEST_ALONE=1`), at an hour agreed with the others. Set
  `VK_DRIVER_FILES` to the NVIDIA driver and check the `Using Device` line. The suites skip an Intel chip and say so, unless `FLINTWAKE_TEST_INTEL=1` allows it.
- **Keep builds apart:** give every run its own profile (`--isolated-xdg <dir>`) and its own NuGet cache
  (`NUGET_PACKAGES`), and pass `--export-templates-dir`. Never replace shared stock Godot templates. An export takes
  `GodotSharp.dll` from the pinned package, so a game can ship old C# code unnoticed. The
  `check_game.py` beside each finished build compares the checksum of an export with that build.
- **Scratch:** `/var/tmp/flintwake-qa/`, or the ignored `local-data/` (with a `.gdignore`).
