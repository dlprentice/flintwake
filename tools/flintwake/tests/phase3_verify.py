#!/usr/bin/env python3
"""Automated Phase 3 (Offline Forge & Dual-Council Workflow) verification suite.

100% zero-API-key offline CI passable! Supports `--offline-only` (portable CPU CI, no GPU/binary)
and full live RTX 4060 playable vertical-slice verification.

Proves:
  1. [3-HYGIENE]    Clean-room scan of all 13 Phase 3 files (0 Tier-3 markers, 0 copyleft headers),
                    durable cross-process flock BudgetLedger (NaN rejection, corrupt ledger fail-closed,
                    persisted open reservations across restart, uncertain hold retention), fail-closed
                    offline walls on all online/external adapters, Astra sandbox/path confinement,
                    and minimal external CLI env (zero API keys leaked).
  2. [3-PROVENANCE] Atomic *.provenance.json writes, raw-JSON secret detection (incl. ElevenLabs `sk_`),
                    .import/.uid/.provenance.json/.godot/symlink protection, strict Tier-0 allowlist
                    (MIT/Apache-2.0/BSD-3 only), NFKC/alnum Tier-3 normalization (blocks separator/zero-width
                    evasion), strict GPL-3.0 `forma` validated-GLB boundary, collision-resistant asset_id,
                    and directory verification fail-closed on missing dirs.
  3. [3-VALIDATORS] Deterministic pure-Python visual/3D/audio generators + strict negative catches:
                    corrupt PNG CRC / missing IEND, periodic normal/depth aliasing (exact streaming),
                    fake 2D checkerboard vs vertical stripes (no false positive!), grayscale normal reject,
                    colorful RGB depth reject, external SVG paint ref & DOCTYPE abort, GLB nested buffer/type/
                    cyclic/nonfinite/incomplete-tri checks, 44-byte empty WAV & odd PCM truncation,
                    and empty motion pose reject.
  4. [3-PROVIDERS]  Local mock HTTP server tests for ElevenLabs (unredirected `xi-api-key`, `model_id` sent,
                    PCM->WAV wrap, codec-extension match, HTTP redirect blocked, malformed CR/LF key rejected),
                    Nano Banana 3 width/height routing (2048x2048 -> gemini_api, `--auto-continue=false`),
                    and live offline `gemini-api decide --api-version v1beta --dry-run` validation on BOTH
                    default rubrics + `answers[qid].noul` parser (0.99 stays 0.99, polarity cache key!).
  5. [3-MEMORY]     Transactional SQLite memory (mid-embed failure leaves 0 half-rows!), cross-space
                    revision invalidation, sync pruning of deleted assets, exact `forge://<id>/<rev>` lookup,
                    canonical generation_fingerprint dedup invalidating on changed seed/dims/provider, and
                    complete provenance preservation across dedup clones (incl. `forma` & `weights_license`).
  6. [3-QA-GATE]    Hunk-tracked semantic diff linter (`++i;`/`--i;` 16 lines, deleted `.cpp` removing
                    `ClassDB::bind_method`, binary `.dll` addition, AST `version.py` single-quote/removal,
                    in-hunk doc-relabelling blocked, AND 0 false positives self-linting all 13 Phase 3 files!),
                    fail-closed VisualQARouter (empty evidence, NaN FLIP, `budget_truncated`, missing terminal
                    `run_summary`, nonzero exit, immutable FLIP/UV/error-fd hard vetoes).
  7. [3-SLICE-LIVE] Playable vertical slice built twice offline (byte-identical hashes) -> 100% SQLite
                    fingerprint dedup hit -> `.import` untouched -> live RTX 4060 offscreen render ->
                    `scene_lint` (0 findings) -> `diag_viewports` -> `render_pixel_probe` pixel->provenance
                    trace -> live `.motion.json` animation + SVG HUD + audible WAV `playing==true` +
                    `input_inject(Space)` gameplay interaction (FLIP > 0) -> live injected clipping hard veto
                    -> Director Mode read-only (`errors_tail(clear=True)` blocked), immutable baseline immune
                    to manual `snapshot_create`, and exception-triggered `finally` rollback FLIP == 0.0 ->
                    Baku rollback FLIP == 0.0 -> clean terminal `run_summary`!
  8. [3-CLI]        End-to-end `python3 -m tools.flintwake.forge` CLI tests (`--json` vs human, dry-run
                    preserving explicit `--provider`, `provenance check`, `forge asset`,
                    `semantic-lint --stdin`).
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
import math
import os
import pathlib
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

import verification_build

if sys.flags.optimize:
    raise RuntimeError("phase3_verify.py must NOT be run with Python optimization (-O/-OO), which disables assertions")

ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Enforce strict zero-API-key, zero-GUI environment for the entire suite.
for _k in (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "CODEX_ACCESS_TOKEN",
    "ANTHROPIC_API_KEY",
    "FLINTWAKE_ELEVENLABS_KEY_FILE",
    "DISPLAY",
    "WAYLAND_DISPLAY",
):
    os.environ.pop(_k, None)
os.environ["FLINTWAKE_FORGE_OFFLINE"] = "1"

from tools.flintwake.forge.director import (  # noqa: E402
    DirectorIntent,
    DirectorPolicy,
    DirectorSidecar,
    DirectorTransport,
    GeminiLiveDuplexTransport,
    OfflineScriptedDirectorTransport,
)
from tools.flintwake.forge.memory import (  # noqa: E402
    SUPPORTED_EMBED_MIMES,
    AssetMemoryIndex,
    EmbeddingProvider,
    GeminiEmbedding2Provider,
    LocalHashEmbeddingProvider,
    compute_generation_fingerprint,
)
from tools.flintwake.forge.orchestrator import (  # noqa: E402
    AntigravitySDKAdapter,
    FlintwakeSession,
    ForgeOrchestrator,
)
from tools.flintwake.forge.provenance import (  # noqa: E402
    ProvenanceError,
    ProvenanceRecord,
    QuarantineViolationError,
    get_tier3_markers,
    is_banned_asset_path,
    make_asset_id,
    publish_asset_and_sidecar,
    read_provenance,
    sha256_file,
    sidecar_path_for,
    validate_pre_publish,
    verify_asset_provenance,
    verify_directory_provenance,
    write_provenance,
)
from tools.flintwake.forge.providers import (  # noqa: E402
    AssetValidationError,
    BudgetConfig,
    BudgetExceededError,
    BudgetLedger,
    ForgeError,
    OfflineOnlyError,
    ProviderUnavailableError,
    minimal_external_env,
    redact_secrets,
    sanitize_structured,
    validate_asset_extension,
    validate_destination_path,
)
from tools.flintwake.forge.providers.audio import (  # noqa: E402
    ElevenLabsAudioProvider,
    GeminiFlashTTSProvider,
    Lyria4AudioProvider,
    OfflineMockAudioProvider,
    validate_audio_file,
)
from tools.flintwake.forge.providers.pbr import (  # noqa: E402
    ComfyTatamiPBRProvider,
    OfflineMockPBRProvider,
    TATAMI_EMPIRICAL_SOURCE_Y,
    build_comfy_tatami_workflow,
    convert_normal_map_y_convention,
    create_pbr_provider,
    encode_png_gray8,
    encode_png_rgb8,
    flip_normal_map_green_png,
    pack_godot_orm_png,
    validate_height_map_16bit,
    validate_orm_map,
)
from tools.flintwake.forge.providers.visual import (  # noqa: E402
    AstraMaxVisualProvider,
    FormaExternalGlbAdapter,
    GameFactory3AAdapter,
    KimodoMotionAdapter,
    NanoBanana3VisualProvider,
    OfflineMockVisualProvider,
    UniRigAdapter,
    encode_png_gray16,
    encode_png_rgba,
    generate_procedural_glb,
    validate_depth_map,
    validate_glb,
    validate_motion_clip,
    validate_normal_map,
    validate_png_texture,
    validate_svg,
)
from tools.flintwake.forge.qa_gate import (  # noqa: E402
    DEFAULT_DIFF_RUBRIC,
    DEFAULT_VISUAL_RUBRIC,
    DecisionScore,
    GeminiDecision2Adapter,
    LocalEvidenceBundle,
    SemanticDiffLinter,
    VisualQARouter,
    parse_unified_diff,
)


def _load_check_hygiene():
    spec = importlib.util.spec_from_file_location("_ch", ROOT / "tools" / "flintwake" / "check_hygiene.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_3_hygiene_budget_and_offline_walls(base_work: pathlib.Path) -> None:
    print("[3-HYGIENE] Checking clean-room purity, durable flock BudgetLedger, and offline/security walls...", flush=True)
    ch = _load_check_hygiene()
    phase3_files = sorted((ROOT / "tools" / "flintwake" / "forge").rglob("*.py")) + [
        ROOT / "tools" / "flintwake" / "tests" / "phase3_verify.py",
        ROOT / "tools" / "flintwake" / "verify_phase3.sh",
    ]
    for fpath in phase3_files:
        body = fpath.read_text(encoding="utf-8")
        low = body.lower()
        for marker in ch.TIER3_MARKERS:
            assert marker.lower() not in low, f"Tier-3 marker {marker!r} leaked into {fpath}"
        assert not ch.COPYLEFT_RE.search(body), f"Copyleft header matched in {fpath}"

    work = base_work / "hygiene"
    work.mkdir(parents=True)

    # 1. Durable cross-process BudgetLedger: NaN rejected, open reservations persisted across restart,
    #    uncertain hold retained, corrupt ledger fails closed!
    try:
        BudgetConfig(max_usd=float("nan"))
        raise AssertionError("NaN max_usd accepted!")
    except ValueError:
        pass

    ledger_file = work / "budget.json"
    os.environ["FLINTWAKE_FORGE_OFFLINE"] = "0"
    try:
        cfg = BudgetConfig(max_usd=0.10, max_requests=3, allow_paid_api=True, offline_only=False, ledger_path=str(ledger_file))
        b1 = BudgetLedger(cfg)
        r1 = b1.reserve("test_api", "op1", 0.06, is_paid_api=True)
        # Fresh ledger instance (simulating crash/restart or concurrent process!) MUST see the open $0.06 reservation!
        b2 = BudgetLedger(cfg)
        assert abs(b2.reserved_usd - 0.06) < 1e-6 and abs(b2.remaining_usd - 0.04) < 1e-6
        try:
            b2.reserve("test_api", "op2", 0.05, is_paid_api=True)
            raise AssertionError("Cross-process overbooking allowed!")
        except BudgetExceededError:
            pass
        # Uncertain post-dispatch failure retains the $0.06 charge!
        b2.reconcile(r1, failed=True, uncertain=True)
        assert abs(b2.spent_usd - 0.06) < 1e-6 and abs(b2.reserved_usd) < 1e-6
    finally:
        os.environ["FLINTWAKE_FORGE_OFFLINE"] = "1"

    # Corrupt ledger, missing schema, missing reservation keys, bool/float numeric fields, and reserved_micros mismatch MUST fail closed!
    for bad_ledger in (
        "{corrupt json",
        json.dumps({"spent_micros": 0, "reserved_micros": 0, "requests_used": 0, "open_reservations": {}}),
        json.dumps({"schema": "flintwake.budget.v2", "spent_micros": 0, "requests_used": 0}),
        json.dumps({"schema": "flintwake.budget.v2", "spent_micros": True, "reserved_micros": 0, "requests_used": 0, "open_reservations": {}}),
        json.dumps({"schema": "flintwake.budget.v2", "spent_micros": 1.5, "reserved_micros": 0, "requests_used": 0, "open_reservations": {}}),
        json.dumps({"schema": "flintwake.budget.v2", "spent_micros": 0, "reserved_micros": 50000, "requests_used": 0, "open_reservations": {}}),
    ):
        ledger_file.write_text(bad_ledger, encoding="utf-8")
        try:
            BudgetLedger(BudgetConfig(max_usd=1.0, allow_paid_api=True, offline_only=False, ledger_path=str(ledger_file)))
            raise AssertionError(f"Malformed ledger did not fail closed: {bad_ledger}")
        except BudgetExceededError:
            pass

    # Injected online visual_registry or qa_router rejected in offline ForgeOrchestrator!
    try:
        ForgeOrchestrator(offline=True, visual_registry={"shader": AstraMaxVisualProvider()})
        raise AssertionError("Online visual_registry accepted in offline ForgeOrchestrator!")
    except OfflineOnlyError:
        pass
    os.environ["FLINTWAKE_FORGE_OFFLINE"] = "0"
    try:
        adv_r = VisualQARouter(mode="advisory")
        try:
            ForgeOrchestrator(offline=True, qa_router=adv_r)
            raise AssertionError("Online qa_router accepted in offline ForgeOrchestrator!")
        except OfflineOnlyError:
            pass
    finally:
        os.environ["FLINTWAKE_FORGE_OFFLINE"] = "1"

    # 2. Secret redaction covers ElevenLabs `sk_`, OpenAI `sk-`, Google `AIza`, OAuth `ya29.`, Bearer, structured JSON!
    for secret in ("sk_elevenlabs_1234567890abcdef", "sk-openai-1234567890abcdef", "AIzaSyAbCdEfGhIjKlMnOpQrStUvWx", "ya29.a0AfB_byC12345678901234567890"):
        red = redact_secrets(f"Authorization: Bearer {secret}")
        assert secret not in red and "[REDACTED]" in red, red
        # On its own as well: behind `Bearer` the whole header is hidden, whatever follows.
        alone = redact_secrets(f"failed for {secret} today")
        assert alone == "failed for [REDACTED] today", alone
    san = sanitize_structured({"api_key": "rawval", "nested": [{"x-goog-api-key": "xyz", "ok": "hello"}]})
    assert san["api_key"] == "[REDACTED]" and san["nested"][0]["x-goog-api-key"] == "[REDACTED]" and san["nested"][0]["ok"] == "hello"

    # Minimal external env strips API keys cleanly.
    os.environ["OPENAI_API_KEY"] = "sk-should-never-leak-123456789"
    os.environ["GEMINI_API_KEY"] = "gemini-should-never-leak-123456789"
    try:
        ext_env = minimal_external_env()
        assert "OPENAI_API_KEY" not in ext_env and "GEMINI_API_KEY" not in ext_env
    finally:
        os.environ.pop("OPENAI_API_KEY", None)
        os.environ.pop("GEMINI_API_KEY", None)

    # 3. Fail-closed offline walls on EVERY online & external CLI adapter (including hosts without `gemini-api`!).
    #    FLINTWAKE_FORGE_OFFLINE and BudgetConfig.offline_only each have to stop every one of them without the other.
    #    Both budgets refuse paid and CLI calls anyway, so a lost wall still sends nothing.
    offline_budget = BudgetLedger(BudgetConfig(offline_only=True))
    wall_key_file = work / "wall_el_key"
    wall_key_file.write_text("sk_mock_wall_key_1234567890\n", encoding="utf-8")
    os.environ["FLINTWAKE_ELEVENLABS_KEY_FILE"] = str(wall_key_file)
    os.environ["GEMINI_API_KEY"] = "mock-wall-gemini-key-1234567890"
    try:
        for budget_only in (False, True):
            os.environ["FLINTWAKE_FORGE_OFFLINE"] = "0" if budget_only else "1"
            wall_budget = BudgetLedger(BudgetConfig(offline_only=budget_only))
            el = ElevenLabsAudioProvider(budget=wall_budget)
            ly = Lyria4AudioProvider(budget=wall_budget)
            gt = GeminiFlashTTSProvider(budget=wall_budget)
            nb = NanoBanana3VisualProvider(budget=wall_budget)
            ax = AstraMaxVisualProvider(budget=wall_budget)
            ge = GeminiEmbedding2Provider(budget=wall_budget)
            gd = GeminiDecision2Adapter(budget=wall_budget)
            ag = AntigravitySDKAdapter(budget=wall_budget)
            dl = GeminiLiveDuplexTransport(model="gemini-live-duplex-1", budget=wall_budget)
            fm = FormaExternalGlbAdapter(budget=wall_budget)

            for label, fn in (
                ("elevenlabs", lambda: el.generate_sfx("boom", work / "el.wav")),
                ("lyria4", lambda: ly.generate_music("ambient", work / "ly.wav")),
                ("gemini_tts", lambda: gt.generate_voice("hello", work / "gt.wav")),
                ("nb3_agy", lambda: nb.generate("texture", "stone", work / "nb1.png")),
                ("nb3_api", lambda: nb.generate("texture", "stone", work / "nb2.png", width=2048, height=2048)),
                ("astra", lambda: ax.generate("shader", "water", work / "s.gdshader")),
                ("embedding2", lambda: ge.embed("granite rock")),
                ("decision2", lambda: gd.evaluate(text_input="diff", questions=[{"id": "q", "instructions": "ok?"}])),
                ("antigravity_sdk", lambda: ag.dispatch({"assets": []})),
                ("live_duplex", lambda: dl.connect()),
                ("forma_offline", lambda: fm.generate("mesh", "pillar", work / "p.glb")),
            ):
                # Adapter and ledger name the wall that stopped them; two adapters name the mode for both.
                wall = "offline_only mode" if budget_only or label in ("antigravity_sdk", "live_duplex") else "FLINTWAKE_FORGE_OFFLINE"
                try:
                    fn()
                    raise AssertionError(f"{label} did not fail closed in offline mode (budget_only={budget_only})!")
                except OfflineOnlyError as exc:
                    assert wall in str(exc), (label, budget_only, str(exc))
    finally:
        os.environ["FLINTWAKE_FORGE_OFFLINE"] = "1"
        os.environ.pop("FLINTWAKE_ELEVENLABS_KEY_FILE", None)
        os.environ.pop("GEMINI_API_KEY", None)
    ax = AstraMaxVisualProvider(budget=offline_budget)

    # 4. Opus Adversarial security wall: Astra rejects danger-full-access, workspace-write (without opt-in), & path escapes!
    for bad_sb in ("danger-full-access", "workspace-write"):
        try:
            ax.generate("shader", "water", work / "s.gdshader", project_root=work, options={"sandbox": bad_sb}, dry_run=True)
            raise AssertionError(f"Astra allowed {bad_sb} sandbox without explicit opt-in!")
        except AssetValidationError:
            pass
    ax_ww = AstraMaxVisualProvider(budget=offline_budget, allow_workspace_write=True)
    dry_ww = ax_ww.generate("shader", "water", work / "s.gdshader", project_root=work, options={"sandbox": "workspace-write"}, dry_run=True)
    assert dry_ww.dry_run and "workspace-write" in (dry_ww.command_preview or [])
    try:
        ax.generate("shader", "water", work / "s.gdshader", project_root=work, options={"images": ["/etc/passwd"]}, dry_run=True)
        raise AssertionError("Astra allowed image upload outside project_root!")
    except AssetValidationError:
        pass
    assert ax.reasoning_effort == "max"
    print(f"  PASS 3-HYGIENE ({len(phase3_files)} files clean-room verified, durable ledger + all 11 offline/sandbox walls enforced)", flush=True)


def test_3_provenance_and_quarantine(base_work: pathlib.Path) -> None:
    print("[3-PROVENANCE] Testing strict Tier-0/1/2/3 quarantine, NFKC evasion, raw-secret scan, .import/.uid/.godot protection...", flush=True)
    work = base_work / "provenance"
    work.mkdir(parents=True)
    asset = work / "rock_albedo.png"
    asset.write_bytes(encode_png_rgba(16, 16, bytes([120, 110, 100, 255] * 256)))

    # Protected Godot files & symlink checks.
    imp = work / "rock_albedo.png.import"
    uid = work / "rock_albedo.png.uid"
    imp.write_text("[remap]\nimporter=\"texture\"\n", encoding="utf-8")
    uid.write_text("uid://abc123\n", encoding="utf-8")
    imp_sha, uid_sha = sha256_file(imp), sha256_file(uid)

    rec = ProvenanceRecord(
        asset_path="rock_albedo.png",
        asset_kind="texture",
        sha256=sha256_file(asset),
        size_bytes=asset.stat().st_size,
        tier=2,
        license="MIT",
        provider="offline_mock_visual",
        model="deterministic-procedural-v1",
        prompt="granite rock surface",
        seed=42,
        dims={"width": 16, "height": 16},
    )
    sc = write_provenance(asset, rec, project_root=work)
    assert sc == sidecar_path_for(asset) and sha256_file(imp) == imp_sha and sha256_file(uid) == uid_sha

    # Refuse .import, .uid, .provenance.json, .godot/, .git/, and parent symlinks EVEN with project_root=None!
    sym_parent = work / "sym_dir"
    sym_target = work / "real_dir"
    sym_target.mkdir()
    sym_parent.symlink_to(sym_target)
    for bad_target in (imp, uid, sc, work / ".godot" / "foo.png", work / ".git" / "config", sym_parent / "x.png"):
        for root_arg in (work, None):
            try:
                validate_destination_path(bad_target, project_root=root_arg)
                raise AssertionError(f"Protected destination allowed (root={root_arg}): {bad_target}")
            except AssetValidationError:
                pass
    # Disallowed executable/config asset extensions AND unknown asset_kinds rejected!
    for bad_kind, bad_file in (("shader", "override.cfg"), ("shader", "evil.gd"), ("texture", "evil.gd"), ("ui_spec", "project.godot"), ("unknown_kind", "a.png")):
        try:
            validate_asset_extension(bad_kind, pathlib.Path(bad_file))
            raise AssertionError(f"Disallowed extension/kind allowed: {bad_kind} -> {bad_file}")
        except AssetValidationError:
            pass
    try:
        sidecar_path_for(sc)
        raise AssertionError("sidecar_path_for allowed self-wrapping *.provenance.json!")
    except ProvenanceError:
        pass

    # Pre-quarantine failure, bool/float seed, non-finite params, AND sidecar ENOSPC failure MUST preserve existing valid pair untouched!
    class _BadLicenseVisualProvider(OfflineMockVisualProvider):
        tier = 0
        license = "CC0-1.0"

    good_sha_before = sha256_file(asset)
    good_sc_sha_before = sha256_file(sc)
    try:
        _BadLicenseVisualProvider().generate("texture", "overwrite attempt", asset, project_root=work, width=16, height=16, seed=9)
        raise AssertionError("Pre-quarantine invalid provider succeeded!")
    except QuarantineViolationError:
        pass
    assert sha256_file(asset) == good_sha_before and sha256_file(sc) == good_sc_sha_before, "Destination clobbered on pre-quarantine failure!"

    # Bool/float seed and NaN parameters rejected pre-publish without altering destination!
    for bad_kw in ({"seed": True}, {"seed": 1.5}, {"parameters": {"scale": float("nan")}}):
        bad_pre_rec = ProvenanceRecord(
            asset_path="rock_albedo.png", asset_kind="texture", sha256=rec.sha256,
            size_bytes=rec.size_bytes, tier=2, license="MIT", provider="offline_mock_visual", model="v1", **bad_kw,
        )
        try:
            validate_pre_publish(asset, asset, bad_pre_rec, project_root=work)
            raise AssertionError(f"validate_pre_publish accepted bad record: {bad_kw}")
        except ProvenanceError:
            pass

    # Versioned Linux shared libraries (`.so.1`, `.so.3.7.10`) banned while `x.a.json` stays allowed!
    assert is_banned_asset_path("libfoo.so.1") and is_banned_asset_path("libdemo.so.3.7.10")
    assert not is_banned_asset_path("assets/x.a.json")

    # Simulated persistent ENOSPC AND fsync_dir EIO inside publish_asset_and_sidecar MUST leave original pair 100% intact!
    import tools.flintwake.forge.provenance as _prov_mod
    new_png_bytes = encode_png_rgba(16, 16, bytes([20, 40, 60, 255] * 256))
    staged_new = work / "_staged_new.png"
    staged_new.write_bytes(new_png_bytes)
    new_rec = ProvenanceRecord(
        asset_path="rock_albedo.png", asset_kind="texture", sha256=sha256_file(staged_new),
        size_bytes=len(new_png_bytes), tier=2, license="MIT", provider="offline_mock_visual", model="v1",
    )
    # 1. Persistent ENOSPC on mkstemp (2nd temp file fails AND any fallback allocation would fail!).
    orig_mkstemp = _prov_mod.tempfile.mkstemp
    mk_calls = {"n": 0}
    def _fail_second_mkstemp(*a, **kw):
        mk_calls["n"] += 1
        if mk_calls["n"] >= 2:
            raise OSError(28, "No space left on device")
        return orig_mkstemp(*a, **kw)
    _prov_mod.tempfile.mkstemp = _fail_second_mkstemp  # type: ignore[assignment]
    try:
        try:
            publish_asset_and_sidecar(staged_new, new_png_bytes, asset, new_rec, project_root=work)
            raise AssertionError("Expected simulated persistent ENOSPC failure!")
        except OSError:
            pass
    finally:
        _prov_mod.tempfile.mkstemp = orig_mkstemp  # type: ignore[assignment]
    assert sha256_file(asset) == good_sha_before and sha256_file(sc) == good_sc_sha_before

    # 2. Directory fsync EIO AFTER both replaces MUST roll back BOTH asset & sidecar AND propagate rollback fsync_dir error!
    orig_fsync_dir = _prov_mod.fsync_dir
    def _fail_fsync_eio(_d):
        raise OSError(5, "Input/output error")
    _prov_mod.fsync_dir = _fail_fsync_eio  # type: ignore[assignment]
    try:
        try:
            publish_asset_and_sidecar(staged_new, new_png_bytes, asset, new_rec, project_root=work)
            raise AssertionError("Expected simulated fsync_dir EIO failure!")
        except OSError as eio_exc:
            assert "rollback failed" in str(eio_exc).lower(), f"Rollback fsync_dir error swallowed: {eio_exc}"
    finally:
        _prov_mod.fsync_dir = orig_fsync_dir  # type: ignore[assignment]
    assert sha256_file(asset) == good_sha_before and sha256_file(sc) == good_sc_sha_before, "fsync_dir EIO corrupted asset/sidecar pair!"
    ok_after_rb, errs_after_rb, _ = verify_asset_provenance(asset, project_root=work)
    assert ok_after_rb, errs_after_rb

    # 2b. Mismatched `staged_bytes != staged_asset_path.read_bytes()` MUST fail BEFORE touching destination!
    try:
        publish_asset_and_sidecar(staged_new, b"tampered_bytes", asset, new_rec, project_root=work)
        raise AssertionError("publish_asset_and_sidecar accepted mismatched staged_bytes!")
    except ProvenanceError:
        pass
    assert sha256_file(asset) == good_sha_before and sha256_file(sc) == good_sc_sha_before

    # 2c. Persistent ENOSPC starting at sidecar replace AND preventing backup restore MUST preserve `.bak_fw_a_*` recovery backup!
    orig_replace = _prov_mod.os.replace
    rep_calls = {"n": 0}
    def _fail_sidecar_and_rollback(src, dst):
        rep_calls["n"] += 1
        if rep_calls["n"] >= 2:
            raise OSError(28, "No space left on device")
        return orig_replace(src, dst)
    _prov_mod.os.replace = _fail_sidecar_and_rollback  # type: ignore[assignment]
    try:
        try:
            publish_asset_and_sidecar(staged_new, new_png_bytes, asset, new_rec, project_root=work)
            raise AssertionError("Expected failed sidecar replace + failed rollback!")
        except OSError as rb_exc:
            assert "rollback failed" in str(rb_exc).lower() and "preserved recovery backups" in str(rb_exc).lower(), rb_exc
    finally:
        _prov_mod.os.replace = orig_replace  # type: ignore[assignment]
    surviving_baks = list(asset.parent.glob(".bak_fw_a_*"))
    assert len(surviving_baks) == 1, f"Failed rollback should leave one asset recovery backup: {surviving_baks}"
    assert sha256_file(surviving_baks[0]) == good_sha_before, "Recovery backup bytes did not match original!"
    # Restore original asset from preserved recovery backup and clean up test backups.
    orig_replace(surviving_baks[0], asset)
    for sb in list(asset.parent.glob(".bak_fw_*")):
        sb.unlink(missing_ok=True)
    assert sha256_file(asset) == good_sha_before and sha256_file(sc) == good_sc_sha_before

    # 3. Rootless publish naming another filename MUST fail BEFORE replacing destination!
    wrong_name_rec = ProvenanceRecord(
        asset_path="different_name.png", asset_kind="texture", sha256=sha256_file(staged_new),
        size_bytes=len(new_png_bytes), tier=2, license="MIT", provider="offline_mock_visual", model="v1",
    )
    try:
        publish_asset_and_sidecar(staged_new, new_png_bytes, asset, wrong_name_rec, project_root=None)
        raise AssertionError("Rootless publish accepted mismatched asset_path filename!")
    except ProvenanceError:
        pass
    assert sha256_file(asset) == good_sha_before and sha256_file(sc) == good_sc_sha_before
    staged_new.unlink(missing_ok=True)

    # Collision-resistant asset_id: a/b.png != a_b.png!
    assert make_asset_id("a/b.png", "texture") != make_asset_id("a_b.png", "texture")

    # Exact `forma` matching: "performance" provider must NOT trigger GPL forma rule!
    perf_rec = ProvenanceRecord(
        asset_path="rock_albedo.png",
        asset_kind="texture",
        sha256=rec.sha256,
        size_bytes=rec.size_bytes,
        tier=2,
        license="MIT",
        provider="high_performance_baker",
        model="v1",
    )
    write_provenance(asset, perf_rec, project_root=work)

    # Strict Tier-0 allowlist (only MIT / Apache-2.0 / BSD-3): CC0-1.0 / Zlib / GPL-3.0 rejected in Tier 0!
    for bad_lic in ("CC0-1.0", "Zlib", "GPL-3.0", "MPL-2.0"):
        bad_t0 = ProvenanceRecord(
            asset_path="rock_albedo.png", asset_kind="texture", sha256=rec.sha256,
            size_bytes=rec.size_bytes, tier=0, license=bad_lic, provider="core", model="v1",
        )
        try:
            write_provenance(asset, bad_t0, project_root=work)
            raise AssertionError(f"Non-Tier-0 license {bad_lic!r} accepted in Tier 0!")
        except QuarantineViolationError:
            pass

    # NFKC + separator-stripped Tier-3 quarantine catches obfuscated separator & zero-width markers!
    t3_obfuscated = get_tier3_markers()[0].replace("-", "_") + "\u200b"
    bad_t3 = ProvenanceRecord(
        asset_path="rock_albedo.png", asset_kind="texture", sha256=rec.sha256,
        size_bytes=rec.size_bytes, tier=2, license="MIT", provider=t3_obfuscated, model="v1",
    )
    try:
        write_provenance(asset, bad_t3, project_root=work)
        raise AssertionError("Obfuscated Tier-3 marker evaded quarantine!")
    except QuarantineViolationError:
        pass

    # Strict `forma` GPL-3.0 boundary: 12-byte stub REJECTED; real validated GLB ACCEPTED!
    stub_glb = work / "stub.glb"
    stub_glb.write_bytes(b"glTF\x02\x00\x00\x00\x0c\x00\x00\x00")
    try:
        write_provenance(
            stub_glb,
            ProvenanceRecord(
                asset_path="stub.glb", asset_kind="mesh", sha256=sha256_file(stub_glb),
                size_bytes=stub_glb.stat().st_size, tier=2, license="GPL-3.0",
                provider="forma_external_cli", model="forma-cli",
                process_boundary={"isolated_subprocess": True, "output_format": "glb", "core_coupling": False, "skill_md_copied": False},
            ),
            project_root=work,
        )
        raise AssertionError("12-byte stub GLB accepted under forma!")
    except QuarantineViolationError:
        pass

    real_glb = work / "forma_prop.glb"
    real_glb.write_bytes(generate_procedural_glb("forma monolith", seed=9))
    write_provenance(
        real_glb,
        ProvenanceRecord(
            asset_path="forma_prop.glb", asset_kind="mesh", sha256=sha256_file(real_glb),
            size_bytes=real_glb.stat().st_size, tier=2, license="GPL-3.0",
            provider="forma_external_cli", model="forma-cli",
            process_boundary={"isolated_subprocess": True, "output_format": "glb", "core_coupling": False, "skill_md_copied": False},
        ),
        project_root=work,
    )

    # Copyleft variants in license & weights_license + nested source_inputs Tier-3 markers rejected!
    for copyleft_lic in (
        "GNU " + "Affero General Public License",
        "GNU " + "Library General Public License",
        "Creative Commons " + "Attribution-" + "ShareAlike 4.0",
        "EUPL-1.2",
        "MPL-1.1",
        "EPL-1.0",
    ):
        bad_cp = ProvenanceRecord(
            asset_path="rock_albedo.png", asset_kind="texture", sha256=rec.sha256,
            size_bytes=rec.size_bytes, tier=2, license="MIT", weights_license=copyleft_lic,
            provider="custom_worker", model="v1",
        )
        try:
            write_provenance(asset, bad_cp, project_root=work)
            raise AssertionError(f"Copyleft weights_license {copyleft_lic!r} accepted outside forma GLB boundary!")
        except QuarantineViolationError:
            pass

    t3_banned_tool = next(m for m in get_tier3_markers() if m.lower().endswith("gen"))
    nested_t3 = ProvenanceRecord(
        asset_path="rock_albedo.png", asset_kind="texture", sha256=rec.sha256,
        size_bytes=rec.size_bytes, tier=2, license="MIT", provider="clean_prov", model="v1",
        source_inputs=[{"nested": {"tool": t3_banned_tool}}],
    )
    try:
        write_provenance(asset, nested_t3, project_root=work)
        raise AssertionError("Nested source_inputs Tier-3 marker evaded quarantine!")
    except QuarantineViolationError:
        pass

    # Nested structured source_inputs lineage quarantine (scalar AND list/dict values: tier=3, Tier-0 non-MIT, CC-BY-NC, GPL) + refresh_token/password!
    for bad_lineage_kw in (
        {"output_rights": "noncommercial"},
        {"source_inputs": [{"tier": 3, "license": "MIT"}]},
        {"source_inputs": [{"tier": 0, "license": "CC0-1.0"}]},
        {"source_inputs": [{"tier": [0], "license": ["CC0-1.0"]}]},
        {"source_inputs": [{"tier": [], "license": "MIT"}]},
        {"source_inputs": [{"tier": 2, "license": "CC-BY-NC-4.0"}]},
        {"source_inputs": [{"tier": 2, "license": ["CC-BY-NC-4.0"]}]},
        {"source_inputs": [{"nested": {"license": "GPL-3.0"}}]},
        {"source_inputs": [{"nested": {"license": ["GPL-3.0"]}}]},
        {"source_inputs": [{"output_rights": ["noncommercial"]}]},
        {"parameters": {"refresh_token": "tok_secret_value_1234"}},
        {"parameters": {"password": "my_secret_password"}},
    ):
        bad_lin = ProvenanceRecord(
            asset_path="rock_albedo.png", asset_kind="texture", sha256=rec.sha256,
            size_bytes=rec.size_bytes, tier=2, license="MIT", provider="clean_prov", model="v1", **bad_lineage_kw,
        )
        try:
            write_provenance(asset, bad_lin, project_root=work)
            raise AssertionError(f"Prohibited lineage/secret accepted: {bad_lineage_kw}")
        except ProvenanceError:
            pass

    # Rootless verification rejects sidecar naming a different asset, AND missing asset_id/revision is NOT synthesized!
    other_asset = work / "renamed.png"
    other_asset.write_bytes(asset.read_bytes())
    other_sc = sidecar_path_for(other_asset)
    other_sc.write_text(sc.read_text(encoding="utf-8"), encoding="utf-8")
    ok_ren, errs_ren, _ = verify_asset_provenance(other_asset, project_root=None)
    assert not ok_ren and any("mismatch" in e.lower() for e in errs_ren), errs_ren
    other_asset.unlink()
    other_sc.unlink()
    complete = sc.read_text(encoding="utf-8")
    assert verify_asset_provenance(asset, project_root=None)[0]
    for missing in ("asset_id", "revision"):
        sc.write_text(json.dumps({k: v for k, v in json.loads(complete).items() if k != missing}), encoding="utf-8")
        ok_noid, errs_noid, _ = verify_asset_provenance(asset, project_root=None)
        assert not ok_noid, (missing, errs_noid)
    sc.write_text(complete, encoding="utf-8")

    # Escaped `\nsk_...` & `\tAIza...` inside JSON sidecar AND secrets in revision/sha256 MUST be caught & redacted!
    for escaped_val in ("prefix\nsk_elevenlabs_escapedsecret99999", "prefix\tAIzaSyEscapedGoogleKey1234567890"):
        raw_sidecar = json.loads(sc.read_text(encoding="utf-8"))
        raw_sidecar["prompt"] = escaped_val
        sc.write_text(json.dumps(raw_sidecar), encoding="utf-8")
        ok_sec, errs_sec, _ = verify_asset_provenance(asset, project_root=work)
        assert not ok_sec and errs_sec == [
            "Raw unredacted secret pattern found on disk in rock_albedo.png.provenance.json",
            "Unredacted secret pattern found in decoded fields of rock_albedo.png.provenance.json",
            "prompt_sha256 mismatch against prompt",
            "Provenance record contains an unredacted secret or credential pattern",
        ], (escaped_val, errs_sec)
        assert all("escapedsecret99999" not in e and "EscapedGoogleKey" not in e for e in errs_sec), errs_sec

    # Nonexistent directory fails closed in verify_directory_provenance!
    missing_rep = verify_directory_provenance(work / "does_not_exist", strict_missing=True)
    assert missing_rep["ok"] is False
    print("  PASS 3-PROVENANCE (strict Tier-0/NFKC Tier-3, real-GLB forma gate, raw-secret scan, .import/.uid/.godot protected)", flush=True)


def test_3_validators_hardened(base_work: pathlib.Path) -> None:
    print("[3-VALIDATORS] Testing hardened PNG/normal/depth/checkerboard/SVG/GLB/WAV/motion validators...", flush=True)
    work = base_work / "validators"
    work.mkdir(parents=True)
    vp = OfflineMockVisualProvider()
    ap = OfflineMockAudioProvider()

    # Positive generation across all 10 visual kinds + 3 audio kinds.
    for kind, fname, opts in (
        ("texture", "albedo.png", {}),
        ("texture", "cutout.png", {"require_cutout": True, "background": "transparent"}),
        ("normal_map", "normal.png", {"space": "tangent", "y_convention": "up"}),
        ("depth_map", "depth.png", {"near": 0.1, "far": 50.0, "units": "meters"}),
        ("mask", "mask.png", {}),
        ("svg", "emblem.svg", {}),
        ("mesh", "monolith.glb", {"size": [1.0, 1.5, 1.0]}),
        ("rig", "character_rig.glb", {"size": [1.0, 1.8, 1.0]}),
        ("motion_clip", "idle.motion.json", {"frames": 24, "fps": 24.0}),
        ("shader", "rock.gdshader", {}),
        ("ui_spec", "hud.json", {}),
    ):
        res = vp.generate(kind, f"test {kind}", work / fname, project_root=work, width=64, height=64, seed=7, options=opts)
        assert res.validation.ok, f"{kind} failed: {res.validation.to_dict()}"

    for fn, fname in (
        (lambda p: ap.generate_voice("Systems nominal.", p, project_root=work, seed=7), "voice.wav"),
        (lambda p: ap.generate_sfx("metal latch click", p, project_root=work, duration_sec=0.4, seed=7), "sfx.wav"),
        (lambda p: ap.generate_music("calm northern lake theme", p, project_root=work, duration_sec=1.0, seed=7), "music.wav"),
    ):
        res = fn(work / fname)
        assert res.validation.ok and res.dims["sample_rate"] == 48000, res.to_dict()

    # Regression 1: Bad PNG CRC rejected!
    good_png = bytearray((work / "albedo.png").read_bytes())
    good_png[29] ^= 0xFF  # flip IHDR CRC byte
    bad_crc = work / "bad_crc.png"
    bad_crc.write_bytes(bytes(good_png))
    assert not validate_png_texture(bad_crc).ok

    # Regression 2: 2D checkerboard caught, while 16-px vertical stripes are NOT false-flagged!
    cb = bytearray(64 * 64 * 4)
    stripes = bytearray(64 * 64 * 4)
    for y in range(64):
        for x in range(64):
            off = (y * 64 + x) * 4
            c_cb = 240 if (((x // 10) + (y // 10)) & 1) == 0 else 190
            c_st = 240 if ((x // 16) & 1) == 0 else 190
            cb[off : off + 4] = bytes((c_cb, c_cb, c_cb, 255))
            stripes[off : off + 4] = bytes((c_st, c_st, c_st, 255))
    cb_p, st_p = work / "cb10.png", work / "stripes16.png"
    cb_p.write_bytes(encode_png_rgba(64, 64, bytes(cb)))
    st_p.write_bytes(encode_png_rgba(64, 64, bytes(stripes)))
    r_cb = validate_png_texture(cb_p, require_alpha=True)
    assert not r_cb.ok and any(f.code == "fake_checkerboard_alpha" for f in r_cb.findings), r_cb.to_dict()
    r_st = validate_png_texture(st_p)
    assert r_st.ok and not any(f.code == "fake_checkerboard_alpha" for f in r_st.findings), r_st.to_dict()

    # Regression 3: Periodic alternating-column broken normal map caught (exact streaming, zero stride aliasing!).
    nrm_bad = bytearray(64 * 64 * 4)
    for y in range(64):
        for x in range(64):
            off = (y * 64 + x) * 4
            nrm_bad[off : off + 4] = bytes((128, 128, 255, 255)) if (x % 2 == 0) else bytes((128, 128, 128, 255))
    nrm_p = work / "periodic_bad_nrm.png"
    nrm_p.write_bytes(encode_png_rgba(64, 64, bytes(nrm_bad)))
    assert not validate_normal_map(nrm_p, space="tangent").ok

    # Regression 4: Camera-space normal map rejected unless allow_unreprojected_camera=True; colorful RGB depth rejected!
    assert not validate_normal_map(work / "normal.png", space="camera").ok
    color_depth = work / "color_depth.png"
    color_depth.write_bytes(encode_png_rgba(32, 32, bytes([(i % 256) for i in range(32 * 32 * 4)])))
    assert not validate_depth_map(color_depth).ok
    assert not validate_depth_map(work / "depth.png", near=float("nan"), far=10.0).ok

    # Regression 4b: Opposite normal Y conventions & depth polarity/encoding generate distinct bytes!
    n_up = vp.generate("normal_map", "granite", work / "n_up.png", project_root=work, width=32, height=32, seed=7, options={"y_convention": "up"})
    n_dn = vp.generate("normal_map", "granite", work / "n_dn.png", project_root=work, width=32, height=32, seed=7, options={"y_convention": "down"})
    assert n_up.sha256 != n_dn.sha256, "Opposite normal Y conventions produced identical bytes!"
    d_w = vp.generate("depth_map", "granite", work / "d_w.png", project_root=work, width=32, height=32, seed=7, options={"near_is_white": True, "encoding": "linear"})
    d_b = vp.generate("depth_map", "granite", work / "d_b.png", project_root=work, width=32, height=32, seed=7, options={"near_is_white": False, "encoding": "linear"})
    d_inv = vp.generate("depth_map", "granite", work / "d_inv.png", project_root=work, width=32, height=32, seed=7, options={"near_is_white": True, "encoding": "inverse"})
    assert len({d_w.sha256, d_b.sha256, d_inv.sha256}) == 3, "Opposite depth polarity/encoding produced identical bytes!"

    # Regression 5: External SVG paint reference & empty SVG rejected!
    ext_svg = work / "ext_paint.svg"
    ext_svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10" fill="url(https://evil.example/g#a)"/></svg>', encoding="utf-8")
    assert not validate_svg(ext_svg).ok
    empty_svg = work / "empty.svg"
    empty_svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"></svg>', encoding="utf-8")
    assert not validate_svg(empty_svg).ok

    # Regression 6: GLB with declared buffer=1B < bufferView=48B AND non-VEC3 POSITION rejected!
    bad_gltf = json.dumps({
        "asset": {"version": "2.0"},
        "buffers": [{"byteLength": 1}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": 48}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": 4, "type": "SCALAR"}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
    }, separators=(",", ":")).encode("utf-8")
    while len(bad_gltf) % 4 != 0:
        bad_gltf += b" "
    bin_pad = b"\x00" * 48
    glb_b = struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(bad_gltf) + 8 + len(bin_pad)) + struct.pack("<I4s", len(bad_gltf), b"JSON") + bad_gltf + struct.pack("<I4s", len(bin_pad), b"BIN\x00") + bin_pad
    bad_glb = work / "bad_nested.glb"
    bad_glb.write_bytes(glb_b)
    short_rep = validate_glb(bad_glb)
    assert not short_rep.ok and any(f.code == "glb_bufferview_oob" for f in short_rep.findings), short_rep.findings

    # Regression 6b: GLB with invalid primitive mode (99), null buffer byteLength, & non-finite TEXCOORD_0 UV rejected!
    def _pack_glb(doc: dict, bin_bytes: bytes) -> bytes:
        jb = json.dumps(doc, separators=(",", ":")).encode("utf-8")
        while len(jb) % 4 != 0:
            jb += b" "
        bb = bin_bytes + (b"\x00" * ((4 - (len(bin_bytes) % 4)) % 4))
        return struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(jb) + 8 + len(bb)) + struct.pack("<I4s", len(jb), b"JSON") + jb + struct.pack("<I4s", len(bb), b"BIN\x00") + bb

    # The buffer above ends the reading early, so type and component type get files of their own.
    for pos_name, pos_component, pos_type, pos_code in (
        ("scalar_position.glb", 5126, "SCALAR", "glb_accessor_wrong_type"),
        ("short_position.glb", 5123, "VEC3", "glb_accessor_wrong_component"),
    ):
        pos_glb = work / pos_name
        pos_glb.write_bytes(_pack_glb({
            "asset": {"version": "2.0"},
            "buffers": [{"byteLength": 48}],
            "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": 48}],
            "accessors": [{"bufferView": 0, "componentType": pos_component, "count": 3, "type": pos_type}],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        }, bin_pad))
        pos_rep = validate_glb(pos_glb)
        assert not pos_rep.ok and any(f.code == pos_code for f in pos_rep.findings), (pos_name, pos_rep.findings)

    pos_3 = struct.pack("<9f", 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    nan_uv = struct.pack("<6f", 0.0, 0.0, float("nan"), 0.5, 1.0, 1.0)
    bad_mode_glb = work / "bad_mode.glb"
    bad_mode_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "buffers": [{"byteLength": len(pos_3)}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}],
        "meshes": [{"primitives": [{"mode": 99, "attributes": {"POSITION": 0}}]}],
    }, pos_3))
    assert not validate_glb(bad_mode_glb).ok

    null_buf_glb = work / "null_buf.glb"
    null_buf_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "buffers": [{"byteLength": None}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
    }, pos_3))
    assert not validate_glb(null_buf_glb).ok

    nan_uv_glb = work / "nan_uv.glb"
    nan_uv_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "buffers": [{"byteLength": len(pos_3) + len(nan_uv)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(nan_uv)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5126, "count": 3, "type": "VEC2"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "TEXCOORD_0": 1}}]}],
    }, pos_3 + nan_uv))
    assert not validate_glb(nan_uv_glb).ok

    # Regression 6c: GLB invalid scene root, invalid skin/joint, unskinned rig, meshless skin node, OOB JOINTS_0, strip idx, zero idx, & bad extensionsRequired!
    assert not validate_glb(work / "monolith.glb", require_skin=True).ok
    assert validate_glb(work / "character_rig.glb", require_skin=True).ok
    j_oob = struct.pack("<12B", 99, 0, 0, 0, 99, 0, 0, 0, 99, 0, 0, 0)
    w_ok = struct.pack("<12f", 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)
    rig_oob_bin = pos_3 + j_oob + w_ok
    rig_oob_glb = work / "rig_oob_joint.glb"
    rig_oob_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}],
        "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(rig_oob_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_oob)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_oob), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, rig_oob_bin))
    assert not validate_glb(rig_oob_glb, require_skin=True).ok

    meshless_skin_glb = work / "meshless_skin.glb"
    j_zero = b"\x00" * 12
    ms_bin = pos_3 + j_zero + w_ok
    meshless_skin_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "nodes": [{"mesh": 0}, {"skin": 0}, {"name": "Bone0"}],
        "skins": [{"joints": [2]}],
        "buffers": [{"byteLength": len(ms_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, ms_bin))
    assert not validate_glb(meshless_skin_glb, require_skin=True).ok

    # Verify NB3 requested raster dims apply to albedo, normal_map, depth_map, AND mask (incl. explicit 1K -> >=1024)!
    for rk, rfile in (("texture", "albedo.png"), ("normal_map", "normal.png"), ("depth_map", "depth.png"), ("mask", "mask.png")):
        assert not vp._validate_by_kind(work / rfile, rk, {"expected_dims": (2048, 2048)}, project_root=work).ok, rk
        assert not vp._validate_by_kind(work / rfile, rk, {"_min_max_dim": 1024}, project_root=work).ok, (rk, "1K")

    # Pre-dispatch directory-name Tier-3 quarantine catches cleanly named file inside prohibited directory!
    from tools.flintwake.forge.providers.visual import _quarantine_and_collect_source_inputs
    t3_dir = work / get_tier3_markers()[0]
    t3_dir.mkdir(exist_ok=True)
    clean_in_t3 = t3_dir / "clean_rock.png"
    clean_in_t3.write_bytes((work / "albedo.png").read_bytes())
    try:
        _quarantine_and_collect_source_inputs([clean_in_t3], work, "nano_banana_3")
        raise AssertionError("Cleanly named file inside Tier-3-marked directory evaded pre-dispatch quarantine!")
    except QuarantineViolationError:
        pass

    # Regression 6d: GLB rig tiny positive weight (5e-7) on OOB joint 99, sparse JOINTS_0 override,
    # unreachable skinned node, and explicit empty `scenes: []` ALL rejected under `require_skin=True`!
    w_tiny_oob = struct.pack("<12f", 1.0 - 5e-7, 5e-7, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)
    j_tiny_oob = struct.pack("<12B", 0, 99, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    tiny_bin = pos_3 + j_tiny_oob + w_tiny_oob
    tiny_oob_glb = work / "rig_tiny_weight_oob.glb"
    tiny_oob_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}],
        "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(tiny_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_tiny_oob)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_tiny_oob), "byteLength": len(w_tiny_oob)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, tiny_bin))
    assert not validate_glb(tiny_oob_glb, require_skin=True).ok, "Positive weight 5e-7 on OOB joint 99 accepted!"

    sparse_j_glb = work / "rig_sparse_joints.glb"
    sparse_j_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}],
        "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(ms_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4", "sparse": {"count": 1, "indices": {"bufferView": 1, "componentType": 5121}, "values": {"bufferView": 1}}},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, ms_bin))
    sparse_report = validate_glb(sparse_j_glb, require_skin=True)
    assert not sparse_report.ok and "glb_unsupported_sparse_accessor" in str(sparse_report), f"Sparse JOINTS_0 override accepted: {sparse_report}"

    for unreach_name, unreach_scenes in (
        ("rig_unreachable_skin.glb", [{"nodes": [2]}]),
        ("rig_empty_scenes.glb", []),
    ):
        up = work / unreach_name
        doc_u = {
            "asset": {"version": "2.0"},
            "scenes": unreach_scenes,
            "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}, {"name": "DummyRoot"}],
            "skins": [{"joints": [1]}],
            "buffers": [{"byteLength": len(ms_bin)}],
            "bufferViews": [
                {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
                {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
                {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
            ],
            "accessors": [
                {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
                {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
                {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
            ],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
        }
        if unreach_scenes:
            doc_u["scene"] = 0
        up.write_bytes(_pack_glb(doc_u, ms_bin))
        assert not validate_glb(up, require_skin=True).ok, f"{unreach_name} accepted!"

    # Regression 6e (v7): Joint/skeleton exclusively in inactive scene[1], OOB joint in JOINTS_1/WEIGHTS_1,
    # AND zero-count JOINTS_0 at end of BIN chunk (no uncaught struct.error crash!) ALL cleanly rejected!
    unreach_joint_glb = work / "rig_joint_other_scene.glb"
    unreach_joint_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}, {"nodes": [1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "BoneInOtherScene"}],
        "skins": [{"joints": [1], "skeleton": 1}],
        "buffers": [{"byteLength": len(ms_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, ms_bin))
    rep_uj = validate_glb(unreach_joint_glb, require_skin=True)
    assert not rep_uj.ok and any(f.code == "glb_unreachable_skin_joint" for f in rep_uj.findings), rep_uj.findings

    w_half = struct.pack("<12f", 0.5, 0, 0, 0, 0.5, 0, 0, 0, 0.5, 0, 0, 0)
    j1_oob = struct.pack("<12B", 99, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    j1_bin = pos_3 + j_zero + w_half + j1_oob + w_half
    j1_glb = work / "rig_joints1_oob.glb"
    j1_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}],
        "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(j1_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_half)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero) + len(w_half), "byteLength": len(j1_oob)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero) + len(w_half) + len(j1_oob), "byteLength": len(w_half)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
            {"bufferView": 3, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 4, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2, "JOINTS_1": 3, "WEIGHTS_1": 4}}]}],
    }, j1_bin))
    rep_j1 = validate_glb(j1_glb, require_skin=True)
    assert not rep_j1.ok and any(f.code == "glb_joint_index_oob" for f in rep_j1.findings), rep_j1.findings

    zero_j_bin = pos_3 + w_ok
    zero_j_glb = work / "rig_zero_joints_eof.glb"
    zero_j_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}],
        "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(zero_j_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(w_ok)},
            {"buffer": 0, "byteOffset": len(zero_j_bin), "byteLength": 0},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5126, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5121, "count": 0, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 2, "WEIGHTS_0": 1}}]}],
    }, zero_j_bin))
    assert not validate_glb(zero_j_glb, require_skin=True).ok, "Zero-count JOINTS_0 at EOF accepted or crashed!"

    # Regression 6f (v7): Exact unrounded cutout fraction (256x256 with 327 opaque pixels = 0.0049896 < 0.005,
    # which rounds to 0.005 at 4 decimals!) MUST fail direct validation AND record cutout_valid=False!
    rgba_327 = bytearray(256 * 256 * 4)
    for pi in range(327):
        rgba_327[pi * 4 : pi * 4 + 4] = bytes((200, 180, 160, 255))
    cutout_327 = work / "cutout_327_of_65536.png"
    cutout_327.write_bytes(encode_png_rgba(256, 256, bytes(rgba_327)))
    rep_327 = validate_png_texture(cutout_327, require_alpha=True, require_cutout=True)
    assert not rep_327.ok and rep_327.metrics.get("cutout_valid") is False, rep_327.metrics
    assert rep_327.metrics["alpha_opaque_pixels"] == 327 and rep_327.metrics["alpha_opaque_fraction"] < 0.005

    # Regression 6g (v8): Multi-primitive GLB w/ prim[1] having ONLY JOINTS_1/WEIGHTS_1 (no JOINTS_0),
    # skeleton-only unreachable, valid 8-influence rig (positive test!), 5000-digit suffix (no ValueError!),
    # AND 64x64 baked checkerboard w/ 64 transparent pixels (`cutout_valid=False`)!
    multi_prim_bad_glb = work / "rig_multiprim_j1_only.glb"
    mp_bin = pos_3 + j_zero + w_ok
    multi_prim_bad_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}],
        "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(mp_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [
            {"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}},
            {"attributes": {"POSITION": 0, "JOINTS_1": 1, "WEIGHTS_1": 2}},
        ]}],
    }, mp_bin))
    rep_mp = validate_glb(multi_prim_bad_glb, require_skin=True)
    assert not rep_mp.ok and any(f.code == "glb_missing_primary_skin_set" for f in rep_mp.findings), rep_mp.findings

    # Positive 8-influence rig test: 8 DISTINCT joints in one hierarchy (JOINTS_0=[0,1,2,3], JOINTS_1=[4,5,6,7], weights=0.125 each)!
    j_set0 = struct.pack("<4B", 0, 1, 2, 3) * 3
    j_set1 = struct.pack("<4B", 4, 5, 6, 7) * 3
    w_eighth = struct.pack("<4f", 0.125, 0.125, 0.125, 0.125) * 3
    j1_valid_bin = pos_3 + j_set0 + w_eighth + j_set1 + w_eighth
    j1_valid_glb = work / "rig_8_influence_valid.glb"
    j1_valid_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1]}],
        "nodes": [
            {"mesh": 0, "skin": 0},
            {"name": "Bone0", "children": [2, 3, 4, 5, 6, 7, 8]},
            {"name": "Bone1"}, {"name": "Bone2"}, {"name": "Bone3"},
            {"name": "Bone4"}, {"name": "Bone5"}, {"name": "Bone6"}, {"name": "Bone7"},
        ],
        "skins": [{"joints": [1, 2, 3, 4, 5, 6, 7, 8], "skeleton": 1}],
        "buffers": [{"byteLength": len(j1_valid_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_set0)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_set0), "byteLength": len(w_eighth)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_set0) + len(w_eighth), "byteLength": len(j_set1)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_set0) + len(w_eighth) + len(j_set1), "byteLength": len(w_eighth)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
            {"bufferView": 3, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 4, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2, "JOINTS_1": 3, "WEIGHTS_1": 4}}]}],
    }, j1_valid_bin))
    assert validate_glb(j1_valid_glb, require_skin=True).ok, "Valid 8-influence rig rejected!"

    # Skeleton-only unreachable (joint 1 IS in scene 0, skeleton 2 is ONLY in scene 1) & 5000-digit JOINTS suffix!
    skel_only_glb = work / "rig_skeleton_only_unreach.glb"
    skel_only_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1]}, {"nodes": [2]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}, {"name": "SkelInScene1"}],
        "skins": [{"joints": [1], "skeleton": 2}],
        "buffers": [{"byteLength": len(mp_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, mp_bin))
    rep_sk = validate_glb(skel_only_glb, require_skin=True)
    assert not rep_sk.ok and any(f.code == "glb_unreachable_skeleton" for f in rep_sk.findings), rep_sk.findings

    huge_suffix_glb = work / "rig_huge_suffix.glb"
    huge_suffix_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}],
        "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(mp_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2, "JOINTS_" + ("9" * 5000): 1}}]}],
    }, mp_bin))
    assert not validate_glb(huge_suffix_glb, require_skin=True).ok

    # 64x64 baked checkerboard with 64 transparent pixels (interior, top-row, 1px shifted, AND 2px solid white border) MUST fail direct cutout & mark cutout_valid=False!
    for cb_lbl, make_px in (
        ("interior", lambda xx, yy: (0, 0, 0, 0) if (28 <= yy < 36 and 28 <= xx < 36) else ((204, 204, 204, 255) if (((xx // 8) + (yy // 8)) % 2 == 0) else (153, 153, 153, 255))),
        ("top_row", lambda xx, yy: (0, 0, 0, 0) if (yy == 0) else ((204, 204, 204, 255) if (((xx // 8) + (yy // 8)) % 2 == 0) else (153, 153, 153, 255))),
        ("shifted_1px_top_row", lambda xx, yy: (0, 0, 0, 0) if (yy == 0) else ((204, 204, 204, 255) if ((((xx + 1) // 8) + (yy // 8)) % 2 == 0) else (153, 153, 153, 255))),
        ("white_border_2px", lambda xx, yy: (0, 0, 0, 0) if (28 <= yy < 36 and 28 <= xx < 36) else ((255, 255, 255, 255) if (xx < 2 or xx >= 62 or yy < 2 or yy >= 62) else ((204, 204, 204, 255) if (((xx // 8) + (yy // 8)) % 2 == 0) else (153, 153, 153, 255)))),
        ("white_border_2px_shift1", lambda xx, yy: (0, 0, 0, 0) if (28 <= yy < 36 and 28 <= xx < 36) else ((255, 255, 255, 255) if (xx < 2 or xx >= 62 or yy < 2 or yy >= 62) else ((255, 255, 255, 255) if ((((xx + 1) // 8) + (yy // 8)) % 2 == 0) else (204, 204, 204, 255)))),
    ):
        cb_rgba = bytearray()
        for yy in range(64):
            for xx in range(64):
                cb_rgba.extend(make_px(xx, yy))
        cb64_path = work / f"baked_cb_64_{cb_lbl}.png"
        cb64_path.write_bytes(encode_png_rgba(64, 64, bytes(cb_rgba)))
        rep_cb_dir = validate_png_texture(cb64_path, require_alpha=True, require_cutout=True)
        rep_cb_plain = validate_png_texture(cb64_path, require_alpha=False, require_cutout=False)
        assert not rep_cb_dir.ok and rep_cb_plain.metrics.get("cutout_valid") is False, (cb_lbl, rep_cb_dir.findings, rep_cb_plain.metrics)

    # v11 Regression: 32x32 white/gray checkerboard (4px & 8px tiles) + 2px solid white border + centered 8x8 transparent patch MUST fail cutout!
    for tile_sz in (4, 8):
        cb32 = bytearray()
        for yy in range(32):
            for xx in range(32):
                if 12 <= yy < 20 and 12 <= xx < 20:
                    cb32.extend((0, 0, 0, 0))
                elif xx < 2 or xx >= 30 or yy < 2 or yy >= 30:
                    cb32.extend((255, 255, 255, 255))
                else:
                    v = 255 if (((xx // tile_sz) + (yy // tile_sz)) % 2 == 0) else 204
                    cb32.extend((v, v, v, 255))
        cb32_p = work / f"baked_cb_32_t{tile_sz}_border2.png"
        cb32_p.write_bytes(encode_png_rgba(32, 32, bytes(cb32)))
        r32_d = validate_png_texture(cb32_p, require_alpha=True, require_cutout=True)
        r32_p = validate_png_texture(cb32_p, require_alpha=False, require_cutout=False)
        assert not r32_d.ok and r32_p.metrics.get("cutout_valid") is False, (tile_sz, r32_d.findings, r32_p.metrics)

    # v12 Regression: 2048x2048 32px checkerboard with centered 512px transparent vertical strip (cols 768..1279) MUST fail cutout!
    w2k, h2k = 2048, 2048
    row_a = bytearray()
    row_b = bytearray()
    for bx in range(0, w2k, 32):
        if 768 <= bx < 1280:
            row_a.extend(b"\x00\x00\x00\x00" * 32)
            row_b.extend(b"\x00\x00\x00\x00" * 32)
        else:
            ca = b"\xcc\xcc\xcc\xff" if ((bx // 32) % 2 == 0) else b"\x99\x99\x99\xff"
            cb_px = b"\x99\x99\x99\xff" if ca == b"\xcc\xcc\xcc\xff" else b"\xcc\xcc\xcc\xff"
            row_a.extend(ca * 32)
            row_b.extend(cb_px * 32)
    cb2k_bytes = ((bytes(row_a) * 32) + (bytes(row_b) * 32)) * (h2k // 64)
    cb2k_p = work / "baked_cb_2048_center_strip.png"
    cb2k_p.write_bytes(encode_png_rgba(w2k, h2k, cb2k_bytes))
    r2k_d = validate_png_texture(cb2k_p, require_alpha=True, require_cutout=True)
    r2k_p = validate_png_texture(cb2k_p, require_alpha=False, require_cutout=False)
    assert not r2k_d.ok and r2k_p.metrics.get("cutout_valid") is False, (r2k_d.findings, r2k_p.metrics)

    # v13 Regression: 1024x1024 128px-tile checkerboard with transparent columns 256..767 MUST fail cutout!
    w1k, h1k = 1024, 1024
    r1a = bytearray()
    r1b = bytearray()
    for bx in range(0, w1k, 128):
        if 256 <= bx < 768:
            r1a.extend(b"\x00\x00\x00\x00" * 128)
            r1b.extend(b"\x00\x00\x00\x00" * 128)
        else:
            ca = b"\xcc\xcc\xcc\xff" if ((bx // 128) % 2 == 0) else b"\x99\x99\x99\xff"
            cb_px = b"\x99\x99\x99\xff" if ca == b"\xcc\xcc\xcc\xff" else b"\xcc\xcc\xcc\xff"
            r1a.extend(ca * 128)
            r1b.extend(cb_px * 128)
    cb1k_bytes = ((bytes(r1a) * 128) + (bytes(r1b) * 128)) * (h1k // 256)
    cb1k_p = work / "baked_cb_1024_128tile_strip.png"
    cb1k_p.write_bytes(encode_png_rgba(w1k, h1k, cb1k_bytes))
    r1k_d = validate_png_texture(cb1k_p, require_alpha=True, require_cutout=True)
    r1k_p = validate_png_texture(cb1k_p, require_alpha=False, require_cutout=False)
    assert not r1k_d.ok and r1k_p.metrics.get("cutout_valid") is False, (r1k_d.findings, r1k_p.metrics)

    # v14 Regression: (a) 2048x2048 32px checkerboard with BOTH 384px transparent outer margins AND 512px center strip
    # (37.5% checkerboard remaining!) MUST still fail cutout; (b) adaptive-filtered (Sub=1) 2K PNG `decode_png(decode_pixels=False)` < 0.25s!
    r_m_a = bytearray()
    r_m_b = bytearray()
    for bx in range(0, 2048, 32):
        if bx < 384 or (768 <= bx < 1280) or bx >= 1664:
            r_m_a.extend(b"\x00\x00\x00\x00" * 32)
            r_m_b.extend(b"\x00\x00\x00\x00" * 32)
        else:
            ca = b"\xcc\xcc\xcc\xff" if ((bx // 32) % 2 == 0) else b"\x99\x99\x99\xff"
            cb_px = b"\x99\x99\x99\xff" if ca == b"\xcc\xcc\xcc\xff" else b"\xcc\xcc\xcc\xff"
            r_m_a.extend(ca * 32)
            r_m_b.extend(cb_px * 32)
    cb_marg_p = work / "baked_cb_2048_margins_and_center.png"
    cb_marg_p.write_bytes(encode_png_rgba(2048, 2048, ((bytes(r_m_a) * 32) + (bytes(r_m_b) * 32)) * (2048 // 64)))
    rm_d = validate_png_texture(cb_marg_p, require_alpha=True, require_cutout=True)
    rm_p = validate_png_texture(cb_marg_p, require_alpha=False, require_cutout=False)
    assert not rm_d.ok and rm_p.metrics.get("cutout_valid") is False, (rm_d.findings, rm_p.metrics)

    def _mk_png_chunk(ct: bytes, pl: bytes) -> bytes:
        return struct.pack(">I", len(pl)) + ct + pl + struct.pack(">I", zlib.crc32(ct + pl) & 0xFFFFFFFF)
    sub_row = b"\x01" + (b"\x00" * (2048 * 4))
    sub_2k_p = work / "adaptive_sub_2k.png"
    sub_2k_p.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _mk_png_chunk(b"IHDR", struct.pack(">IIBBBBB", 2048, 2048, 8, 6, 0, 0, 0))
        + _mk_png_chunk(b"IDAT", zlib.compress(sub_row * 2048, level=1))
        + _mk_png_chunk(b"IEND", b"")
    )
    from tools.flintwake.forge.providers.visual import decode_png
    t_sub0 = time.monotonic()
    dec_fast = decode_png(sub_2k_p, decode_pixels=False)
    dt_sub = time.monotonic() - t_sub0
    assert dec_fast["width"] == 2048 and dec_fast["height"] == 2048 and dt_sub < 0.35, (dec_fast, dt_sub)
    bad_filt_p = work / "bad_filter_byte.png"
    bad_filt_p.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _mk_png_chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0))
        + _mk_png_chunk(b"IDAT", zlib.compress((b"\x09" + b"\x00" * 16) * 4, level=1))
        + _mk_png_chunk(b"IEND", b"")
    )
    try:
        decode_png(bad_filt_p, decode_pixels=False)
        raise AssertionError("decode_png(decode_pixels=False) accepted invalid filter byte 9!")
    except AssetValidationError:
        pass

    # Regression 6h (v9): glTF 2.0 full-mesh skinning (unskinned prim[1] on skinned mesh), gapped JOINTS_0+JOINTS_2,
    # nonfinite inverseBindMatrices, AND unrelated skin.skeleton root ALL rejected!
    unskinned_prim1_glb = work / "rig_unskinned_prim1.glb"
    unskinned_prim1_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}],
        "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(mp_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [
            {"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}},
            {"attributes": {"POSITION": 0}},
        ]}],
    }, mp_bin))
    rep_up1 = validate_glb(unskinned_prim1_glb, require_skin=True)
    assert not rep_up1.ok and any(f.code == "glb_skinned_mesh_unskinned_primitive" for f in rep_up1.findings), rep_up1.findings

    gapped_sets_glb = work / "rig_gapped_sets.glb"
    gapped_sets_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}],
        "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(j1_valid_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_half)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero) + len(w_half), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero) + len(w_half) + len(j_zero), "byteLength": len(w_half)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
            {"bufferView": 3, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 4, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2, "JOINTS_2": 3, "WEIGHTS_2": 4}}]}],
    }, j1_valid_bin))
    rep_gap = validate_glb(gapped_sets_glb, require_skin=True)
    assert not rep_gap.ok and any(f.code == "glb_noncontiguous_skin_sets" for f in rep_gap.findings), rep_gap.findings

    nan_ibm = struct.pack("<16f", float("nan"), 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)
    ibm_bin = mp_bin + nan_ibm
    nan_ibm_glb = work / "rig_nan_ibm.glb"
    nan_ibm_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}],
        "skins": [{"joints": [1], "inverseBindMatrices": 3}],
        "buffers": [{"byteLength": len(ibm_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
            {"buffer": 0, "byteOffset": len(mp_bin), "byteLength": len(nan_ibm)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
            {"bufferView": 3, "componentType": 5126, "count": 1, "type": "MAT4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, ibm_bin))
    rep_ibm = validate_glb(nan_ibm_glb, require_skin=True)
    assert not rep_ibm.ok and any(f.code == "glb_nonfinite_ibm" for f in rep_ibm.findings), rep_ibm.findings

    unrelated_skel_glb = work / "rig_unrelated_skel.glb"
    unrelated_skel_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1, 2]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}, {"name": "UnrelatedNode"}],
        "skins": [{"joints": [1], "skeleton": 2}],
        "buffers": [{"byteLength": len(mp_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, mp_bin))
    rep_us = validate_glb(unrelated_skel_glb, require_skin=True)
    assert not rep_us.ok and any(f.code == "glb_skeleton_not_joint_ancestor" for f in rep_us.findings), rep_us.findings

    # Regression 6i (v10): Disconnected joint trees w/o skeleton, all-zero/bad-bottom-row/singular IBM,
    # zero-weight OOB joint index, duplicate positive joint influence, unnormalized int WEIGHTS, & normalized JOINTS!
    # Plus partially unskinned GLB labeled `mesh` MUST fail BOTH `validate_glb(require_skin=False)` AND `validate_pre_publish`!
    assert not validate_glb(unskinned_prim1_glb, require_skin=False).ok
    disconn_glb = work / "rig_disconnected_joints.glb"
    disconn_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0, 1, 2]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "RootA"}, {"name": "RootB"}],
        "skins": [{"joints": [1, 2]}],
        "buffers": [{"byteLength": len(mp_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, mp_bin))
    rep_dc = validate_glb(disconn_glb, require_skin=False)
    assert not rep_dc.ok and any(f.code == "glb_joints_disconnected_hierarchy" for f in rep_dc.findings), rep_dc.findings

    for ibm_lbl, ibm_vals, exp_code in (
        ("zero_ibm", [0.0] * 16, "glb_ibm_bad_bottom_row"),
        ("bad_row4_ibm", [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 2], "glb_ibm_bad_bottom_row"),
        ("singular_ibm", [0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1], "glb_ibm_singular"),
    ):
        b_ibm = mp_bin + struct.pack("<16f", *[float(v) for v in ibm_vals])
        p_ibm = work / f"rig_{ibm_lbl}.glb"
        p_ibm.write_bytes(_pack_glb({
            "asset": {"version": "2.0"},
            "scene": 0,
            "scenes": [{"nodes": [0, 1]}],
            "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}],
            "skins": [{"joints": [1], "inverseBindMatrices": 3}],
            "buffers": [{"byteLength": len(b_ibm)}],
            "bufferViews": [
                {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
                {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
                {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
                {"buffer": 0, "byteOffset": len(mp_bin), "byteLength": 64},
            ],
            "accessors": [
                {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
                {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
                {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
                {"bufferView": 3, "componentType": 5126, "count": 1, "type": "MAT4"},
            ],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
        }, b_ibm))
        rep_i = validate_glb(p_ibm, require_skin=False)
        assert not rep_i.ok and any(f.code == exp_code for f in rep_i.findings), (ibm_lbl, rep_i.findings)

    # Zero-weight OOB joint index (joint=99 with weight=0.0) & duplicate positive-weight joint index (joint=0 twice w/ 0.5+0.5)
    j_oob_w0 = struct.pack("<4B", 0, 99, 0, 0) * 3
    w_oob_w0 = struct.pack("<4f", 1.0, 0.0, 0.0, 0.0) * 3
    b_oob0 = pos_3 + j_oob_w0 + w_oob_w0
    p_oob0 = work / "rig_oob_zero_weight.glb"
    p_oob0.write_bytes(_pack_glb({
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}], "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(b_oob0)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_oob_w0)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_oob_w0), "byteLength": len(w_oob_w0)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, b_oob0))
    rep_oob0 = validate_glb(p_oob0, require_skin=False)
    assert not rep_oob0.ok and any(f.code == "glb_joint_index_oob" for f in rep_oob0.findings), rep_oob0.findings

    w_dup = struct.pack("<4f", 0.5, 0.5, 0.0, 0.0) * 3
    b_dup = pos_3 + j_zero + w_dup
    p_dup = work / "rig_dup_joint_influence.glb"
    p_dup.write_bytes(_pack_glb({
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}], "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(b_dup)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_dup)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, b_dup))
    rep_dup = validate_glb(p_dup, require_skin=False)
    assert not rep_dup.ok and any(f.code == "glb_duplicate_joint_influence" for f in rep_dup.findings), rep_dup.findings

    w_u8_unnorm = struct.pack("<4B", 255, 0, 0, 0) * 3
    b_u8 = pos_3 + j_zero + w_u8_unnorm
    p_u8 = work / "rig_unnorm_u8_weights.glb"
    p_u8.write_bytes(_pack_glb({
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}], "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(b_u8)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_u8_unnorm)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5121, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, b_u8))
    rep_u8 = validate_glb(p_u8, require_skin=False)
    assert not rep_u8.ok and any(f.code == "glb_weights_unnormalized_int" for f in rep_u8.findings), rep_u8.findings

    # Regression 6j (v11): Meshless skin node (even require_skin=False), quantized U8 sum==254,
    # inactive ghost parent joining 2 scene roots, AND duplicate node children ALL rejected!
    meshless_skin_glb = work / "meshless_skin.glb"
    meshless_skin_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0, 1, 2]}],
        "nodes": [{"mesh": 0}, {"skin": 0}, {"name": "Bone0"}], "skins": [{"joints": [2]}],
        "buffers": [{"byteLength": len(pos_3)}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
    }, pos_3))
    rep_ms = validate_glb(meshless_skin_glb, require_skin=False)
    assert not rep_ms.ok and any(f.code == "glb_skin_without_mesh" for f in rep_ms.findings), rep_ms.findings

    w_u8_254 = struct.pack("<4B", 254, 0, 0, 0) * 3
    b_u8_254 = pos_3 + j_zero + w_u8_254
    p_u8_254 = work / "rig_u8_sum_254.glb"
    p_u8_254.write_bytes(_pack_glb({
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0"}], "skins": [{"joints": [1]}],
        "buffers": [{"byteLength": len(b_u8_254)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_u8_254)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5121, "count": 3, "type": "VEC4", "normalized": True},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, b_u8_254))
    rep_254 = validate_glb(p_u8_254, require_skin=False)
    assert not rep_254.ok and any(f.code == "glb_skin_weight_sum" for f in rep_254.findings), rep_254.findings

    ghost_par_glb = work / "rig_inactive_ghost_parent.glb"
    ghost_par_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0, 1, 2]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "RootA"}, {"name": "RootB"}, {"name": "GhostInactive", "children": [1, 2]}],
        "skins": [{"joints": [1, 2]}],
        "buffers": [{"byteLength": len(mp_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, mp_bin))
    rep_gp = validate_glb(ghost_par_glb, require_skin=False)
    assert not rep_gp.ok and any(f.code == "glb_joints_disconnected_hierarchy" for f in rep_gp.findings), rep_gp.findings

    dup_child_glb = work / "rig_dup_children.glb"
    dup_child_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0, 1]}],
        "nodes": [{"mesh": 0, "skin": 0}, {"name": "Bone0", "children": [2, 2]}, {"name": "Bone1"}],
        "skins": [{"joints": [1, 2]}],
        "buffers": [{"byteLength": len(mp_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]}],
    }, mp_bin))
    rep_dc2 = validate_glb(dup_child_glb, require_skin=False)
    assert not rep_dc2.ok and any(f.code == "glb_node_duplicate_child" for f in rep_dc2.findings), rep_dc2.findings

    # Regression 6k (v12): Valid secondary-scene rig (parent+child joints in scenes[1], active scene=0) PASSES;
    # mixed quantized U8(254)+U16(0) FAILS `glb_skin_weight_sum`; mixed U8(128)+U16(32639) (`257*128+32639==65535`) PASSES!
    sec_rig_glb = work / "secondary_scene_valid_rig.glb"
    sec_rig_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"}, "scene": 0,
        "scenes": [{"nodes": [0]}, {"nodes": [1, 2]}],
        "nodes": [{"mesh": 0}, {"mesh": 1, "skin": 0}, {"name": "SecRoot", "children": [3]}, {"name": "SecChild"}],
        "skins": [{"joints": [2, 3], "skeleton": 2}],
        "buffers": [{"byteLength": len(mp_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [
            {"primitives": [{"attributes": {"POSITION": 0}}]},
            {"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]},
        ],
    }, mp_bin))
    rep_sec = validate_glb(sec_rig_glb, require_skin=False)
    assert rep_sec.ok, f"Valid secondary-scene rig falsely rejected: {rep_sec.findings}"

    # v13 Regression: Broken secondary-scene rig (skeleton root 2 removed from scenes[1]!) MUST fail even with require_skin=False!
    broken_sec_glb = work / "secondary_scene_broken_rig.glb"
    broken_sec_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"}, "scene": 0,
        "scenes": [{"nodes": [0]}, {"nodes": [1]}],
        "nodes": [{"mesh": 0}, {"mesh": 1, "skin": 0}, {"name": "SecRoot", "children": [3]}, {"name": "SecChild"}],
        "skins": [{"joints": [2, 3], "skeleton": 2}],
        "buffers": [{"byteLength": len(mp_bin)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
            {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_zero)},
            {"buffer": 0, "byteOffset": len(pos_3) + len(j_zero), "byteLength": len(w_ok)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
            {"bufferView": 2, "componentType": 5126, "count": 3, "type": "VEC4"},
        ],
        "meshes": [
            {"primitives": [{"attributes": {"POSITION": 0}}]},
            {"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2}}]},
        ],
    }, mp_bin))
    rep_bsec = validate_glb(broken_sec_glb, require_skin=False)
    assert not rep_bsec.ok and any(f.code == "glb_unreachable_skin_joint" for f in rep_bsec.findings), rep_bsec.findings

    # v14 Regression: Crafted GLB with > MAX_GLB_SCENES (300 scenes) rejected cleanly in O(1)!
    many_sc_glb = work / "too_many_scenes.glb"
    many_sc_glb.write_bytes(_pack_glb({
        "asset": {"version": "2.0"}, "scene": 0,
        "scenes": [{"nodes": [0]} for _ in range(300)],
        "nodes": [{"mesh": 0}],
        "buffers": [{"byteLength": len(pos_3)}],
        "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)}],
        "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
    }, pos_3))
    rep_ms_cap = validate_glb(many_sc_glb, require_skin=False)
    assert not rep_ms_cap.ok and any(f.code == "glb_scene_cap_exceeded" for f in rep_ms_cap.findings), rep_ms_cap.findings

    j_s0_2 = struct.pack("<4B", 0, 0, 0, 0) * 3
    j_s1_2 = struct.pack("<4B", 1, 0, 0, 0) * 3
    for m_lbl, u8_v, u16_v, exp_ok in (
        ("mixed_u8_254_u16_0_bad", 254, 0, False),
        ("mixed_u8_128_u16_32639_ok", 128, 32639, True),
    ):
        wu8 = struct.pack("<4B", u8_v, 0, 0, 0) * 3
        wu16 = struct.pack("<4H", u16_v, 0, 0, 0) * 3
        bm = pos_3 + j_s0_2 + wu8 + j_s1_2 + wu16
        pm = work / f"rig_{m_lbl}.glb"
        pm.write_bytes(_pack_glb({
            "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0, 1]}],
            "nodes": [{"mesh": 0, "skin": 0}, {"name": "B0", "children": [2]}, {"name": "B1"}],
            "skins": [{"joints": [1, 2], "skeleton": 1}],
            "buffers": [{"byteLength": len(bm)}],
            "bufferViews": [
                {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)},
                {"buffer": 0, "byteOffset": len(pos_3), "byteLength": len(j_s0_2)},
                {"buffer": 0, "byteOffset": len(pos_3) + len(j_s0_2), "byteLength": len(wu8)},
                {"buffer": 0, "byteOffset": len(pos_3) + len(j_s0_2) + len(wu8), "byteLength": len(j_s1_2)},
                {"buffer": 0, "byteOffset": len(pos_3) + len(j_s0_2) + len(wu8) + len(j_s1_2), "byteLength": len(wu16)},
            ],
            "accessors": [
                {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
                {"bufferView": 1, "componentType": 5121, "count": 3, "type": "VEC4"},
                {"bufferView": 2, "componentType": 5121, "count": 3, "type": "VEC4", "normalized": True},
                {"bufferView": 3, "componentType": 5121, "count": 3, "type": "VEC4"},
                {"bufferView": 4, "componentType": 5123, "count": 3, "type": "VEC4", "normalized": True},
            ],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "JOINTS_0": 1, "WEIGHTS_0": 2, "JOINTS_1": 3, "WEIGHTS_1": 4}}]}],
        }, bm))
        rm = validate_glb(pm, require_skin=True)
        assert rm.ok is exp_ok, (m_lbl, rm.ok, rm.findings)
    for bad_glb_name, bad_doc, bad_codes in (
        ("bad_scene.glb", {"asset": {"version": "2.0"}, "scene": 5, "scenes": [{"nodes": [99]}], "nodes": [{"mesh": 0}], "buffers": [{"byteLength": len(pos_3)}], "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)}], "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}], "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}]}, {"glb_invalid_scene_root", "glb_invalid_default_scene"}),
        ("bad_skin.glb", {"asset": {"version": "2.0"}, "nodes": [{"mesh": 0, "skin": 0}], "skins": [{"joints": [99]}], "buffers": [{"byteLength": len(pos_3)}], "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)}], "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}], "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}]}, {"glb_invalid_joint_ref", "glb_skinned_mesh_unskinned_primitive"}),
        ("bad_strip.glb", {"asset": {"version": "2.0"}, "buffers": [{"byteLength": len(pos_3)}], "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)}], "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}], "meshes": [{"primitives": [{"mode": 5, "indices": 99, "attributes": {"POSITION": 0}}]}]}, {"glb_bad_accessor_idx"}),
        ("bad_zero_idx.glb", {"asset": {"version": "2.0"}, "buffers": [{"byteLength": len(pos_3) + 4}], "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)}, {"buffer": 0, "byteOffset": len(pos_3), "byteLength": 4}], "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}, {"bufferView": 1, "componentType": 5123, "count": 0, "type": "SCALAR"}], "meshes": [{"primitives": [{"mode": 4, "indices": 1, "attributes": {"POSITION": 0}}]}]}, {"glb_empty_indices"}),
        ("bad_ext_type.glb", {"asset": {"version": "2.0"}, "extensionsRequired": "not-a-list", "buffers": [{"byteLength": len(pos_3)}], "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_3)}], "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}], "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}]}, {"glb_bad_extensions_required"}),
    ):
        bp = work / bad_glb_name
        bp.write_bytes(_pack_glb(bad_doc, pos_3 + b"\x00\x00\x00\x00"))
        bad_rep = validate_glb(bp)
        assert not bad_rep.ok and {f.code for f in bad_rep.findings if f.severity == "error"} == bad_codes, (bad_glb_name, bad_rep.findings)

    # Regression 7: 44B empty WAV, odd PCM, 4ch WAV, header-only OGG, truncated FLAC, & 64B truncated MP3 rejected!
    empty_wav = work / "empty44.wav"
    empty_wav.write_bytes(b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 48000, 96000, 2, 16) + b"data" + struct.pack("<I", 1600))
    cut_rep = validate_audio_file(empty_wav)
    assert not cut_rep.ok and [f.code for f in cut_rep.findings] == ["wav_corrupt"], cut_rep.findings
    no_data_wav = work / "nodata44.wav"
    no_data_wav.write_bytes(b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 48000, 96000, 2, 16) + b"data" + struct.pack("<I", 0))
    no_data_rep = validate_audio_file(no_data_wav)
    assert not no_data_rep.ok and [f.code for f in no_data_rep.findings] == ["wav_payload_alignment_error"], no_data_rep.findings
    odd_wav = work / "odd.wav"
    odd_wav.write_bytes(b"RIFF" + struct.pack("<I", 39) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 48000, 96000, 2, 16) + b"data" + struct.pack("<I", 3) + b"\x01\x02\x03")
    assert not validate_audio_file(odd_wav).ok
    ch4_pcm = b"\x00\x10" * (4 * 4000)
    ch4_wav = work / "quad4ch.wav"
    ch4_wav.write_bytes(b"RIFF" + struct.pack("<I", 36 + len(ch4_pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 4, 48000, 48000 * 8, 8, 16) + b"data" + struct.pack("<I", len(ch4_pcm)) + ch4_pcm)
    assert not validate_audio_file(ch4_wav).ok
    # Header-only 2-page OGG (granule == 0 on both pages) and truncated FLAC (STREAMINFO + sync without payload/CRC8) rejected!
    ogg_p0 = b"OggS\x00\x02" + struct.pack("<qIII", 0, 1, 0, 0) + b"\x01\x1e" + b"\x01vorbis" + b"\x00" * 23
    ogg_p1 = b"OggS\x00\x00" + struct.pack("<qIII", 0, 1, 1, 0) + b"\x01\x10" + b"\x03vorbis" + b"\x00" * 9
    flac_si = b"\x00" * 10 + ((48000 << 44) | (0 << 41) | (15 << 36) | 48000).to_bytes(8, "big") + b"\x00" * 16
    flac_trunc = b"fLaC" + bytes([0x80, 0, 0, 34]) + flac_si + b"\xff\xf8\x69\x00\x00\x00"
    for stub_name, stub_bytes in (
        ("stub.mp3", b"ID3" + b"\x00" * 16),
        ("trunc64.mp3", b"\xff\xfb\x90\x00" + b"\x00" * 60),
        ("stub16.ogg", b"OggS" + b"\x00" * 12),
        ("hdronly.ogg", ogg_p0 + ogg_p1),
        ("stub16.flac", b"fLaC" + b"\x00" * 12),
        ("trunc.flac", flac_trunc),
    ):
        sp = work / stub_name
        sp.write_bytes(stub_bytes)
        assert not validate_audio_file(sp).ok, stub_name

    # Real FFmpeg-encoded FLAC intact vs first-frame truncated (22/32/64/128 frame bytes) RFC 9639 CRC-16 check!
    if shutil.which("ffmpeg"):
        real_flac = work / "real_intact.flac"
        r_ff = subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=0.5", str(real_flac)],
            capture_output=True, timeout=20,
        )
        assert r_ff.returncode == 0 and real_flac.is_file(), r_ff.stderr
        assert validate_audio_file(real_flac).ok, "Intact real FLAC failed validation!"
        raw_flac = real_flac.read_bytes()
        # Locate start of frame 0 after FLAC metadata blocks.
        fpos = 4
        while True:
            is_last = bool(raw_flac[fpos] & 0x80)
            blen = (raw_flac[fpos + 1] << 16) | (raw_flac[fpos + 2] << 8) | raw_flac[fpos + 3]
            fpos += 4 + blen
            if is_last:
                break
        for keep_n in (22, 32, 64, 128):
            tf = work / f"trunc_frame_{keep_n}.flac"
            tf.write_bytes(raw_flac[: fpos + keep_n])
            assert not validate_audio_file(tf).ok, f"Truncated real FLAC (+{keep_n}B) passed validation!"
    else:
        print("  SKIP truncated real FLAC: ffmpeg is not installed", flush=True)

    # Regression 8: Empty motion pose, sub-1 FPS, explicit null pos_xyz/rot_xyzw, and overflow vector rejected!
    good_key = {"pos_xyz": [0, 0, 0], "rot_xyzw": [0, 0, 0, 1]}
    for bad_mot_doc, mot_code in (
        ({"fps": 0.5, "frame_count": 1, "skeleton": "s", "tracks": {"Hips": [good_key]}}, "motion_bad_fps"),
        ({"fps": 30.0, "frame_count": 1, "skeleton": "s", "tracks": {"Hips": [{}]}}, "motion_empty_or_invalid_pose"),
        ({"fps": 30.0, "frame_count": 1, "skeleton": "s", "tracks": {"Hips": [{**good_key, "pos_xyz": None}]}}, "motion_bad_pos"),
        ({"fps": 30.0, "frame_count": 1, "skeleton": "s", "tracks": {"Hips": [{**good_key, "rot_xyzw": None}]}}, "motion_bad_quat"),
        ({"fps": 30.0, "frame_count": 1, "skeleton": "s", "tracks": {"Hips": [{**good_key, "rot_xyzw": [1e200, 0, 0, 1]}]}}, "motion_bad_quat"),
    ):
        bad_mot = work / "bad.motion.json"
        bad_mot.write_text(json.dumps(bad_mot_doc), encoding="utf-8")
        mot_rep = validate_motion_clip(bad_mot)
        assert not mot_rep.ok and [f.code for f in mot_rep.findings] == [mot_code], (bad_mot_doc, mot_rep.findings)
    print("  PASS 3-VALIDATORS (all 10 visual + 3 audio kinds verified; all 8 council validator regressions caught)", flush=True)


def test_3_provider_contracts_and_mock_http(base_work: pathlib.Path) -> None:
    print("[3-PROVIDERS] Testing ElevenLabs mock HTTP (PCM->WAV, unredirected header, redirect block), NB3 routing, & live gemini-api decide --dry-run...", flush=True)
    work = base_work / "providers"
    work.mkdir(parents=True)

    # 1. Local mock HTTP server testing ElevenLabs contract end-to-end with ZERO external network!
    captured: list[dict] = []
    followed: list[tuple[str, str | None]] = []
    # 0.2s of 440 Hz 44.1 kHz signed 16-bit LE mono PCM:
    n_samp = 8820
    pcm_payload = b"".join(struct.pack("<h", int(12000 * math.sin(2.0 * math.pi * 440.0 * i / 44100.0))) for i in range(n_samp))

    class _MockELHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            # Only a followed redirect sends a GET: urllib turns the redirected POST into one.
            followed.append((self.path, self.headers.get("xi-api-key")))
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            if self.path == "/v1/redirected_to":
                followed.append((self.path, self.headers.get("xi-api-key")))
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            captured.append({"path": self.path, "xi_api_key": self.headers.get("xi-api-key"), "body": body})
            req_path = self.path.split("?", 1)[0]
            if req_path == "/v1/redirect":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/v1/redirected_to")
                self.end_headers()
                return
            if req_path == "/v1/json_err":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":"unexpected json body"}')
                return
            if req_path == "/v1/png_err":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(pcm_payload)
                return
            if req_path == "/v1/octet_json":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                self.wfile.write(b'{"error":"mislabeled octet json"}')
                return
            if req_path == "/v1/octet_bom_json":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                self.wfile.write(b'\xef\xbb\xbf{"error":"bom json"}')
                return
            if req_path == "/v1/octet_json_str":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                self.wfile.write(b'"' + (b"x" * 5200) + b'"')
                return
            if req_path == "/v1/octet_json_num":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                self.wfile.write(b"1" * 5202)
                return
            if req_path == "/v1/octet_json_bool":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                self.wfile.write(b"\xef\xbb\xbf  true \n")
                return
            if req_path == "/v1/octet_json_null":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                self.wfile.write(b"  null\n")
                return
            if req_path == "/v1/octet_mp3":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                # Three consecutive matching MPEG1 Layer III 128kbps 44.1kHz frames (417 bytes each) at offset 0.
                self.wfile.write((b"\xff\xfb\x90\x00" + b"\x00" * 413) * 3)
                return
            if req_path == "/v1/octet_quiet_pcm":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                # Genuine s16le PCM starting right at offset 0 with `-1` (`FF FF`) + incidental `FF FB` noise!
                noisy_head = b"\xff\xff\x90\x00" + (b"\x00\x00" * 16) + b"\xff\xfb\x90\x00"
                self.wfile.write(noisy_head + pcm_payload[len(noisy_head):])
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            self.wfile.write(pcm_payload)

    srv = HTTPServer(("127.0.0.1", 0), _MockELHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    key_file = work / "mock_el_key"
    key_file.write_text("sk_mock_elevenlabs_test_key_12345678\n", encoding="utf-8")
    bad_key_file = work / "bad_el_key"
    bad_key_file.write_text("sk_bad\r\nX-Injected: yes", encoding="utf-8")

    os.environ["FLINTWAKE_FORGE_OFFLINE"] = "0"
    os.environ["FLINTWAKE_ELEVENLABS_KEY_FILE"] = str(key_file)
    try:
        budget = BudgetLedger(BudgetConfig(max_usd=2.0, max_requests=20, allow_paid_api=True, offline_only=False))
        el = ElevenLabsAudioProvider(budget=budget, api_base=f"http://127.0.0.1:{port}/v1", allow_http_localhost=True)
        res = el.generate_sfx("anvil clink", work / "sfx.wav", project_root=work, duration_sec=0.5)
        assert res.validation.ok and res.dims["format"] == "wav" and res.dims["sample_rate"] == 44100 and res.dims["channels"] == 2
        assert len(captured) == 1
        assert captured[0]["path"] == "/v1/sound-generation?output_format=pcm_44100", captured[0]["path"]
        assert captured[0]["xi_api_key"] == "sk_mock_elevenlabs_test_key_12345678"
        assert captured[0]["body"]["model_id"] == el.sfx_model

        # Voice TTS returns 1-channel mono 44.1 kHz PCM; Music returns 2-channel stereo 44.1 kHz PCM!
        res_v = el.generate_voice("Ready.", work / "voice.wav", project_root=work)
        assert res_v.validation.ok and res_v.dims["format"] == "wav" and res_v.dims["sample_rate"] == 44100 and res_v.dims["channels"] == 1
        assert captured[1]["body"]["model_id"] == el.default_model

        # Music with stems MUST send `composition_plan` ONLY (never both `prompt` + `composition_plan`)!
        res_m = el.generate_music("unused prompt", work / "song.wav", project_root=work, stems={"sections": ["intro"]})
        assert res_m.validation.ok and res_m.dims["channels"] == 2
        assert captured[2]["body"] == {"model_id": el.music_model, "composition_plan": {"sections": ["intro"]}}, captured[2]["body"]

        # Redirect blocked: nothing is asked of the Location, with or without xi-api-key!
        refusal = "no error"
        try:
            el._post_json("/redirect", {"text": "hi"}, output_format="pcm_44100", accept="application/octet-stream", operation="redirect_test")
        except ProviderUnavailableError as exc:
            refusal = str(exc)
        assert followed == [], f"HTTP redirect on credential-bearing ElevenLabs request was followed: {followed}"
        assert refusal == "Blocked HTTP 302 redirect on authenticated audio API request", refusal

        # Non-audio JSON (objects, BOM, strings, numbers, bool, null), image/png, AND offset-0 3-frame MP3 rejected!
        for bad_ep in (
            "/json_err", "/png_err", "/octet_json", "/octet_bom_json",
            "/octet_json_str", "/octet_json_num", "/octet_json_bool", "/octet_json_null", "/octet_mp3",
        ):
            try:
                el._post_json(bad_ep, {"text": "hi"}, output_format="pcm_44100", accept="application/octet-stream", operation="bad_ct_test")
                raise AssertionError(f"Invalid PCM response on {bad_ep} was not rejected!")
            except AssetValidationError:
                pass
        # Genuine s16le PCM starting with `-1` (`FF FF`) at offset 0 + incidental `FF FB` noise MUST PASS!
        ok_pcm_raw = el._post_json("/octet_quiet_pcm", {"text": "hi"}, output_format="pcm_44100", accept="application/octet-stream", operation="quiet_pcm_ok")
        assert len(ok_pcm_raw) == len(pcm_payload)

        # Malformed key with embedded CRLF rejected BEFORE touching http.client!
        os.environ["FLINTWAKE_ELEVENLABS_KEY_FILE"] = str(bad_key_file)
        try:
            el.generate_sfx("test", work / "bad.wav", project_root=work)
            raise AssertionError("Malformed CRLF key was not rejected!")
        except ProviderUnavailableError as exc:
            assert "sk_bad" not in str(exc) and "X-Injected" not in str(exc), str(exc)
            assert str(exc) == "Malformed API key format for ElevenLabs (must be 16-256 safe ASCII token chars without whitespace)", str(exc)
    finally:
        srv.shutdown()
        srv.server_close()
        os.environ.pop("FLINTWAKE_ELEVENLABS_KEY_FILE", None)
        os.environ["FLINTWAKE_FORGE_OFFLINE"] = "1"

    # 2. Nano Banana 3 width/height, WxH image_size, reference inputs, lossless PNG, 8K cost routing, & caller `_min_max_dim` floor!
    nb = NanoBanana3VisualProvider()
    # Caller-supplied `_min_max_dim=32` MUST NOT weaken explicit `image_size="1K"` floor (>= 1024)!
    os.environ["FLINTWAKE_FORGE_OFFLINE"] = "0"
    try:
        from tools.flintwake.forge.providers import visual as _vis_mod
        nb_live = NanoBanana3VisualProvider(
            budget=BudgetLedger(BudgetConfig(max_usd=1.0, max_requests=5, allow_paid_api=True, allow_subscription_cli=True, offline_only=False)),
        )
        orig_run = _vis_mod.run_subprocess_bounded
        orig_which = _vis_mod.shutil.which
        tiny_png = encode_png_rgba(32, 32, bytes([120, 140, 160, 255] * 1024))
        def _fake_nb_run(cmd, *, env=None, cwd=None, timeout=60.0):
            (pathlib.Path(cwd) / "floor_1k.png").write_bytes(tiny_png)
            return (0, "ok", "")
        _vis_mod.run_subprocess_bounded = _fake_nb_run  # type: ignore[assignment]
        _vis_mod.shutil.which = lambda _x: "/bin/true"  # type: ignore[assignment]
        try:
            try:
                nb_live.generate(
                    "texture", "granite", work / "floor_1k.png", project_root=work,
                    width=32, height=32, options={"image_size": "1K", "_min_max_dim": 32},
                )
                raise AssertionError("Caller _min_max_dim=32 weakened explicit image_size=1K floor!")
            except AssetValidationError:
                pass
        finally:
            _vis_mod.run_subprocess_bounded = orig_run  # type: ignore[assignment]
            _vis_mod.shutil.which = orig_which  # type: ignore[assignment]
    finally:
        os.environ["FLINTWAKE_FORGE_OFFLINE"] = "1"
    assert nb.select_route("texture", {}, width=1024, height=1024) == "agy_subscription"
    assert nb.select_route("texture", {}, width=2048, height=2048) == "gemini_api"
    assert nb.select_route("texture", {"image_size": "4096x4096"}, width=1024, height=1024) == "gemini_api"
    assert nb.select_route("texture", {"inputs": ["ref.png"]}, width=1024, height=1024) == "gemini_api"
    assert nb._estimate_usd(8192, 8192, {}) >= 0.40 and nb._estimate_usd(1024, 1024, {"image_size": "4096x4096"}) >= 0.24
    nb_dry = nb.generate("texture", "granite", work / "hi.png", project_root=work, width=2048, height=2048, options={"lossless": True}, dry_run=True)
    nb_cmd = nb_dry.command_preview
    assert "--auto-continue=false" in nb_cmd and nb_cmd[nb_cmd.index("--image-size") + 1] == "2048x2048", nb_cmd
    assert nb_cmd[nb_cmd.index("--output-mime-type") + 1] == "image/png", nb_cmd
    try:
        nb.generate("texture", "granite", work / "bad_lossless.png", project_root=work, width=1024, height=1024, options={"lossless": True, "output_mime_type": "image/jpeg"}, dry_run=True)
        raise AssertionError("lossless=True allowed image/jpeg override!")
    except AssetValidationError:
        pass
    try:
        nb.select_route("texture", {"route": "agy", "background": "transparent"}, width=1024, height=1024)
        raise AssertionError("Forced agy route allowed for transparent background!")
    except AssetValidationError:
        pass

    # 3. GeminiDecision2Adapter: verify `answers[qid].noul` parsing (0.99 stays 0.99!), polarity cache key,
    #    AND live installed `gemini-api decide --api-version v1beta --dry-run` acceptance on BOTH rubrics!
    dec = GeminiDecision2Adapter()
    dummy_png = work / "frame.png"
    dummy_png.write_bytes(encode_png_rgba(32, 32, bytes([110, 120, 130, 255] * 1024)))
    dry_def = dec.evaluate(text_input="frame", image_paths=[dummy_png], questions=[{"id": "visual.silhouette", "polarity": "defect", "instructions": "Bad?"}], dry_run=True)
    dry_suc = dec.evaluate(text_input="frame", image_paths=[dummy_png], questions=[{"id": "visual.silhouette", "polarity": "success", "instructions": "Bad?"}], dry_run=True)
    assert dry_def["cache_key"] != dry_suc["cache_key"], "Polarity must participate in decision cache key!"
    assert dry_def["wire_id_map"]["visual.silhouette"] == "visual_silhouette"

    # Parse documented `answers` response shape: 0.99 MUST stay 0.99 (never silently 0.5)!
    _, mapped = dec.build_decision_request(text_input="x", questions=[{"id": "visual.silhouette", "polarity": "defect", "instructions": "Bad?"}])
    parsed_scores = dec.parse_noul_scores(
        {"answers": {"visual_silhouette": {"type": "noul", "noul": 0.99}}, "usage": {"total_output_tokens": 0}},
        mapped,
    )
    assert len(parsed_scores) == 1 and abs(parsed_scores[0].p_yes - 0.99) < 1e-6 and abs(parsed_scores[0].risk - 0.99) < 1e-6

    # Live offline dry-run against installed `gemini-api` binary (if installed on host)!
    dry_run_note = "SKIPPED, not installed"
    if shutil.which("gemini-api") or os.path.isfile(os.path.expanduser("~/.local/bin/gemini-api")):
        ok_v, out_v = dec.validate_with_cli_dry_run(text_input="Inspect frame", image_paths=[dummy_png], questions=DEFAULT_VISUAL_RUBRIC)
        assert ok_v, f"Installed gemini-api rejected visual rubric dry-run:\n{out_v}"
        ok_d, out_d = dec.validate_with_cli_dry_run(text_input="diff --git a/x b/x", questions=DEFAULT_DIFF_RUBRIC)
        assert ok_d, f"Installed gemini-api rejected diff rubric dry-run:\n{out_d}"
        dry_run_note = "accepted"

    print(f"  PASS 3-PROVIDERS (ElevenLabs mock HTTP + NB3 routing + answers parser; gemini-api decide --dry-run {dry_run_note})", flush=True)


def test_3_sqlite_memory_hardened(base_work: pathlib.Path) -> None:
    print("[3-MEMORY] Testing transactional rollback on embed error, revision invalidation, sync pruning, & fingerprint dedup...", flush=True)
    work = base_work / "memory"
    work.mkdir(parents=True)
    vp = OfflineMockVisualProvider()
    r1 = vp.generate("texture", "pink granite boulder", work / "granite.png", project_root=work, width=64, height=64, seed=1, tags=["granite"])
    r2 = vp.generate("texture", "mossy pine bark", work / "bark.png", project_root=work, width=64, height=64, seed=2, tags=["pine"])

    class _FailingEmbedder(EmbeddingProvider):
        model_id = "failing-emb"
        dims = 64
        supports_offline = True

        def embed(self, *args, **kwargs):
            raise RuntimeError("simulated mid-write embed failure")

    # 0. Foreign SQLite DB refusal (BOTH without meta AND with conflicting app_id + matching table names!):
    #    MUST NEVER mutate journal_mode to WAL, relabel app_id, or drop foreign tables (even with allow_rebuild=True)!
    foreign_db = work / "foreign_app.sqlite"
    fconn = sqlite3.connect(str(foreign_db))
    fconn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    fconn.execute("INSERT INTO users VALUES (1, 'alice')")
    fconn.commit()
    fconn.close()
    for reb in (False, True):
        try:
            AssetMemoryIndex(foreign_db, embedder=LocalHashEmbeddingProvider(dims=64), allow_rebuild=reb)
            raise AssertionError(f"AssetMemoryIndex touched foreign DB (allow_rebuild={reb})!")
        except ForgeError:
            pass
    fconn2 = sqlite3.connect(str(foreign_db))
    assert fconn2.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal", "Foreign DB mutated to WAL!"
    assert fconn2.execute("SELECT id, name FROM users").fetchall() == [(1, "alice")]
    fconn2.close()

    # Conflicting explicit app_id with matching Forge table names & schema_version=2 MUST ALSO be rejected!
    foreign_clash_db = work / "foreign_clash.sqlite"
    c_conn = sqlite3.connect(str(foreign_clash_db))
    c_conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    c_conn.execute("CREATE TABLE assets (asset_id TEXT PRIMARY KEY)")
    c_conn.execute("CREATE TABLE embeddings (asset_id TEXT PRIMARY KEY)")
    c_conn.execute("INSERT INTO meta VALUES ('app_id', 'other.app.db'), ('schema_version', '2')")
    c_conn.execute("INSERT INTO assets VALUES ('foreign_row')")
    c_conn.commit()
    c_conn.close()
    for reb in (False, True):
        try:
            AssetMemoryIndex(foreign_clash_db, embedder=LocalHashEmbeddingProvider(dims=64), allow_rebuild=reb)
            raise AssertionError(f"Conflicting app_id foreign DB accepted (allow_rebuild={reb})!")
        except ForgeError:
            pass
    c_conn2 = sqlite3.connect(str(foreign_clash_db))
    assert c_conn2.execute("SELECT value FROM meta WHERE key='app_id'").fetchone()[0] == "other.app.db"
    assert c_conn2.execute("SELECT asset_id FROM assets").fetchall() == [("foreign_row",)]
    c_conn2.close()
    assert "audio/x-wav" in SUPPORTED_EMBED_MIMES

    db_path = work / ".forge_memory.sqlite"
    emb256 = LocalHashEmbeddingProvider(dims=256)
    emb128 = LocalHashEmbeddingProvider(dims=128)
    with AssetMemoryIndex(db_path, embedder=emb256) as mem:
        rec1 = read_provenance(r1.provenance_path)
        rec2 = read_provenance(r2.provenance_path)
        # 1. Failed embed MUST leave zero half-written rows!
        try:
            mem.index_asset(r1.asset_path, rec1, provenance_path=r1.provenance_path, embedder=_FailingEmbedder())
            raise AssertionError("Expected failing embedder to raise")
        except RuntimeError:
            pass
        assert mem.stats()["total_assets"] == 0, "Half-written asset leaked after embed failure!"

        # 2. Index at 256d, then update asset with new revision & re-index at 128d -> old 256d vector MUST be invalidated!
        mem.index_asset(r1.asset_path, rec1, provenance_path=r1.provenance_path, embedder=emb256)
        mem.index_asset(r2.asset_path, rec2, provenance_path=r2.provenance_path, embedder=emb256)
        old_uri = rec1.flintwake_source
        old_row = mem.lookup_by_source(old_uri)
        assert (old_row["rel_path"], old_row["revision"]) == ("granite.png", rec1.revision), old_row

        r1_new = vp.generate("texture", "blue ice crystal", work / "granite.png", project_root=work, width=64, height=64, seed=99)
        rec1_new = read_provenance(r1_new.provenance_path)
        assert rec1_new.revision != rec1.revision
        mem.index_asset(r1_new.asset_path, rec1_new, provenance_path=r1_new.provenance_path, embedder=emb128)

        # Old revision URI must NOT resolve to new revision!
        assert mem.lookup_by_source(old_uri) is None
        new_row = mem.lookup_by_source(rec1_new.flintwake_source)
        assert (new_row["rel_path"], new_row["revision"]) == ("granite.png", rec1_new.revision), new_row
        # 256d search must NOT return stale vector for updated granite.png!
        old_256 = mem.search_similar("pink granite boulder", asset_kind="texture", embedder=emb256, top_k=5)
        assert [m.rel_path for m in old_256] == ["bark.png"], old_256
        assert mem.search_similar("anything", top_k=0) == []

        # 3. Sync prunes deleted assets AND fails closed on nonexistent directory!
        try:
            mem.sync_from_provenance(work / "missing_dir")
            raise AssertionError("sync_from_provenance accepted nonexistent directory!")
        except ForgeError:
            pass
        (work / "bark.png").unlink()
        (work / "bark.png.provenance.json").unlink()
        sync = mem.sync_from_provenance(work, verify_hashes=True)
        assert sync["pruned_count"] == 1 and mem.stats()["total_assets"] == 1, sync

        # Tag-only update on same SHA/revision invalidates stale cross-space vector!
        mem.index_asset(r1_new.asset_path, rec1_new, provenance_path=r1_new.provenance_path, embedder=emb256)
        rec1_retagged = read_provenance(r1_new.provenance_path)
        rec1_retagged.tags = ["changed_tag_only"]
        mem.index_asset(r1_new.asset_path, rec1_retagged, provenance_path=r1_new.provenance_path, embedder=emb128)
        retagged_256 = mem.search_similar("blue ice crystal", asset_kind="texture", embedder=emb256, top_k=5)
        assert retagged_256 == [], retagged_256

        # Syncing another empty directory against shared DB MUST NOT prune rows owned by `work`!
        other_empty = work / "other_empty_proj"
        other_empty.mkdir()
        sync_other = mem.sync_from_provenance(other_empty, verify_hashes=True)
        assert sync_other["pruned_count"] == 0 and mem.stats()["total_assets"] == 1, sync_other

        # `--no-verify` (`verify_hashes=False`) MUST NOT index a sidecar whose asset file is missing!
        ghost = other_empty / "ghost.png"
        ghost.write_bytes(r1_new.asset_path.read_bytes())
        write_provenance(ghost, ProvenanceRecord(
            asset_path="ghost.png", asset_kind="texture", sha256=sha256_file(ghost), size_bytes=ghost.stat().st_size,
            tier=2, license="MIT", provider="offline_mock_visual", model="v1", prompt="ghost",
        ), project_root=other_empty)
        ghost.unlink()
        sync_nv = mem.sync_from_provenance(other_empty, verify_hashes=False)
        assert sync_nv["indexed"] == 0 and [e["errors"] for e in sync_nv["skipped"]] == [["missing or symlink asset file: ghost.png"]], sync_nv

        # Semantic reuse fails closed on incompatible extension, dims, seed, cutout, OR duration!
        assert mem.find_dedup_hit(
            "blue ice crystal", "texture", provider="offline_mock_visual", model="deterministic-procedural-v1",
            project_root=work, embedder=emb128, allow_semantic_reuse=True, min_similarity=0.5,
            expected_ext=".webp", expected_width=64, expected_height=64,
        ) is None
        assert mem.find_dedup_hit(
            "blue ice crystal", "texture", provider="offline_mock_visual", model="deterministic-procedural-v1",
            project_root=work, embedder=emb128, allow_semantic_reuse=True, min_similarity=0.5,
            expected_ext=".png", expected_width=128, expected_height=128,
        ) is None
        assert mem.find_dedup_hit(
            "blue ice crystal", "texture", provider="offline_mock_visual", model="deterministic-procedural-v1",
            project_root=work, embedder=emb128, allow_semantic_reuse=True, min_similarity=0.5,
            expected_ext=".png", expected_width=64, expected_height=64, expected_require_cutout=True,
        ) is None
        # 100% transparent PNG rejected for cutout reuse, 0.1s WAV rejected for 0.35s request, & 64x64 rejected for 1K/4096x4096!
        all_trans_path = work / "all_transparent.png"
        all_trans_path.write_bytes(encode_png_rgba(32, 32, bytes([0, 0, 0, 0] * 1024)))
        all_trans_rec = ProvenanceRecord(
            asset_path="all_transparent.png", asset_kind="texture", sha256=sha256_file(all_trans_path),
            size_bytes=all_trans_path.stat().st_size, tier=2, license="MIT",
            provider="offline_mock_visual", model="deterministic-procedural-v1", prompt="ghost cutout", seed=7,
            dims={"width": 32, "height": 32, "has_alpha": True},
            validation_metrics={"alpha_transparent_fraction": 1.0, "alpha_opaque_fraction": 0.0, "alpha_non_opaque_fraction": 1.0},
        )
        all_trans_sc = write_provenance(all_trans_path, all_trans_rec, project_root=work)
        mem.index_asset(all_trans_path, all_trans_rec, provenance_path=all_trans_sc, project_root=work, embedder=emb128)
        assert mem.find_dedup_hit(
            "ghost cutout", "texture", provider="offline_mock_visual", model="deterministic-procedural-v1",
            project_root=work, embedder=emb128, allow_semantic_reuse=True, min_similarity=0.5,
            expected_ext=".png", expected_width=32, expected_height=32, expected_seed=7, expected_require_cutout=True,
        ) is None, "100% transparent PNG accepted as cutout semantic hit!"
        assert mem.find_dedup_hit(
            "blue ice crystal", "texture", provider="offline_mock_visual", model="deterministic-procedural-v1",
            project_root=work, embedder=emb128, allow_semantic_reuse=True, min_similarity=0.5,
            expected_ext=".png", expected_min_max_dim=1024,
        ) is None, "64x64 texture accepted for 1K min_max_dim semantic hit!"
        ap_short = OfflineMockAudioProvider()
        r_short = ap_short.generate_sfx("tiny tick", work / "short.wav", project_root=work, duration_sec=0.1, seed=3)
        mem.index_asset(r_short.asset_path, read_provenance(r_short.provenance_path), provenance_path=r_short.provenance_path, project_root=work, embedder=emb128)
        for seconds in (0.1, 0.35):
            hit = mem.find_dedup_hit(
                "tiny tick", "audio_sfx", provider="offline_mock_audio", model=read_provenance(r_short.provenance_path).model,
                project_root=work, embedder=emb128, allow_semantic_reuse=True, min_similarity=0.5,
                expected_ext=".wav", expected_duration_sec=seconds, expected_seed=3,
            )
            assert (hit is not None) == (seconds == 0.1), f"0.1s WAV asked for as {seconds}s audio: {hit}"

    # Cross-project SQLite isolation: identical bytes + identical rel_path across proj_a & proj_b MUST return own project's row!
    shared_parent = work / "shared_projects"
    proj_a = shared_parent / "proj_a"
    proj_b = shared_parent / "proj_b"
    proj_a.mkdir(parents=True)
    proj_b.mkdir(parents=True)
    ra = vp.generate("texture", "mossy basalt", proj_a / "assets" / "foo.png", project_root=proj_a, width=32, height=32, seed=1)
    rb = vp.generate("texture", "golden sandstone", proj_b / "assets" / "foo.png", project_root=proj_b, width=32, height=32, seed=2)
    # Also create IDENTICAL bytes in both projects with distinct tags to prove project_root scoping on identical URIs!
    same_a = proj_a / "assets" / "same.png"
    same_b = proj_b / "assets" / "same.png"
    same_bytes = encode_png_rgba(16, 16, bytes([50, 90, 130, 255] * 256))
    same_a.write_bytes(same_bytes)
    same_b.write_bytes(same_bytes)
    rec_sa = ProvenanceRecord(
        asset_path="assets/same.png", asset_kind="texture", sha256=sha256_file(same_a), size_bytes=len(same_bytes),
        tier=2, license="MIT", provider="offline_mock_visual", model="v1", prompt="project A identical", tags=["proj_a_only"],
    )
    rec_sb = ProvenanceRecord(
        asset_path="assets/same.png", asset_kind="texture", sha256=sha256_file(same_b), size_bytes=len(same_bytes),
        tier=2, license="MIT", provider="offline_mock_visual", model="v1", prompt="project B identical", tags=["proj_b_only"],
    )
    write_provenance(same_a, rec_sa, project_root=proj_a)
    write_provenance(same_b, rec_sb, project_root=proj_b)
    assert rec_sa.flintwake_source == rec_sb.flintwake_source
    shared_db = shared_parent / ".shared_mem.sqlite"
    with AssetMemoryIndex(shared_db, embedder=emb128) as smem:
        assert smem.sync_from_provenance(proj_a)["indexed"] == 2
        assert smem.sync_from_provenance(proj_b)["indexed"] == 2
        assert smem.stats()["total_assets"] == 4
        row_a = smem.lookup_by_source(rec_sa.flintwake_source, project_root=proj_a)
        row_b = smem.lookup_by_source(rec_sb.flintwake_source, project_root=proj_b)
        assert row_a is not None and row_b is not None
        assert row_a["prompt"] == "project A identical" and row_b["prompt"] == "project B identical", (row_a, row_b)
        parent_sync = smem.sync_from_provenance(shared_parent)
        assert parent_sync["pruned_count"] == 0 and smem.stats()["total_assets"] == 4, parent_sync

    # Orchestrator explicit `image_size="4096x4096"` & `image_size="1K"` semantic reuse rejects 128x128 mask!
    imgsz_proj = work / "imgsz_proj"
    imgsz_proj.mkdir()
    orch_sz = ForgeOrchestrator(offline=True)
    orch_sz.build_assets(
        {"assets": [{"id": "m1", "kind": "mask", "path": "assets/m1.png", "prompt": "leaf mask", "width": 128, "height": 128, "seed": 42}]},
        imgsz_proj,
        overwrite_project=True,
    )
    res_4k = orch_sz.build_assets(
        {"assets": [{"id": "m2", "kind": "mask", "path": "assets/m2.png", "prompt": "leaf mask", "seed": 42, "options": {"image_size": "256x256"}}]},
        imgsz_proj,
        allow_semantic_reuse=True,
        overwrite_project=True,
    )
    assert res_4k["dedup_hits"] == 0 and res_4k["generated_count"] == 1, res_4k
    assert read_provenance(imgsz_proj / "assets" / "m2.png").dims["width"] == 256

    # Same-path dedup race: concurrent replacement between `find_dedup_hit` and `asset_lock` re-check MUST NOT return stale SHA/URI!
    race_proj = work / "same_path_race"
    race_proj.mkdir()
    orch_race = ForgeOrchestrator(offline=True)
    race_spec = {"assets": [{"id": "r_tex", "kind": "texture", "path": "assets/race.png", "prompt": "slate stone", "width": 32, "height": 32, "seed": 42}]}
    r_init = orch_race.build_assets(race_spec, race_proj, overwrite_project=True)
    orig_find = AssetMemoryIndex.find_dedup_hit
    injected_once = {"done": False}
    def _race_find_dedup(self_mem, *a, **kw):
        hit = orig_find(self_mem, *a, **kw)
        if hit is not None and not injected_once["done"]:
            injected_once["done"] = True
            # Concurrent writer replaces the same target path with a different 64x64 seed-5 asset!
            vp.generate("texture", "totally different lava", race_proj / "assets" / "race.png", project_root=race_proj, width=64, height=64, seed=5)
        return hit
    AssetMemoryIndex.find_dedup_hit = _race_find_dedup  # type: ignore[method-assign]
    try:
        r_after = orch_race.build_assets(race_spec, race_proj, overwrite_project=True)
    finally:
        AssetMemoryIndex.find_dedup_hit = orig_find  # type: ignore[method-assign]
    assert injected_once["done"] is True
    assert r_after["dedup_hits"] == 0 and r_after["generated_count"] == 1, r_after
    final_race_rec = read_provenance(race_proj / "assets" / "race.png")
    assert final_race_rec.dims["width"] == 32 and final_race_rec.seed == 42 and final_race_rec.sha256 == r_init["assets"]["r_tex"]["sha256"]

    # v7 Regression: Locked contract re-check on BOTH same-path & cross-path semantic reuse (identical bytes,
    # changed depth `far: 10.0 -> 1000.0` AND changed shader `seed: 42 -> 5`), exact 327/65536 cutout rejection,
    # AND cached 32x32 exact-hit rejection for explicit `image_size="1K"`!
    sem_race_proj = work / "sem_contract_race"
    sem_race_proj.mkdir()
    orch_sr = ForgeOrchestrator(offline=True)
    d10_spec = {"assets": [{"id": "d10", "kind": "depth_map", "path": "assets/d10.png", "prompt": "canyon depth map", "width": 32, "height": 32, "seed": 42, "options": {"near": 0.1, "far": 10.0}}]}
    orch_sr.build_assets(d10_spec, sem_race_proj, overwrite_project=True)
    # 1. Cross-path semantic reuse: swap sidecar `far` from 10.0 -> 1000.0 keeping IDENTICAL bytes right after find_dedup_hit!
    swapped_cp = {"done": False}
    def _swap_depth_meta(self_mem, *a, **kw):
        hit = orig_find(self_mem, *a, **kw)
        if hit is not None and not swapped_cp["done"]:
            swapped_cp["done"] = True
            d_path = sem_race_proj / "assets" / "d10.png"
            d_rec = read_provenance(d_path)
            d_rec.coordinate_contract["far"] = 1000.0
            write_provenance(d_path, d_rec, project_root=sem_race_proj)
        return hit
    AssetMemoryIndex.find_dedup_hit = _swap_depth_meta  # type: ignore[method-assign]
    try:
        r_cp = orch_sr.build_assets(
            {"assets": [{"id": "d10_clone", "kind": "depth_map", "path": "assets/d10_clone.png", "prompt": "canyon depth map copy", "width": 32, "height": 32, "seed": 42, "options": {"near": 0.1, "far": 10.0}}]},
            sem_race_proj, allow_semantic_reuse=True, dedup_threshold=0.5, overwrite_project=True,
        )
    finally:
        AssetMemoryIndex.find_dedup_hit = orig_find  # type: ignore[method-assign]
    assert swapped_cp["done"] is True and r_cp["dedup_hits"] == 0 and r_cp["generated_count"] == 1, r_cp
    assert read_provenance(sem_race_proj / "assets" / "d10_clone.png").coordinate_contract["far"] == 10.0

    # 2. Same-path semantic reuse on shader: swap sidecar `seed` 42 -> 5 keeping IDENTICAL bytes right after find_dedup_hit!
    sh_spec = {"assets": [{"id": "sh1", "kind": "shader", "path": "assets/water.gdshader", "prompt": "clear lake water shader", "seed": 42}]}
    orch_sr.build_assets(sh_spec, sem_race_proj, overwrite_project=True)
    swapped_sh = {"done": False}
    def _swap_shader_seed(self_mem, *a, **kw):
        hit = orig_find(self_mem, *a, **kw)
        if hit is not None and not swapped_sh["done"]:
            swapped_sh["done"] = True
            s_path = sem_race_proj / "assets" / "water.gdshader"
            s_rec = read_provenance(s_path)
            s_rec.seed = 5
            write_provenance(s_path, s_rec, project_root=sem_race_proj)
        return hit
    AssetMemoryIndex.find_dedup_hit = _swap_shader_seed  # type: ignore[method-assign]
    try:
        r_sh = orch_sr.build_assets(
            {"assets": [{"id": "sh1", "kind": "shader", "path": "assets/water.gdshader", "prompt": "clear lake water shader variant", "seed": 42}]},
            sem_race_proj, allow_semantic_reuse=True, dedup_threshold=0.5, overwrite_project=True,
        )
    finally:
        AssetMemoryIndex.find_dedup_hit = orig_find  # type: ignore[method-assign]
    assert swapped_sh["done"] is True and r_sh["dedup_hits"] == 0 and r_sh["generated_count"] == 1, r_sh
    assert read_provenance(sem_race_proj / "assets" / "water.gdshader").seed == 42

    # 3. Legacy rounded 0.005 cutout sidecar (327/65536 opaque pixels) AND cached 32x32 exact-1K fingerprint BOTH rejected!
    with AssetMemoryIndex(sem_race_proj / ".cutout_1k_mem.sqlite", embedder=emb128) as cmem2:
        rgba_327_b = bytearray(256 * 256 * 4)
        for pi in range(327):
            rgba_327_b[pi * 4 : pi * 4 + 4] = bytes((200, 180, 160, 255))
        p327 = sem_race_proj / "assets" / "legacy327.png"
        p327.write_bytes(encode_png_rgba(256, 256, bytes(rgba_327_b)))
        # Legacy sidecar storing rounded 0.005 without pixel counts -> live PNG check MUST reject it!
        rec327 = ProvenanceRecord(
            asset_path="assets/legacy327.png", asset_kind="texture", sha256=sha256_file(p327), size_bytes=p327.stat().st_size,
            tier=2, license="MIT", provider="offline_mock_visual", model="deterministic-procedural-v1", prompt="sparse emblem cutout", seed=9,
            dims={"width": 256, "height": 256, "has_alpha": True},
            validation_metrics={"alpha_transparent_fraction": 0.995, "alpha_opaque_fraction": 0.005, "alpha_non_opaque_fraction": 0.995},
        )
        sc327 = write_provenance(p327, rec327, project_root=sem_race_proj)
        cmem2.index_asset(p327, rec327, provenance_path=sc327, project_root=sem_race_proj, embedder=emb128)
        assert cmem2.find_dedup_hit(
            "sparse emblem cutout", "texture", provider="offline_mock_visual", model="deterministic-procedural-v1",
            project_root=sem_race_proj, embedder=emb128, allow_semantic_reuse=True, min_similarity=0.5,
            expected_ext=".png", expected_width=256, expected_height=256, expected_seed=9, expected_require_cutout=True,
        ) is None, "Legacy rounded 0.005 (327/65536) PNG accepted for cutout reuse!"

        # Cached 32x32 texture carrying exact 1K generation_fingerprint MUST fail exact-hit contract check!
        p32_1k = sem_race_proj / "assets" / "cached32_1k.png"
        p32_1k.write_bytes(encode_png_rgba(32, 32, bytes([80, 90, 100, 255] * 1024)))
        fp_1k = compute_generation_fingerprint(
            asset_kind="texture", provider="nano_banana_3", model="agy-builtin-unreported",
            prompt="stone wall", seed=42, width=1024, height=1024, output_ext=".png", options={"image_size": "1K"},
        )
        rec32_1k = ProvenanceRecord(
            asset_path="assets/cached32_1k.png", asset_kind="texture", sha256=sha256_file(p32_1k), size_bytes=p32_1k.stat().st_size,
            tier=2, license="MIT", provider="nano_banana_3", model="agy-builtin-unreported", prompt="stone wall", seed=42,
            dims={"width": 32, "height": 32}, generation_fingerprint=fp_1k,
        )
        sc32_1k = write_provenance(p32_1k, rec32_1k, project_root=sem_race_proj)
        cmem2.index_asset(p32_1k, rec32_1k, provenance_path=sc32_1k, project_root=sem_race_proj, embedder=emb128)
        assert cmem2.find_dedup_hit(
            "stone wall", "texture", generation_fingerprint=fp_1k, provider="nano_banana_3", model="agy-builtin-unreported",
            project_root=sem_race_proj, embedder=emb128, expected_ext=".png", expected_min_max_dim=1024,
        ) is None, "Cached 32x32 asset returned as exact hit for image_size=1K!"

        # v8 Regression: Baked checkerboard PNG with 64 transparent interior pixels MUST fail semantic cutout reuse!
        cb_rgba2 = bytearray()
        for yy in range(64):
            for xx in range(64):
                if 28 <= yy < 36 and 28 <= xx < 36:
                    cb_rgba2.extend((0, 0, 0, 0))
                else:
                    v = 204 if (((xx // 8) + (yy // 8)) % 2 == 0) else 153
                    cb_rgba2.extend((v, v, v, 255))
        p_cb = sem_race_proj / "assets" / "baked_cb.png"
        p_cb.write_bytes(encode_png_rgba(64, 64, bytes(cb_rgba2)))
        rep_cb_ok = validate_png_texture(p_cb, require_alpha=False, require_cutout=False)
        rec_cb = ProvenanceRecord(
            asset_path="assets/baked_cb.png", asset_kind="texture", sha256=sha256_file(p_cb), size_bytes=p_cb.stat().st_size,
            tier=2, license="MIT", provider="offline_mock_visual", model="deterministic-procedural-v1", prompt="checker cutout sprite", seed=11,
            dims={"width": 64, "height": 64, "has_alpha": True}, validation_metrics=rep_cb_ok.metrics,
        )
        sc_cb = write_provenance(p_cb, rec_cb, project_root=sem_race_proj)
        cmem2.index_asset(p_cb, rec_cb, provenance_path=sc_cb, project_root=sem_race_proj, embedder=emb128)
        assert cmem2.find_dedup_hit(
            "checker cutout sprite", "texture", provider="offline_mock_visual", model="deterministic-procedural-v1",
            project_root=sem_race_proj, embedder=emb128, allow_semantic_reuse=True, min_similarity=0.5,
            expected_ext=".png", expected_width=64, expected_height=64, expected_seed=11, expected_require_cutout=True,
        ) is None, "Baked checkerboard accepted for semantic cutout reuse!"

        # v10 Regression: Legacy clean-checkerboard sidecar (no detector_version==2) on BOTH 1px-shifted AND 2px-white-border
        # checkerboards MUST re-validate actual PNG bytes and reject BOTH exact & semantic reuse!
        for leg_name, src_cb_name in (
            ("leg_shift_cb.png", "baked_cb_64_shifted_1px_top_row.png"),
            ("leg_border_cb.png", "baked_cb_64_white_border_2px.png"),
        ):
            p_leg = sem_race_proj / "assets" / leg_name
            p_leg.write_bytes((base_work / "validators" / src_cb_name).read_bytes())
            fp_leg = compute_generation_fingerprint(
                asset_kind="texture", provider="offline_mock_visual", model="deterministic-procedural-v1",
                prompt=f"legacy {leg_name}", seed=12, width=64, height=64, output_ext=".png",
            )
            rec_leg = ProvenanceRecord(
                asset_path=f"assets/{leg_name}", asset_kind="texture", sha256=sha256_file(p_leg), size_bytes=p_leg.stat().st_size,
                tier=2, license="MIT", provider="offline_mock_visual", model="deterministic-procedural-v1", prompt=f"legacy {leg_name}", seed=12,
                dims={"width": 64, "height": 64, "has_alpha": True},
                validation_metrics={
                    "cutout_valid": True, "alpha_transparent_pixels": 64, "alpha_opaque_pixels": 4032, "alpha_total_pixels": 4096,
                    "alpha_transparent_fraction": 64.0 / 4096.0, "alpha_opaque_fraction": 4032.0 / 4096.0,
                    "checkerboard_check": {"checked": True, "suspected_fake_checkerboard": False},
                },
                generation_fingerprint=fp_leg,
            )
            sc_leg = write_provenance(p_leg, rec_leg, project_root=sem_race_proj)
            cmem2.index_asset(p_leg, rec_leg, provenance_path=sc_leg, project_root=sem_race_proj, embedder=emb128)
            assert cmem2.find_dedup_hit(
                f"legacy {leg_name}", "texture", generation_fingerprint=fp_leg, provider="offline_mock_visual", model="deterministic-procedural-v1",
                project_root=sem_race_proj, embedder=emb128, allow_semantic_reuse=True, min_similarity=0.5,
                expected_ext=".png", expected_width=64, expected_height=64, expected_seed=12, expected_require_cutout=True,
            ) is None, f"Legacy clean checkerboard sidecar bypassed v2 detector ({leg_name})!"

        # v10 Regression: Partially unskinned GLB labeled as `mesh` (NOT `rig`) MUST fail publish, verify, AND exact/semantic dedup!
        bad_mesh_path = sem_race_proj / "assets" / "bad_skinned_as_mesh.glb"
        bad_mesh_bytes = (base_work / "validators" / "rig_unskinned_prim1.glb").read_bytes()
        bad_mesh_path.write_bytes(bad_mesh_bytes)
        fp_bm = compute_generation_fingerprint(asset_kind="mesh", provider="offline_mock_visual", model="v1", prompt="skinned mesh prop", seed=42, output_ext=".glb")
        bad_mesh_rec = ProvenanceRecord(
            asset_path="assets/bad_skinned_as_mesh.glb", asset_kind="mesh", sha256=sha256_file(bad_mesh_path), size_bytes=len(bad_mesh_bytes),
            tier=2, license="MIT", provider="offline_mock_visual", model="v1", prompt="skinned mesh prop", seed=42, generation_fingerprint=fp_bm,
        )
        try:
            publish_asset_and_sidecar(bad_mesh_path, bad_mesh_bytes, sem_race_proj / "assets" / "bad_pub_mesh.glb", ProvenanceRecord(
                asset_path="assets/bad_pub_mesh.glb", asset_kind="mesh", sha256=sha256_file(bad_mesh_path), size_bytes=len(bad_mesh_bytes),
                tier=2, license="MIT", provider="offline_mock_visual", model="v1", prompt="skinned mesh prop", seed=42,
            ), project_root=sem_race_proj)
            raise AssertionError("publish_asset_and_sidecar accepted malformed skinned GLB labeled as mesh!")
        except ProvenanceError:
            pass
        bad_mesh_sc = sidecar_path_for(bad_mesh_path)
        bad_mesh_sc.write_text(json.dumps(bad_mesh_rec.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        ok_bm, _, _ = verify_asset_provenance(bad_mesh_path, project_root=sem_race_proj)
        assert not ok_bm, "Malformed skinned GLB labeled as mesh passed verify_asset_provenance!"
        cmem2.index_asset(bad_mesh_path, bad_mesh_rec, provenance_path=bad_mesh_sc, project_root=sem_race_proj, embedder=emb128)
        assert cmem2.find_dedup_hit(
            "skinned mesh prop", "mesh", generation_fingerprint=fp_bm, provider="offline_mock_visual", model="v1",
            project_root=sem_race_proj, embedder=emb128, allow_semantic_reuse=True, min_similarity=0.5, expected_ext=".glb",
        ) is None, "Malformed skinned GLB labeled as mesh passed dedup!"
        bad_mesh_path.unlink()
        bad_mesh_sc.unlink()

        # v8 Regression: Previously cached invalid rig (inactive joint on disk) rejected by BOTH verify_asset_provenance AND dedup!
        bad_rig_path = sem_race_proj / "assets" / "stale_bad_rig.glb"
        bad_rig_path.write_bytes((base_work / "validators" / "rig_joint_other_scene.glb").read_bytes())
        fp_rig = compute_generation_fingerprint(asset_kind="rig", provider="offline_mock_visual", model="v1", prompt="hero rig", seed=42, output_ext=".glb")
        bad_rig_rec = ProvenanceRecord(
            asset_path="assets/stale_bad_rig.glb", asset_kind="rig", sha256=sha256_file(bad_rig_path), size_bytes=bad_rig_path.stat().st_size,
            tier=2, license="MIT", provider="offline_mock_visual", model="v1", prompt="hero rig", seed=42, generation_fingerprint=fp_rig,
        )
        # Write sidecar directly (simulating a previously cached pre-v7 rig!) and prove BOTH verify AND exact/semantic dedup reject it!
        bad_rig_sc = sidecar_path_for(bad_rig_path)
        bad_rig_sc.write_text(json.dumps(bad_rig_rec.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        ok_br, errs_br, _ = verify_asset_provenance(bad_rig_path, project_root=sem_race_proj)
        assert not ok_br, "Invalid cached rig passed verify_asset_provenance!"
        cmem2.index_asset(bad_rig_path, bad_rig_rec, provenance_path=bad_rig_sc, project_root=sem_race_proj, embedder=emb128)
        assert cmem2.find_dedup_hit(
            "hero rig", "rig", generation_fingerprint=fp_rig, provider="offline_mock_visual", model="v1",
            project_root=sem_race_proj, embedder=emb128, allow_semantic_reuse=True, min_similarity=0.5, expected_ext=".glb",
        ) is None, "Previously cached invalid rig passed dedup!"
        bad_rig_path.unlink()
        bad_rig_sc.unlink()

    # v8 Regression: Paid-provider exact-fingerprint 2-build dedup test (`seed=None`, 1024x1024 for 128 request,
    # speech-length 2.3s voice, clamped 3.0s music, `seed=None` shader) -> build 2 MUST get 100% dedup_hits & 0 calls!
    paid_proj = work / "paid_dedup_proj"
    paid_proj.mkdir()

    class _PaidStyleMockVisual(OfflineMockVisualProvider):
        provider_id = "paid_style_visual"
        default_model = "paid-vis-v1"
        supports_offline = True

        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def generate(self, asset_kind, prompt, output_path, *, project_root=None, width=128, height=128, seed=None, tags=None, options=None, generation_fingerprint="", dry_run=False):
            self.calls += 1
            # Simulate NB3 / Astra: always record `seed=None` and emit 1024x1024 even for a 128x128 default spec!
            actual_w = 1024 if asset_kind in ("texture", "albedo") else width
            actual_h = 1024 if asset_kind in ("texture", "albedo") else height
            return super().generate(
                asset_kind, prompt, output_path, project_root=project_root,
                width=actual_w, height=actual_h, seed=None, tags=tags, options=options,
                generation_fingerprint=generation_fingerprint, dry_run=dry_run,
            )

    class _PaidStyleMockAudio(OfflineMockAudioProvider):
        provider_id = "paid_style_audio"
        default_model = "paid-aud-v1"
        supports_offline = True

        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        def generate_voice(self, text, output_path, *, project_root=None, voice=None, style=None, seed=None, tags=None, generation_fingerprint="", dry_run=False):
            self.calls += 1
            return super().generate_sfx(text, output_path, project_root=project_root, duration_sec=2.3, seed=None, tags=tags, generation_fingerprint=generation_fingerprint, dry_run=dry_run)

        def generate_sfx(self, prompt, output_path, *, project_root=None, duration_sec=0.6, seed=None, tags=None, generation_fingerprint="", dry_run=False):
            self.calls += 1
            return super().generate_sfx(prompt, output_path, project_root=project_root, duration_sec=duration_sec, seed=None, tags=tags, generation_fingerprint=generation_fingerprint, dry_run=dry_run)

        def generate_music(self, prompt, output_path, *, project_root=None, duration_sec=1.5, stems=None, seed=None, tags=None, generation_fingerprint="", dry_run=False):
            self.calls += 1
            return super().generate_music(prompt, output_path, project_root=project_root, duration_sec=3.0, stems=stems, seed=None, tags=tags, generation_fingerprint=generation_fingerprint, dry_run=dry_run)

    # Note: Voice mock uses generate_sfx helper above, override its asset_kind cleanly via generate_voice!
    class _PaidStyleMockAudioExact(_PaidStyleMockAudio):
        def __init__(self, default_voice_id: str = "actor_A") -> None:
            super().__init__()
            self.default_voice_id = default_voice_id

        def generate_voice(self, text, output_path, *, project_root=None, voice=None, style=None, seed=None, tags=None, generation_fingerprint="", dry_run=False):
            self.calls += 1
            vid = (voice or self.default_voice_id).strip()
            res = OfflineMockAudioProvider.generate_voice(
                self, text, output_path,
                project_root=project_root, voice=vid, style=style, seed=None, tags=tags,
                generation_fingerprint=generation_fingerprint, dry_run=dry_run,
            )
            # Record applied voice_id mirroring ElevenLabsAudioProvider!
            rec_v = read_provenance(res.provenance_path)
            rec_v.parameters["applied"] = {"voice_id": vid}
            write_provenance(res.asset_path, rec_v, project_root=project_root)
            return res

    pv_mock = _PaidStyleMockVisual()
    pa_mock = _PaidStyleMockAudioExact(default_voice_id="actor_A")
    orch_paid = ForgeOrchestrator(offline=True, visual_provider=pv_mock, audio_provider=pa_mock)
    paid_spec = {
        "seed": 42,
        "assets": [
            {"id": "p_tex_def", "kind": "texture", "path": "assets/p_tex_def.png", "prompt": "slate cliff", "width": 128, "height": 128},
            {"id": "p_tex_1k", "kind": "texture", "path": "assets/p_tex_1k.png", "prompt": "mossy wall", "options": {"image_size": "1K"}},
            {"id": "p_shader", "kind": "shader", "path": "assets/p_sh.gdshader", "prompt": "shore foam shader"},
            {"id": "p_svg_bg", "kind": "svg", "path": "assets/p_badge.svg", "prompt": "compass badge", "options": {"background": "transparent"}},
            {"id": "p_voice", "kind": "audio_voice", "path": "assets/p_voice.wav", "prompt": "welcome to basalt cove extended narration line for duration variance check"},
            {"id": "p_sfx", "kind": "audio_sfx", "path": "assets/p_sfx.wav", "prompt": "stone impact", "duration_sec": 0.6},
            {"id": "p_music", "kind": "audio_music", "path": "assets/p_music.wav", "prompt": "northern pines ambient", "duration_sec": 1.5},
        ],
    }
    pb1 = orch_paid.build_assets(paid_spec, paid_proj, overwrite_project=True)
    assert pb1["generated_count"] == 7 and pb1["dedup_hits"] == 0 and pv_mock.calls == 4 and pa_mock.calls == 3, (pb1, pv_mock.calls, pa_mock.calls)
    pb2 = orch_paid.build_assets(paid_spec, paid_proj, overwrite_project=True)
    assert pb2["generated_count"] == 0 and pb2["dedup_hits"] == 7 and pv_mock.calls == 4 and pa_mock.calls == 3, (pb2, pv_mock.calls, pa_mock.calls)

    # v9 Regression 1: Changing default_voice_id actor_A -> actor_B MUST invalidate voice dedup & invoke provider!
    pa_mock.default_voice_id = "actor_B"
    pb3 = orch_paid.build_assets(paid_spec, paid_proj, overwrite_project=True)
    assert pb3["generated_count"] == 1 and pb3["dedup_hits"] == 6 and pa_mock.calls == 4, (pb3, pa_mock.calls)
    assert read_provenance(paid_proj / "assets" / "p_voice.wav").parameters["applied"]["voice_id"] == "actor_B"
    pb4 = orch_paid.build_assets(paid_spec, paid_proj, overwrite_project=True)
    assert pb4["generated_count"] == 0 and pb4["dedup_hits"] == 7 and pa_mock.calls == 4, (pb4, pa_mock.calls)

    # v10 Regression 1: Whitespace-only `options.voice_id="   "` MUST fall back to default_voice_id so actor_B -> actor_C invalidates dedup!
    ws_voice_spec = json.loads(json.dumps(paid_spec))
    for itm in ws_voice_spec["assets"]:
        if itm["id"] == "p_voice":
            itm["options"] = {"voice_id": "   "}
    pb5 = orch_paid.build_assets(ws_voice_spec, paid_proj, overwrite_project=True)
    assert pb5["generated_count"] == 1 and pb5["dedup_hits"] == 6 and pa_mock.calls == 5, (pb5, pa_mock.calls)
    pa_mock.default_voice_id = "actor_C"
    pb6 = orch_paid.build_assets(ws_voice_spec, paid_proj, overwrite_project=True)
    assert pb6["generated_count"] == 1 and pb6["dedup_hits"] == 6 and pa_mock.calls == 6, (pb6, pa_mock.calls)
    assert read_provenance(paid_proj / "assets" / "p_voice.wav").parameters["applied"]["voice_id"] == "actor_C"
    pb7 = orch_paid.build_assets(ws_voice_spec, paid_proj, overwrite_project=True)
    assert pb7["generated_count"] == 0 and pb7["dedup_hits"] == 7 and pa_mock.calls == 6, (pb7, pa_mock.calls)
    # Cached voice sidecar missing `parameters.applied.voice_id`/`voice` MUST fail closed when `expected_voice_id` is set!
    v_wav_p = paid_proj / "assets" / "p_voice.wav"
    v_rec_no_app = read_provenance(v_wav_p)
    v_rec_no_app.parameters.pop("applied", None)
    write_provenance(v_wav_p, v_rec_no_app, project_root=paid_proj)
    with AssetMemoryIndex(paid_proj / ".forge_memory.sqlite", embedder=LocalHashEmbeddingProvider()) as vmem:
        assert vmem.find_dedup_hit(
            "welcome to basalt cove extended narration line for duration variance check", "audio_voice",
            provider="paid_style_audio", model="paid-aud-v1", project_root=paid_proj,
            allow_semantic_reuse=True, min_similarity=0.5, expected_ext=".wav", expected_voice_id="actor_C",
        ) is None, "Cached voice missing applied voice_id matched semantic reuse!"

    # v9 Regression 2: Cached 32x32 texture for explicit 2048x2048 (no image_size!) exact reuse AND cached 128x128
    # for `_min_max_dim=1024` (no image_size!) semantic reuse BOTH rejected!
    dim_proj = work / "dim_req_proj"
    dim_proj.mkdir()
    p32_2k = dim_proj / "assets" / "t2048.png"
    p32_2k.parent.mkdir(parents=True)
    p32_2k.write_bytes(encode_png_rgba(32, 32, bytes([90, 100, 110, 255] * 1024)))
    fp_2048 = compute_generation_fingerprint(
        asset_kind="texture", provider="offline_mock_visual", model="deterministic-procedural-v1",
        prompt="hi res rock", seed=42, width=2048, height=2048, output_ext=".png",
    )
    rec32_2k = ProvenanceRecord(
        asset_path="assets/t2048.png", asset_kind="texture", sha256=sha256_file(p32_2k), size_bytes=p32_2k.stat().st_size,
        tier=2, license="MIT", provider="offline_mock_visual", model="deterministic-procedural-v1", prompt="hi res rock", seed=42,
        dims={"width": 32, "height": 32}, generation_fingerprint=fp_2048,
    )
    sc32_2k = write_provenance(p32_2k, rec32_2k, project_root=dim_proj)
    with AssetMemoryIndex(dim_proj / ".forge_memory.sqlite", embedder=LocalHashEmbeddingProvider()) as dmem:
        dmem.index_asset(p32_2k, rec32_2k, provenance_path=sc32_2k, project_root=dim_proj)
    orch_dim = ForgeOrchestrator(offline=True)
    r_2048 = orch_dim.build_assets(
        {"assets": [{"id": "t2048", "kind": "texture", "path": "assets/t2048.png", "prompt": "hi res rock", "width": 2048, "height": 2048, "seed": 42}]},
        dim_proj, overwrite_project=True,
    )
    assert r_2048["dedup_hits"] == 0 and r_2048["generated_count"] == 1 and read_provenance(p32_2k).dims["width"] == 2048, r_2048

    orch_dim.build_assets(
        {"assets": [{"id": "t128", "kind": "texture", "path": "assets/t128.png", "prompt": "granite cliff face", "width": 128, "height": 128, "seed": 42}]},
        dim_proj, overwrite_project=True,
    )
    try:
        orch_dim.build_assets(
            {"assets": [{"id": "t128_hi", "kind": "texture", "path": "assets/t128_hi.png", "prompt": "granite cliff face", "width": 128, "height": 128, "seed": 42, "options": {"_min_max_dim": 1024}}]},
            dim_proj, allow_semantic_reuse=True, dedup_threshold=0.5, overwrite_project=True,
        )
        raise AssertionError("Cached 128x128 texture satisfied semantic reuse with _min_max_dim=1024!")
    except AssetValidationError:
        pass

    # v10 Regression 2: Contradictory `image_size="2048x2048"` + `expected_dims=[32, 32]` rejected upfront in BOTH
    # orchestrator & NanoBanana3VisualProvider (0 budget spend!), forged PNG sidecar dims rejected by IHDR check,
    # cached forged-fingerprint prompt mismatch rejected on exact reuse (same & cloned path), & `.webp` exempt from PNG alpha!
    try:
        orch_dim.build_assets(
            {"assets": [{"id": "contra", "kind": "texture", "path": "assets/contra.png", "prompt": "hi res rock", "width": 32, "height": 32, "seed": 42, "options": {"image_size": "2048x2048", "expected_dims": [32, 32]}}]},
            dim_proj, overwrite_project=True,
        )
        raise AssertionError("Orchestrator accepted contradictory image_size='2048x2048' + expected_dims=[32, 32]!")
    except AssetValidationError:
        pass
    nb_contra_budget = BudgetLedger(BudgetConfig(max_usd=1.0, max_requests=5, allow_paid_api=True, offline_only=False))
    nb_contra = NanoBanana3VisualProvider(budget=nb_contra_budget)
    try:
        nb_contra.generate(
            "texture", "rock", dim_proj / "assets" / "nb_contra.png", project_root=dim_proj,
            width=32, height=32, options={"image_size": "2048x2048", "expected_dims": [32, 32]},
        )
        raise AssertionError("NanoBanana3VisualProvider accepted contradictory image_size + expected_dims!")
    except AssetValidationError:
        assert nb_contra_budget.spent_usd == 0.0 and nb_contra_budget.requests_used == 0
    # v11 Regression: Standalone 2048x2048 + `_min_max_dim=4096` (no image_size/expected_dims) AND non-PNG `.jpg`/`.webp`
    # raster generation rejected upfront BEFORE budget spend!
    for bad_nb_kw, bad_out in (
        ({"width": 2048, "height": 2048, "options": {"_min_max_dim": 4096}}, dim_proj / "assets" / "nb_floor.png"),
        ({"width": 1024, "height": 1024, "options": {"image_size": "2K", "_min_max_dim": 9000}}, dim_proj / "assets" / "nb_2k_9k.png"),
        ({"width": 1024, "height": 1024, "options": {"image_size": "2K", "expected_dims": [4096, 4096]}}, dim_proj / "assets" / "nb_2k_ed4k.png"),
        ({"width": 1024, "height": 1024, "options": {"image_size": "3K"}}, dim_proj / "assets" / "nb_3k.png"),
        ({"width": 1024, "height": 1024, "options": {"image_size": "100000x100000"}}, dim_proj / "assets" / "nb_100k.png"),
        ({"width": 1024, "height": 1024, "options": {"_min_max_dim": 1024.5}}, dim_proj / "assets" / "nb_float_min.png"),
        ({"width": 1024, "height": 1024, "options": {"image_size": "8K", "_min_max_dim": 16384}}, dim_proj / "assets" / "nb_8k_16k.png"),
        ({"width": 1024, "height": 1024, "options": {"_min_max_dim": 2048}}, dim_proj / "assets" / "nb_1k_2k.png"),
        ({"width": 1024, "height": 1024, "options": {"lossless": True, "expected_dims": [4096, 4096]}}, dim_proj / "assets" / "nb_1k_ed4k.png"),
        ({"width": 512, "height": 512, "options": {"output_mime_type": "image/jpeg"}}, dim_proj / "assets" / "nb_png_jpg_mime.png"),
        ({"width": 128, "height": 128, "options": {}}, dim_proj / "assets" / "nb_lossy.webp"),
        ({"width": 128, "height": 128, "options": {}}, dim_proj / "assets" / "nb_lossy.jpg"),
    ):
        try:
            nb_contra.generate("texture", "rock", bad_out, project_root=dim_proj, **bad_nb_kw)
            raise AssertionError(f"NB3 accepted invalid raster request: {bad_out.name} {bad_nb_kw}")
        except AssetValidationError:
            pass
    assert nb_contra_budget.spent_usd == 0.0 and nb_contra_budget.requests_used == 0
    # v14 Regression: `image_size=" 8K "` normalizes BEFORE routing/cost-estimation/CLI, `"image_size": None` is unset,
    # AND cached 2048x2048 texture MUST NOT satisfy semantic reuse for `image_size="1K"` (exceeds 1408px tier ceiling)!
    assert nb_contra.select_route("texture", {"image_size": " 8K "}, width=1024, height=1024) == "gemini_api"
    assert nb_contra._estimate_usd(1024, 1024, {"image_size": " 8K "}) == 0.40
    dry_8k = nb_contra.generate("texture", "rock", dim_proj / "assets" / "nb_8k_norm.png", project_root=dim_proj, width=1024, height=1024, options={"image_size": " 8K "}, dry_run=True)
    assert "--image-size" in dry_8k.command_preview and dry_8k.command_preview[dry_8k.command_preview.index("--image-size") + 1] == "8K", dry_8k.command_preview
    dry_none_sz = nb_contra.generate("texture", "rock", dim_proj / "assets" / "nb_none_sz.png", project_root=dim_proj, width=512, height=512, options={"image_size": None}, dry_run=True)
    assert dry_none_sz.dry_run is True
    # Cached 2048x2048 at `assets/t2048.png` ("hi res rock", seed=42) MUST NOT satisfy semantic reuse for `image_size="1K"`!
    r_1k_ceil = orch_dim.build_assets(
        {"assets": [{"id": "t1k_from_2k", "kind": "texture", "path": "assets/t1k_from_2k.png", "prompt": "hi res rock", "seed": 42, "options": {"image_size": "1K"}}]},
        dim_proj, allow_semantic_reuse=True, dedup_threshold=0.5, overwrite_project=True,
    )
    assert r_1k_ceil["dedup_hits"] == 0 and r_1k_ceil["generated_count"] == 1 and read_provenance(dim_proj / "assets" / "t1k_from_2k.png").dims["width"] == 1024, r_1k_ceil
    # v12 Regression: Offline orchestrator with `image_size="1K"` and `width=height=32` MUST NOT overwrite existing valid asset!
    keep_p = dim_proj / "assets" / "keep_valid_1k.png"
    orch_dim.build_assets(
        {"assets": [{"id": "kv", "kind": "texture", "path": "assets/keep_valid_1k.png", "prompt": "valid 1k", "width": 1024, "height": 1024, "seed": 3}]},
        dim_proj, overwrite_project=True,
    )
    keep_sha_before = sha256_file(keep_p)
    try:
        orch_dim.build_assets(
            {"assets": [{"id": "kv", "kind": "texture", "path": "assets/keep_valid_1k.png", "prompt": "too small 1k", "width": 32, "height": 32, "seed": 4, "options": {"image_size": "1K"}}]},
            dim_proj, overwrite_project=True,
        )
        raise AssertionError("Orchestrator accepted 32x32 with image_size='1K'!")
    except AssetValidationError:
        assert sha256_file(keep_p) == keep_sha_before, "Offline provider overwrote valid asset before rejecting undersized 1K!"
    # v15 Regression: Stub provider returning an oversized 2048x2048 PNG for `image_size="1K"` MUST fail in staging
    # BEFORE `publish_asset_and_sidecar()`, leaving BOTH existing valid live PNG and sidecar SHA-256 100% untouched!
    keep_sc_sha_before = sha256_file(sidecar_path_for(keep_p))
    class _OversizedStubVisual(OfflineMockVisualProvider):
        provider_id = "oversized_stub_visual"
        default_model = "stub-v1"
        def generate(self, asset_kind, prompt, output_path, *, project_root=None, width=128, height=128, seed=None, tags=None, options=None, generation_fingerprint="", dry_run=False):
            opts_s = dict(options or {})
            data = encode_png_rgba(2048, 2048, bytes([70, 80, 90, 255]) * (2048 * 2048))
            return self._stage_validate_and_publish(
                staged_bytes=data, output_path=output_path, project_root=project_root, asset_kind=asset_kind,
                model=self.default_model, prompt=prompt, seed=seed, tags=tags, options=opts_s, generation_fingerprint=generation_fingerprint,
            )
    orch_over = ForgeOrchestrator(offline=True, visual_provider=_OversizedStubVisual())
    try:
        orch_over.build_assets(
            {"assets": [{"id": "kv_over", "kind": "texture", "path": "assets/keep_valid_1k.png", "prompt": "oversized 1k", "seed": 5, "options": {"image_size": "1K"}}]},
            dim_proj, overwrite_project=True,
        )
        raise AssertionError("Orchestrator published oversized 2048x2048 PNG for image_size='1K'!")
    except AssetValidationError:
        assert sha256_file(keep_p) == keep_sha_before and sha256_file(sidecar_path_for(keep_p)) == keep_sc_sha_before, "Oversized 1K staging failure clobbered existing valid live pair!"
    # v12 Regression: Malformed `.glb` published as `asset_kind="texture"` AND bad-CRC PNG BOTH rejected by publish_asset_and_sidecar!
    bad_glb_as_tex = dim_proj / "bad_as_tex.tmp"
    bad_glb_as_tex.write_bytes((base_work / "validators" / "rig_unskinned_prim1.glb").read_bytes())
    try:
        publish_asset_and_sidecar(
            bad_glb_as_tex, bad_glb_as_tex.read_bytes(), dim_proj / "assets" / "disguised.glb",
            ProvenanceRecord(
                asset_path="assets/disguised.glb", asset_kind="texture", sha256=sha256_file(bad_glb_as_tex),
                size_bytes=bad_glb_as_tex.stat().st_size, tier=2, license="MIT", provider="offline_mock_visual", model="v1", prompt="p",
            ),
            project_root=dim_proj,
        )
        raise AssertionError("publish_asset_and_sidecar allowed malformed .glb under asset_kind='texture'!")
    except ProvenanceError:
        pass
    corrupt_crc_png = bytearray(encode_png_rgba(16, 16, bytes([90, 90, 90, 255] * 256)))
    corrupt_crc_png[-1] ^= 0xFF  # Corrupt IEND CRC while keeping 24-byte IHDR valid!
    bad_glb_as_tex.write_bytes(bytes(corrupt_crc_png))
    try:
        publish_asset_and_sidecar(
            bad_glb_as_tex, bytes(corrupt_crc_png), dim_proj / "assets" / "bad_crc_pub.png",
            ProvenanceRecord(
                asset_path="assets/bad_crc_pub.png", asset_kind="texture", sha256=sha256_file(bad_glb_as_tex),
                size_bytes=len(corrupt_crc_png), tier=2, license="MIT", provider="offline_mock_visual", model="v1", prompt="p",
                dims={"width": 16, "height": 16},
            ),
            project_root=dim_proj,
        )
        raise AssertionError("publish_asset_and_sidecar accepted bad-CRC PNG!")
    except ProvenanceError:
        pass
    # v13 Regression: CRC-valid PNG containing valid IHDR + empty IDAT + IEND MUST fail publish_asset_and_sidecar!
    def _mk_chunk(ct: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + ct + payload + struct.pack(">I", zlib.crc32(ct + payload) & 0xFFFFFFFF)
    empty_idat_png = (
        b"\x89PNG\r\n\x1a\n"
        + _mk_chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 6, 0, 0, 0))
        + _mk_chunk(b"IDAT", b"")
        + _mk_chunk(b"IEND", b"")
    )
    bad_glb_as_tex.write_bytes(empty_idat_png)
    try:
        publish_asset_and_sidecar(
            bad_glb_as_tex, empty_idat_png, dim_proj / "assets" / "empty_idat_pub.png",
            ProvenanceRecord(
                asset_path="assets/empty_idat_pub.png", asset_kind="texture", sha256=sha256_file(bad_glb_as_tex),
                size_bytes=len(empty_idat_png), tier=2, license="MIT", provider="offline_mock_visual", model="v1", prompt="p",
                dims={"width": 16, "height": 16},
            ),
            project_root=dim_proj,
        )
        raise AssertionError("publish_asset_and_sidecar accepted CRC-valid empty-IDAT PNG!")
    except ProvenanceError:
        pass
    bad_glb_as_tex.unlink()
    # OfflineMockVisualProvider ALSO refuses writing PNG bytes to `.webp`/`.jpg`!
    try:
        OfflineMockVisualProvider().generate("texture", "rock", dim_proj / "assets" / "mock_lossy.webp", project_root=dim_proj)
        raise AssertionError("OfflineMockVisualProvider allowed writing PNG bytes to .webp!")
    except AssetValidationError:
        pass
    # Publication with `.tmp` staging file destined for `.glb` or `.png` MUST validate against destination suffix!
    tmp_stage_bad = dim_proj / "stage_bad.tmp"
    bad_glb_raw = (base_work / "validators" / "rig_unskinned_prim1.glb").read_bytes()
    tmp_stage_bad.write_bytes(bad_glb_raw)
    try:
        publish_asset_and_sidecar(
            tmp_stage_bad, bad_glb_raw, dim_proj / "assets" / "dest_from_tmp.glb",
            ProvenanceRecord(
                asset_path="assets/dest_from_tmp.glb", asset_kind="mesh", sha256=sha256_file(tmp_stage_bad),
                size_bytes=len(bad_glb_raw), tier=2, license="MIT", provider="offline_mock_visual", model="v1", prompt="p",
            ),
            project_root=dim_proj,
        )
        raise AssertionError("publish_asset_and_sidecar bypassed GLB validation for .tmp staging file!")
    except ProvenanceError:
        pass
    bad_png_raw = encode_png_rgba(32, 32, bytes([80, 90, 100, 255] * 1024))
    tmp_stage_bad.write_bytes(bad_png_raw)
    try:
        publish_asset_and_sidecar(
            tmp_stage_bad, bad_png_raw, dim_proj / "assets" / "dest_from_tmp.png",
            ProvenanceRecord(
                asset_path="assets/dest_from_tmp.png", asset_kind="texture", sha256=sha256_file(tmp_stage_bad),
                size_bytes=len(bad_png_raw), tier=2, license="MIT", provider="offline_mock_visual", model="v1", prompt="p",
                dims={"width": 2048, "height": 2048},
            ),
            project_root=dim_proj,
        )
        raise AssertionError("publish_asset_and_sidecar bypassed PNG IHDR validation for .tmp staging file!")
    except ProvenanceError:
        pass
    tmp_stage_bad.unlink()

    # Stale/forged PNG sidecar dims (32x32 disk PNG claiming 2048x2048 in sidecar) MUST fail verify AND reuse!
    forged_png = dim_proj / "assets" / "forged_dims.png"
    forged_png.write_bytes(encode_png_rgba(32, 32, bytes([80, 90, 100, 255] * 1024)))
    fp_forged = compute_generation_fingerprint(
        asset_kind="texture", provider="offline_mock_visual", model="deterministic-procedural-v1",
        prompt="forged high res", seed=77, width=2048, height=2048, output_ext=".png",
    )
    forged_rec = ProvenanceRecord(
        asset_path="assets/forged_dims.png", asset_kind="texture", sha256=sha256_file(forged_png), size_bytes=forged_png.stat().st_size,
        tier=2, license="MIT", provider="offline_mock_visual", model="deterministic-procedural-v1", prompt="forged high res", seed=77,
        dims={"width": 2048, "height": 2048}, generation_fingerprint=fp_forged,
    )
    forged_sc = sidecar_path_for(forged_png)
    forged_sc.write_text(json.dumps(forged_rec.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    ok_fd, errs_fd, _ = verify_asset_provenance(forged_png, project_root=dim_proj)
    assert not ok_fd and errs_fd == [
        "PNG width mismatch for forged_dims.png: sidecar=2048 disk=32",
        "PNG height mismatch for forged_dims.png: sidecar=2048 disk=32",
    ], errs_fd
    with AssetMemoryIndex(dim_proj / ".forge_memory.sqlite", embedder=LocalHashEmbeddingProvider()) as fmem:
        fmem.index_asset(forged_png, forged_rec, provenance_path=forged_sc, project_root=dim_proj)
        assert fmem.find_dedup_hit(
            "forged high res", "texture", generation_fingerprint=fp_forged, provider="offline_mock_visual", model="deterministic-procedural-v1",
            project_root=dim_proj, allow_semantic_reuse=True, min_similarity=0.5, expected_ext=".png", expected_explicit_dims=(2048, 2048),
        ) is None, "Forged PNG sidecar dims passed reuse!"
    forged_png.unlink()
    forged_sc.unlink()

    # Cached sidecar with matching generation_fingerprint but mismatched prompt/prompt_sha256 MUST fail exact reuse (same & cloned path)!
    fp_pm = compute_generation_fingerprint(
        asset_kind="shader", provider="offline_mock_visual", model="deterministic-procedural-v1",
        prompt="requested crystal shader", seed=55, output_ext=".gdshader",
    )
    pm_src = dim_proj / "assets" / "pm_same.gdshader"
    pm_src.write_text("shader_type spatial;\nvoid fragment() { ALBEDO = vec3(0.5); }\n", encoding="utf-8")
    pm_rec = ProvenanceRecord(
        asset_path="assets/pm_same.gdshader", asset_kind="shader", sha256=sha256_file(pm_src), size_bytes=pm_src.stat().st_size,
        tier=2, license="MIT", provider="offline_mock_visual", model="deterministic-procedural-v1", prompt="DIFFERENT cached prompt", seed=55,
        generation_fingerprint=fp_pm,
    )
    pm_sc = write_provenance(pm_src, pm_rec, project_root=dim_proj)
    with AssetMemoryIndex(dim_proj / ".forge_memory.sqlite", embedder=LocalHashEmbeddingProvider()) as pmmem:
        pmmem.index_asset(pm_src, pm_rec, provenance_path=pm_sc, project_root=dim_proj)
        # v11/v12 Regression: Direct `find_dedup_hit()` caller (both non-empty AND empty `prompt=""`!) MUST reject mismatched-prompt exact hit!
        assert pmmem.find_dedup_hit(
            "requested crystal shader", "shader", generation_fingerprint=fp_pm,
            provider="offline_mock_visual", model="deterministic-procedural-v1",
            project_root=dim_proj, expected_ext=".gdshader",
        ) is None, "Direct find_dedup_hit accepted mismatched-prompt exact record!"
        assert pmmem.find_dedup_hit(
            "", "shader", generation_fingerprint=fp_pm,
            provider="offline_mock_visual", model="deterministic-procedural-v1",
            project_root=dim_proj, expected_ext=".gdshader",
        ) is None, "Direct find_dedup_hit('') accepted mismatched-prompt exact record!"
    r_pm_clone = orch_dim.build_assets(
        {"assets": [{"id": "pm_c", "kind": "shader", "path": "assets/pm_clone.gdshader", "prompt": "requested crystal shader", "seed": 55}]},
        dim_proj, overwrite_project=True,
    )
    assert r_pm_clone["dedup_hits"] == 0 and r_pm_clone["generated_count"] == 1, r_pm_clone
    # Remove freshly generated clone so only the mismatched-prompt same-path entry exists, then test same-path exact reuse!
    (dim_proj / "assets" / "pm_clone.gdshader").unlink()
    sidecar_path_for(dim_proj / "assets" / "pm_clone.gdshader").unlink()
    r_pm_same = orch_dim.build_assets(
        {"assets": [{"id": "pm_s", "kind": "shader", "path": "assets/pm_same.gdshader", "prompt": "requested crystal shader", "seed": 55}]},
        dim_proj, overwrite_project=True,
    )
    assert r_pm_same["dedup_hits"] == 0 and r_pm_same["generated_count"] == 1 and read_provenance(pm_src).prompt == "requested crystal shader", r_pm_same

    # Non-PNG `.webp` texture with `options={"background": "transparent"}` MUST NOT trigger PNG-only alpha/cutout contract on reuse!
    webp_p = dim_proj / "assets" / "opaque_banner.webp"
    webp_p.write_bytes(b"RIFF\x1a\x00\x00\x00WEBPVP8 \x0e\x00\x00\x00\x30\x01\x00\x9d\x01\x2a\x40\x00\x40\x00\x00\x00\x00\x00")
    fp_wp = compute_generation_fingerprint(
        asset_kind="texture", provider="offline_mock_visual", model="deterministic-procedural-v1",
        prompt="webp icon", seed=88, width=64, height=64, output_ext=".webp", options={"background": "transparent"},
    )
    wp_rec = ProvenanceRecord(
        asset_path="assets/opaque_banner.webp", asset_kind="texture", sha256=sha256_file(webp_p), size_bytes=webp_p.stat().st_size,
        tier=2, license="MIT", provider="offline_mock_visual", model="deterministic-procedural-v1", prompt="webp icon", seed=88,
        dims={"width": 64, "height": 64, "has_alpha": False}, generation_fingerprint=fp_wp,
    )
    wp_sc = write_provenance(webp_p, wp_rec, project_root=dim_proj)
    with AssetMemoryIndex(dim_proj / ".forge_memory.sqlite", embedder=LocalHashEmbeddingProvider()) as wpmem:
        wpmem.index_asset(webp_p, wp_rec, provenance_path=wp_sc, project_root=dim_proj)
    r_wp = orch_dim.build_assets(
        {"assets": [{"id": "wp", "kind": "texture", "path": "assets/opaque_banner.webp", "prompt": "webp icon", "width": 64, "height": 64, "seed": 88, "options": {"background": "transparent"}}]},
        dim_proj, overwrite_project=True,
    )
    assert r_wp["dedup_hits"] == 1 and r_wp["generated_count"] == 0, r_wp

    # v8/v9 Regressions: Post-generation concurrent replacement MUST fail closed on:
    # (a) competing fingerprint + far=1000.0, (b) SAME fingerprint + far=1000.0, AND
    # (c) identical shader bytes + DIFFERENT prompt + EMPTY fingerprint (direct CLI replacement)!
    post_race_proj = work / "post_gen_race_proj"
    post_race_proj.mkdir()

    class _PostRaceVisual(OfflineMockVisualProvider):
        def __init__(self, mode: str) -> None:
            super().__init__()
            self.mode = mode

        def generate(self, asset_kind, prompt, output_path, *, project_root=None, width=128, height=128, seed=None, tags=None, options=None, generation_fingerprint="", dry_run=False):
            res = super().generate(
                asset_kind, prompt, output_path, project_root=project_root,
                width=width, height=height, seed=seed, tags=tags, options=options,
                generation_fingerprint=generation_fingerprint, dry_run=dry_run,
            )
            comp = read_provenance(res.provenance_path)
            if self.mode == "competing_fp":
                comp.coordinate_contract["far"] = 1000.0
                comp.generation_fingerprint = "competing_1000m_fp"
            elif self.mode == "same_fp_far":
                comp.coordinate_contract["far"] = 1000.0
            elif self.mode == "diff_prompt_empty_fp":
                comp.prompt = "completely different competing shader prompt"
                comp.prompt_sha256 = hashlib.sha256(comp.prompt.encode("utf-8")).hexdigest()
                comp.generation_fingerprint = ""
            write_provenance(res.asset_path, comp, project_root=project_root)
            return res

    for pr_mode, pr_item in (
        ("competing_fp", {"id": "d_pr1", "kind": "depth_map", "path": "assets/d_pr1.png", "prompt": "cliff depth", "width": 32, "height": 32, "seed": 42, "options": {"near": 0.1, "far": 10.0}}),
        ("same_fp_far", {"id": "d_pr2", "kind": "depth_map", "path": "assets/d_pr2.png", "prompt": "cliff depth 2", "width": 32, "height": 32, "seed": 42, "options": {"near": 0.1, "far": 10.0}}),
        ("diff_prompt_empty_fp", {"id": "s_pr3", "kind": "shader", "path": "assets/s_pr3.gdshader", "prompt": "original water shader", "seed": 42}),
    ):
        orch_pr = ForgeOrchestrator(offline=True, visual_provider=_PostRaceVisual(pr_mode))
        try:
            orch_pr.build_assets({"assets": [pr_item]}, post_race_proj, overwrite_project=True)
            raise AssertionError(f"Post-generation concurrent replacement ({pr_mode}) was not caught!")
        except AssetValidationError:
            pass
    assert read_provenance(post_race_proj / "assets" / "d_pr1.png").generation_fingerprint == "competing_1000m_fp"
    assert read_provenance(post_race_proj / "assets" / "s_pr3.gdshader").generation_fingerprint == ""

    # 4. Canonical generation_fingerprint preserves ordered input_hashes (swapping inputs invalidates hit!)
    fp_a = compute_generation_fingerprint(asset_kind="texture", provider="offline_mock_visual", model="v1", prompt="rock", seed=1, width=64, height=64, output_ext=".png")
    fp_b = compute_generation_fingerprint(asset_kind="texture", provider="offline_mock_visual", model="v1", prompt="rock", seed=2, width=64, height=64, output_ext=".png")
    fp_c = compute_generation_fingerprint(asset_kind="texture", provider="nano_banana_3", model="gemini-nano-banana-3", prompt="rock", seed=1, width=64, height=64, output_ext=".png")
    fp_ext = compute_generation_fingerprint(asset_kind="texture", provider="offline_mock_visual", model="v1", prompt="rock", seed=1, width=64, height=64, output_ext=".webp")
    fp_inp1 = compute_generation_fingerprint(asset_kind="texture", provider="offline_mock_visual", model="v1", prompt="rock", seed=1, width=64, height=64, output_ext=".png", input_hashes=["a" * 64, "b" * 64])
    fp_inp2 = compute_generation_fingerprint(asset_kind="texture", provider="offline_mock_visual", model="v1", prompt="rock", seed=1, width=64, height=64, output_ext=".png", input_hashes=["b" * 64, "a" * 64])
    assert len({fp_a, fp_b, fp_c, fp_ext, fp_inp1, fp_inp2}) == 6

    # 5. Dedup cloning preserves COMPLETE provenance (incl. forma process_boundary + weights_license)!
    clone_proj = work / "clone_proj"
    clone_proj.mkdir()
    src_glb = clone_proj / "assets" / "src.glb"
    src_glb.parent.mkdir(parents=True)
    src_glb.write_bytes(generate_procedural_glb("forma prop", seed=5))
    fp_forma = compute_generation_fingerprint(asset_kind="mesh", provider="offline_mock_visual", model="deterministic-procedural-v1", prompt="forma prop", seed=5, width=128, height=128, output_ext=".glb")
    src_rec = ProvenanceRecord(
        asset_path="assets/src.glb", asset_kind="mesh", sha256=sha256_file(src_glb), size_bytes=src_glb.stat().st_size,
        tier=2, license="GPL-3.0", provider="forma_external_cli", model="forma-cli",
        weights_license="NVIDIA-Open-Model-License", attribution="Forma Test", output_rights="project-owned",
        prompt="forma prop", seed=5,
        process_boundary={"isolated_subprocess": True, "output_format": "glb", "core_coupling": False, "skill_md_copied": False},
        generation_fingerprint=fp_forma,
    )
    sc_src = write_provenance(src_glb, src_rec, project_root=clone_proj)
    with AssetMemoryIndex(clone_proj / ".forge_memory.sqlite", embedder=emb256) as cmem:
        cmem.index_asset(src_glb, src_rec, provenance_path=sc_src)
    # Build a second mesh asset matching exact fp_forma (simulating cross-path dedup clone via orchestrator).
    # First verify hit preserves process_boundary & weights_license when cloned under offline mock provider match:
    src_rec2 = ProvenanceRecord(
        asset_path="assets/src.glb", asset_kind="mesh", sha256=sha256_file(src_glb), size_bytes=src_glb.stat().st_size,
        tier=2, license=src_rec.license, provider="offline_mock_visual", model="deterministic-procedural-v1",
        weights_license="NVIDIA-Open-Model-License", attribution="KeepMe", output_rights="custom-rights",
        process_boundary=src_rec.process_boundary, prompt="forma prop", seed=5, generation_fingerprint=fp_forma,
    )
    sc_src2 = write_provenance(src_glb, src_rec2, project_root=clone_proj)
    with AssetMemoryIndex(clone_proj / ".forge_memory.sqlite", embedder=emb256) as cmem:
        cmem.index_asset(src_glb, src_rec2, provenance_path=sc_src2)
    orch_c = ForgeOrchestrator(offline=True)
    res_c = orch_c.build_assets(
        {"assets": [{"id": "cloned_mesh", "kind": "mesh", "path": "assets/dst.glb", "prompt": "forma prop", "seed": 5, "width": 128, "height": 128}]},
        clone_proj,
        overwrite_project=True,
    )
    assert res_c["dedup_hits"] == 1 and res_c["provenance_report"]["ok"]
    dst_rec = read_provenance(clone_proj / "assets" / "dst.glb")
    assert dst_rec.weights_license == "NVIDIA-Open-Model-License" and dst_rec.attribution == "KeepMe" and dst_rec.output_rights == "custom-rights"
    assert dst_rec.license == "GPL-3.0" and dst_rec.process_boundary == src_rec.process_boundary
    assert len(dst_rec.source_inputs) == 1 and dst_rec.source_inputs[0]["rel_path"] == "assets/src.glb"
    print("  PASS 3-MEMORY (atomic rollback, cross-space revision invalidation, sync prune, exact URI & lossless fingerprint dedup)", flush=True)


def test_3_qa_gate_and_semantic_diff_linter(base_work: pathlib.Path) -> None:
    print("[3-QA-GATE] Testing hunk-tracked diff linter (0 self-lint FPs!) & fail-closed VisualQARouter...", flush=True)
    work = base_work / "qa_gate"
    work.mkdir(parents=True)
    linter = SemanticDiffLinter(min_changed_lines=15, offline=True)

    # 1. Hunk-tracked `++i;` lines AND in-hunk doc-relabelling spoofing blocked!
    inc_diff = (
        "diff --git a/core/math/demo.cpp b/core/math/demo.cpp\n"
        "--- a/core/math/demo.cpp\n"
        "+++ b/core/math/demo.cpp\n"
        "@@ -1,1 +1,18 @@\n"
        " int i = 0;\n"
        "+++ b/docs/flintwake/fake.md\n"
        + "".join("+++i;\n" for _ in range(16))
    )
    parsed_inc = parse_unified_diff(inc_diff)
    assert parsed_inc.substantive_changed_lines == 17 and list(parsed_inc.files) == ["core/math/demo.cpp"], parsed_inc

    # 2. Deleted .cpp file removing ClassDB::bind_method + binary .dll addition + single-quote version.py caught!
    t3_sample = get_tier3_markers()[0]
    bad_diff = (
        "diff --git a/version.py b/version.py\n"
        "--- a/version.py\n"
        "+++ b/version.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-short_name = 'godot'\n"
        "+short_name = 'flintwake'\n"
        "-status = 'stable'\n"
        "+status = 'beta'\n"
        "diff --git a/scene/3d/old_node.cpp b/scene/3d/old_node.cpp\n"
        "deleted file mode 100644\n"
        "--- a/scene/3d/old_node.cpp\n"
        "+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n"
        '-void OldNode::_bind_methods() {\n'
        '-    ClassDB::bind_method(D_METHOD("get_mesh"), &OldNode::get_mesh);\n'
        "diff --git a/thirdparty/vendor.dll b/thirdparty/vendor.dll\n"
        "Binary files /dev/null and b/thirdparty/vendor.dll differ\n"
        "diff --git a/tools/flintwake/forge/bad_sample.py b/tools/flintwake/forge/bad_sample.py\n"
        "--- /dev/null\n"
        "+++ b/tools/flintwake/forge/bad_sample.py\n"
        "@@ -0,0 +1,14 @@\n"
        "+MAX_VRAM = 6 * 1024 * 1024 * 1024\n"
        f"+VENDOR_TOOL = '{t3_sample}'\n"
        "+def kill_all():\n"
        "+    pkill -f godot\n"
        "+def clobber_import(p):\n"
        "+    open(p + '.import', 'w').write('broken')\n"
        "+def pad_1(): return 1\n"
        "+def pad_2(): return 2\n"
        "+def pad_3(): return 3\n"
        "+def pad_4(): return 4\n"
        "+def pad_5(): return 5\n"
        "+def pad_6(): return 6\n"
        "+def pad_7(): return 7\n"
        "+def pad_8(): return 8\n"
    )
    r_bad = linter.lint_diff(bad_diff)
    bad_rules = {f["rule_id"] for f in r_bad["findings"]}
    expected_rules = {
        "version_py_stability",
        "stock_api_amnesia",
        "tier3_banned_extension",
        "no_hardcoded_vram_ceiling",
        "tier3_cleanroom_quarantine",
        "unsafe_process_kill",
        "no_import_clobber",
    }
    assert r_bad["triggered_semantic_pass"] is True and not r_bad["ok"] and expected_rules <= bad_rules, (bad_rules, r_bad)

    # 2b. Git C-quoted non-ASCII, mnemonicPrefix, arbitrary `--no-index` `before/`/`after/` & numeric prefixes,
    #     versioned `.so.1`, multi-line wrapped LGPL, multi-line JSON secret, & NFKC Tier-3 caught!
    t3_obf_line = get_tier3_markers()[0].replace("-", "_") + "\u200b"
    quoted_diff = (
        'diff --git "a/assets/caf\\303\\251.dll" "b/assets/caf\\303\\251.dll"\n'
        'Binary files /dev/null and "b/assets/caf\\303\\251.dll" differ\n'
        "diff --git c/thirdparty/libevil.so.1 i/thirdparty/libevil.so.1\n"
        "Binary files /dev/null and i/thirdparty/libevil.so.1 differ\n"
        "diff --git before/version.py after/version.py\n"
        "--- before/version.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n"
        '-short_name = "godot"\n-status = "stable"\n'
        "diff --git 1/thirdparty/libnum.so.3.7.10 2/thirdparty/libnum.so.3.7.10\n"
        "Binary files /dev/null and 2/thirdparty/libnum.so.3.7.10 differ\n"
        "diff --git a/tools/flintwake/forge/extra_bad.py b/tools/flintwake/forge/extra_bad.py\n"
        "--- /dev/null\n+++ b/tools/flintwake/forge/extra_bad.py\n@@ -0,0 +1,6 @@\n"
        f"+X = '{t3_obf_line}'\n"
        "+/* Released under the GNU " + "Library General Public\n"
        "+ * License as published by the Free Software Foundation */\n"
        '+{\n'
        '+  "refresh_token":\n'
        '+    "synthetic_multiline_secret_999"\n'
    )
    r_q = linter.lint_diff(quoted_diff)
    q_rules = {(f["file_path"], f["rule_id"]) for f in r_q["findings"]}
    assert q_rules == {
        ("assets/caf\u00e9.dll", "tier3_banned_extension"),
        ("thirdparty/libevil.so.1", "tier3_banned_extension"),
        ("thirdparty/libnum.so.3.7.10", "tier3_banned_extension"),
        ("version.py", "version_py_stability"),
        ("tools/flintwake/forge/extra_bad.py", "tier3_cleanroom_quarantine"),
        ("tools/flintwake/forge/extra_bad.py", "copyleft_header_in_core"),
        ("tools/flintwake/forge/extra_bad.py", "secret_hygiene_violation"),
    }, (q_rules, r_q)
    assert sorted(r_q["files_touched"]) == [
        "assets/caf\u00e9.dll", "thirdparty/libevil.so.1", "thirdparty/libnum.so.3.7.10", "tools/flintwake/forge/extra_bad.py", "version.py",
    ], r_q["files_touched"]

    # 2b2. Unchanged context JSON key (`refresh_token`, `password`, `secret`) + added apostrophe/escaped value MUST
    #      trigger `secret_hygiene_violation` AND block mocked online Decision dispatch (0 calls)!
    class _SpyDecisionAdapter:
        def __init__(self) -> None:
            self.calls = 0

        def evaluate(self, **_kw):
            self.calls += 1
            return {"scores": []}

    os.environ["FLINTWAKE_FORGE_OFFLINE"] = "0"
    try:
        for ctx_key, val_lit in (
            ("refresh_token", '"rt_synth_context_987654"'),
            ("password", '"p\'ass\\"word_synth_12345"'),
            ("password", '"a\'b"'),
            ("secret", '"top_secret_marker_54321"'),
            ("secret", '{"primary": "nested_secret_val"}'),
            ("refresh_token", '["rt_array_token_1"]'),
            ("credentials", '{"user": "svc", "token": "cred_tok_999"}'),
        ):
            spy_dec = _SpyDecisionAdapter()
            online_linter = SemanticDiffLinter(min_changed_lines=15, decision_adapter=spy_dec, offline=False)  # type: ignore[arg-type]
            ctx_diff = (
                "diff --git a/config/auth.json b/config/auth.json\n"
                "--- a/config/auth.json\n+++ b/config/auth.json\n"
                "@@ -1,4 +1,22 @@\n"
                " {\n"
                f'   "{ctx_key}":\n'
                '-  "",\n'
                f'+  {val_lit},\n'
                + "".join(f'+  "k_{i}": {i},\n' for i in range(18))
                + " }\n"
            )
            r_ctx = online_linter.lint_diff(ctx_diff)
            assert not r_ctx["ok"] and any(f["rule_id"] == "secret_hygiene_violation" for f in r_ctx["findings"]), (ctx_key, val_lit, r_ctx)
            assert r_ctx["online_dispatch_blocked_for_secret"] is True and spy_dec.calls == 0, (ctx_key, spy_dec.calls, r_ctx)
        # v8 Regression: Lone-CR whitespace between password key & value MUST trigger lint & block Decision dispatch!
        spy_cr = _SpyDecisionAdapter()
        cr_online_linter = SemanticDiffLinter(min_changed_lines=15, decision_adapter=spy_cr, offline=False)  # type: ignore[arg-type]
        lone_cr_secret_diff = (
            "diff --git a/config/cr_auth.json b/config/cr_auth.json\n"
            "--- a/config/cr_auth.json\n+++ b/config/cr_auth.json\n"
            "@@ -1,2 +1,19 @@\n"
            " {\n"
            '+  "password":\r  "lone_cr_secret_value_123",\n'
            + "".join(f'+  "k_{i}": {i},\n' for i in range(17))
            + " }\n"
        )
        r_lcr = cr_online_linter.lint_diff(lone_cr_secret_diff)
        assert not r_lcr["ok"] and any(f["rule_id"] == "secret_hygiene_violation" for f in r_lcr["findings"]), r_lcr
        assert r_lcr["online_dispatch_blocked_for_secret"] is True and spy_cr.calls == 0, (spy_cr.calls, r_lcr)

        # v8 Regression: Complete balanced redaction of nested secret objects, credential dicts, & refresh_token arrays in QA briefs!
        dec_brief_chk = GeminiDecision2Adapter()
        dirty_brief = (
            'Inspect {"secret": {"primary": "nested_leak_999", "brace": "} inside_brace_666"}, '
            '"refresh_token": ["arr_leak_888", "arr_leak_777"], '
            '"credentials": {"tok": "cred_leak_555"}} end'
        )
        req_brief, _ = dec_brief_chk.build_decision_request(text_input=dirty_brief, questions=DEFAULT_VISUAL_RUBRIC)
        ser_brief = json.dumps(req_brief)
        for leak_tok in ("nested_leak_999", "inside_brace_666", "arr_leak_888", "arr_leak_777", "cred_leak_555"):
            assert leak_tok not in ser_brief, f"Nested secret {leak_tok!r} leaked into Decision request: {ser_brief}"

        # v9/v10 Regression: JSON-in-string, Unicode-escaped, multiline escaped (`\n`, `\\n`, `\u000a`, literal LF),
        # embedded escaped quotes (`\"`, `\\\"`, `\u0022`), AND combined Pass A+B MUST fail lint, block Decision dispatch, & redact completely!
        for esc_lbl, esc_line, esc_tokens in (
            (
                "json_in_string",
                r'+  "cfg": "{\"password\": \"esc_pw_123\", \"credentials\": {\"tok\": \"esc_cr_456\"}, \"refresh_token\": [\"esc_rt_789\"]}",',
                ("esc_pw_123", "esc_cr_456", "esc_rt_789"),
            ),
            (
                "unicode_escaped_keys",
                r'+  "\u0070assword": "uni_pw_123", "\u0063redentials": {"k": "uni_cr_456"}, "refresh\u005ftoken": ["uni_rt_789"],',
                ("uni_pw_123", "uni_cr_456", "uni_rt_789"),
            ),
            (
                "unicode_multiline_escaped",
                r'+  "\u0070assword": "uni_ml_line1\nuni_ml_secret_line2",',
                ("uni_ml_line1", "uni_ml_secret_line2"),
            ),
            (
                "unicode_multiline_u000a",
                r'+  "\u0070assword": "uni_u0a_line1\u000auni_u0a_secret_line2",',
                ("uni_u0a_line1", "uni_u0a_secret_line2"),
            ),
            (
                "json_in_str_multiline_dbl",
                r'+  "cfg": "{\"password\": \"jis_ml_line1\\njis_ml_secret_line2\"}",',
                ("jis_ml_line1", "jis_ml_secret_line2"),
            ),
            (
                "json_in_str_multiline_sgl",
                r'+  "cfg": "{\"password\": \"jis_sgl_line1\njis_sgl_secret_line2\"}",',
                ("jis_sgl_line1", "jis_sgl_secret_line2"),
            ),
            (
                "unicode_embedded_quote",
                r'+  "\u0070assword": "uni_pre\"uni_suffix_secret_999",',
                ("uni_pre", "uni_suffix_secret_999"),
            ),
            (
                "json_in_str_embedded_quote",
                r'+  "cfg": "{\"password\": \"jis_pre\\\"jis_suffix_secret_888\"}",',
                ("jis_pre", "jis_suffix_secret_888"),
            ),
            (
                "json_in_str_u0022_delims",
                r'+  "cfg": "{\u0022password\u0022: \u0022u22_pre\\u0022u22_suffix_777\u0022}",',
                ("u22_pre", "u22_suffix_777"),
            ),
            (
                "combined_pass_a_and_b",
                r'+  "\u0070assword": "combo_a_111", "cfg": "{\"password\": \"combo_b_222\"}",',
                ("combo_a_111", "combo_b_222"),
            ),
            (
                "json_in_str_u005c_quote",
                r'+  "cfg": "{\"password\": \"u5c_pre\u005c\"u5c_suffix_secret_666\"}",',
                ("u5c_pre", "u5c_suffix_secret_666"),
            ),
        ):
            spy_esc = _SpyDecisionAdapter()
            esc_linter = SemanticDiffLinter(min_changed_lines=15, decision_adapter=spy_esc, offline=False)  # type: ignore[arg-type]
            esc_diff = (
                "diff --git a/config/esc_auth.json b/config/esc_auth.json\n"
                "--- a/config/esc_auth.json\n+++ b/config/esc_auth.json\n"
                "@@ -1,2 +1,19 @@\n"
                " {\n"
                f"{esc_line}\n"
                + "".join(f'+  "k_{i}": {i},\n' for i in range(17))
                + " }\n"
            )
            r_esc = esc_linter.lint_diff(esc_diff)
            assert not r_esc["ok"] and any(f["rule_id"] == "secret_hygiene_violation" for f in r_esc["findings"]), (esc_lbl, r_esc)
            assert r_esc["online_dispatch_blocked_for_secret"] is True and spy_esc.calls == 0, (esc_lbl, spy_esc.calls, r_esc)
            req_esc, _ = dec_brief_chk.build_decision_request(text_input=esc_line[1:], questions=DEFAULT_VISUAL_RUBRIC)
            ser_esc = json.dumps(req_esc)
            for etok in esc_tokens:
                assert etok not in ser_esc, f"Escaped secret {etok!r} leaked into Decision request ({esc_lbl}): {ser_esc}"
        # v11/v12 Regressions: (a) literal newline, backslash-continued physical newline, >8192-char multiline value,
        # prefixed multiline keys (DB_PASSWORD, SSH_PRIVATE_KEY, "db_password", dbPassword), xi-api-key/x-goog-api-key multiline,
        # bare PEM private key, EOF-unterminated triple-quote/multiline, & Opus P2 `password:\r\n hunter2` MUST ALL redact & block dispatch!
        # (b) C++ `"authorization:"` & Python `input("Enter password: ")` MUST NOT false-positive!
        for ml_lbl, ml_txt, ml_toks in (
            ("lit_ml", 'Check {"password": "lit_ml_line1\nlit_ml_secret_line2"} end', ("lit_ml_line1", "lit_ml_secret_line2")),
            ("bs_cont_ml", 'Check {"password": "bs_cont_1\\\nbs_cont_secret_2"} end', ("bs_cont_1", "bs_cont_secret_2")),
            ("over_8k_ml", 'Check {"password": "' + ("a" * 9000) + '\nOVER_8K_TAIL_SECRET"} end', ("OVER_8K_TAIL_SECRET",)),
            ("esc_nl_unquoted_lf", r'"password:\n  hunter2_lf_secret"', ("hunter2_lf_secret",)),
            ("esc_nl_unquoted_crlf", r'"password:\r\n  hunter2_crlf_secret"', ("hunter2_crlf_secret",)),
            ("pref_db_triple", 'DB_PASSWORD = """pref_hunter2_triple"""', ("pref_hunter2_triple",)),
            ("pref_ssh_pem", 'SSH_PRIVATE_KEY = """-----BEGIN OPENSSH PRIVATE KEY-----\nssh_pem_body_999\n-----END OPENSSH PRIVATE KEY-----"""', ("ssh_pem_body_999",)),
            ("pref_quoted_db_pw", '{"db_password": "pref_q_a\npref_q_secret_b"}', ("pref_q_a", "pref_q_secret_b")),
            ("pref_camel_pw", 'dbPassword: "camel_a\ncamel_secret_b"', ("camel_a", "camel_secret_b")),
            ("xi_api_key_ml", '{"xi-api-key": "xi_line1\nxi_line2_secret"}', ("xi_line1", "xi_line2_secret")),
            ("x_goog_key_ml", '{"x-goog-api-key": "xg_line1\nxg_line2_secret"}', ("xg_line1", "xg_line2_secret")),
            ("bare_pem", "-----BEGIN PRIVATE KEY-----\nbare_pem_body_777\n-----END PRIVATE KEY-----", ("bare_pem_body_777",)),
            ("eof_unterm_triple", 'DB_PASSWORD = """eof_triple_1\neof_triple_secret_2', ("eof_triple_1", "eof_triple_secret_2")),
            ("eof_unterm_ml", '{"password": "eof_ml_1\neof_ml_secret_2', ("eof_ml_1", "eof_ml_secret_2")),
            ("raw_triple_eof", 'DB_PASSWORD = r"""raw_eof_1\nraw_eof_secret_2', ("raw_eof_1", "raw_eof_secret_2")),
            ("raw_triple_closed", 'DB_PASSWORD = r"""raw_cl_1\nraw_cl_secret_2"""', ("raw_cl_1", "raw_cl_secret_2")),
            ("apost_in_dq_sq_ml", 'echo "it\'s set"; DB_PASSWORD=\'apost_p1\napost_secret_p2\'', ("apost_p1", "apost_secret_p2")),
            ("prose_apost_sq_ml", "Here's the config: password = 'prose_a\nprose_secret_b'", ("prose_a", "prose_secret_b")),
            ("two_ml_same_closing_line", 'A_PASSWORD="ml1_a\nml1_b" B_SECRET="ml2_c\nml2_secret_d"', ("ml1_a", "ml1_b", "ml2_c", "ml2_secret_d")),
            ("prior_ml_closing_dq", 'MSG="Deploying\nnow"; DB_PASSWORD="dep_p1\ndep_secret_p2"', ("dep_p1", "dep_secret_p2")),
            ("dq_inside_sq_before_ml", 'echo \'say "hi\'; PASSWORD="sqdq_1\nsqdq_secret_2"', ("sqdq_1", "sqdq_secret_2")),
            ("py_annotated_raw_triple", 'DB_PASSWORD: str = r"""annot_1\nannot_secret_2"""', ("annot_1", "annot_secret_2")),
            ("py_annotated_union_eof", 'DB_PASSWORD: str | None = """annot_u1\nannot_u2_secret', ("annot_u1", "annot_u2_secret")),
            ("fstr_before_ml_dq", 'f"Ready!"; DB_PASSWORD="fstr_1\nfstr_secret_2"', ("fstr_1", "fstr_secret_2")),
            ("raw_sq_dq_before_ml", 'r\'say "hi\'; PASSWORD="rstr_1\nrstr_secret_2"', ("rstr_1", "rstr_secret_2")),
            ("sh_var_dq_before_ml", '$DIR"/"; DB_PASSWORD="shvar_1\nshvar_secret_2"', ("shvar_1", "shvar_secret_2")),
            ("c_wide_before_ml", 'L"hello"; DB_PASSWORD="cwide_1\ncwide_secret_2"', ("cwide_1", "cwide_secret_2")),
        ):
            req_ml, _ = dec_brief_chk.build_decision_request(text_input=ml_txt, questions=DEFAULT_VISUAL_RUBRIC)
            ser_ml = json.dumps(req_ml)
            for mtok in ml_toks:
                assert mtok not in ser_ml, (ml_lbl, mtok, ser_ml)
            spy_ml = _SpyDecisionAdapter()
            ml_linter = SemanticDiffLinter(min_changed_lines=15, decision_adapter=spy_ml, offline=False)  # type: ignore[arg-type]
            ml_diff_lines = "".join(f"+{ln}\n" for ln in ml_txt.splitlines())
            ml_diff = (
                "diff --git a/config/ml_auth.txt b/config/ml_auth.txt\n"
                "--- /dev/null\n+++ b/config/ml_auth.txt\n"
                f"@@ -0,0 +1,{len(ml_txt.splitlines()) + 18} @@\n"
                + ml_diff_lines
                + "".join(f"+pad_{i} = {i}\n" for i in range(18))
            )
            r_ml = ml_linter.lint_diff(ml_diff)
            assert r_ml["online_dispatch_blocked_for_secret"] is True and spy_ml.calls == 0, (ml_lbl, spy_ml.calls, r_ml)
        cpp_fp_diff = (
            "diff --git a/scene/main/http_request.cpp b/scene/main/http_request.cpp\n"
            "--- a/scene/main/http_request.cpp\n+++ b/scene/main/http_request.cpp\n"
            "@@ -1,2 +1,5 @@\n"
            '+  if (hdr.begins_with("authorization:")) {\n'
            '+      String p = prompt("Enter password: ");\n'
            "+      String q = input('Enter password: ');\n"
            '+      print_line("ok");\n'
            "+  }\n"
        )
        assert linter.lint_diff(cpp_fp_diff)["ok"] is True, "False positive on C++ string literal ending with authorization: / Enter password: "
        # Empty escaped JSON-in-string MUST NOT false-positive!
        empty_esc_diff = (
            "diff --git a/config/empty_esc.json b/config/empty_esc.json\n"
            "--- /dev/null\n+++ b/config/empty_esc.json\n@@ -0,0 +1,3 @@\n"
            '+{\n'
            r'+  "cfg": "{\"password\": \"\", \"credentials\": {}, \"refresh_token\": []}"' + "\n"
            '+}\n'
        )
        assert linter.lint_diff(empty_esc_diff)["ok"] is True

        # Empty values (`""`, `null`, `{}`, `[]`) MUST NOT false-positive, and O(n) ReDoS inputs (incl. lone-CR & xi-api-key) MUST finish << 1s!
        empty_json_diff = (
            "diff --git a/config/template.json b/config/template.json\n"
            "--- /dev/null\n+++ b/config/template.json\n@@ -0,0 +1,7 @@\n"
            '+{\n+  "password": "",\n+  "secret": {},\n+  "credentials": {},\n+  "refresh_token": [],\n+  "api_key": null\n+}\n'
        )
        assert linter.lint_diff(empty_json_diff)["ok"] is True
        from tools.flintwake.forge.providers import contains_secret_pattern
        for redos_lbl, redos_s in (
            ("lf_space_40", '"password"' + "\n " * 40 + "x"),
            ("crlf_plus_40", '"password"' + "\r\n+" * 40 + "x"),
            ("crlf_40", '"password"' + "\r\n" * 40 + "x"),
            ("lone_cr_space_40", '"password"' + "\r " * 40 + "x"),
            ("lone_cr_plus_40", '"password"' + "\r+" * 40 + "x"),
            ("crlf_indent_40", '"password":' + "\r\n  " * 40 + '""'),
            ("xi_api_key_spaces_5k", "xi-api-key" + (" " * 5000) + "x"),
            ("hyphen_run_20k", '"\n' + ("-" * 20000)),
            ("base64url_run_20k", '"\n' + ("a-" * 10000)),
        ):
            t0 = time.monotonic()
            assert contains_secret_pattern(redos_s) is False
            elapsed = time.monotonic() - t0
            assert elapsed < 0.5, f"Regex ReDoS regression on {redos_lbl}: {elapsed:.3f}s"
        # Non-UTF-8 raw diff bytes decoded with `surrogateescape` AND malformed quoted octal git paths MUST NOT crash!
        raw_non_utf8 = b"diff --git a/tools/flintwake/forge/bin_note.txt b/tools/flintwake/forge/bin_note.txt\n--- /dev/null\n+++ b/tools/flintwake/forge/bin_note.txt\n@@ -0,0 +1,1 @@\n+raw\x80\xffbyte\n"
        r_non_u = linter.lint_diff(raw_non_utf8.decode("utf-8", errors="surrogateescape"))
        assert r_non_u["ok"] is True and len(r_non_u["diff_sha256"]) == 64
        r_bad_oct = linter.lint_diff('diff --git "a/bad\\777\\1x2.py" "b/bad\\777\\1x2.py"\n--- /dev/null\n+++ "b/bad\\777\\1x2.py"\n@@ -0,0 +1,1 @@\n+x = 1\n')
        assert r_bad_oct["ok"] is True
    finally:
        os.environ["FLINTWAKE_FORGE_OFFLINE"] = "1"

    # 2b3. Real `git diff --no-index` with multi-component prefixes (both disjoint & shared-tail) deleting `version.py` caught!
    ni_dir = work / "no_index_ver"
    ni_dir.mkdir()
    (ni_dir / "version.py").write_text('short_name = "godot"\nstatus = "stable"\n', encoding="utf-8")
    for pref_args in (
        ["--src-prefix=old/src/", "--dst-prefix=new/dst/"],
        ["--src-prefix=old/root/", "--dst-prefix=new/root/"],
    ):
        ni_run = subprocess.run(
            ["git", "diff", "--no-index", *pref_args, "version.py", "/dev/null"],
            cwd=str(ni_dir), capture_output=True, text=True, timeout=15,
        )
        r_ni = linter.lint_diff(ni_run.stdout)
        assert not r_ni["ok"] and any(f["rule_id"] == "version_py_stability" for f in r_ni["findings"]), (pref_args, ni_run.stdout, r_ni)

    # 2c. Cached DecisionResult validation rejects null scores & inconsistent max_risk; parse_noul_scores rejects float tokens/missing usage!
    cache_dir = work / "dec_cache"
    cache_dir.mkdir()
    dec_c = GeminiDecision2Adapter(cache_dir=cache_dir)
    q_test = [{"id": "q1", "polarity": "defect", "instructions": "bad?"}]
    req_p, mapped_q = dec_c.build_decision_request(text_input="hi", questions=q_test)
    ck = dec_c._cache_key(req_p, mapped_q)
    assert not dec_c._is_valid_cached_result({"cache_key": ck, "output_tokens": 0, "scores": [None], "max_risk": 0.0}, ck, mapped_q)
    assert not dec_c._is_valid_cached_result({"cache_key": ck, "output_tokens": 0, "scores": [{"question_id": "q1", "polarity": "defect", "p_yes": 0.99, "risk": 0.99}], "max_risk": 0.0}, ck, mapped_q)
    for bad_resp in (
        {"answers": {"q1": {"type": "noul", "noul": 0.1}}},
        {"usage": {"total_output_tokens": 0.0}, "answers": {"q1": {"type": "noul", "noul": 0.1}}},
        {"usage": {"total_output_tokens": 0}, "answers": {"q1": {"noul": 0.1}}},
    ):
        try:
            dec_c.parse_noul_scores(bad_resp, mapped_q)
            raise AssertionError(f"parse_noul_scores accepted malformed response: {bad_resp}")
        except AssetValidationError:
            pass

    # 3. SELF-LINT ALL 13 PHASE 3 FILES -> MUST HAVE 0 FALSE POSITIVES!
    self_diff_parts = []
    phase3_files = sorted((ROOT / "tools" / "flintwake" / "forge").rglob("*.py")) + [
        ROOT / "tools" / "flintwake" / "tests" / "phase3_verify.py",
        ROOT / "tools" / "flintwake" / "verify_phase3.sh",
    ]
    for fp in phase3_files:
        rel = fp.relative_to(ROOT).as_posix()
        lines = fp.read_text(encoding="utf-8").splitlines()
        self_diff_parts.append(
            f"diff --git a/{rel} b/{rel}\n--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(lines)} @@\n"
            + "\n".join("+" + ln for ln in lines)
            + "\n"
        )
    r_self = linter.lint_diff("".join(self_diff_parts))
    assert r_self["ok"] is True and r_self["error_count"] == 0, f"Self-lint false positives: {r_self['findings']}"

    # 4. Fail-closed VisualQARouter regressions: empty evidence, NaN FLIP, budget_truncated, missing run_summary, nonzero exit!
    dummy_png = work / "frame.png"
    dummy_png.write_bytes(encode_png_rgba(32, 32, bytes([100, 120, 140, 255] * 1024)))
    router_off = VisualQARouter(mode="offline", review_queue_dir=work / "q")
    os.environ["FLINTWAKE_FORGE_OFFLINE"] = "0"
    try:
        router_adv = VisualQARouter(mode="advisory", review_queue_dir=work / "q")
        router_rej = VisualQARouter(mode="advisory", review_queue_dir=work / "q", advisory_can_reject=True)
    finally:
        os.environ["FLINTWAKE_FORGE_OFFLINE"] = "1"

    # Empty bundle MUST NOT auto-accept!
    v_empty = router_off.evaluate(LocalEvidenceBundle())
    assert v_empty["route"] == "HUMAN_REVIEW_QUEUE" and v_empty["promotion_blocked"] is True, v_empty

    good_summary = {
        "type": "run_summary", "clean_shutdown": True, "exit_code": 0,
        "errors": 0, "shader_errors": 0, "dropped_errors": 0, "dropped_telemetry": 0,
        "vk_sync_hazards": 0, "render_valid": True,
    }
    clean_ev = LocalEvidenceBundle(
        capture_path=dummy_png,
        flip_diff={"identical": True, "mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0},
        is_rollback_check=True,
        scene_lint={"findings": [], "budget_truncated": False, "geometry_lint_enabled": True},
        error_fd_summary=good_summary,
        provenance_report={"ok": True, "errors": []},
        process_exit_code=0,
    )
    assert router_off.evaluate(clean_ev)["route"] == "AUTO_ACCEPT"
    # Advisory mode with NO adapter and NO scores MUST NOT auto-accept!
    assert router_adv.evaluate(clean_ev)["route"] == "HUMAN_REVIEW_QUEUE"

    glowing = [DecisionScore("visual_silhouette", "defect", 0.01, 0.01), DecisionScore("intent_fulfilled", "success", 0.99, 0.01)]
    assert router_adv.evaluate(clean_ev, mock_advisory_scores=glowing)["route"] == "AUTO_ACCEPT"
    assert router_rej.evaluate(clean_ev, mock_advisory_scores=[DecisionScore("visual_material", "defect", 0.96, 0.96)])["route"] == "AUTO_REJECT"

    # Each sample below is the clean evidence with one thing changed, and the router has to name that thing.
    edit_flip = {**clean_ev.flip_diff, "identical": False}

    # NaN FLIP -> AUTO_REJECT even with glowing advisory score!
    for nan_key in ("mean_flip", "max_flip", "p99_flip"):
        nan_flip = {**edit_flip, nan_key: float("nan")}
        v_nan = router_adv.evaluate(dataclasses.replace(clean_ev, flip_diff=nan_flip, is_rollback_check=False), mock_advisory_scores=glowing)
        assert v_nan["route"] == "AUTO_REJECT", (nan_key, v_nan)
        assert v_nan["local_hard_vetoes"] == ["flip_non_finite_flip:mean={mean_flip!r},max={max_flip!r},p99={p99_flip!r}".format(**nan_flip)], (nan_key, v_nan)

    # `budget_truncated=True` -> HUMAN_REVIEW_QUEUE (blocks promotion)!
    v_trunc = router_off.evaluate(dataclasses.replace(clean_ev, scene_lint={**clean_ev.scene_lint, "budget_truncated": True}))
    assert v_trunc["route"] == "HUMAN_REVIEW_QUEUE" and v_trunc["local_hard_vetoes"] == [], v_trunc
    assert v_trunc["incomplete_evidence"] == ["scene_lint_truncated"], v_trunc

    # Wrong terminal record, unclean shutdown, nonzero exit: each alone -> AUTO_REJECT!
    for crash_changes, crash_vetoes in (
        ({"error_fd_summary": {**good_summary, "type": "missing_run_summary"}}, ["error_fd_missing_terminal_run_summary:type='missing_run_summary'"]),
        ({"error_fd_summary": {**good_summary, "clean_shutdown": False}}, ["error_fd_unclean_shutdown:False"]),
        ({"error_fd_summary": {**good_summary, "exit_code": -9}, "process_exit_code": -9}, ["engine_nonzero_exit:-9", "error_fd_nonzero_exit:-9"]),
    ):
        v_crash = router_adv.evaluate(dataclasses.replace(clean_ev, **crash_changes), mock_advisory_scores=glowing)
        assert v_crash["route"] == "AUTO_REJECT" and v_crash["local_hard_vetoes"] == crash_vetoes, (crash_changes, v_crash)
    # Negative FLIP, invalid_triangles, missing geometry/completeness flags, intentional edit w/o protected diff,
    # missing/non-int drop counters, contradictory exit codes, duplicate summaries, & trailing_errors!
    v_neg = router_off.evaluate(dataclasses.replace(clean_ev, flip_diff={**edit_flip, "mean_flip": -0.01}, is_rollback_check=False))
    assert v_neg["route"] == "AUTO_REJECT" and v_neg["local_hard_vetoes"] == ["flip_negative_flip:mean=-0.01,max=0.0,p99=0.0"], v_neg

    v_tri = router_off.evaluate(dataclasses.replace(clean_ev, scene_lint={**clean_ev.scene_lint, "invalid_triangles": 1}))
    assert v_tri["route"] == "AUTO_REJECT" and v_tri["local_hard_vetoes"] == ["scene_lint_invalid_triangles:1"], v_tri

    for inc_bundle in (
        LocalEvidenceBundle(capture_path=dummy_png, flip_diff={"identical": False, "mean_flip": 0.2, "max_flip": 0.4, "p99_flip": 0.3}, intentional_edit=True, protected_flip_diff=None, scene_lint={"findings": [], "budget_truncated": False, "geometry_lint_enabled": True}, error_fd_summary=good_summary, provenance_report={"ok": True, "errors": []}, process_exit_code=0),
        LocalEvidenceBundle(capture_path=dummy_png, flip_diff={"identical": True, "mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0}, is_rollback_check=True, scene_lint={"findings": []}, error_fd_summary=good_summary, provenance_report={"ok": True, "errors": []}, process_exit_code=0),
        LocalEvidenceBundle(capture_path=dummy_png, flip_diff={"identical": True, "mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0}, is_rollback_check=True, scene_lint={"findings": ["bad_str"], "budget_truncated": False, "geometry_lint_enabled": True}, error_fd_summary=good_summary, provenance_report={"ok": True, "errors": []}, process_exit_code=0),
        LocalEvidenceBundle(capture_path=dummy_png, flip_diff={"identical": True, "mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0}, is_rollback_check=True, scene_lint={"findings": [{}], "budget_truncated": False, "geometry_lint_enabled": True}, error_fd_summary=good_summary, provenance_report={"ok": True, "errors": []}, process_exit_code=0),
        LocalEvidenceBundle(capture_path=dummy_png, flip_diff={"identical": True, "mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0}, is_rollback_check=True, scene_lint={"findings": [{"code": None, "severity": "warning"}], "budget_truncated": False, "geometry_lint_enabled": True}, error_fd_summary=good_summary, provenance_report={"ok": True, "errors": []}, process_exit_code=0),
        LocalEvidenceBundle(capture_path=dummy_png, flip_diff={"identical": True, "mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0}, is_rollback_check=True, scene_lint={"findings": [], "budget_truncated": False, "geometry_lint_enabled": True}, error_fd_summary=good_summary, provenance_report={"ok": True, "errors": []}, process_exit_code=None),
        LocalEvidenceBundle(capture_path=dummy_png, flip_diff={"identical": True, "mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0}, is_rollback_check=True, scene_lint={"findings": [], "budget_truncated": False, "geometry_lint_enabled": True}, error_fd_summary={k: v for k, v in good_summary.items() if k != "dropped_errors"}, provenance_report={"ok": True, "errors": []}, process_exit_code=0),
        LocalEvidenceBundle(capture_path=dummy_png, flip_diff={"identical": True, "mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0}, is_rollback_check=True, scene_lint={"findings": [], "budget_truncated": False, "geometry_lint_enabled": True}, error_fd_summary={**good_summary, "dropped_errors": "oops"}, provenance_report={"ok": True, "errors": []}, process_exit_code=0),
        LocalEvidenceBundle(capture_path=dummy_png, flip_diff={"identical": True, "mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0}, is_rollback_check=True, scene_lint={"findings": [], "budget_truncated": False, "geometry_lint_enabled": True}, error_fd_summary=good_summary, provenance_report={"ok": True, "errors": []}, process_exit_code=0, pixel_probe={"render_valid": True, "truncated": True}),
        LocalEvidenceBundle(capture_path=dummy_png, flip_diff={"identical": True, "mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0}, is_rollback_check=True, scene_lint={"findings": [], "budget_truncated": False, "geometry_lint_enabled": True}, error_fd_summary=good_summary, provenance_report={"ok": True, "errors": []}, process_exit_code=0, pixel_probe={"render_valid": True, "budget_truncated": True}),
    ):
        assert router_off.evaluate(inc_bundle)["route"] == "HUMAN_REVIEW_QUEUE", inc_bundle

    for rej_summary, proc_rc in (
        ({**good_summary, "trailing_errors": 1}, 0),
        ({**good_summary, "summary_count": 2}, 0),
        ({**good_summary, "exit_code": 1}, 0),
    ):
        assert router_off.evaluate(LocalEvidenceBundle(
            capture_path=dummy_png, flip_diff={"identical": True, "mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0}, is_rollback_check=True,
            scene_lint={"findings": [], "budget_truncated": False, "geometry_lint_enabled": True},
            error_fd_summary=rej_summary, provenance_report={"ok": True, "errors": []}, process_exit_code=proc_rc,
        ))["route"] == "AUTO_REJECT", (rej_summary, proc_rc)
    assert router_off.evaluate(LocalEvidenceBundle(
        capture_path=dummy_png, flip_diff={"identical": True, "mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0}, is_rollback_check=True,
        scene_lint={"findings": [], "budget_truncated": False, "geometry_lint_enabled": True},
        error_fd_summary=good_summary, provenance_report={"ok": True, "errors": []}, process_exit_code=0,
        pixel_probe={"render_valid": True, "stale_revision": True},
    ))["route"] == "AUTO_REJECT"

    # Director raw pixel_sha256 mandatory (no PNG-file fallback) + timeout on first mutation keeps checkpoint & rolls back!
    class _FakeDirectorSess:
        def __init__(self, *, omit_sha: bool = False, timeout_mut: bool = False) -> None:
            self.scene_revision = 1
            self.omit_sha = omit_sha
            self.timeout_mut = timeout_mut
            self.restored: list[str] = []

        def snapshot_create(self, label: str = ""):
            return {"snapshot_id": "snap_1"}

        def snapshot_restore(self, snap_id: str):
            self.restored.append(snap_id)
            return {"restored": snap_id}

        def capture_frame(self, **_kw):
            out = {"artifact_id": "a1", "render_valid": True, "stale_revision": False, "path": str(dummy_png)}
            if not self.omit_sha:
                out["pixel_sha256"] = "a" * 64
            return out

        def visual_diff(self, _r, _t):
            return {"identical": True, "mean_flip": 0.0, "max_flip": 0.0}

        def call_tool(self, name, args=None, *, expected_revision=None):
            if self.timeout_mut and name == "node_set":
                raise TimeoutError("simulated RPC timeout after engine apply")
            return {"ok": True}

    ds_nosha = DirectorSidecar(
        _FakeDirectorSess(omit_sha=True),  # type: ignore[arg-type]
        OfflineScriptedDirectorTransport([DirectorIntent("d1", "node_set", {"path": "Hero", "set": {"position": [1, 0, 0]}})]),
        policy=DirectorPolicy(read_only=False, auto_checkpoint=True, enforce_rate_limits=False),
    )
    try:
        ds_nosha.run_until_eof()
        raise AssertionError("Director accepted baseline capture missing engine raw pixel_sha256!")
    except RuntimeError:
        pass

    sess_to = _FakeDirectorSess(omit_sha=False, timeout_mut=True)
    ds_to = DirectorSidecar(
        sess_to,  # type: ignore[arg-type]
        OfflineScriptedDirectorTransport([DirectorIntent("d2", "node_set", {"path": "Hero", "set": {"position": [1, 0, 0]}})]),
        policy=DirectorPolicy(read_only=False, auto_checkpoint=True, enforce_rate_limits=False),
    )
    res_to = ds_to.run_session(rollback_on_exit=True)
    assert res_to["packets"][0].accepted is False and sess_to.restored == ["snap_1"] and res_to["rollback"]["verified_exact_rollback"] is True

    print("  PASS 3-QA-GATE (hunk-tracked + mnemonicPrefix + multi-line LGPL, 0 self-lint FPs, fail-closed QA & cache vetoes)", flush=True)


def _vertical_slice_spec() -> dict:
    return {
        "schema": "flintwake.slice.v1",
        "name": "Phase3CoastalPlayableSlice",
        "seed": 42,
        "resolution": [640, 360],
        "assets": [
            {
                "id": "ground_albedo",
                "kind": "texture",
                "path": "assets/ground_albedo.png",
                "prompt": "northern granite shore stone albedo evenly lit diffuse",
                "width": 128,
                "height": 128,
                "seed": 42,
                "tags": ["ground", "granite", "albedo"],
            },
            {
                "id": "ground_normal",
                "kind": "normal_map",
                "path": "assets/ground_normal.png",
                "prompt": "northern granite shore stone tangent space normal map",
                "width": 128,
                "height": 128,
                "seed": 42,
                "tags": ["ground", "granite", "normal"],
            },
            {
                "id": "hero_depth",
                "kind": "depth_map",
                "path": "assets/hero_depth.png",
                "prompt": "granite monolith metric depth reference",
                "width": 64,
                "height": 64,
                "seed": 42,
                "tags": ["hero", "depth"],
            },
            {
                "id": "emblem_svg",
                "kind": "svg",
                "path": "assets/emblem.svg",
                "prompt": "minimalist compass emblem decal",
                "width": 128,
                "height": 128,
                "seed": 42,
                "tags": ["ui", "emblem"],
            },
            {
                "id": "hero_mesh",
                "kind": "mesh",
                "path": "assets/hero_monolith.glb",
                "prompt": "weathered granite camp monolith prop 1.2m wide 1.8m tall",
                "seed": 42,
                "size": [1.2, 1.8, 1.2],
                "tags": ["hero", "monolith", "mesh"],
            },
            {
                "id": "beacon_motion",
                "kind": "motion_clip",
                "path": "assets/beacon_hover.motion.json",
                "prompt": "gentle hovering beacon idle oscillation loop",
                "seed": 42,
                "options": {"frames": 30, "fps": 30.0},
                "tags": ["beacon", "motion"],
            },
            {
                "id": "ambient_cue",
                "kind": "audio_music",
                "path": "assets/ambient.wav",
                "prompt": "quiet lakeside pine wind ambient cue",
                "duration_sec": 1.0,
                "seed": 42,
                "tags": ["ambient", "lake"],
            },
        ],
        "scene": {
            "camera": {"position": [0.0, 1.6, 4.6], "look_at": [0.0, 0.9, 0.0], "fov": 52.0},
            "light": {"rotation_deg": [-42.0, 28.0, 0.0], "energy": 1.35},
            "objects": [
                {
                    "name": "Ground",
                    "primitive": "plane",
                    "size": [12.0, 12.0],
                    "position": [0.0, 0.0, 0.0],
                    "albedo_asset": "ground_albedo",
                    "normal_asset": "ground_normal",
                    "roughness": 0.85,
                },
                {
                    "name": "HeroMonolith",
                    "mesh_asset": "hero_mesh",
                    "position": [0.0, 0.9, 0.0],
                    "albedo_asset": "ground_albedo",
                    "normal_asset": "ground_normal",
                    "roughness": 0.65,
                },
            ],
            "audio_asset": "ambient_cue",
            "motion_asset": "beacon_motion",
            "ui_svg_asset": "emblem_svg",
            "interactive_node": "HeroMonolith",
        },
        "probes": [{"name": "hero_center", "x": 320, "y": 180}],
        "rollback_test": {"node": "HeroMonolith", "set": {"position": [1.25, 0.9, 0.0]}},
    }


def test_3_end_to_end_slice_offline_and_live(base_work: pathlib.Path, *, live_gpu: bool) -> pathlib.Path:
    print(f"[3-SLICE-{'LIVE' if live_gpu else 'OFFLINE'}] Running deterministic playable slice + fingerprint dedup + {'live RTX 4060' if live_gpu else 'offline-only'}...", flush=True)
    work = base_work / "vertical_slice"
    work.mkdir(parents=True)
    spec = _vertical_slice_spec()
    orch = ForgeOrchestrator(offline=True)

    # 1. Build identical spec TWICE -> byte-identical canonical hashes + .import untouched!
    dir_a = work / "slice_a"
    dir_b = work / "slice_b"
    b1 = orch.build_assets(spec, dir_a)
    b2 = orch.build_assets(spec, dir_b)
    assert b1["provenance_report"]["ok"] and b2["provenance_report"]["ok"]
    # Plant Godot `.import` sentinel inside initialized Forge project and confirm re-build never touches it!
    sentinel_imp = dir_a / "assets" / "ground_albedo.png.import"
    sentinel_imp.write_text("[remap]\nimporter=\"texture\"\n", encoding="utf-8")
    sentinel_sha = sha256_file(sentinel_imp)
    hashes_a = {k: v["sha256"] for k, v in b1["assets"].items()}
    hashes_b = {k: v["sha256"] for k, v in b2["assets"].items()}
    assert hashes_a == hashes_b and b1["generated_count"] == 7 and b1["dedup_hits"] == 0

    # 2. Exact re-run -> 100% SQLite fingerprint dedup hit; changed seed -> cache MISS & fresh asset (.import untouched)!
    b1_reuse = orch.build_assets(spec, dir_a)
    assert b1_reuse["dedup_hits"] == 7 and b1_reuse["generated_count"] == 0, b1_reuse
    assert sha256_file(sentinel_imp) == sentinel_sha
    spec_changed_seed = json.loads(json.dumps(spec))
    spec_changed_seed["assets"][0]["seed"] = 999
    b1_miss = orch.build_assets(spec_changed_seed, dir_a)
    assert b1_miss["generated_count"] == 1 and b1_miss["dedup_hits"] == 6, b1_miss
    assert sha256_file(sentinel_imp) == sentinel_sha
    # Restore seed=42 asset before live render.
    orch.build_assets(spec, dir_a)

    # 3. Non-empty non-Forge directory protection (BOTH with project.godot AND arbitrary non-empty dir without project.godot!)
    for dname, fname, content in (
        ("foreign_proj", "project.godot", 'config_version=5\n[application]\nconfig/name="Foreign"\n'),
        ("nonempty_dir", "README.txt", "do not overwrite me\n"),
    ):
        foreign = work / dname
        foreign.mkdir()
        (foreign / fname).write_text(content, encoding="utf-8")
        try:
            orch.build_assets(spec, foreign)
            raise AssertionError(f"build_assets wrote into non-empty non-Forge dir {dname}!")
        except AssetValidationError:
            pass
        try:
            orch.materialize_scene(spec, foreign, b1["assets"])
            raise AssertionError(f"materialize_scene wrote into non-empty non-Forge dir {dname}!")
        except AssetValidationError:
            pass

    # Preflight blocks duplicate IDs, duplicate paths, reserved filenames, `.forge_artifacts/` collisions, & disallowed extensions!
    # Also symlinked project_dir and empty Forge marker are refused!
    sym_proj = work / "sym_proj"
    sym_proj.symlink_to(dir_a)
    try:
        orch.build_assets(spec, sym_proj)
        raise AssertionError("build_assets accepted symlinked project_dir!")
    except AssetValidationError:
        pass
    empty_marker_dir = work / "empty_marker_dir"
    empty_marker_dir.mkdir()
    (empty_marker_dir / "main.gd").write_text("# foreign script\n", encoding="utf-8")
    (empty_marker_dir / ".flintwake_forge_project").write_text("", encoding="utf-8")
    try:
        orch.materialize_scene(spec, empty_marker_dir, b1["assets"])
        raise AssertionError("materialize_scene accepted empty Forge marker!")
    except AssetValidationError:
        pass

    for bad_assets in (
        [
            {"id": "dup", "kind": "texture", "path": "assets/a.png"},
            {"id": "dup", "kind": "texture", "path": "assets/b.png"},
        ],
        [
            {"id": "a1", "kind": "texture", "path": "assets/same.png"},
            {"id": "a2", "kind": "texture", "path": "assets/same.png"},
        ],
        [{"id": "resv", "kind": "ui_spec", "path": "slice_manifest.json"}],
        [{"id": "art_col", "kind": "texture", "path": ".forge_artifacts/baseline_a.png"}],
        [{"id": "badext", "kind": "shader", "path": "override.cfg"}],
    ):
        try:
            orch.build_assets({"assets": bad_assets}, work / "preflight_tmp")
            raise AssertionError(f"Preflight failed to reject invalid spec: {bad_assets}")
        except AssetValidationError:
            pass

    # A disallowed extension is refused before anything is built, the good asset in front of it included.
    try:
        orch.build_assets({"assets": [
            {"id": "good", "kind": "texture", "path": "assets/good.png"},
            {"id": "cfg", "kind": "texture", "path": "assets/x.cfg"},
        ]}, work / "preflight_ext")
        raise AssertionError("Preflight accepted assets/x.cfg as a texture!")
    except AssetValidationError as exc:
        assert str(exc).startswith("Disallowed file extension '.cfg'"), str(exc)
    assert not (work / "preflight_ext" / "assets").exists(), sorted((work / "preflight_ext").rglob("*"))

    if not live_gpu:
        orch.materialize_scene(spec, dir_a, b1["assets"])
        print(f"  PASS 3-SLICE-OFFLINE (7 deterministic assets, 7/7 dedup hits, seed-change cache miss, foreign-dir protected)", flush=True)
        return dir_a

    # 4. Full LIVE RTX 4060 playable vertical slice!
    editor_bin = verification_build.editor(ROOT)
    slice_res = orch.run_vertical_slice(
        spec,
        dir_a,
        live_render=True,
        verify_rollback=True,
        verify_interaction=True,
        editor_bin=editor_bin,
    )
    lr = slice_res["live_render"]
    assert lr is not None and lr["exit_code"] == 0, lr
    assert lr["scene_info"]["display_driver"] == "offscreen", lr["scene_info"]
    assert lr["diag_viewports"]["potentially_wasted_count"] == 0, lr["diag_viewports"]
    assert lr["scene_lint"]["findings"] == [], lr["scene_lint"]
    assert lr["qa_verdict"]["route"] == "AUTO_ACCEPT" and lr["qa_verdict"]["advisory_mode"] == "local_only", lr["qa_verdict"]
    # Retained baseline PNG MUST still exist after session cleanup!
    assert pathlib.Path(lr["baseline_capture"]["retained_path"]).is_file()

    # Playable interaction + animation + SVG HUD + audio playback proofs!
    inter = lr["interaction"]
    assert inter is not None
    props_before = inter["root_before"].get("properties", {})
    props_after = inter["root_after"].get("properties", {})
    assert props_before.get("audio_playing") is True, props_before
    assert props_before.get("svg_hud_loaded") is True, props_before
    assert props_before.get("motion_loaded") is True, props_before
    assert int(props_after.get("anim_frame_index", 0)) > int(props_before.get("anim_frame_index", 0)), (props_before, props_after)
    assert int(props_after.get("interact_count", 0)) >= 1, props_after
    assert inter["play_diff"]["identical"] is False and inter["play_diff"]["mean_flip"] > 0.005, inter["play_diff"]

    # Pixel-to-provenance trace proof!
    pt = lr["probe_traces"][0]
    hero_traces = [t for t in pt["traces"] if "HeroMonolith" in str(t.get("node_path", ""))]
    assert len(hero_traces) >= 1 and hero_traces[0]["provenance_verified"] is True
    assert hero_traces[0]["asset_sha256"] == hashes_a["hero_mesh"]

    # Baku rollback FLIP == 0.0 + terminal run_summary!
    rb = lr["rollback"]
    assert rb["edit_diff"]["mean_flip"] > 0.01 and rb["rollback_diff"]["identical"] is True and rb["rollback_diff"]["mean_flip"] == 0.0
    es = lr["error_fd_summary"]
    assert es.get("type") == "run_summary" and es.get("clean_shutdown") is True and es.get("errors") == 0

    # 4b. verify_rollback=False MUST NOT fabricate self-FLIP AUTO_ACCEPT (routes honestly to HUMAN_REVIEW_QUEUE)!
    no_rb_res = orch.run_vertical_slice(
        spec,
        dir_a,
        live_render=True,
        verify_rollback=False,
        verify_interaction=False,
        editor_bin=editor_bin,
    )
    assert no_rb_res["live_render"]["rollback"] is None
    assert no_rb_res["live_render"]["qa_verdict"]["route"] == "HUMAN_REVIEW_QUEUE", no_rb_res["live_render"]["qa_verdict"]
    assert "missing_flip_diff" in no_rb_res["live_render"]["qa_verdict"]["incomplete_evidence"]

    # 5. Live Director Mode hardened regressions:
    #    - read-only blocks errors_tail(clear=True) and step>0 probe
    #    - director_baseline* capture/heatmap overwrite attempts blocked
    #    - manual snapshot_create does NOT clobber immutable baseline
    #    - transport exception triggers automatic `finally` rollback to exact FLIP == 0.0!
    class _CrashingTransport(DirectorTransport):
        def __init__(self, items: list[DirectorIntent]) -> None:
            self._items = list(items)
            self.sent = []

        def receive_intent(self) -> DirectorIntent | None:
            if not self._items:
                raise ConnectionResetError("simulated abrupt disconnect")
            return self._items.pop(0)

        def send_state(self, packet) -> None:
            self.sent.append(packet)

    with FlintwakeSession(dir_a, editor_bin=editor_bin, resolution=(640, 360)) as sess:
        assert sess.scene_revision >= 1
        sess.step_frames(2)

        ro_sidecar = DirectorSidecar(
            sess,
            OfflineScriptedDirectorTransport([
                DirectorIntent("ro-1", "scene_info"),
                DirectorIntent("ro-2", "errors_tail", {"clear": True}),
                DirectorIntent("ro-3", "render_pixel_probe", {"x": 320, "y": 180, "step": 1}),
                DirectorIntent("ro-4", "node_set", {"path": "HeroMonolith", "set": {"position": [1.0, 0.9, 0.0]}}),
            ]),
            policy=DirectorPolicy(read_only=True, enforce_rate_limits=False),
        )
        ro_pkts = ro_sidecar.run_until_eof()
        assert [p.accepted for p in ro_pkts] == [True, False, False, False], [p.to_dict() for p in ro_pkts]

        # Rejected first stale mutation MUST NOT create or restore a checkpoint!
        stale_first = DirectorSidecar(
            sess,
            OfflineScriptedDirectorTransport([
                DirectorIntent("stale-1", "node_set", {"path": "HeroMonolith", "set": {"position": [1.0, 0.9, 0.0]}}, expected_revision=9999),
            ]),
            policy=DirectorPolicy(read_only=False, auto_checkpoint=True, enforce_rate_limits=False),
        )
        stale_res = stale_first.run_session(rollback_on_exit=True)
        assert stale_res["packets"][0].accepted is False and stale_first.checkpoint_snapshot_id is None and stale_res["rollback"] is None

        # Mutation session + whitespace-padded director_baseline overwrite block + manual snapshot_create + simulated abrupt disconnect!
        crash_t = _CrashingTransport([
            DirectorIntent("m-0a", "capture_frame", {"name": " director_baseline_1.png", "step": 0}),
            DirectorIntent("m-0b", "visual_diff", {"ref": "a", "test": "b", "heatmap": " director_baseline_1.png "}),
            DirectorIntent("m-1", "node_set", {"path": "HeroMonolith", "set": {"position": [0.0, 0.2, 0.0]}}),
            DirectorIntent("m-2", "snapshot_create", {"label": "director_user_snap"}),
        ])
        mut_sidecar = DirectorSidecar(sess, crash_t, policy=DirectorPolicy(read_only=False, auto_checkpoint=True, enforce_rate_limits=False))
        run_res = mut_sidecar.run_session(rollback_on_exit=True)
        # Both are refused for the reserved name, not for something else that is wrong with them.
        assert [p.accepted for p in crash_t.sent[:2]] == [False, False] and all("reserved_baseline" in p.denial_reason for p in crash_t.sent[:2]), [p.to_dict() for p in crash_t.sent[:2]]
        assert run_res["transport_error"] is not None and "ConnectionResetError" in run_res["transport_error"]
        assert len(mut_sidecar.user_snapshots) == 1 and mut_sidecar.checkpoint_snapshot_id != mut_sidecar.user_snapshots[0]
        assert run_res["rollback"]["verified_exact_rollback"] is True and run_res["rollback"]["exact_flip_zero"] is True, run_res["rollback"]
        assert sess.scene_lint()["findings"] == []

    print(
        f"  PASS 3-SLICE-LIVE (7 deterministic assets, animated+interactive+audio playback verified, "
        f"play FLIP={inter['play_diff']['mean_flip']:.4f}, Baku & Director crash-rollback FLIP=0.0)",
        flush=True,
    )
    return dir_a


def test_3_cli_entrypoint(base_work: pathlib.Path, slice_dir: pathlib.Path) -> None:
    print("[3-CLI] Testing `python3 -m tools.flintwake.forge` CLI (JSON + human + dry-run provider preservation)...", flush=True)
    env = os.environ.copy()
    env["FLINTWAKE_FORGE_OFFLINE"] = "1"

    r1 = subprocess.run(
        [sys.executable, "-m", "tools.flintwake.forge", "--json", "provenance", "check", str(slice_dir), "--strict"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r1.returncode == 0 and json.loads(r1.stdout)["checked_count"] == 7, (r1.stdout, r1.stderr)

    # Human mode output differs cleanly from JSON mode!
    r1_hum = subprocess.run(
        [sys.executable, "-m", "tools.flintwake.forge", "provenance", "check", str(slice_dir), "--strict"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r1_hum.returncode == 0 and r1_hum.stdout == "provenance check: OK (checked=7, missing=0, errors=0)\n", r1_hum.stdout

    # Explicit `--provider elevenlabs --dry-run` preserves ElevenLabs even under `--offline`!
    r_dry = subprocess.run(
        [
            sys.executable, "-m", "tools.flintwake.forge", "--json",
            "forge", "asset", "--kind", "audio_sfx", "--provider", "elevenlabs",
            "--prompt", "stone click", "--out", str(base_work / "el_dry.wav"), "--offline", "--dry-run",
        ],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r_dry.returncode == 0 and json.loads(r_dry.stdout)["provider"] == "elevenlabs", (r_dry.stdout, r_dry.stderr)

    # semantic-lint --stdin
    clean_diff = (
        "diff --git a/tools/flintwake/forge/ex.py b/tools/flintwake/forge/ex.py\n"
        "--- /dev/null\n+++ b/tools/flintwake/forge/ex.py\n@@ -0,0 +1,18 @@\n"
        + "\n".join(f"+x_{i} = {i}" for i in range(18)) + "\n"
    )
    r_sl = subprocess.run(
        [sys.executable, "-m", "tools.flintwake.forge", "--json", "semantic-lint", "--stdin", "--offline"],
        cwd=str(ROOT), env=env, input=clean_diff, capture_output=True, text=True, timeout=30,
    )
    assert r_sl.returncode == 0 and json.loads(r_sl.stdout)["triggered_semantic_pass"] is True, (r_sl.stdout, r_sl.stderr)
    # Real git repo test with `diff.mnemonicPrefix = true` + versioned `.so.1` (user ~/.config/git/config case)
    mn_repo = base_work / "git_mnemonic_repo"
    mn_repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(mn_repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(mn_repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(mn_repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(mn_repo), "config", "diff.mnemonicPrefix", "true"], check=True)
    (mn_repo / "version.py").write_text('short_name = "godot"\nstatus = "stable"\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(mn_repo), "add", "version.py"], check=True)
    subprocess.run(["git", "-C", str(mn_repo), "commit", "-q", "-m", "init"], check=True)
    (mn_repo / "version.py").write_text('short_name = "flintwake"\nstatus = "stable"\n', encoding="utf-8")
    (mn_repo / "bad_lib.so").write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32)
    (mn_repo / "libx.so.1").write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32)
    subprocess.run(["git", "-C", str(mn_repo), "add", "version.py", "bad_lib.so", "libx.so.1"], check=True)
    r_mn = subprocess.run(
        [sys.executable, "-m", "tools.flintwake.forge", "--json", "semantic-lint", "--staged", "--repo-root", str(mn_repo), "--offline"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r_mn.returncode == 1, (r_mn.returncode, r_mn.stdout, r_mn.stderr)
    mn_parsed = json.loads(r_mn.stdout)
    mn_rules = {f["rule_id"] for f in mn_parsed["findings"]}
    mn_ban_files = {f["file_path"] for f in mn_parsed["findings"] if f["rule_id"] == "tier3_banned_extension"}
    assert {"version_py_stability", "tier3_banned_extension"} <= mn_rules and {"bad_lib.so", "libx.so.1"} <= mn_ban_files, mn_parsed

    # Real git `--staged` lone-CR diff MUST NOT desync hunk counts or spoof doc exemption!
    cr_repo = base_work / "git_cr_repo"
    cr_repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(cr_repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(cr_repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(cr_repo), "config", "user.email", "test@example.com"], check=True)
    (cr_repo / "sample.py").write_bytes(b"x = 1\r+++ b/docs/flintwake/fake.md\nMAX_VRAM = 6 * 1024 * 1024 * 1024\n")
    subprocess.run(["git", "-C", str(cr_repo), "add", "sample.py"], check=True)
    r_cr = subprocess.run(
        [sys.executable, "-m", "tools.flintwake.forge", "--json", "semantic-lint", "--staged", "--repo-root", str(cr_repo), "--offline"],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r_cr.returncode == 1, (r_cr.returncode, r_cr.stdout, r_cr.stderr)
    cr_parsed = json.loads(r_cr.stdout)
    assert any(f["rule_id"] == "no_hardcoded_vram_ceiling" for f in cr_parsed["findings"]), cr_parsed
    assert cr_parsed["files_touched"] == ["sample.py"], cr_parsed

    # CLI option validation error redacts secrets in stderr!
    r_opt_sec = subprocess.run(
        [
            sys.executable, "-m", "tools.flintwake.forge", "--json",
            "forge", "asset", "--kind", "normal_map", "--provider", "offline",
            "--prompt", "stone", "--out", str(base_work / "bad_opt_nrm.png"),
            "--option", "y_convention=sk_elevenlabs_secret_opt_99999", "--offline",
        ],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r_opt_sec.returncode == 1 and "sk_elevenlabs_secret_opt_99999" not in (r_opt_sec.stdout + r_opt_sec.stderr)
    opt_err = json.loads(r_opt_sec.stderr)["error"]
    assert opt_err == "Visual validation failed for bad_opt_nrm.png (normal_map): normal_unknown_y_convention: [REDACTED]", opt_err

    # Argparse type-conversion errors (--width / --seed) MUST ALSO redact secrets from stderr!
    for bad_flag, bad_val in (
        ("--width", "sk_elevenlabs_argparse_999999999"),
        ("--seed", "AIzaSyArgparseLeakMarker1234567890"),
    ):
        r_ap_sec = subprocess.run(
            [
                sys.executable, "-m", "tools.flintwake.forge",
                "forge", "asset", "--kind", "texture", "--prompt", "x",
                "--out", str(base_work / "ap_sec.png"), bad_flag, bad_val, "--offline",
            ],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
        )
        assert r_ap_sec.returncode == 2 and bad_val not in (r_ap_sec.stdout + r_ap_sec.stderr), (bad_flag, r_ap_sec.stderr)
        assert r_ap_sec.stderr.endswith(f"error: argument {bad_flag}: invalid int value: '[REDACTED]'\n"), (bad_flag, r_ap_sec.stderr)

    # provenance inspect MUST suppress leaked secrets on invalid sidecars (even inside revision/sha256 error strings!)
    leak_dir = base_work / "cli_leak_check"
    leak_dir.mkdir(parents=True, exist_ok=True)
    leak_asset = leak_dir / "t.png"
    leak_asset.write_bytes(encode_png_rgba(16, 16, bytes([100, 100, 100, 255] * 256)))
    leak_rec = ProvenanceRecord(
        asset_path="t.png", asset_kind="texture", sha256=sha256_file(leak_asset),
        size_bytes=leak_asset.stat().st_size, tier=2, license="MIT",
        provider="offline_mock_visual", model="v1", prompt="clean",
    )
    leak_sc = write_provenance(leak_asset, leak_rec, project_root=leak_dir)
    raw_l = json.loads(leak_sc.read_text(encoding="utf-8"))
    raw_l["prompt"] = "leak\nsk_elevenlabs_cli_must_suppress_999"
    raw_l["revision"] = "sk_elevenlabs_rev_must_suppress_888"
    leak_sc.write_text(json.dumps(raw_l), encoding="utf-8")
    r_insp = subprocess.run(
        [sys.executable, "-m", "tools.flintwake.forge", "--json", "provenance", "inspect", str(leak_asset)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    combined_out = r_insp.stdout + r_insp.stderr
    assert r_insp.returncode == 1 and "sk_elevenlabs_cli_must_suppress_999" not in combined_out and "sk_elevenlabs_rev_must_suppress_888" not in combined_out, combined_out
    insp = json.loads(r_insp.stdout)
    assert insp["record"] is None and insp["errors"][:2] == [
        "Raw unredacted secret pattern found on disk in t.png.provenance.json",
        "Unredacted secret pattern found in decoded fields of t.png.provenance.json",
    ], insp

    # v10 Regression: Standalone CLI `forge asset --kind audio_voice` MUST honor `--option voice_id=...` (skipping blank `voice=   `)!
    cli_voice_out = base_work / "cli_voice_custom.wav"
    r_cv = subprocess.run(
        [
            sys.executable, "-m", "tools.flintwake.forge", "--json",
            "forge", "asset", "--kind", "audio_voice", "--provider", "offline",
            "--prompt", "hello granite narrator", "--out", str(cli_voice_out),
            "--option", "voice=   ", "--option", "voice_id=custom_narrator", "--offline",
        ],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r_cv.returncode == 0 and cli_voice_out.is_file(), (r_cv.stdout, r_cv.stderr)
    assert read_provenance(cli_voice_out).parameters.get("applied", {}).get("voice") == "custom_narrator"

    # v13 Regression: Standalone CLI `--offline --width 32 --height 32 --option image_size=1K` MUST fail upfront without overwriting valid PNG!
    cli_keep_png = base_work / "cli_keep_valid_1k.png"
    r_k1 = subprocess.run(
        [
            sys.executable, "-m", "tools.flintwake.forge", "--json",
            "forge", "asset", "--kind", "texture", "--provider", "offline",
            "--prompt", "valid 1k cli", "--out", str(cli_keep_png),
            "--width", "1024", "--height", "1024", "--offline",
        ],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r_k1.returncode == 0 and cli_keep_png.is_file(), (r_k1.stdout, r_k1.stderr)
    keep_cli_sha = sha256_file(cli_keep_png)
    r_k2 = subprocess.run(
        [
            sys.executable, "-m", "tools.flintwake.forge", "--json",
            "forge", "asset", "--kind", "texture", "--provider", "offline",
            "--prompt", "undersized 1k cli", "--out", str(cli_keep_png),
            "--width", "32", "--height", "32", "--option", "image_size=1K", "--offline",
        ],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r_k2.returncode == 1 and sha256_file(cli_keep_png) == keep_cli_sha, (r_k2.returncode, r_k2.stdout, r_k2.stderr)
    k2_err = json.loads(r_k2.stderr)["error"]
    assert k2_err == "OfflineMockVisualProvider dimensions (32, 32) incompatible with image_size='1K' (1024..1408px)", k2_err

    print("  PASS 3-CLI (JSON + human summary, mnemonicPrefix git --staged, voice_id option, dry-run provider preserved, secret-suppressed inspect)", flush=True)


def test_3_pbr_tatami_adapter(base_work: pathlib.Path) -> None:
    print("[3-PBR-TATAMI] Testing ComfyTatamiPBRProvider (offline walls, normal Y-flip, 16b height, ORM SHA-bind, same-stem rollback, mock HTTP+proxy + Colab tar/SIGINT/stop, SQLite dedup, CLI)...", flush=True)
    import io
    import urllib.parse
    import tools.flintwake.forge.providers.pbr as pbr_mod

    work = base_work / "pbr_tatami"
    work.mkdir(parents=True)
    proj = work / "proj"
    proj.mkdir()
    in_dir = proj / "inputs"
    in_dir.mkdir()

    # Create two distinct valid 32x32 input textures
    img_a = in_dir / "granite_albedo.png"
    img_b = in_dir / "bark_albedo.png"
    img_a.write_bytes(encode_png_rgb8(32, 32, bytes([160, 120, 110] * (32 * 32))))
    img_b.write_bytes(encode_png_rgb8(32, 32, bytes([95, 78, 62] * (32 * 32))))
    img_a_sha = hashlib.sha256(img_a.read_bytes()).hexdigest()

    # 1. Offline fail-closed walls + endpoint origin/userinfo/query/fragment security!
    for bad_ep in (
        "http://198.51.100.10:8188",
        "http://user:pass@127.0.0.1:8188",
        "http://127.0.0.1:8188/?x=1",
        "http://127.0.0.1:8188/#frag",
        "http://127.0.0.1:8188/;param=1",
    ):
        try:
            ComfyTatamiPBRProvider(endpoint=bad_ep)
            raise AssertionError(f"Unsafe ComfyUI endpoint accepted: {bad_ep!r}")
        except ProviderUnavailableError:
            pass
    try:
        ForgeOrchestrator(offline=True, pbr_provider=ComfyTatamiPBRProvider(endpoint="http://127.0.0.1:8188"))
        raise AssertionError("Online ComfyTatamiPBRProvider accepted in offline ForgeOrchestrator!")
    except OfflineOnlyError:
        pass
    try:
        create_pbr_provider("bogus_pbr_provider", offline=True)
        raise AssertionError("Unknown PBR provider accepted by create_pbr_provider!")
    except ValueError:
        pass
    # Explicit comfy_tatami MUST NEVER silently downgrade to OfflineMockPBRProvider under offline=True!
    explicit_tatami = create_pbr_provider("comfy_tatami", offline=True, endpoint="http://127.0.0.1:8188")
    assert isinstance(explicit_tatami, ComfyTatamiPBRProvider)
    try:
        explicit_tatami.generate_pbr_set(img_a, proj / "out_explicit_blocked", project_root=proj)
        raise AssertionError("Explicit comfy_tatami ran under FLINTWAKE_FORGE_OFFLINE=1!")
    except OfflineOnlyError:
        pass

    p_off = ComfyTatamiPBRProvider(endpoint="http://127.0.0.1:8188")
    try:
        p_off.generate_pbr_set(img_a, proj / "out_blocked", project_root=proj)
        raise AssertionError("ComfyTatamiPBRProvider ran under FLINTWAKE_FORGE_OFFLINE=1!")
    except OfflineOnlyError:
        pass

    # Dry-run succeeds offline without writing files or calling network, and exposes workflow_preview in to_dict()!
    dry = p_off.generate_pbr_set(img_a, proj / "out_dry", project_root=proj, pack_orm=True, dry_run=True)
    assert dry.dry_run is True and set(dry.maps.keys()) == {"basecolor", "normal", "height", "roughness", "ao", "orm"}
    assert dry.workflow_preview is not None and dry.workflow_preview["82"]["inputs"]["format.bit_depth"] == "16-bit"
    assert dry.to_dict()["workflow_preview"]["82"]["inputs"]["format.bit_depth"] == "16-bit"
    assert not (proj / "out_dry").exists()

    # 2. Normal Y-polarity conversion (DirectX -Y -> OpenGL +Y) + 16-bit height (incl. faux 8->16) validation!
    w = h = 32
    cx = cy = 15.5
    h_u16: list[int] = []
    dx_nrm = bytearray(w * h * 3)
    for y in range(h):
        for x in range(w):
            rx = (x - cx) / 10.0
            ry = (y - cy) / 10.0
            r2 = rx * rx + ry * ry
            z = math.sqrt(max(0.0, 1.0 - r2)) if r2 < 1.0 else 0.0
            h_u16.append(int(round(z * 65535.0)))
            if r2 < 0.98:
                nx = rx
                # DirectX -Y down: top slope (ry < 0) has ny < 0 -> G < 128; bottom slope (ry > 0) has ny > 0 -> G > 128!
                ny_dx = ry
                nz = math.sqrt(max(0.01, 1.0 - min(0.99, nx * nx + ny_dx * ny_dx)))
            else:
                nx, ny_dx, nz = 0.0, 0.0, 1.0
            inv = 1.0 / math.sqrt(nx * nx + ny_dx * ny_dx + nz * nz)
            off = (y * w + x) * 3
            dx_nrm[off] = max(0, min(255, int(round((nx * inv * 0.5 + 0.5) * 255.0))))
            dx_nrm[off + 1] = max(0, min(255, int(round((ny_dx * inv * 0.5 + 0.5) * 255.0))))
            dx_nrm[off + 2] = max(0, min(255, int(round((nz * inv * 0.5 + 0.5) * 255.0))))
    dome_h_png = encode_png_gray16(w, h, h_u16)
    dome_dx_png = encode_png_rgb8(w, h, bytes(dx_nrm))
    dome_gl_png, did_flip = convert_normal_map_y_convention(dome_dx_png, source_y="down", target_y="up")
    assert did_flip is True
    gl_same, did_flip_same = convert_normal_map_y_convention(dome_gl_png, source_y="up", target_y="up")
    assert did_flip_same is False and gl_same == dome_gl_png

    h_tmp = work / "dome_h16.png"
    n_dx_tmp = work / "dome_dx.png"
    n_tmp = work / "dome_gl.png"
    h_tmp.write_bytes(dome_h_png)
    n_dx_tmp.write_bytes(dome_dx_png)
    n_tmp.write_bytes(dome_gl_png)
    h_rep = validate_height_map_16bit(h_tmp, require_16bit=True)
    assert h_rep.ok and h_rep.metrics["bit_depth"] == 16 and h_rep.metrics["color_type"] == 0 and h_rep.metrics["distinct_values"] >= 32, h_rep.to_dict()
    dx_rep = validate_normal_map(n_dx_tmp, space="tangent", y_convention="up", height_map_path=h_tmp)
    assert any(f.code == "normal_green_inverted_dx" for f in dx_rep.findings), dx_rep.to_dict()
    n_rep = validate_normal_map(n_tmp, space="tangent", y_convention="up", height_map_path=h_tmp)
    assert n_rep.ok and n_rep.warning_count == 0 and n_rep.metrics.get("green_height_correlation", 0.0) > 0.75, n_rep.to_dict()
    # 8-bit height AND faux 8->16 promoted heights (v*257 and v<<8) MUST fail 16-bit height validation!
    h8_tmp = work / "dome_h8.png"
    h8_tmp.write_bytes(encode_png_gray8(w, h, bytes(v >> 8 for v in h_u16)))
    assert not validate_height_map_16bit(h8_tmp, require_16bit=True).ok
    h16_dup = work / "dome_h16_dup.png"
    h16_dup.write_bytes(encode_png_gray16(w, h, [((v >> 8) * 257) for v in h_u16]))
    rep_dup = validate_height_map_16bit(h16_dup, require_16bit=True)
    assert not rep_dup.ok and any(f.code == "height_8bit_promoted_to_16bit" for f in rep_dup.findings), rep_dup.to_dict()
    h16_lsb0 = work / "dome_h16_lsb0.png"
    h16_lsb0.write_bytes(encode_png_gray16(w, h, [((v >> 8) << 8) for v in h_u16]))
    rep_lsb0 = validate_height_map_16bit(h16_lsb0, require_16bit=True)
    assert not rep_lsb0.ok and any(f.code == "height_8bit_promoted_to_16bit" for f in rep_lsb0.findings), rep_lsb0.to_dict()
    # Grayscale normal rejected by green flip!
    try:
        flip_normal_map_green_png(encode_png_gray8(16, 16, bytes([128] * 256)))
        raise AssertionError("Grayscale PNG accepted by flip_normal_map_green_png!")
    except AssetValidationError:
        pass

    # Fail-closed normal_green_inverted_dx rejection inside generate_pbr_set for BOTH target_y="up" AND target_y="down"!
    bad_y_prov = OfflineMockPBRProvider(output_size=32, simulate_source_y="down")
    try:
        bad_y_prov.generate_pbr_set(
            img_a, proj / "mat_inverted_y_up", project_root=proj, memory_db_path=proj / ".mock_inv.sqlite",
            normal_source_y="up", normal_target_y="up",
        )
        raise AssertionError("Inverted normal polarity (target=up) accepted by generate_pbr_set!")
    except AssetValidationError as exc:
        assert "inverted" in str(exc).lower(), str(exc)
    assert not (proj / "mat_inverted_y_up").exists()

    bad_y_down_prov = OfflineMockPBRProvider(output_size=32, simulate_source_y="up")
    try:
        bad_y_down_prov.generate_pbr_set(
            img_a, proj / "mat_inverted_y_down", project_root=proj, memory_db_path=proj / ".mock_inv.sqlite",
            normal_source_y="down", normal_target_y="down",
        )
        raise AssertionError("Inverted normal polarity (target=down) accepted by generate_pbr_set!")
    except AssetValidationError as exc:
        assert "inverted" in str(exc).lower(), str(exc)
    assert not (proj / "mat_inverted_y_down").exists()

    # Input/output path collision MUST be rejected upfront!
    collide_dir = proj / "collide_io"
    collide_dir.mkdir()
    collide_in = collide_dir / "same_basecolor.png"
    collide_in.write_bytes(img_a.read_bytes())
    try:
        bad_y_down_prov.generate_pbr_set(collide_in, collide_dir, stem="same", project_root=proj, memory_db_path=proj / ".mock_inv.sqlite")
        raise AssertionError("Input/output destination collision accepted!")
    except AssetValidationError as exc:
        assert "collides" in str(exc).lower(), str(exc)

    # 3. Godot ORM packing (`R=AO, G=Roughness, B=0`, monochrome RGB8 accepted, colorful RGB8 & mismatch rejected)!
    ao_png = encode_png_gray8(16, 16, bytes([(i * 3) % 256 for i in range(256)]))
    rough_png = encode_png_gray8(16, 16, bytes([200 - (i % 40) for i in range(256)]))
    orm_png, orm_m = pack_godot_orm_png(ao_png, rough_png)
    assert orm_m["blue_metallic_max"] == 0 and orm_m["metalness"] is None
    orm_tmp = work / "packed_orm.png"
    orm_tmp.write_bytes(orm_png)
    assert validate_orm_map(orm_tmp).ok
    from tools.flintwake.forge.providers.visual import decode_png as _dec_png
    dec_orm = _dec_png(orm_tmp)
    assert dec_orm["pixels"][0] == 0 and dec_orm["pixels"][1] == 200 and dec_orm["pixels"][2] == 0
    assert dec_orm["pixels"][3] == 3 and dec_orm["pixels"][4] == 199 and dec_orm["pixels"][5] == 0
    # Neutral monochrome RGB8 AO/roughness accepted; colorful RGB8 AO rejected!
    mono_rgb = encode_png_rgb8(16, 16, bytes([180, 180, 180] * 256))
    orm_mono, _ = pack_godot_orm_png(mono_rgb, mono_rgb)
    mono_tmp = work / "mono_orm.png"
    mono_tmp.write_bytes(orm_mono)
    mono_px = tuple(_dec_png(mono_tmp)["pixels"][:3])
    assert mono_px == (180, 180, 0), mono_px
    color_rgb = encode_png_rgb8(16, 16, bytes([240, 40, 20] * 256))
    try:
        pack_godot_orm_png(color_rgb, rough_png)
        raise AssertionError("Colorful RGB8 AO accepted by pack_godot_orm_png!")
    except AssetValidationError:
        pass
    bad_orm = work / "bad_orm.png"
    bad_orm.write_bytes(encode_png_rgb8(16, 16, bytes([200, 180, 12] * 256)))
    assert not validate_orm_map(bad_orm).ok
    try:
        pack_godot_orm_png(ao_png, encode_png_gray8(8, 8, bytes([180] * 64)))
        raise AssertionError("Mismatched AO/Roughness dims accepted by pack_godot_orm_png!")
    except AssetValidationError:
        pass

    # 3b. OfflineMockPBRProvider honest MIT provenance (zero Tatami/Qwen/Marigold lineage!) + output_size cache invalidation + transactional rollback!
    mock_db = proj / ".mock_pbr.sqlite"
    mock32 = OfflineMockPBRProvider(output_size=32)
    m1 = mock32.generate_pbr_set(img_a, proj / "mock_32", project_root=proj, memory_db_path=mock_db, pack_orm=True)
    assert not m1.cache_hit and m1.license == "MIT"
    m1_rec = read_provenance(m1.maps["normal"].asset_path)
    assert m1_rec.license == "MIT" and m1_rec.prompt.startswith("offline_mock_pbr:")
    assert m1_rec.attribution == "Flintwake Forge OfflineMockPBRProvider (deterministic stdlib synthesizer, MIT)", m1_rec.attribution
    assert "upstream_citations" not in m1_rec.parameters and m1_rec.parameters.get("synthetic_mock") is True
    # Changing ONLY output_size=64 MUST invalidate SQLite cache!
    mock64 = OfflineMockPBRProvider(output_size=64)
    m2 = mock64.generate_pbr_set(img_a, proj / "mock_64", project_root=proj, memory_db_path=mock_db, pack_orm=True)
    assert not m2.cache_hit and m2.maps["normal"].dims["width"] == 64

    # Transactional multi-map rollback on mid-publish failure (fresh dir -> 0 files; existing dir -> original bytes restored)!
    orig_pub = pbr_mod.publish_asset_and_sidecar
    call_ctr = {"n": 0}

    def _failing_pub(*args, **kwargs):
        call_ctr["n"] += 1
        if call_ctr["n"] == 3:
            raise OSError("simulated mid-set ENOSPC")
        return orig_pub(*args, **kwargs)

    pbr_mod.publish_asset_and_sidecar = _failing_pub
    try:
        try:
            mock32.generate_pbr_set(img_b, proj / "mock_rb_fresh", project_root=proj, memory_db_path=mock_db)
            raise AssertionError("Simulated mid-set publish failure did not raise!")
        except OSError:
            pass
        assert not (proj / "mock_rb_fresh").exists() or not list((proj / "mock_rb_fresh").glob("*"))

        # Overwriting existing mock_32 with IDENTICAL stem (`granite_albedo`) & img_b: mid-set failure MUST restore
        # EVERY original asset PNG byte, EVERY `.provenance.json` sidecar byte, AND matching SQLite rows!
        orig_asset_bytes = {role: res.asset_path.read_bytes() for role, res in m1.maps.items()}
        orig_sidecar_bytes = {role: res.provenance_path.read_bytes() for role, res in m1.maps.items()}
        orig_db_shas = {}
        with sqlite3.connect(str(mock_db)) as conn:
            for rel, sha in conn.execute("SELECT rel_path, sha256 FROM assets WHERE rel_path LIKE 'mock_32/%'").fetchall():
                orig_db_shas[rel] = sha
        assert len(orig_db_shas) == 6, orig_db_shas
        call_ctr["n"] = 0
        try:
            mock32.generate_pbr_set(
                img_b, proj / "mock_32", stem="granite_albedo", project_root=proj, memory_db_path=mock_db, pack_orm=True
            )
            raise AssertionError("Simulated mid-set same-stem overwrite failure did not raise!")
        except OSError:
            pass
        for role, res in m1.maps.items():
            assert res.asset_path.read_bytes() == orig_asset_bytes[role], f"Asset rollback mismatch on {role}"
            assert res.provenance_path.read_bytes() == orig_sidecar_bytes[role], f"Sidecar rollback mismatch on {role}"
        assert verify_directory_provenance(proj / "mock_32", project_root=proj, strict_missing=True)["ok"] is True
        after_db_shas = {}
        with sqlite3.connect(str(mock_db)) as conn:
            for rel, sha in conn.execute("SELECT rel_path, sha256 FROM assets WHERE rel_path LIKE 'mock_32/%'").fetchall():
                after_db_shas[rel] = sha
        assert after_db_shas == orig_db_shas, (after_db_shas, orig_db_shas)
    finally:
        pbr_mod.publish_asset_and_sidecar = orig_pub

    # P1-1: Pre-existing sidecar symlink MUST be rejected BEFORE rollback and remain an untouched symlink!
    sym_dir = proj / "sym_target_dir"
    sym_dir.mkdir()
    sym_real = work / "real_secret_sidecar.txt"
    sym_real.write_text("DO_NOT_OVERWRITE_OR_REPLACE", encoding="utf-8")
    sym_sc = sym_dir / "granite_albedo_normal.png.provenance.json"
    sym_sc.symlink_to(sym_real)
    try:
        mock32.generate_pbr_set(img_a, sym_dir, project_root=proj, memory_db_path=work / "empty_sym.sqlite")
        raise AssertionError("Pre-existing sidecar symlink accepted!")
    except AssetValidationError:
        pass
    assert sym_sc.is_symlink() and sym_sc.resolve() == sym_real.resolve()
    assert sym_real.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE_OR_REPLACE"

    # P1-3: Mid-index embedder failure (BudgetExceededError on 3rd map) MUST roll back BOTH disk AND SQLite rows with 0 embedder retries!
    class _FlakyEmbedder(LocalHashEmbeddingProvider):
        def __init__(self, fail_after: int) -> None:
            super().__init__()
            self.fail_after = fail_after
            self.calls = 0

        def embed(self, text: str, **kwargs):
            self.calls += 1
            if self.calls > self.fail_after:
                raise BudgetExceededError("simulated mid-index embedder quota exhaustion")
            return super().embed(text, **kwargs)

    with sqlite3.connect(str(mock_db)) as conn:
        orig_emb_rows = sorted(
            conn.execute(
                "SELECT e.entry_key, e.model_id, e.modality, e.vector_blob FROM embeddings e "
                "JOIN assets a ON a.entry_key = e.entry_key WHERE a.rel_path LIKE 'mock_32/%'"
            ).fetchall()
        )
    assert len(orig_emb_rows) >= 6, len(orig_emb_rows)
    flaky_emb = _FlakyEmbedder(fail_after=4)  # 2 calls/asset -> succeeds on 2 assets, fails on 3rd!
    mock32_flaky = OfflineMockPBRProvider(output_size=32, embedder=flaky_emb)
    try:
        mock32_flaky.generate_pbr_set(
            img_b, proj / "mock_32", stem="granite_albedo", project_root=proj, memory_db_path=mock_db, pack_orm=True
        )
        raise AssertionError("Mid-index BudgetExceededError did not raise!")
    except BudgetExceededError:
        pass
    assert flaky_emb.calls == 5, flaky_emb.calls  # rollback made ZERO extra embedder calls!
    for role, res in m1.maps.items():
        assert res.asset_path.read_bytes() == orig_asset_bytes[role], f"Mid-index disk rollback mismatch on {role}"
        assert res.provenance_path.read_bytes() == orig_sidecar_bytes[role], f"Mid-index sidecar rollback mismatch on {role}"
    with sqlite3.connect(str(mock_db)) as conn:
        post_flaky_shas = dict(conn.execute("SELECT rel_path, sha256 FROM assets WHERE rel_path LIKE 'mock_32/%'").fetchall())
        post_emb_rows = sorted(
            conn.execute(
                "SELECT e.entry_key, e.model_id, e.modality, e.vector_blob FROM embeddings e "
                "JOIN assets a ON a.entry_key = e.entry_key WHERE a.rel_path LIKE 'mock_32/%'"
            ).fetchall()
        )
    assert post_flaky_shas == orig_db_shas, (post_flaky_shas, orig_db_shas)
    assert post_emb_rows == orig_emb_rows, "Embeddings rows not restored cleanly after mid-index rollback!"

    # P1-4a: Input vanishing between snapshot and quarantine verification MUST fail closed (empty lineage rejected)!
    orig_q = pbr_mod._quarantine_and_collect_source_inputs
    pbr_mod._quarantine_and_collect_source_inputs = lambda *_a, **_kw: []
    try:
        try:
            mock32.generate_pbr_set(img_a, proj / "mock_empty_lin", project_root=proj, memory_db_path=work / "empty_lin.sqlite")
            raise AssertionError("Empty source_lineage accepted!")
        except AssetValidationError as exc:
            assert str(exc) == f"Input image vanished or failed quarantine lineage check (TOCTOU): {img_a}", str(exc)
    finally:
        pbr_mod._quarantine_and_collect_source_inputs = orig_q

    # 4. Local mock ComfyUI HTTP server: unique upload name + overwrite=false, DX->GL flip, 16b height, cached ORM pack, single-var invalidations!
    synth = OfflineMockPBRProvider(output_size=32, simulate_source_y="down")
    server_state: dict = {"prompt_calls": 0, "workflows": [], "uploaded_bytes": {}, "upload_names": [], "overwrites": []}

    class _MockComfyHandler(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def do_POST(self):
            clen = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(clen)
            if self.path == "/upload/image":
                ct_hdr = self.headers.get("Content-Type", "")
                b_marker = ct_hdr.split("boundary=", 1)[1].strip().encode("utf-8")
                parts = raw.split(b"--" + b_marker)
                up_name = ""
                up_img = b""
                ov_val = ""
                for part in parts:
                    if b"\r\n\r\n" not in part:
                        continue
                    hdr_b, val_b = part.split(b"\r\n\r\n", 1)
                    if val_b.endswith(b"\r\n"):
                        val_b = val_b[:-2]
                    hdr_s = hdr_b.decode("utf-8", errors="replace")
                    if 'name="image"' in hdr_s:
                        up_name = hdr_s.split('filename="', 1)[1].split('"', 1)[0]
                        up_img = val_b
                    elif 'name="overwrite"' in hdr_s:
                        ov_val = val_b.decode("utf-8").strip()
                server_state["upload_names"].append(up_name)
                server_state["overwrites"].append(ov_val)
                server_state["uploaded_bytes"][up_name] = up_img
                body = json.dumps({"name": up_name, "subfolder": "", "type": "input"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/prompt":
                req_json = json.loads(raw.decode("utf-8"))
                wf = req_json["prompt"]
                server_state["prompt_calls"] += 1
                server_state["workflows"].append(wf)
                pid = f"mock-job-{server_state['prompt_calls']}"
                tx = bool(wf["54"]["inputs"]["tile_x"])
                ty = bool(wf["54"]["inputs"]["tile_y"])
                up_ref = wf["99"]["inputs"]["image"]
                up_raw = server_state["uploaded_bytes"][up_ref]
                tmp_in = work / f"srv_in_{pid}.png"
                tmp_in.write_bytes(up_raw)
                maps, _ = synth._infer_raw_maps(
                    tmp_in, up_raw, hashlib.sha256(up_raw).hexdigest(), pid, tile_x=tx, tile_y=ty, timeout_sec=30.0
                )
                server_state[pid] = maps
                body = json.dumps({"prompt_id": pid}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_GET(self):
            if self.path.startswith("/history/"):
                pid = self.path.split("/history/", 1)[1]
                if pid in server_state:
                    outs = {
                        "69": {"images": [{"filename": f"{pid}_basecolor.png", "subfolder": "", "type": "output"}]},
                        "91": {"images": [{"filename": f"{pid}_normal.png", "subfolder": "", "type": "output"}]},
                        "82": {"images": [{"filename": f"{pid}_height.png", "subfolder": "", "type": "output"}]},
                        "66": {"images": [{"filename": f"{pid}_roughness.png", "subfolder": "", "type": "output"}]},
                        "79": {"images": [{"filename": f"{pid}_ao.png", "subfolder": "", "type": "output"}]},
                    }
                    body = json.dumps({pid: {"status": {"status_str": "success", "completed": True}, "outputs": outs}}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
            if self.path.startswith("/view?"):
                q = urllib.parse.parse_qs(self.path.split("?", 1)[1])
                fname = q["filename"][0]
                pid, role_ext = fname.rsplit("_", 1)
                role = role_ext[:-4]
                data = server_state[pid][role]
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_response(404)
            self.end_headers()

    httpd = HTTPServer(("127.0.0.1", 0), _MockComfyHandler)
    port = httpd.server_address[1]
    t_srv = threading.Thread(target=httpd.serve_forever, daemon=True)
    t_srv.start()
    prev_offline = os.environ.get("FLINTWAKE_FORGE_OFFLINE")
    os.environ["FLINTWAKE_FORGE_OFFLINE"] = "0"
    try:
        budget = BudgetLedger(BudgetConfig(offline_only=False, allow_external_cli=True, max_requests=25))

        # P1-C & P1-2: create_pbr_provider("comfy_tatami", offline=True, budget=online_budget, embedder=online_embedder)
        # MUST fail closed BEFORE opening SQLite/embedder even on a populated cache DB (0 embedder & 0 HTTP calls)!
        class _CountingOnlineEmbedder(LocalHashEmbeddingProvider):
            supports_offline = False

            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            def embed(self, text: str, **kwargs):
                self.calls += 1
                return super().embed(text, **kwargs)

        online_emb = _CountingOnlineEmbedder()
        forced_off = create_pbr_provider(
            "comfy_tatami", offline=True, endpoint=f"http://127.0.0.1:{port}", budget=budget, embedder=online_emb
        )
        for label, cand_prov in (
            ("comfy_tatami/offline=True", forced_off),
            ("auto/offline=True", create_pbr_provider("auto", offline=True, budget=budget, embedder=online_emb)),
            ("mock/offline=True", create_pbr_provider("mock", offline=True, budget=budget, embedder=online_emb)),
            ("offline/offline=False", create_pbr_provider("offline", offline=False, budget=budget, embedder=online_emb)),
        ):
            try:
                cand_prov.generate_pbr_set(img_a, proj / f"mat_fo_{label.replace('/', '_')}", project_root=proj, memory_db_path=mock_db)
                raise AssertionError(f"create_pbr_provider({label}) bypassed offline embedder wall!")
            except OfflineOnlyError:
                pass
        assert online_emb.calls == 0 and server_state["prompt_calls"] == 0

        prov = ComfyTatamiPBRProvider(
            endpoint=f"http://127.0.0.1:{port}",
            poll_interval_sec=0.05,
            budget=budget,
        )
        db_p = proj / ".forge_memory.sqlite"
        # Seed shared SQLite DB with OfflineMockPBRProvider on img_a FIRST to verify mock-vs-Tatami isolation!
        shared_mock = OfflineMockPBRProvider(output_size=32)
        sm = shared_mock.generate_pbr_set(img_a, proj / "shared_mock_a", project_root=proj, memory_db_path=db_p, pack_orm=True)
        assert not sm.cache_hit and sm.provider == "offline_mock_pbr"

        # Run 1 (pack_orm=False) WITH dead HTTP_PROXY set: proves loopback proxy bypass AND zero collision with mock DB rows!
        prev_hp = os.environ.get("HTTP_PROXY")
        prev_hpl = os.environ.get("http_proxy")
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        os.environ["http_proxy"] = "http://127.0.0.1:1"
        try:
            r1 = prov.generate_pbr_set(
                img_a, proj / "mat_a", project_root=proj, memory_db_path=db_p,
                tile_x=True, tile_y=True, pack_orm=False, normal_source_y="down", normal_target_y="up",
            )
        finally:
            if prev_hp is None:
                os.environ.pop("HTTP_PROXY", None)
            else:
                os.environ["HTTP_PROXY"] = prev_hp
            if prev_hpl is None:
                os.environ.pop("http_proxy", None)
            else:
                os.environ["http_proxy"] = prev_hpl
        assert not r1.cache_hit and r1.backend == "comfyui_http" and r1.normal_green_flipped is True
        assert server_state["prompt_calls"] == 1
        assert re.fullmatch(rf"fw_{img_a_sha[:16]}_[0-9a-f]{{8}}\.png", server_state["upload_names"][0]), server_state["upload_names"]
        assert server_state["overwrites"][0] == "false"
        wf0 = server_state["workflows"][0]
        assert wf0["52"]["inputs"]["unet_name"] == "qwen_image_edit_2509_int8_convrot.safetensors"
        assert wf0["54"]["inputs"]["tile_x"] is True and wf0["100"]["inputs"]["tile_y"] is True
        assert wf0["82"]["inputs"]["format.bit_depth"] == "16-bit"
        assert set(r1.maps.keys()) == {"basecolor", "normal", "height", "roughness", "ao"}
        assert r1.maps["height"].dims["bit_depth"] == 16
        assert r1.maps["height"].validation.metrics["distinct_values"] > 256, r1.maps["height"].validation.metrics
        rec_nrm = read_provenance(r1.maps["normal"].asset_path)
        assert rec_nrm.license == "Apache-2.0" and rec_nrm.parameters["metalness"] is None
        assert rec_nrm.attribution == (
            "Comfy-Org/Comfy-Tatami (Rolland & Comfy Org, 2026, Apache-2.0); Qwen/Qwen-Image-Edit-2509 (Apache-2.0); "
            "Marigold-V2 (Pavlovic et al., ACM TOG 2026, Apache-2.0); workflow template MIT"
        ), rec_nrm.attribution
        assert rec_nrm.coordinate_contract["y"] == "up" and rec_nrm.coordinate_contract["green_flipped"] is True
        assert verify_directory_provenance(proj / "mat_a", project_root=proj, strict_missing=True)["ok"] is True

        # Run 2 (same path, same params): 100% SQLite cache hit, 0 new HTTP calls, seamless_metrics preserved!
        r2 = prov.generate_pbr_set(
            img_a, proj / "mat_a", project_root=proj, memory_db_path=db_p,
            tile_x=True, tile_y=True, pack_orm=False, normal_source_y="down", normal_target_y="up",
        )
        assert r2.cache_hit is True and server_state["prompt_calls"] == 1
        assert set(r2.seamless_metrics.keys()) == {"basecolor", "normal", "height", "roughness", "ao"}

        # Run 3 (pack_orm=True on already-cached 5 core maps): packs ORM locally from cached AO+Roughness with 0 new HTTP calls!
        r3_orm = prov.generate_pbr_set(
            img_a, proj / "mat_a", project_root=proj, memory_db_path=db_p,
            tile_x=True, tile_y=True, pack_orm=True, normal_source_y="down", normal_target_y="up",
        )
        assert r3_orm.cache_hit is True and r3_orm.backend == "sqlite_cache_orm_pack" and server_state["prompt_calls"] == 1
        assert set(r3_orm.maps.keys()) == {"basecolor", "normal", "height", "roughness", "ao", "orm"}
        rec_orm = read_provenance(r3_orm.maps["orm"].asset_path)
        assert rec_orm.coordinate_contract["b"] == "metallic_zero" and rec_orm.coordinate_contract["metalness"] is None
        orm_src_shas = {s.get("role"): s.get("sha256") for s in rec_orm.source_inputs if isinstance(s, dict) and "role" in s}
        assert orm_src_shas == {"ao": r3_orm.maps["ao"].sha256, "roughness": r3_orm.maps["roughness"].sha256}, orm_src_shas
        assert verify_directory_provenance(proj / "mat_a", project_root=proj, strict_missing=True)["ok"] is True

        # P1-2 (exact populated-cache repro): force_offline=True + online embedder MUST block BEFORE cache clone (0 embedder calls)!
        try:
            forced_off.generate_pbr_set(
                img_a, proj / "mat_a_forced_off_clone", project_root=proj, memory_db_path=db_p,
                tile_x=True, tile_y=True, pack_orm=True, normal_source_y="down", normal_target_y="up",
            )
            raise AssertionError("force_offline=True with online embedder ran on populated cache DB!")
        except OfflineOnlyError:
            pass
        assert online_emb.calls == 0 and server_state["prompt_calls"] == 1

        # P1-B: If cached AO bytes change (same core fingerprint, new AO SHA), ORM lookup MUST miss stale ORM and re-pack from NEW AO!
        ao_path = r3_orm.maps["ao"].asset_path
        ao_rec = read_provenance(ao_path)
        new_ao_bytes = encode_png_gray8(32, 32, bytes([210] * (32 * 32)))
        new_ao_sha = hashlib.sha256(new_ao_bytes).hexdigest()
        assert new_ao_sha != ao_rec.sha256
        ao_path.write_bytes(new_ao_bytes)
        ao_rec.sha256 = new_ao_sha
        ao_rec.size_bytes = len(new_ao_bytes)
        ao_rec.revision = f"r-{new_ao_sha[:12]}"
        ao_rec.flintwake_source = f"forge://{ao_rec.asset_id}/{ao_rec.revision}"
        write_provenance(ao_path, ao_rec, project_root=proj)
        with AssetMemoryIndex(db_p) as m_sync:
            m_sync.sync_from_provenance(proj, verify_hashes=True)
        r3_repack = prov.generate_pbr_set(
            img_a, proj / "mat_a_repack", project_root=proj, memory_db_path=db_p,
            tile_x=True, tile_y=True, pack_orm=True, normal_source_y="down", normal_target_y="up",
        )
        assert r3_repack.cache_hit is True and r3_repack.backend == "sqlite_cache_orm_pack" and server_state["prompt_calls"] == 1
        new_orm_bytes, _ = pack_godot_orm_png(new_ao_bytes, r3_repack.maps["roughness"].asset_path.read_bytes())
        assert r3_repack.maps["orm"].sha256 == hashlib.sha256(new_orm_bytes).hexdigest(), "ORM is not packed from the new AO!"
        rec_repack_orm = read_provenance(r3_repack.maps["orm"].asset_path)
        assert rec_repack_orm.parameters["ao_sha256"] == new_ao_sha
        repack_src_shas = {s.get("role"): s.get("sha256") for s in rec_repack_orm.source_inputs if isinstance(s, dict) and "role" in s}
        assert repack_src_shas["ao"] == new_ao_sha, repack_src_shas

        # Run 4 (cross-path clone to mat_a_copy): 100% SQLite cache hit, 0 new HTTP calls, full provenance & seamless_metrics preserved!
        r4_clone = prov.generate_pbr_set(
            img_a, proj / "mat_a_copy", project_root=proj, memory_db_path=db_p,
            tile_x=True, tile_y=True, pack_orm=True, normal_source_y="down", normal_target_y="up",
        )
        assert r4_clone.cache_hit is True and server_state["prompt_calls"] == 1
        assert set(r4_clone.seamless_metrics) == {"basecolor", "normal", "height", "roughness", "ao", "orm"}, sorted(r4_clone.seamless_metrics)
        assert verify_directory_provenance(proj / "mat_a_copy", project_root=proj, strict_missing=True)["ok"] is True

        # Run 5 (SINGLE-VARIABLE toggle: tile_x=False only): MUST invalidate cache and run HTTP!
        r5 = prov.generate_pbr_set(
            img_a, proj / "mat_a_notile", project_root=proj, memory_db_path=db_p,
            tile_x=False, tile_y=True, pack_orm=True, normal_source_y="down", normal_target_y="up",
        )
        assert r5.cache_hit is False and server_state["prompt_calls"] == 2
        assert server_state["workflows"][1]["54"]["inputs"]["tile_x"] is False

        # Run 6 (SINGLE-VARIABLE toggle: normal_target_y="down" only, matching synth's DX -Y output): MUST invalidate cache!
        r6 = prov.generate_pbr_set(
            img_a, proj / "mat_a_dx", project_root=proj, memory_db_path=db_p,
            tile_x=True, tile_y=True, pack_orm=True, normal_source_y="down", normal_target_y="down",
        )
        assert r6.cache_hit is False and r6.normal_green_flipped is False and server_state["prompt_calls"] == 3

        # P1-4b: Cached target_y="down" normal with inverted green_height_correlation (> +0.35) MUST be rejected by cache lookup!
        dx_nrm_path = r6.maps["normal"].asset_path
        dx_nrm_rec = read_provenance(dx_nrm_path)
        dx_nrm_rec.validation_metrics["green_height_correlation"] = 0.92
        write_provenance(dx_nrm_path, dx_nrm_rec, project_root=proj)
        r6_after_bad = prov.generate_pbr_set(
            img_a, proj / "mat_a_dx_recheck", project_root=proj, memory_db_path=db_p,
            tile_x=True, tile_y=True, pack_orm=True, normal_source_y="down", normal_target_y="down",
        )
        assert r6_after_bad.cache_hit is False and server_state["prompt_calls"] == 4

        # Run 7 (SINGLE-VARIABLE toggle: hf_revision changed): MUST invalidate cache!
        prov_rev2 = ComfyTatamiPBRProvider(
            endpoint=f"http://127.0.0.1:{port}",
            hf_revision="rev-pin-2026-12",
            poll_interval_sec=0.05,
            budget=budget,
        )
        r7 = prov_rev2.generate_pbr_set(
            img_a, proj / "mat_a_rev2", project_root=proj, memory_db_path=db_p,
            tile_x=True, tile_y=True, pack_orm=True, normal_source_y="down", normal_target_y="up",
        )
        assert r7.cache_hit is False and server_state["prompt_calls"] == 5

        # Run 8 (SINGLE-VARIABLE toggle: changed input image SHA-256): MUST invalidate cache!
        r8 = prov.generate_pbr_set(
            img_b, proj / "mat_b", project_root=proj, memory_db_path=db_p,
            tile_x=True, tile_y=True, pack_orm=False, normal_source_y="down", normal_target_y="up",
        )
        assert r8.cache_hit is False and server_state["prompt_calls"] == 6

        # 5. Mock Colab CLI dispatch tests (new-fail cleanup, stop-fail orphan config warning, AND full success tar path)!
        prev_gem = os.environ.get("GEMINI_API_KEY")
        os.environ["GEMINI_API_KEY"] = "TEST_SENTINEL_KEY_MUST_NEVER_LEAK_TO_COLAB"
        prev_oai = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "TEST_SENTINEL_OPENAI_KEY_MUST_NEVER_LEAK_TO_COLAB"
        try:
            # 5a. `colab new` failure STILL calls `colab stop`, leaks 0 API keys, and if stop also fails without sessions.json does NOT point into deleted temp dir!
            colab_log_newfail = work / "colab_newfail.jsonl"
            fake_colab_newfail = work / "fake_colab_newfail.py"
            fake_colab_newfail.write_text(
                f"""#!/usr/bin/env python3
import json, os, sys
rec = {{"argv": sys.argv[1:], "has_gemini": "GEMINI_API_KEY" in os.environ, "has_openai": "OPENAI_API_KEY" in os.environ}}
with open({str(colab_log_newfail)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec) + "\\n")
verb = sys.argv[3]
if verb == "new":
    sys.exit(5)
if verb == "stop":
    sys.stderr.write("session not found\\n")
    sys.exit(2)
sys.exit(0)
""",
                encoding="utf-8",
            )
            fake_colab_newfail.chmod(0o755)
            c_newfail = ComfyTatamiPBRProvider(backend="colab", colab_bin=str(fake_colab_newfail), colab_gpu="L4", budget=budget)
            nf_msg = ""
            old_stderr = sys.stderr
            buf_nf = io.StringIO()
            sys.stderr = buf_nf
            try:
                try:
                    c_newfail.generate_pbr_set(img_b, proj / "mat_colab_newfail", project_root=proj, memory_db_path=work / "empty1.sqlite")
                    raise AssertionError("Failed colab new should raise ProviderUnavailableError!")
                except ProviderUnavailableError as exc:
                    nf_msg = str(exc)
            finally:
                sys.stderr = old_stderr
            assert "no local sessions.json preserved" in nf_msg and "fw_tatami_colab_" not in nf_msg, nf_msg
            assert "CLEANUP_WARNING" in buf_nf.getvalue()
            nf_calls = [json.loads(line) for line in colab_log_newfail.read_text(encoding="utf-8").splitlines() if line.strip()]
            assert [c["argv"][2] for c in nf_calls] == ["new", "stop", "stop"], nf_calls
            assert all((not c["has_gemini"]) and (not c["has_openai"]) for c in nf_calls), nf_calls

            # 5b. `colab exec` failure + `colab stop` failure retries stop twice, preserves orphan sessions.json (0600 in unpredictable 0700 dir), & surfaces CLEANUP_WARNING!
            colab_log_stopfail = work / "colab_stopfail.jsonl"
            fake_colab_stopfail = work / "fake_colab_stopfail.py"
            fake_colab_stopfail.write_text(
                f"""#!/usr/bin/env python3
import json, os, pathlib, sys
rec = {{"argv": sys.argv[1:], "has_gemini": "GEMINI_API_KEY" in os.environ, "has_openai": "OPENAI_API_KEY" in os.environ}}
with open({str(colab_log_stopfail)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec) + "\\n")
cfg_p = pathlib.Path(sys.argv[2])
verb = sys.argv[3]
if verb == "new":
    cfg_p.write_text(json.dumps({{"sessions": {{"mock": True}}}}), encoding="utf-8")
    sys.exit(0)
if verb == "exec":
    sys.exit(7)
if verb == "stop":
    sys.stderr.write("transient network failure\\n")
    sys.exit(9)
sys.exit(0)
""",
                encoding="utf-8",
            )
            fake_colab_stopfail.chmod(0o755)
            c_stopfail = ComfyTatamiPBRProvider(backend="colab", colab_bin=str(fake_colab_stopfail), colab_gpu="L4", budget=budget)
            stop_warn_msg = ""
            buf_sf = io.StringIO()
            old_stderr = sys.stderr
            sys.stderr = buf_sf
            try:
                try:
                    c_stopfail.generate_pbr_set(img_b, proj / "mat_colab_stopfail", project_root=proj, memory_db_path=work / "empty2.sqlite")
                    raise AssertionError("Failed colab exec+stop should raise ProviderUnavailableError!")
                except ProviderUnavailableError as exc:
                    stop_warn_msg = str(exc)
            finally:
                sys.stderr = old_stderr
            assert "CLEANUP_WARNING" in stop_warn_msg and ".sessions.json" in stop_warn_msg, stop_warn_msg
            assert "CLEANUP_WARNING" in buf_sf.getvalue()
            sf_calls = [json.loads(line) for line in colab_log_stopfail.read_text(encoding="utf-8").splitlines() if line.strip()]
            assert [c["argv"][2] for c in sf_calls] == ["new", "upload", "exec", "stop", "stop"], sf_calls
            assert all((not c["has_gemini"]) and (not c["has_openai"]) for c in sf_calls), sf_calls
            preserved_match = [tok for tok in stop_warn_msg.split() if tok.endswith(".sessions.json")]
            assert preserved_match, stop_warn_msg
            preserved_p = pathlib.Path(preserved_match[0])
            assert preserved_p.is_file()
            assert (preserved_p.stat().st_mode & 0o777) == 0o600
            assert (preserved_p.parent.stat().st_mode & 0o777) == 0o700
            shutil.rmtree(preserved_p.parent, ignore_errors=True)

            # 5b2. P1-D: KeyboardInterrupt during `colab exec` + failing `colab stop` attaches CLEANUP_WARNING via add_note + stderr!
            orig_rsb = pbr_mod.run_subprocess_bounded

            def _sigint_rsb(cmd, **kwargs):
                if len(cmd) >= 4 and cmd[3] == "exec":
                    raise KeyboardInterrupt("simulated user SIGINT")
                return orig_rsb(cmd, **kwargs)

            pbr_mod.run_subprocess_bounded = _sigint_rsb
            buf_ki = io.StringIO()
            old_stderr = sys.stderr
            sys.stderr = buf_ki
            ki_notes: list[str] = []
            try:
                try:
                    c_stopfail.generate_pbr_set(img_b, proj / "mat_colab_sigint", project_root=proj, memory_db_path=work / "empty_ki.sqlite")
                    raise AssertionError("Simulated KeyboardInterrupt did not propagate!")
                except KeyboardInterrupt as ki_exc:
                    ki_notes = list(getattr(ki_exc, "__notes__", []))
            finally:
                sys.stderr = old_stderr
                pbr_mod.run_subprocess_bounded = orig_rsb
            assert any("CLEANUP_WARNING" in n for n in ki_notes), ki_notes
            assert "CLEANUP_WARNING" in buf_ki.getvalue()
            for tok in buf_ki.getvalue().split():
                if tok.endswith(".sessions.json") and pathlib.Path(tok).is_file():
                    shutil.rmtree(pathlib.Path(tok).parent, ignore_errors=True)

            # 5c. Full Colab SUCCESS path: compiles generated run_remote.py, returns real 5-map tar, validates + publishes + indexes!
            colab_log_ok = work / "colab_ok.jsonl"
            tar_fixture_dir = work / "colab_tar_src"
            tar_fixture_dir.mkdir()
            colab_synth = OfflineMockPBRProvider(output_size=32, simulate_source_y="up")
            img_b_bytes = img_b.read_bytes()
            colab_maps, _ = colab_synth._infer_raw_maps(
                img_b, img_b_bytes, hashlib.sha256(img_b_bytes).hexdigest(), "colab_ok", tile_x=True, tile_y=True, timeout_sec=30.0
            )
            for role, data in colab_maps.items():
                (tar_fixture_dir / f"{role}.png").write_bytes(data)

            rel_cfg = pathlib.Path("rel_colab_sessions.json")
            fake_colab_ok = work / "fake_colab_ok.py"
            fake_colab_ok.write_text(
                f"""#!/usr/bin/env python3
import json, os, pathlib, sys, tarfile
rec = {{"argv": sys.argv[1:], "has_gemini": "GEMINI_API_KEY" in os.environ, "has_openai": "OPENAI_API_KEY" in os.environ, "cfg_abs": os.path.isabs(sys.argv[2])}}
with open({str(colab_log_ok)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec) + "\\n")
verb = sys.argv[3]
if verb == "exec":
    script_path = pathlib.Path(sys.argv[sys.argv.index("-f") + 1])
    compile(script_path.read_text(encoding="utf-8"), str(script_path), "exec")
elif verb == "download":
    dst_tar = pathlib.Path(sys.argv[-1])
    src_dir = pathlib.Path({str(tar_fixture_dir)!r})
    with tarfile.open(dst_tar, "w") as tf:
        for p in sorted(src_dir.glob("*.png")):
            tf.add(p, arcname=p.name)
sys.exit(0)
""",
                encoding="utf-8",
            )
            fake_colab_ok.chmod(0o755)
            prev_cwd = os.getcwd()
            os.chdir(work)
            try:
                c_ok = ComfyTatamiPBRProvider(
                    backend="colab",
                    colab_bin=str(fake_colab_ok),
                    colab_gpu="L4",
                    colab_config=rel_cfg,
                    budget=budget,
                )
                assert c_ok.colab_config == work.resolve() / rel_cfg, c_ok.colab_config
                rc_ok = c_ok.generate_pbr_set(
                    img_b, proj / "mat_colab_ok", project_root=proj, memory_db_path=proj / ".colab_ok.sqlite",
                    pack_orm=True, normal_source_y="up", normal_target_y="up",
                )
            finally:
                os.chdir(prev_cwd)
            assert not rc_ok.cache_hit and rc_ok.backend == "colab_cli" and set(rc_ok.maps.keys()) == {"basecolor", "normal", "height", "roughness", "ao", "orm"}
            assert verify_directory_provenance(proj / "mat_colab_ok", project_root=proj, strict_missing=True)["ok"] is True
            ok_calls = [json.loads(line) for line in colab_log_ok.read_text(encoding="utf-8").splitlines() if line.strip()]
            assert [c["argv"][2] for c in ok_calls] == ["new", "upload", "exec", "download", "stop"], ok_calls
            assert all(c["cfg_abs"] and (not c["has_gemini"]) and (not c["has_openai"]) for c in ok_calls), ok_calls

            # 5d. Hostile tar archive (symlink member & ../ path traversal) MUST be rejected!
            for mode in ("symlink", "traversal"):
                fake_colab_badtar = work / f"fake_colab_badtar_{mode}.py"
                fake_colab_badtar.write_text(
                    f"""#!/usr/bin/env python3
import io, pathlib, sys, tarfile
verb = sys.argv[3]
if verb == "download":
    dst_tar = pathlib.Path(sys.argv[-1])
    src_dir = pathlib.Path({str(tar_fixture_dir)!r})
    with tarfile.open(dst_tar, "w") as tf:
        for p in sorted(src_dir.glob("*.png")):
            if {mode!r} == "symlink" and p.name == "normal.png":
                ti = tarfile.TarInfo("normal.png")
                ti.type = tarfile.SYMTYPE
                ti.linkname = "/etc/passwd"
                tf.addfile(ti)
            else:
                tf.add(p, arcname=p.name)
        if {mode!r} == "traversal":
            ti = tarfile.TarInfo("../escape.png")
            data = b"evil"
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
sys.exit(0)
""",
                    encoding="utf-8",
                )
                fake_colab_badtar.chmod(0o755)
                c_badtar = ComfyTatamiPBRProvider(backend="colab", colab_bin=str(fake_colab_badtar), colab_gpu="L4", budget=budget)
                try:
                    c_badtar.generate_pbr_set(
                        img_b, proj / f"mat_colab_badtar_{mode}", project_root=proj, memory_db_path=work / f"empty_bt_{mode}.sqlite"
                    )
                    raise AssertionError(f"Hostile Colab tar ({mode}) was accepted!")
                except AssetValidationError:
                    pass
        finally:
            if prev_gem is None:
                os.environ.pop("GEMINI_API_KEY", None)
            else:
                os.environ["GEMINI_API_KEY"] = prev_gem
            if prev_oai is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = prev_oai
    finally:
        if prev_offline is None:
            os.environ.pop("FLINTWAKE_FORGE_OFFLINE", None)
        else:
            os.environ["FLINTWAKE_FORGE_OFFLINE"] = prev_offline
        httpd.shutdown()
        httpd.server_close()

    # 6. CLI `forge pbr`: offline + `--pack-orm` + cache-hit + `--dry-run --provider comfy_tatami` + fail-closed explicit/bogus!
    env = os.environ.copy()
    env["FLINTWAKE_FORGE_OFFLINE"] = "1"
    cli_out = proj / "cli_pbr"
    r_c1 = subprocess.run(
        [
            sys.executable, "-m", "tools.flintwake.forge", "--json",
            "forge", "pbr", "--input", str(img_a), "--out-dir", str(cli_out),
            "--project-root", str(proj), "--db", str(proj / ".cli_pbr.sqlite"),
            "--pack-orm", "--offline",
        ],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r_c1.returncode == 0, (r_c1.stdout, r_c1.stderr)
    p1 = json.loads(r_c1.stdout)
    assert p1["cache_hit"] is False and p1["license"] == "MIT" and p1["metalness"] is None and len(p1["maps"]) == 6
    r_c2 = subprocess.run(
        [
            sys.executable, "-m", "tools.flintwake.forge", "--json",
            "forge", "pbr", "--input", str(img_a), "--out-dir", str(cli_out),
            "--project-root", str(proj), "--db", str(proj / ".cli_pbr.sqlite"),
            "--pack-orm", "--offline",
        ],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r_c2.returncode == 0 and json.loads(r_c2.stdout)["cache_hit"] is True, (r_c2.stdout, r_c2.stderr)
    r_cdry = subprocess.run(
        [
            sys.executable, "-m", "tools.flintwake.forge", "--json",
            "forge", "pbr", "--input", str(img_a), "--out-dir", str(proj / "cli_pbr_dry"),
            "--project-root", str(proj), "--provider", "comfy_tatami", "--endpoint", "http://127.0.0.1:8188",
            "--offline", "--dry-run",
        ],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r_cdry.returncode == 0, (r_cdry.stdout, r_cdry.stderr)
    pdry = json.loads(r_cdry.stdout)
    assert pdry["provider"] == "comfy_tatami_pbr", pdry
    preview = pdry["workflow_preview"]
    assert preview["99"]["inputs"] == {"image": "granite_albedo.png"} and preview["82"]["inputs"]["format.bit_depth"] == "16-bit", preview
    # Explicit `--provider comfy_tatami --offline` (without `--dry-run`) MUST fail closed (never fall back to mock)!
    r_cblock = subprocess.run(
        [
            sys.executable, "-m", "tools.flintwake.forge", "--json",
            "forge", "pbr", "--input", str(img_a), "--out-dir", str(proj / "cli_pbr_blocked"),
            "--project-root", str(proj), "--provider", "comfy_tatami", "--endpoint", "http://127.0.0.1:8188",
            "--offline",
        ],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r_cblock.returncode == 1 and json.loads(r_cblock.stderr)["error_type"] == "OfflineOnlyError", (r_cblock.returncode, r_cblock.stdout, r_cblock.stderr)
    # Unknown provider MUST exit non-zero!
    r_cbogus = subprocess.run(
        [
            sys.executable, "-m", "tools.flintwake.forge", "--json",
            "forge", "pbr", "--input", str(img_a), "--out-dir", str(proj / "cli_pbr_bogus"),
            "--project-root", str(proj), "--provider", "totally_unknown_pbr", "--offline",
        ],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30,
    )
    assert r_cbogus.returncode == 1 and json.loads(r_cbogus.stderr) == {
        "error": "Unknown PBR provider: 'totally_unknown_pbr'", "error_type": "ValueError", "ok": False,
    }, (r_cbogus.returncode, r_cbogus.stdout, r_cbogus.stderr)
    print("  PASS 3-PBR-TATAMI (offline walls, DX->GL normal flip, faux-16b reject, inverted-Y fail-closed, Godot ORM B=0, transactional rollback, mock HTTP+Colab tar/stop, single-var SQLite dedup, CLI)", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline-only", action="store_true", help="Skip live GPU engine slice (portable CPU CI mode)")
    args = parser.parse_args()

    qa_parent = pathlib.Path("/var/tmp/flintwake-qa")
    qa_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="verify-phase3-", dir=str(qa_parent)) as tmp:
        base_work = pathlib.Path(tmp)
        test_3_hygiene_budget_and_offline_walls(base_work)
        test_3_provenance_and_quarantine(base_work)
        test_3_validators_hardened(base_work)
        test_3_provider_contracts_and_mock_http(base_work)
        test_3_sqlite_memory_hardened(base_work)
        test_3_qa_gate_and_semantic_diff_linter(base_work)
        test_3_pbr_tatami_adapter(base_work)
        slice_dir = test_3_end_to_end_slice_offline_and_live(base_work, live_gpu=not args.offline_only)
        test_3_cli_entrypoint(base_work, slice_dir)

    print("PHASE3_OFFLINE_PASS" if args.offline_only else "PHASE3_ALL_PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
