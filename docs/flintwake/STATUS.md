# Flintwake Engine: live status

- **Base:** Godot 4.8-stable, tag `upstream-4.8-stable` (`6b1d9928daae3867beddb1110a99468b4b09cf34`).
- **Published:** `4.8.0.1-flintwake.5` on `main`, source only (<https://github.com/dlprentice/flintwake>). It is one commit on top of `.3`; `.4` was never published, and its fixes are included.
- **Not tested:** Windows, macOS, AMD and Intel graphics, two cards, real speakers. Finished builds follow only after an Intel check on another machine.
- **Timings:** RTX 4060 Laptop, alone on the machine, 24 December 2026. One large game, the same 1,309 pictures at 1920x1080 on a filled shader cache, four runs each of `.4` and `.5`: median 6.1 and 6.2 ms, longest picture 90 and 85 ms, pictures over 50 ms 2, 1, 1, 2 and 2, 1, 3, 1 per run (the same three moments in both), none over 100 ms.
  This is one battle on one card, no more. With an empty cache one picture in that game takes about 2 seconds, and loading 40 seconds instead of 10.
- **Last updated:** 2026-12-24

## Where `.5` stands on 24 December 2026

Version `.5` holds the repairs from the full review of our code. It is accepted, see below.

- **Proven:** all repairs on this branch have a test that failed before, unless their commit or row in [PROOFS.md](PROOFS.md) says otherwise.
- **The review** of all our code found about 400 faults. Those that lose data, crash or report a false success are repaired here, except the ones under "Known gaps". Most of the others are small and still open.
- **`.4` has these faults, `.5` repairs them:** `scene_save` can report lost scripts, references and edits as saved; on a full disk saving answers OK and can empty a scene; after a rewind
  `render_valid` can be true although a shader is broken; `--test-dotnet` can pass although tests did not run.
- **Next:** `.6`, small and quick: less memory per shader, material features of glTF files, faults in the asset tool, a warning when an export bakes no shaders.
  The long list follows after it: who owns a C# object while it is disposed, fog with SDFGI on NVIDIA, `asset_reload` for collision shapes, animations and skeletons, and the other open faults.

## Version `4.8.0.1-flintwake.4` (local only, not published)

- Fixes only: crashes, freezes and tool faults found in `.3`. Each has a test that fails on `.3` (`FW4-*` rows in [PROOFS.md](PROOFS.md)).
- One number, one build. The build, its checksums and `MOVE.md` are in the ignored `release/4.8.0.1-flintwake.4/` of the main checkout. Never build this number again.
- `check_game.py` beside the build prints PASS or FAIL for an exported game or a project. An export takes `GodotSharp.dll` from the pinned package, so an old pin ships old C# code.
- With `--mcp-socket`, a run that hangs while closing ignores SIGTERM and Ctrl+C, as on `.3`, so that a save can finish. Scripts should use `timeout -k`.
- The engine's own tests read `tests/`, `misc/` and `version.py` beside `bin/`. Run them from a source checkout, or link those next to a copy of the build.
- **Known fault:** a game with a C# class of its own derived from `AudioEffect` or `AudioStream` can crash while quitting (2 of 24 quits), because the sound thread still calls C# after it has been shut down. `.5` repairs it.
- **Open:** Windows, a real sound card, AMD cards. Untested on Intel graphics, where two heavy scenes hung the chip on 22 December. No public release without the owner's approval, and before the first one an Intel check on another machine.

## Version `.5` (accepted on 24 December 2026)

- **The build is candidate 6 (`57bfe9087a`), unchanged,** so its number is `4.8.0.1-flintwake.5-candidate.6`, and a game pins it with the suffix. Never build the numbers of candidates 2 to 6 again. Move away from the earlier ones: candidate 2 can lose scene edits, candidate 3 can damage C# objects, 4 and 5 lack later repairs. The tests and what they don't cover are in [PROOFS.md](PROOFS.md), `FW5-CAND6`.
- See the `FW5-*` rows in [PROOFS.md](PROOFS.md) for the failing versions, tests and scope of each result.
- **Games.** The tests cover specific cases of white frames from invalid pixels, shadow dots after a camera cut, late shader code, missing geometry during threaded loading, fade stalls, graphics memory pressure, lost devices, audio clicks and wrong stream lengths.
- **C# and shutdown.** The fixes cover callbacks during garbage collection, leaked arrays, throwing tool constructors, tasks still running at exit, unfreed nodes and missing .NET files. Several threads may use one resource: `.4` and candidate 3 can damage other C# objects then, also without threads of the game's own, because .NET's finalizer is one. The same goes for the last object of a C# class derived from `Resource` or `RefCounted` when it goes while a new one is made: `.4` ends then. A finalizer crash seen once during a threaded mesh test may have been the same fault.
- **Sound.** Quitting while C# code runs on the sound thread no longer crashes, stopping several voices of one player no longer stops all sound, and music goes on after one damaged Ogg packet.
- **Exit checks.** Read the exit code and the final `run_summary` together. Treat a missing or unclean summary as incomplete. A stalled C# shutdown can end with the game's exit code and `reason="csharp_watchdog"`. A closed or blocked stream may lose that record.
- **Bounced light (SDFGI):** dense scenes are lit completely, lamps with static light stay as bright as they are, leaves and fading objects count correctly, no hang with an extreme camera, and `RenderingServer.sdfgi_refresh()` after something large has changed.
- **Shaders:** `--validate-shaders` also checks those inside scenes, ones that only the graphics compiler rejects are named once, and a local variable may be named like a later uniform.
- **Agent tools.** `scene_save` replays recorded edits on the nodes of the file and names those of nodes that only the game made. `asset_reload` updates shared textures and model instances. `render_pixel_probe` inspects visible geometry, the HUD, particles and shader values. Additional tests cover lint findings, oversized answers and journal write failures.
- **New:** `flintwake_color_8bit` on a viewport for games made for an 8-bit color buffer, the project setting `rendering/flintwake/shaders/avoid_draw_stalls` (the picture doesn't wait for unfinished shaders), a counter of shader versions still being built, `--gpu NAME`, `--random-seed`, `--fail-on-error`, `check_material.py`, `height_to_maps.py`, `examples/` and the guides [MODELS_AND_MATERIALS.md](MODELS_AND_MATERIALS.md) and [LIGHTING.md](LIGHTING.md).
- **Look instead of start again:** `look.py` keeps a game waiting at one moment, shows changed shaders, textures and models old beside new in seconds, and answers what a pixel is ([LOOK.md](LOOK.md)). Works with `.4`.
- **Film reviews that count:** `review.py` measures flashing, repeated pictures, silence and loudness, and shows whether a model that reviews the film really saw and heard it ([REVIEW.md](REVIEW.md)).
- **Check before accepting edits.** After a reload, check what changed, any unapplied parts and `render_valid` on both reload and capture. Fix every rejected shader before comparing. On a scene save conflict, use a new path and compare. `force=true` can overwrite edits. The final content check cannot lock out a concurrent writer.
- **Test the selected build.** Give the editor, templates, packages and export checker the same pin, including the candidate suffix. Check both the executable and the bindings, including exports with an embedded pack. A zero exit from a tool alone does not prove its tests ran.
- **C# tests in the engine:** `--test-dotnet` now fails, with a reason, if tests or their set-up could not run as they are meant. Runs that passed only because something was left out fail now.
- **Saving on a full disk** is noticed on Linux: the call answers with an error and the good file stays. Windows, Android and the exporters in `platform/` still miss it.
- **`forge slice`** into a folder made by an older version needs `--overwrite-project` once.
- **Load first, then take the card:** `turn.py` lets a program load without the card's line and pauses it until its turn ([LOOK.md](LOOK.md)). Works with `.4`.
- **Not checked yet:** `--gpu` on a machine with two cards, the message for a lost card on a desktop, Windows, Intel and AMD graphics.
- **Known gaps.** A crash during a hot reload in the C# editor can still come from .NET's finalizer working on an object that is being removed. With an autoload, `render_valid` can stay true after `scene_load` although its shader is broken. `asset_reload` names but doesn't bring new collision shapes, animations and skeletons, and refuses models that their import changes. `scene_save` doesn't notice a setter that writes into a resource with a file of its own inside its own one, and saves what a script changes in shared sub-resources after `scene_load`. It refuses more than it must in two cases: parts of instances in a scene that the game put in place itself and that was then saved with `live`, and deleting an instance whose part the game has moved out. Where SDFGI gets no memory for its cells, that part of the scene has no bounced light until SDFGI is switched off and on; turning it on while the card has no memory left at all is untested. `EditorInterface.save_scene()` answers OK even if nothing was saved, as in Godot: read the file or the log. `node_set` leaves a new whole number in an empty dictionary a decimal. The asset tool checks prompts and most options for secrets before it pays, but not tags. On NVIDIA, volumetric fog gets 69 % of SDFGI's light where its cells are stretched (`.4`: 14 %). A C# class derived from `Resource` that only C# holds can come back from the cache with its fields reset. A rejected live shader can show a fallback until repaired. An agent must discard those pictures.

## Finished work and standing limits

- Phases 0 to 4 of [PLAN.md](PLAN.md) are finished. Their results are in [PROOFS.md](PROOFS.md); the full checklists are in this file as published with `.3` (commit `01ac8143fb`).
- **Frozen until a game needs them:** the `Apex` renderer, the live Director (`director.py`), `kimodo.cpp` and Steam Audio.
- **Checked on:** NVIDIA RTX 4060 and the software renderer `llvmpipe`; Intel Raptor Lake-U only up to `.3`, on Linux and Windows 11. AMD cards were never tested.
- **Restoring a scene is not exact for physics:** after `snapshot_restore` or `replay_tape` rewind, some bodies can drift from the first tick on. The generated skill page ([SKILL.md](skills/SKILL.md), "Restore scope") lists which.
