# Flintwake Engine — Verified Tech Radar & License Quarantine

> Audited `2026-12-16` from public open-source repositories, technical research, and live upstream `LICENSE` inspections.
> **Core Rule:** Only **Tier 0** code enters this repository statically.

## Tier 0 — Core Engine Safe (MIT / Apache-2.0 / BSD-3)

| Technology / Repo | Verified License | Role in Flintwake | Target Phase |
|---|---|---|---|
| `godotengine/godot` (`4.8-stable`) | MIT | Base engine (`6b1d9928d`) | Phase 0 |
| `zeux/meshoptimizer` (`clusterlod.h`) | MIT | **Implemented & Verified (`aa298ffac6`):** vendored MIT `clusterlod.h` (`9e1f07b15`) driving opt-in `Apex` hierarchical meshlet DAG (`41.20×` draw calls, `3.77×` zero-estimation tris, `0` syncval hazards RTX 4060 + Intel ANV) | Phase 4 (EXITED) |
| `jrouwe/JoltPhysics` | MIT | High-performance physics (already integrated in Godot 4.x) | Phase 0+ |
| `GPUOpen-LibrariesAndSDKs/FidelityFX-SDK` (`v1.1.4`, FSR 3.1.4 native GLSL) | MIT | Cross-vendor spatial/temporal upscaling (100% pure MIT + native GLSL; `v2.4.0` mixed-license HLSL excluded from Tier 0) | Phase 2 |
| `nvpro-samples/vk_lod_clusters` | Apache-2.0 | Cluster LOD Vulkan reference (`VK_NV_cluster_acceleration_structure` strictly optional) | Phase 4 (Apex) |
| `NVIDIA-RTX/godot` (`nvidia-pt-dlss` source glue) | MIT (source only) | Reference for DLSS/PT Vulkan hooks (**never** bundle fetched Streamline/NGX binaries; note upstream disables Streamline on Linux) | Phase 2 / 4 |
| `NVIDIA-RTX/RTXMU` | MIT | BLAS compaction / suballocation helper (optional RT path) | Phase 4 |
| `NVlabs/flip` | BSD-3 | Perceptual visual regression diffs for agentic QA loop | Phase 1 |
| `sebbbi/NoGraphicsAPI` | MIT | Vulkan 1.4 BDA + Push Data + Descriptor Heap architectural reference | Phase 4 (Apex) |
| Architectural Patterns: **Baku / Vork / 67js / Spawn / SpawnForge** | Design pattern (clean-room) | Single typed command registry → CLI + ≤23-tool / ≤3k-token MCP, scene snapshots/rollback, clipping/UV lint, edit→capture→console loop | Phase 1 |

## Tier 1 — Optional Dynamic Runtime Plugins / User-Downloaded Weights (Separate Repo)

