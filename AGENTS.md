# Flintwake Engine

Read `~/AGENTS.md`, `~/Projects/AGENTS.md`, and `~/Projects/game-dev/AGENTS.md` first.
Flintwake is an **MIT-licensed, agentic-native, AAA-capable fork of Godot 4.8-stable** (`upstream-4.8-stable` = `6b1d9928daae3867beddb1110a99468b4b09cf34`), hosted at `dlprentice/flintwake`.

## Prime Directives

1. **Zero AI Amnesia:** Keep stock Godot 4.x public scene/node/C# APIs 100% compatible. Engine upgrades are internal fixes or strictly additive namespaces/modules (`Flintwake.*`, `modules/agent_bridge`, opt-in `Apex` renderer).
2. **MIT Clean-Room Core:** Core repo (`Tier 0`) accepts **MIT / Apache-2.0 / BSD-3** source only. Never commit proprietary binaries (NVIDIA Streamline/NGX/NRD/RTXDI/RTXGI/RTXNTC, AMD FSR 4 binaries, Intel XeSS), GPL code (`forma`), or model weights. See [docs/flintwake/TECH_RADAR.md](docs/flintwake/TECH_RADAR.md).
3. **Slowness & Bloat Are Bugs:** Never hardcode fixed VRAM ceilings (e.g. 6 GiB lockouts). Target dynamic adaptive residency (~80–85% of live per-heap `VK_EXT_memory_budget`) scaling cleanly from 8 GB RTX 4060 Laptop up to 24 GB+ GPUs.
4. **Atomic, Proven Commits:** One focused commit per fix or feature; every fix requires a reproducible before/after entry in [docs/flintwake/PROOFS.md](docs/flintwake/PROOFS.md). Do not edit `short_name` or `status` in `version.py` (use `BUILD_NAME=flintwake`).
5. **Overlapping Dual-Council Workflow:** Gemini 4 Neon XHigh leads architecture/plumbing/integration; **GPT-6.3 Astra Max** (`codex exec`) actively co-authors 2D/3D/shaders/UI/UX/visual tooling and reviews code; **Claude Opus 5.5 XHigh** (`claude -p --model opus --effort xhigh`) audits systems/runtime/legal. Overlap both councils (normal + adversarial) on the **same** designs and diffs because each catches distinct bugs.
6. **Zero Upstream Friction & CI Guard:** `upstream` push is `DISABLED`. Never submit AI-written issues/PRs or Flintwake bugs to `godotengine/godot`. Keep GitHub Actions **disabled** / manual-only (`.github/workflows/flintwake-hygiene.yml` uses `workflow_dispatch` only — no upstream Godot CI fan-out on forks).

## Living Docs (Strict Anti-Bloat Caps)

Start every new thread or post-compaction session by reading `STATUS.md` first, then only what the active phase requires:

| File | Purpose | Hard Cap |
|---|---|---|
| [docs/flintwake/STATUS.md](docs/flintwake/STATUS.md) | Live phase, HEAD SHA, checklist, "Pick Up Here" | ≤ 100 lines |
| [docs/flintwake/PLAN.md](docs/flintwake/PLAN.md) | Canonical architecture, phases 0–4, hard exit gates | ≤ 220 lines |
| [docs/flintwake/PROOFS.md](docs/flintwake/PROOFS.md) | Reproducible before/after proofs per commit | Append table rows |
| [docs/flintwake/TECH_RADAR.md](docs/flintwake/TECH_RADAR.md) | Verified OSS radar & 4-tier license quarantine | ≤ 120 lines |

Never add narrative status logs, session diaries, or duplicate plans. Git commits + `PROOFS.md` hold history.

## Build & Verify (Linux)

- **Build wrapper (preferred):** `./tools/flintwake/build.sh [editor|template_release|template_release_profile|glue|assemblies|tests]` (uses `scons` or `uvx --from scons --with zstandard scons`, `use_llvm=yes`, `BUILD_NAME=flintwake`, temp dir in `/var/tmp/flintwake-build`).
- **Host policy:** Build & run GPU/Vulkan validation proofs on a local workstation GPU (`-j16` max to preserve desktop RAM). Use cloud/CI workers (e.g., Colab) for clean-build CI sweeps. Do **not** compile Godot C++ on low-RAM VMs (< 8 GiB RAM will OOM during linking; reserve them for headless tests).
- **GUI & isolation hygiene:** Always unset `DISPLAY` / `WAYLAND_DISPLAY` and render natively via `--display-driver offscreen --audio-driver Dummy` (`verify_phase0.sh` still uses `godot-offscreen --binary` — never double-lock `/var/tmp/godot-gpu.lock`). Hold `/var/tmp/godot-gpu.lock` (NVIDIA) or `/var/tmp/godot-igpu.lock` + `--gpu-index` (Intel) and verify `Using Device`. Isolate `XDG_CONFIG_HOME`/`XDG_DATA_HOME`/`XDG_CACHE_HOME` under `/var/tmp/flintwake-qa/`, pass `--export-templates-dir`, and isolate NuGet caches with exported `GodotSharp.dll` SHA-256 verification. Put scratch/artifacts in `local-data/` (with `.gdignore`) or `/var/tmp/flintwake-qa/`.
