# Flintwake Engine — Canonical Living Plan

> **Identity:** `Flintwake Engine` (`BUILD_NAME=flintwake`) · **License:** MIT (upstream Godot attribution preserved) · **Repo:** `dlprentice/flintwake` · **Base:** `upstream-4.8-stable` (`6b1d9928d`).
> **Mission:** Transform Godot 4.8-stable into an **agentic-native, AAA-capable** engine with zero stock-API amnesia, Vulkan-validated rendering, dynamic VRAM residency, and deterministic edit→capture→console→rollback loops.

---

## 1. Non-Negotiable Architecture Rules

1. **Zero AI Amnesia:** Never break stock Godot 4.x scene formats (`.tscn`/`.tres`), node APIs, or C# signatures. All new capabilities live in engine internals, additive `Flintwake.*` APIs, or optional modules/plugins.
2. **4-Tier Clean-Room License Quarantine:**
   - **Tier 0 (Static Core — MIT / Apache-2.0 / BSD-3):** Core engine, Forward+ fixes, `meshoptimizer`, `JoltPhysics`, `vk_lod_clusters`, AMD FSR 3.1.4 MIT native GLSL (`FidelityFX-SDK v1.1.4`), `NVIDIA-RTX/godot` MIT glue (no bundled binaries), `RTXMU`, `NVlabs/flip`.
   - **Tier 1 (Optional Dynamic Plugins / Separate Repo):** `Steam Audio` (Apache-2.0, built without Intel IPP), `kimodo.cpp` / `motion-bricks.cpp` / `godot-kimodo` (Apache-2.0 code; user-downloaded SOMA/G1 weights only under NVIDIA Open Model License — never committed), proprietary upscalers/denoisers via dynamic runtime loaders (NVIDIA NGX Vulkan on Linux / Streamline on Windows, AMD FSR 4 binaries, Intel XeSS 2).
   - **Tier 2 (Offline Forge — Modular Provider Adapters, Separate Process):** Everything is swappable behind clean provider interfaces; never a build prerequisite. Defaults: **ElevenLabs** (default voice/SFX/music provider), **Nano Banana 3** (`agy` 1K free / `gemini-api` >1K, RGBA masks, layers, editable SVGs, validated normal/depth maps), **GPT-6.3 Astra Max** (active 2D/3D/UI/UX hybrid writer). Optional swappable adapters: `gemini-decision-2` (async advisory QA & diff semantic-lint hook on >15-line edits; local FLIP + UV/clipping lint always vetoes), `gemini-embedding-2` (SQLite asset memory beside `*.provenance.json`, storing `model_id` + dims), `lyria-4` (GA optional stem-editing music adapter), `gemini-3.8-flash-tts` (optional TTS adapter), `GameFactory-3A`, `UniRig`, `forma` (GPL-3.0 external CLI emitting GLB only — never link or copy its `SKILL.md`), and optional `google-antigravity` SDK daemon + `gemini-live-duplex-1` / `gemini-live-1` Director sidecar connecting via Phase 1's socket. Workers emit assets + `*.provenance.json` sidecars (never clobbering `.import`).
   - **Tier 3 (Banned / Quarantined):** `OpenDLSS-NR` (requires extracted DLSS 5 weights), `SmartImposter` (unlicensed), `HY-Motion-1.0` (territory/MAU limits), `AniGen` (non-commercial `CUBVH`).
3. **Dynamic Adaptive VRAM Residency (No Hardcoded 6 GB Lockout):**
   - Query live per-heap `VK_EXT_memory_budget` (`heapBudget` & `heapUsage`, targeting ~80–85% of `heapBudget` with hysteresis, deferred-free accounting, transient peak headroom, allocation-failure recovery, and missing-extension fallback).
   - On an 8 GB RTX 4060 Laptop GPU this naturally stabilizes around ~6.2–6.8 GB without desktop contention; on 16/24 GB+ GPUs it scales automatically. Expose a user/project Quality Scale override while keeping OOM recovery active.
4. **Branding & Packaging Stability:**
   - Use `BUILD_NAME=flintwake`. Do **not** alter `short_name` or `status` in `version.py` during Phases 0–1 (avoids breaking config dirs, export templates, and `Godot.NET.Sdk`).
   - Ship patched C# assemblies to a local/private NuGet feed preserving upstream package IDs (`Godot.NET.Sdk`, `GodotSharp`, `GodotSharpEditor`, `Godot.SourceGenerators`) with distinct semver suffix (`4.8.0.1-flintwake.N`).