| Technology / Repo | Verified License | Guardrail / Integration Rule | Target Phase |
|---|---|---|---|
| `ValveSoftware/steam-audio` + `stechyo/godot-steam-audio` | Apache-2.0 + MIT | **Frozen / On-Demand — Built & Live-Verified (`tools/flintwake/build_steam_audio.sh` → `local-data/tier1-addons/godot-steam-audio/`):** `libphonon.so` (`STEAMAUDIO_ENABLE_{IPP,MKL,EMBREE}=OFF`, 10 notices staged: `LICENSE.{steam-audio,godot-steam-audio,godot-cpp,libmysofa,libmysofa-kdtree,libmysofa-speex-resampler,pffft,flatbuffers}`, `THIRDPARTY.steam-audio.md` incl. CIPIC HRTF + Google SH, and `NOTICE` w/ Apache-2.0 §4(b) patches; **0** proprietary symbols) + debug/release GDExtension `.so`s loaded live with `0` errors & binaural/occluded Capture WAV (`rms_R 0.02299 > rms_L 0.01751`). | Phase 2–4 (Frozen until game opt-in) |
| `localai-org/kimodo.cpp` + `shiena/godot-kimodo` + `localai-org/motion-bricks.cpp` + `NVlabs/motionbricks` | Apache-2.0 (code) / NVIDIA Open Model License (SOMA/G1 weights) | **Frozen / On-Demand — Benchmarked 2026-12-17 (Tier-1 Async / Tier-2 Forge Clip Gen GO, not 16.6 ms per-frame):** `soma-rp-v1.1` F32 (1.06 GiB, 120f/4s) on RTX 4060 Vulkan = **`119–124 ms/step`** (10 steps warm `1.22s` = 3.3× RT; **10.0×** vs 16t CPU `1,220 ms/step`, **12.6×** vs Intel UHD `1,540 ms/step`). User-downloaded SOMA/G1 weights only; never commit weights. | Phase 2 (Frozen until game opt-in) |
| NVIDIA DLSS / DLAA / RR SDK | Proprietary NVIDIA RTX SDK | Optional runtime loader (direct Vulkan NGX on Linux; Streamline on Windows); user/SDK-provided binaries | Phase 2 |
| AMD FSR 4 ("Redstone" SDK 2.4.0 binaries) | Proprietary binary-only (`Kits/FidelityFX/docs/license.md`) | **NOT MIT**; optional runtime DLL/SO loader only | Phase 2 |
| Intel XeSS 2 | Closed EULA | Optional runtime loader only (Windows FG/LL) | Phase 2 |
| `NVIDIA-RTX/{NRD,RTXDI,RTXGI}` | Proprietary NVIDIA RTX SDKs License | **NOT MIT**; optional runtime plugin only if Apex RT needs them | Phase 4 (Optional) |

## Tier 2 — Offline Forge Workers (Separate Process, Emits Assets + `*.provenance.json`)

| Tool / Repo | License | Guardrail |
|---|---|---|
| **ElevenLabs** (Default Audio Provider) | Commercial API | **Implemented & Verified (`a1eb2bfadd`):** modular default voice/SFX/music provider in `tools/flintwake/forge/providers/audio.py` with `voice_id` fingerprint dedup & zero-key offline CI |
| **Nano Banana 3** (`agy` 1K / `gemini-api` >1K) + **GPT-6.3 Astra Max** | Subscription / Approved APIs | **Implemented & Verified (`a1eb2bfadd`):** primary texture/mask/layer/SVG/normal/depth & 2D/3D hybrid adapters in `tools/flintwake/forge/providers/visual.py` with pre-publish tier ceilings & strict PNG/glTF 2.0/checkerboard v6 validators |
| **`Comfy-Org/Comfy-Tatami`** (`Qwen-Image-Edit-2509` + `Marigold-V2` 5-LoRA PBR; MIT `workflow_templates`) | **Apache-2.0** (weights) / MIT (host stdlib adapter & template) | **Implemented & Live-Verified:** pure-stdlib Tier-2 offline PBR adapter (`tools/flintwake/forge/providers/pbr.py`, zero build prereq, never commits 27.74 GiB weights); ComfyUI server (GPL-3.0) runs strictly as an isolated remote/external HTTP or private Colab VM process boundary (never linked or vendored); emits 5 maps (`basecolor`, empirically verified OpenGL `+Y` `normal`, 16-bit `height` + `"R"` `.exr` (`float32` lossless / `half` compact lossy), `roughness` w/ `material_class` presets, `ao`) + optional Godot ORM (`R=AO, G=Roughness, B=0`, `metalness: null`), periodic edge-detrending/quality gate, warm 1-session Colab batching, optional aspect-preserving `2K→1K` supersampling, deterministic `DisableNoise` (`seed=None` on Tatami), `workflow_sha256`/`model_weights_rev` (default `"main"` unless pinned SHA) provenance, & SQLite dedup (`postprocess_version=2`) |
| **`gemini-decision-2`** (`v1beta`, 0 output tokens) | Paid API (`\$0.10`/1M input) | **Calibrated (`forge/qa_gate.py`, `tests/calibrate_decision2.py`):** `noul`/`choice`/`score` (<=40 Qs/shared prefix), HTTPS keep-alive + CLI fallback (live run CLI-only), exact `usage` reconciliation (`20×` floor / `34.6×` measured vs legacy `\$0.01`), `n=8` in-sample matched pairs `8/8` mean/max rank (`defect_any@0.10` `5/8`, `score` `0.625`, `choice` `1/8`, `0.55`=`1/8` severe hit, `\$0.000289/call` avg, local vetoes immutable) |
| **`gemini-embedding-2`** + optional **`lyria-4`** (GA) / **`gemini-3.8-flash-tts`** | Paid API | **Implemented & Verified (`a1eb2bfadd`):** SQLite multimodal provenance memory (`memory.py`) with atomic rollback & fingerprint dedup + optional swappable Lyria/Gemini TTS adapters |
| **`google-antigravity`** Python SDK | Apache-2.0 / Google SDK | **Implemented (live `director.py` stub frozen / on-demand):** optional Phase 3 Forge orchestration & Director sidecar (`orchestrator.py`, `director.py`) with durable flock `BudgetLedger` |
| `OpenDCAI/GameFactory-3A`, `VAST-AI-Research/UniRig` | Apache-2.0 / MIT (verify weights separately) | **Implemented & Verified (`a1eb2bfadd`):** optional offline external CLI adapters emitting GLB + strict `*.provenance.json` |
| `wrong-nebula/forma` | **GPL-3.0** | **Implemented & Verified (`a1eb2bfadd`):** strict process-boundary external CLI exporting GLB only (`visual.py` + `provenance.py` quarantine; never linked into core or copying `SKILL.md`) |
| **Blender** (`blender_worker.py`) | **GPL-2.0+/3.0** (external process) | **Out-of-process daemon only:** pure-stdlib Unix-socket client invokes installed `/usr/bin/blender` (`5.3.0`, `--background --factory-startup`) emitting validated `.glb` + metrics; never linked into core |

## Clean-Room Algorithmic Gems (Research Notes — Re-Implement Natively Only)

- **`crownSunlight`:** canopy directional translucency / crown sunlight attenuation shaping inside dense conifer/broadleaf volumes (re-implement cleanly in game/engine shaders; no third-party code copied).
- **`shadowDepthGradient`:** receiver/contact shadow depth-gradient softening & bias shaping for thin twigs/foliage and crisp near-field contacts.
- **`wake.slang` meniscus & wetness:** clean-room shoreline meniscus highlight and progressive capillary wetness band response around waterline contacts.
- **Stateless hierarchical wind:** deterministic phase-based trunk → limb → twig → leaf sway driven strictly by world position + time (zero simulation history, perfect for deterministic `SimClock` / replays).

## Parked (Revisit Only When Real Scenes Expose a Bottleneck)

- `NVIDIA-RTX/RTXNTC` (proprietary SDK license), `rms80/trellis2cpp` (verify weights), `vibegameengine/mesh-2-hair` (MIT), `patch-gg/anymove` (Apache-2.0), `gokayfem/glsl-studies` (MIT), `SkyeShark/Eanpa-Sky` (MIT), `azakhary/humanoit` (editor code MIT, **but** downloaded character meshes/rigs/Oodle are under **Epic Unreal Engine EULA** + non-commercial `SAFE-Hair` — never embed in core; optional external studio only if EULA-tracked), `gemini-live-duplex-1` / `gemini-live-1` (launched Dec 16, 2026; optional Phase 3 full-duplex Director sidecar over `--mcp-socket`, never baked into Box 1 runtime), `gemini-transcribe-live-1`, wholesale skill pack imports (`awesome-gamedev-agent-skills`, `scenario-labs/skills`, `blender-skills` — replaced by `--dump-skills`).

## Tier 3 — Quarantined / Banned (Do Not Clone or Use)

- **`maanHimself/OpenDLSS-NR`**: Requires user-extracted NVIDIA DLSS 5 weights (EULA violation). Permanently excluded.
- **`SmartImposter`**: No license file (= all rights reserved).
- **`Tencent-Hunyuan/HY-Motion-1.0`**: Territory & MAU commercial restrictions.
- **`VAST-AI-Research/AniGen`**: Non-commercial `CUBVH` dependency (excluded unless replaced with Apache-2.0 Embree).