5. **Upstream Rebase Hygiene:**
   - Keep fork diffs in isolated, clean commits (`00-fixes`, `10-agentic`, `20-rendering`, `30-apex`).
   - Run automated rebase dry-runs against moving `upstream/4.8` nightly and `upstream/master` weekly (via local/Colab script, not private GitHub Actions minutes).

---

## 2. Two Technical Pillars

### Pillar A — Agentic-Native Core (The Real Differentiator)
Inspired by Spawn (`Lume`/`Mantle`/`Savi`), SpawnForge, Baku, Vork, and 67js:
- **True Headless GPU (`DisplayServerOffscreen`):** Offscreen Vulkan/RD rendering without a Hyprland/X11 window or `--headless` `--write-movie` crash.
- **Deterministic `SimClock`:** Fixed-step simulation + frame-exact video/audio capture with cumulative rational audio sample accounting (zero audio/video drift).
- **Structured Error Pipe (`--error-fd=N`):** Validated via `fcntl(F_GETFD)`, streaming JSONL errors/warnings/asserts directly to the calling harness without polluting `stdout`.
- **Single Typed Command Registry → CLI + Unix-Socket MCP (`modules/agent_bridge`):**
  - One C++ command registry drives CLI, editor actions, and `--mcp-socket` (Unix socket default so `print()` never corrupts JSON-RPC stdio).
  - **Hard Context Budget:** **≤ 23 MCP tools capped at ≤ 3,000 total schema tokens (CI-enforced)** so agent context stays razor-sharp.
  - **Baku Safety Layer:** Durable engine transaction journal (works offscreen without `EditorUndoRedoManager`), exact scene snapshots/rollback, automated 3D clipping/intersection/UV-stretch linter, and FLIP visual diffs (`NVlabs/flip` — hard veto on unintended regressions, Baku rollback `0.0`, and protected invariants; advisory change maps + A/A controls for intentional artistic edits).
- **Zero-Drift Live Skills (`--dump-skills`):** Generate `SKILL.md` / tool references directly from live ClassDB + command registry + version SHA; verify freshness in CI.

### Pillar B — Dual-Tier AAA Rendering
- **Track A (Surgical Forward+ — Immediate Shipping Value):**
  - Fix upstream Forward+ bugs (TAA `prev_velocity` format + `internal_size` copy, Reverse-Z nearest depth, `pos_group_top_left` underflow/shift, OOB disocclusion read, directional soft-shadow Vogel center tap).
  - Add Vulkan sync validation (`VK_LAYER_KHRONOS_validation` + synchronization2 checks) to catch RTX-tolerant missing barriers that fail on Mesa Intel ANV / `llvmpipe` (AMD RADV not locally present/tested), plus per-pipeline compile telemetry on `--error-fd`.
  - Add Dynamic Adaptive VRAM Residency (`VK_EXT_memory_budget`) + `template_release_profile` build target (Release speed with live GPU/frame telemetry).
  - Integrate MIT AMD FSR 3.1.4 native GLSL (`FidelityFX-SDK v1.1.4`) + dynamic Tier-1 upscaler loader interface (NVIDIA NGX Vulkan on Linux / Streamline on Windows, FSR 4, XeSS 2).
  - Production C# / audio / export / render-control hardening (blind-validated by `onslaught-godot`): pre-shutdown finalizer drain + `--lifetime=strict` + static default empty collections + `Array<T>.Dispose()`, offline deterministic `AudioDriverCapture` PCM tap + Vorbis EOF fix, hermetic `--no-write-project` / `--export-templates-dir` export + headless `OS::alert`/IDE-server suppression, virtual focus/resize/gamepad input injection, and additive Forward+ low-level render controls + viewport/pixel-probe diagnostics.
- **Track B (Opt-In `Apex` Renderer — Future Scale):**
  - Vulkan 1.4 bindless architecture informed by `sebbbi/NoGraphicsAPI` (BDA + Push Data + Descriptor Heap), `zeux/meshoptimizer` (`clusterlod.h`) meshlets, and `nvpro-samples/vk_lod_clusters` (keeping `VK_NV_cluster_acceleration_structure` strictly optional).
  - Never disrupts stock Forward+ or existing Godot games.

---

## 3. Phased Roadmap & Hard Exit Gates

| Phase | Scope | Hard Exit Gate (Must Be Proven in `PROOFS.md`) |
|---|---|---|
| **Phase 0: Clean Foundation & Core Fixes** | MIT repo, living docs, fast Linux LLVM build, TAA format/copy fix, TAA Reverse-Z + `pos_group_top_left` + OOB fix, directional soft-shadow center tap, native C++ `bindings_generator.cpp` `GC.KeepAlive` (`godot#125198`), local NuGet pack, license allowlist + rebase dry-run script. | Clean `editor` + `template_release` + `GodotSharp` Debug/Release builds with `BUILD_NAME=flintwake`; zero TAA format/validation warnings under `--verbose`; forced-GC C# Release stress test passes; `keepalive_glue.py` oracle parity verified; all commits bisectable & pushed. |
| **Phase 1: Agentic Core** | `DisplayServerOffscreen`, `SimClock` (exact rational audio), `--error-fd=N`, durable transaction journal + scene snapshots/rollback, `modules/agent_bridge` (typed registry → CLI + Unix-socket MCP ≤23 tools / ≤3k tokens), geometry/UV linter, `--dump-skills`, `template_release_profile`. | Headless offscreen edit→render→FLIP-diff→console-JSONL→rollback loop completes in <500 ms incremental on RTX 4060 with zero Hyprland windows; MCP schema token count ≤3,000 CI-verified; `--dump-skills` matches live binary. |
| **Phase 2: Forward+ AAA, Dynamic VRAM & Production Runtime** | **2A:** Dynamic `VK_EXT_memory_budget` residency (per-heap ~80–85%, hysteresis, OOM recovery, fallback), `VK_LAYER_KHRONOS_validation` sync2 CI gate, per-PSO compile telemetry on `--error-fd`, `ForceDraw` transform flush, MIT AMD FSR 3.1.4 native GLSL + Tier-1 upscaler loader interface. **2B:** Engine-owned pre-shutdown C# finalizer drain + `--lifetime=strict` + static empty default collections + `Array<T>.Dispose()` + `LatestMinor` runtimeconfig, offline `AudioDriverCapture` WAV tap + Vorbis EOF fix, hermetic `--no-write-project` / `--export-templates-dir` + headless `OS::alert`/IDE-server suppression, virtual focus/resize/gamepad input & `--test-dotnet` hook. **2C:** `diag_viewports` & `render_pixel_probe` (staying ≤23 MCP tools / ≤3k tokens), additive Forward+ display-space/depth/projection controls, Tier-1 `Steam Audio` (no IPP) + `kimodo.cpp` benchmark. | Zero Vulkan sync-validation errors on reference scenes; live `VK_EXT_memory_budget` adaptive VRAM scaling & stress proof on RTX 4060 (no thrashing/OOM); FSR 3.1.4 live offscreen render proof; zero C# exit SIGSEGVs under finalizer stress; deterministic offline WAV PCM capture without PipeWire; zero stray `.uid`/`.import` on hermetic `--export-release`; MCP ≤23 tools / ≤3k tokens; `Steam Audio` & `kimodo.cpp` reports logged. |
| **Phase 3: Offline Forge & Dual-Council Workflow** | Modular provider-adapter Forge layer: **ElevenLabs** default audio (voice/SFX/music), **Nano Banana 3** (masks/layers/SVGs/validated normals), **GPT-6.3 Astra Max** active 2D/3D/UI/UX co-author, `gemini-embedding-2` SQLite provenance index, calibrated `gemini-decision-2` (`noul`/`choice`/`score`, persistent keep-alive + CLI fallback, real `usage` reconciliation, local FLIP/UV lint vetoes), persistent headless Blender Unix-socket daemon (`blender_worker.py`), closed-loop `MaterialBench` (`material_bench.py`), `forge new-game` (`scaffold.py`), `forge hunt-defects` (`defect_hunter.py`), plus optional swappable adapters (`lyria-4` GA, `gemini-live-duplex-1` / `gemini-live-1` Director sidecar over MCP socket, `UniRig`, `GameFactory-3A`, CLI-only `forma`). | End-to-end agentic scene build from prompt → textured/lit/animated playable vertical slice with full provenance hashes, zero-API-key offline CI pass, and overlapping dual-council sign-off. |
| **Phase 4: Opt-In `Apex` Vulkan 1.4 Tier** | Experimental opt-in bindless GPU-driven meshlet renderer (`clusterlod.h`, `NoGraphicsAPI` patterns, optional ray-tracing/RTGI via Tier-1). **Status: frozen / on-demand** until adopted by a real game milestone (same freeze applies to `director.py` live stub, `kimodo.cpp`, and `Steam Audio`). | Beats Forward+ draw-call and triangle throughput by ≥3× on dense foliage/geometry stress scenes while passing Vulkan sync validation on local NVIDIA RTX 4060 + Intel ANV/Raptor Lake-U + `llvmpipe` (AMD RADV not locally present/tested) AND matching/beating Forward+ on real player routes (foliage/alpha edges, water, shadows, worst-second frame stability, memory peaks). |
