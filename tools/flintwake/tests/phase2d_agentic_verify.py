#!/usr/bin/env python3
"""Automated Phase 2D Agentic Core verification suite for Flintwake Engine.

Verifies:
  1. Exact MCP schema budget (23/23 tools, <= 3,000/3,000 tokens), exact stock Godot 4.8
     ClassDB API hashes (CORE=3328341454, EDITOR=4127424438), tools_reference.md enum/range
     rendering, stock template_release isolation, and template_release_profile non-editor
     --validate-shaders / non-debug render_inspect checks (explicit skip note if absent).
  2. Headless --validate-shaders [res://path] CLI:
     - Passes on clean shaders across all 6 modes (spatial, canvas_item, particles, sky, fog,
       texture_blit), shared .gdshaderinc includes, and project.godot global uniforms (no main_scene).
     - Skips hidden dirs (.worktrees/), .gdignore dirs (local-data/), and nested project.godot dirs.
     - Catches broken unary '-' on mat3 shader (rc=1, exact file + line on both
       --error-fd shader_validation JSONL and clean stdout JSON summary).
     - Catches 2-level nested #include errors, cyclic #include, diamond shared-header DAG (linear time),
       missing vs unsupported shader_type honest line locations, global uniform mismatches,
       symlink/traversal/newline-split/multiline-quote/non-gdshaderinc/.remap confinement bypasses,
       missing project.godot, empty target, and competing CLI flag conflicts.
  3. MCP Tool #20 replay_tape (Gameplay Time Machine & deterministic .gdtape replay) on RTX 4060:
     - Full loop: bookmark -> record_start -> key+distinct physical_key, action, mouse_motion,
       mouse_button, gamepad connect/axis/button, focus_out/focus_in, window_resize + RigidBody3D
       -> mid-tape bookmark -> capture_frame -> stuck-input -> record_stop -> save .gdtape (0600)
       -> mutate scene -> rewind -> play (natural completion to cursor==duration_steps) ->
       pixel-exact match (FLIP 0.0, identical pixel_sha256, identical RigidBody3D transform) ->
       load .gdtape & different step chunking pixel-exact -> mid-bookmark rewind pixel-exact!
     - Regressions: unconsumed-input bookmark rejection, active-session node_set rejection,
       journal dict aliasing (rw["op"] == "rewind"), unpaused rejection, modifier-key rejection,
       malformed .gdtape suite (missing device OOB, duplicate device, missing version/step,
       out-of-order, duplicate bookmark IDs, inconsistent next_event_index, fixed_fps mismatch).
     - Verifies DisplayServerOffscreen keyboard_get_{label,keycode}_from_physical identity overrides.
  4. MCP Tool #21 render_inspect on RTX 4060 with --gpu-validation=sync (safe + separate render threads):
     - All 13 debug_draw modes on BOTH safe and separate threads, visual diffs + pixel-exact restore,
       consecutive step=0 stale_debug_draw tracking, ScopedRestoreDebugDraw guard on scene_save/snapshot,
       clean SIGTERM shutdown while wireframe is active.
     - Non-zero visible/shadow/canvas/global counters, positive GPU/CPU timings & target-viewport passes,
       profile=false suppression, disabled SubViewport freshness/timing honesty, World3D Environment &
       World3D-scoped Light3D summaries.
     - Affirmative Vulkan syncval verification (vk_validation_layers.sync=true, debug_utils=true,
       explicit 0 errors/shader_errors/dropped_errors/dropped_telemetry/sync hazards).
"""
from __future__ import annotations

import fcntl
import json
import math
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from phase1b_verify import (  # noqa: E402
    FlintwakeMcpClient,
    GPU_LOCK,
    ROOT,
    clean_env,
    find_editor_bin,
    stop_engine,
    wait_for_socket,
)

QA_DIR = pathlib.Path("/var/tmp/flintwake-qa/verify-agentic")
LAYERS = pathlib.Path("/var/tmp/flintwake-vk-layers/usr")
EXPECTED_CORE_HASH = "3328341454"
EXPECTED_EDITOR_HASH = "4127424438"
EXPECTED_TOOL_COUNT = 23
MAX_SCHEMA_TOKENS_TARGET = 3000
HARD_MAX_SCHEMA_TOKENS = 3000


def call_ok(cli: FlintwakeMcpClient, name: str, arguments: dict | None = None) -> dict:
    payload, is_error, _ = cli.call_tool(name, arguments or {})
    assert not is_error, f"MCP tool {name} returned error: {payload}"
    return payload


def call_err(cli: FlintwakeMcpClient, name: str, arguments: dict | None = None) -> dict:
    payload, is_error, _ = cli.call_tool(name, arguments or {})
    assert is_error, f"Expected MCP tool {name}({arguments}) to fail, got ok: {payload}"
    return payload


def layers_env(base: dict[str, str]) -> dict[str, str]:
    env = dict(base)
    if LAYERS.is_dir():
        env["VK_ADD_LAYER_PATH"] = str(LAYERS / "share/vulkan/explicit_layer.d")
        env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, [str(LAYERS / "lib"), env.get("LD_LIBRARY_PATH")]))
    return env


def run_with_error_fd(
    cmd: list[str],
    env: dict[str, str],
    cwd: pathlib.Path | None = None,
    timeout: float = 30.0,
) -> tuple[subprocess.CompletedProcess[str], list[dict]]:
    # Use a TemporaryFile (never a blocking pipe read before communicate) so bounded timeout always holds.
    with tempfile.TemporaryFile(mode="w+b") as evf:
        fd = evf.fileno()
        os.set_inheritable(fd, True)
        full_cmd = [*cmd, f"--error-fd={fd}"]
        res = subprocess.run(
            full_cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            pass_fds=(fd,),
            timeout=timeout,
        )
        evf.seek(0)
        raw_ev = evf.read().decode("utf-8", errors="replace")
        recs = [json.loads(line) for line in raw_ev.splitlines() if line.strip()]
        return res, recs


def assert_clean_syncval_log(ev_path: pathlib.Path, label: str) -> list[dict]:
    recs = [json.loads(line) for line in ev_path.read_text().splitlines() if line.strip()]
    assert recs, f"{label}: empty --error-fd JSONL log"

    # Affirmative proof that Vulkan validation + synchronization validation + debug_utils were active.
    vk_layer_recs = [r for r in recs if r.get("type") == "vk_validation_layers"]
    assert vk_layer_recs, f"{label}: missing affirmative vk_validation_layers telemetry record"
    assert any(r.get("sync") is True and r.get("debug_utils") is True for r in vk_layer_recs), (
        f"{label}: vk_validation_layers did not confirm sync=true & debug_utils=true: {vk_layer_recs}"
    )

    summaries = [r for r in recs if r.get("type") == "run_summary"]
    assert len(summaries) == 1 and recs[-1].get("type") == "run_summary", f"{label}: expected single terminal run_summary (got {summaries})"
    summary = summaries[0]
    assert summary.get("clean_shutdown") is True, f"{label}: unclean shutdown {summary}"
    assert summary.get("exit_code") == 0, f"{label}: non-zero summary exit_code {summary}"
    # Require explicit zero counters (never default missing keys to 0).
    for key in ("errors", "shader_errors", "dropped_errors", "dropped_telemetry"):
        assert key in summary and summary[key] == 0, f"{label}: expected {key}==0 in run_summary, got {summary}"

    hazards = [r for r in recs if r.get("is_sync_hazard") is True]
    assert not hazards, f"{label}: structured sync hazards detected: {hazards[:5]}"

    err_recs = [r for r in recs if r.get("level") == "error" or r.get("severity") == "error"]
    assert not err_recs, f"{label}: error-level telemetry records present: {err_recs[:5]}"

    bad_vk = [
        r for r in recs
        if any(tok in json.dumps(r) for tok in ("SYNC-HAZARD", "VUID-", "VALIDATION ERROR"))
        and r.get("level") in ("error", "warning")
    ]
    assert not bad_vk, f"{label}: Vulkan validation errors/hazards: {bad_vk[:5]}"
    return recs


def find_release_bins() -> tuple[pathlib.Path | None, pathlib.Path | None]:
    bin_dir = ROOT / "bin"
    stock_rel = None
    profile_rel = None
    if bin_dir.is_dir():
        for p in sorted(bin_dir.glob("godot.linuxbsd.template_release*")):
            if not p.is_file() or not os.access(p, os.X_OK):
                continue
            if p.suffix in (".debugsymbols", ".dwp"):
                continue
            if "profile" in p.name:
                if profile_rel is None:
                    profile_rel = p
            else:
                if stock_rel is None:
                    stock_rel = p
    return stock_rel, profile_rel


# ---------------------------------------------------------------------------
# 1. Schema budget, ClassDB hash lock, and stock template_release isolation
# ---------------------------------------------------------------------------
def test_schema_and_classdb_budget(bin_path: pathlib.Path) -> None:
    print("[2D-SCHEMA] verifying 23/23 MCP tools, <=3000/3000 tokens, exact ClassDB hashes, and release isolation...")
    env = clean_env()
    r = subprocess.run([str(bin_path), "--quiet", "--dump-mcp-schema"], env=env, capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, f"--dump-mcp-schema failed: {r.stderr}"
    raw = r.stdout.strip()
    data = json.loads(raw)
    tools = data["tools"]
    byte_len = len(raw.encode("utf-8"))
    est_tokens = math.ceil(byte_len / 3.5)

    assert len(tools) == EXPECTED_TOOL_COUNT, f"Expected {EXPECTED_TOOL_COUNT} tools, got {len(tools)}"
    assert len(tools) <= 23, f"Exceeded 23-tool cap: {len(tools)}"
    assert est_tokens <= MAX_SCHEMA_TOKENS_TARGET, f"Schema tokens {est_tokens} > target {MAX_SCHEMA_TOKENS_TARGET} ({byte_len} B)"
    assert est_tokens <= HARD_MAX_SCHEMA_TOKENS, f"Schema tokens {est_tokens} > hard cap {HARD_MAX_SCHEMA_TOKENS}"

    by_name = {t["name"]: t for t in tools}
    assert "replay_tape" in by_name and "render_inspect" in by_name and "orbit_sweep" in by_name and "asset_reload" in by_name
    assert by_name["replay_tape"]["inputSchema"].get("additionalProperties") is False
    assert by_name["render_inspect"]["inputSchema"].get("additionalProperties") is False
    assert by_name["replay_tape"]["inputSchema"]["properties"]["from_step"].get("maximum") == 10000000
    assert set(by_name["input_inject"]["inputSchema"]["properties"]["kind"]["enum"]) == {
        "key", "action", "mouse_button", "mouse_motion", "focus_in", "focus_out", "window_resize", "gamepad",
    }
    assert set(by_name["replay_tape"]["inputSchema"]["properties"]["op"]["enum"]) == {
        "record_start", "record_stop", "save", "load", "play", "play_stop", "status", "bookmark", "rewind",
    }
    assert set(by_name["render_inspect"]["inputSchema"]["properties"]["debug_draw"]["enum"]) == {
        "disabled", "unshaded", "lighting", "overdraw", "wireframe", "normal_buffer",
        "motion_vectors", "internal_buffer", "decal_atlas", "cluster_omni_lights",
        "cluster_spot_lights", "voxel_gi_albedo", "voxel_gi_lighting",
    }

    with tempfile.TemporaryDirectory(prefix="fw_2d_skills_") as tmp:
        r_sk = subprocess.run([str(bin_path), "--quiet", "--dump-skills", tmp], cwd=tmp, env=env, capture_output=True, text=True, timeout=20)
        assert r_sk.returncode == 0, f"--dump-skills failed: {r_sk.stderr}"
        summary = json.loads((pathlib.Path(tmp) / "classdb_summary.json").read_text())
        assert summary["core_api_hash"] == EXPECTED_CORE_HASH, f"CORE hash drifted: {summary['core_api_hash']}"
        assert summary["editor_api_hash"] == EXPECTED_EDITOR_HASH, f"EDITOR hash drifted: {summary['editor_api_hash']}"
        assert summary["mcp_tool_count"] == EXPECTED_TOOL_COUNT
        assert summary["mcp_schema_est_tokens"] == est_tokens
        skill_md = (pathlib.Path(tmp) / "SKILL.md").read_text()
        assert "--validate-shaders" in skill_md and "replay_tape" in skill_md and "render_inspect" in skill_md
        tools_md = (pathlib.Path(tmp) / "tools_reference.md").read_text()
        assert "enum:" in tools_md and "range `0..60`" in tools_md and "range `0..10000000`" in tools_md

    allow_missing_rel = os.environ.get("FLINTWAKE_ALLOW_MISSING_RELEASE_BINS") == "1"
    stock_rel, profile_rel = find_release_bins()
    if stock_rel is not None:
        r_rel = subprocess.run([str(stock_rel), "--validate-shaders"], env=env, capture_output=True, text=True, timeout=15)
        assert r_rel.returncode != 0 and "module_agent_bridge_enabled=yes" in (r_rel.stdout + r_rel.stderr), (
            f"Stock template_release must reject --validate-shaders cleanly: rc={r_rel.returncode} out={r_rel.stdout} err={r_rel.stderr}"
        )
        print(f"  OK stock template_release isolated: {stock_rel.name}")
    elif allow_missing_rel:
        print("  [SKIP] stock template_release binary missing (FLINTWAKE_ALLOW_MISSING_RELEASE_BINS=1)")
    else:
        raise AssertionError("Missing stock template_release binary in bin/ (set FLINTWAKE_ALLOW_MISSING_RELEASE_BINS=1 to skip)")

    if profile_rel is not None:
        print(f"  OK found template_release_profile: {profile_rel.name} (will verify non-editor shader validation)")
    elif allow_missing_rel:
        print("  [SKIP] template_release_profile binary missing (FLINTWAKE_ALLOW_MISSING_RELEASE_BINS=1)")
    else:
        raise AssertionError("Missing template_release_profile binary in bin/ (set FLINTWAKE_ALLOW_MISSING_RELEASE_BINS=1 to skip)")

    print(
        f"  PASS 2D-SCHEMA ({len(tools)}/23 tools, ~{est_tokens}/3000 tokens, {byte_len} B, "
        f"CORE={EXPECTED_CORE_HASH}, EDITOR={EXPECTED_EDITOR_HASH})"
    )


# ---------------------------------------------------------------------------
# 2. Headless --validate-shaders CLI
# ---------------------------------------------------------------------------
def make_shader_validation_project(proj_dir: pathlib.Path) -> None:
    if proj_dir.exists():
        shutil.rmtree(proj_dir)
    (proj_dir / "shaders").mkdir(parents=True)
    # Intentionally omit run/main_scene to prove --validate-shaders works on libraries/projects without a main scene.
    (proj_dir / "project.godot").write_text(
        'config_version=5\n\n'
        '[application]\nconfig/name="FlintwakeShaderVal"\n\n'
        '[shader_globals]\n'
        'global_tint={\n"type": "color",\n"value": Color(0.2, 0.6, 0.9, 1)\n}\n'
    )
    (proj_dir / "shaders" / "common.gdshaderinc").write_text(
        "vec3 tint_albedo(vec3 base_col, vec4 tint) {\n"
        "\treturn mix(base_col, tint.rgb, 0.25);\n"
        "}\n"
    )
    (proj_dir / "shaders" / "clean_spatial.gdshader").write_text(
        'shader_type spatial;\n'
        '#include "common.gdshaderinc"\n'
        'global uniform vec4 global_tint : source_color;\n'
        'void fragment() {\n'
        '\tALBEDO = tint_albedo(vec3(0.5, 0.4, 0.3), global_tint);\n'
        '}\n'
    )
    (proj_dir / "shaders" / "clean_canvas.gdshader").write_text(
        "shader_type canvas_item;\n"
        "void fragment() {\n"
        "\tCOLOR = vec4(UV.x, UV.y, 0.5, 1.0);\n"
        "}\n"
    )
    (proj_dir / "shaders" / "clean_particles.gdshader").write_text(
        "shader_type particles;\n"
        "void start() {\n"
        "\tVELOCITY = vec3(0.0, 1.0, 0.0);\n"
        "}\n"
    )
    (proj_dir / "shaders" / "clean_sky.gdshader").write_text(
        "shader_type sky;\n"
        "void sky() {\n"
        "\tCOLOR = vec3(0.2, 0.4, 0.8);\n"
        "}\n"
    )
    (proj_dir / "shaders" / "clean_fog.gdshader").write_text(
        "shader_type fog;\n"
        "void fog() {\n"
        "\tDENSITY = 0.05;\n"
        "\tALBEDO = vec3(0.6);\n"
        "}\n"
    )
    (proj_dir / "shaders" / "clean_blit.gdshader").write_text(
        "shader_type texture_blit;\n"
        "void blit() {\n"
        "\tCOLOR0 = vec4(UV, 0.0, 1.0);\n"
        "}\n"
    )

    # Ignored trees matching EditorFileSystem rules (broken shaders here MUST NOT fail a whole-project scan!):
    (proj_dir / ".worktrees" / "wip").mkdir(parents=True)
    (proj_dir / ".worktrees" / "wip" / "broken_wip.gdshader").write_text("NOT VALID SHADER\n")
    (proj_dir / "local-data").mkdir(parents=True)
    (proj_dir / "local-data" / ".gdignore").write_text("")
    (proj_dir / "local-data" / "broken_scratch.gdshader").write_text("NOT VALID SHADER\n")
    (proj_dir / "nested_subproj").mkdir(parents=True)
    (proj_dir / "nested_subproj" / "project.godot").write_text('config_version=5\n')
    (proj_dir / "nested_subproj" / "broken_sub.gdshader").write_text("NOT VALID SHADER\n")


def test_validate_shaders_cli(bin_path: pathlib.Path) -> None:
    print("[2D-SHADERS] verifying --validate-shaders headless CLI (all 6 modes, mat3, nested/cyclic/DAG includes, confinement, skips)...")
    env = clean_env()
    proj = QA_DIR / "shader_proj"
    make_shader_validation_project(proj)

    # 1) Clean full project scan (no --quiet passed: stdout MUST still be pure non-empty single-line JSON!).
    res, recs = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders"], env)
    assert res.returncode == 0, f"Clean shader scan failed rc={res.returncode}\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}"
    assert res.stdout.strip(), f"Expected non-empty JSON summary on stdout (got empty; stderr={res.stderr})"
    summary = json.loads(res.stdout.strip())
    assert summary["ok"] is True and summary["scanned"] == 6 and summary["passed"] == 6 and summary["failed"] == 0, summary
    assert summary["skipped_dirs"] >= 3, f"Expected .worktrees + .gdignore + nested project.godot skipped: {summary}"
    assert "project_rendering_method" in summary, summary
    sv_recs = [r for r in recs if r.get("type") == "shader_validation"]
    assert len(sv_recs) == 6 and all(r.get("ok") is True for r in sv_recs), sv_recs
    assert recs[-1].get("type") == "run_summary" and recs[-1].get("exit_code") == 0, recs[-1]

    # 2) Argument ordering: --validate-shaders followed immediately by --path (must not swallow --path!).
    res_ord, _ = run_with_error_fd([str(bin_path), "--validate-shaders", "--path", str(proj)], env)
    assert res_ord.returncode == 0, f"Adjacent-flag order failed: {res_ord.stdout} {res_ord.stderr}"
    assert json.loads(res_ord.stdout.strip())["scanned"] == 6

    # 3) Shader regression: unary '-' on mat3!
    bad_mat3 = proj / "shaders" / "broken_mat3.gdshader"
    bad_mat3.write_text(
        "shader_type spatial;\n"
        "void fragment() {\n"
        "\tmat3 m = mat3(1.0);\n"
        "\tmat3 neg = -m;\n"
        "\tALBEDO = neg[0];\n"
        "}\n"
    )
    res_bad, recs_bad = run_with_error_fd(
        [str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/broken_mat3.gdshader"],
        env,
    )
    assert res_bad.returncode == 1, f"Expected rc=1 on broken mat3 shader, got {res_bad.returncode}"
    sum_bad = json.loads(res_bad.stdout.strip())
    assert sum_bad["ok"] is False and sum_bad["scanned"] == 1 and sum_bad["failed"] == 1, sum_bad
    fail_item = sum_bad["failures"][0]
    assert fail_item["file"] == "res://shaders/broken_mat3.gdshader", fail_item
    assert fail_item["line"] == 4 and fail_item["location_available"] is True, fail_item
    assert fail_item["stage"] == "compile", fail_item
    sv_bad = [r for r in recs_bad if r.get("type") == "shader_validation"]
    assert len(sv_bad) == 1 and sv_bad[0]["ok"] is False and sv_bad[0]["line"] == 4, sv_bad
    assert sv_bad[0]["file"] == "res://shaders/broken_mat3.gdshader", sv_bad
    assert recs_bad[-1].get("type") == "run_summary" and recs_bad[-1].get("exit_code") == 1, recs_bad[-1]
    bad_mat3.unlink()

    # 4) Global uniform type mismatch (explicit post-compile validation).
    bad_glob = proj / "shaders" / "bad_global.gdshader"
    bad_glob.write_text(
        "shader_type spatial;\n"
        "global uniform float global_tint;\n"
        "void fragment() {\n"
        "\tALBEDO = vec3(global_tint);\n"
        "}\n"
    )
    res_g, recs_g = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders", "res://shaders/bad_global.gdshader"], env)
    assert res_g.returncode == 1, f"Expected rc=1 on global uniform type mismatch: {res_g.stdout}"
    sum_g = json.loads(res_g.stdout.strip())
    assert sum_g["failures"][0]["stage"] == "global_uniform", sum_g
    sv_g = [r for r in recs_g if r.get("type") == "shader_validation"]
    assert sv_g and sv_g[0]["stage"] == "global_uniform", sv_g
    bad_glob.unlink()

    # 5) Missing shader_type (honest line=null, location_available=false) vs unsupported shader_type (exact line=2).
    bad_type = proj / "shaders" / "no_type.gdshader"
    bad_type.write_text("void fragment() { ALBEDO = vec3(1.0); }\n")
    res_t, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/no_type.gdshader"], env)
    assert res_t.returncode == 1
    ft = json.loads(res_t.stdout.strip())["failures"][0]
    assert ft["stage"] == "shader_type" and ft["line"] is None and ft["location_available"] is False, ft
    bad_type.unlink()

    unsup_type = proj / "shaders" / "bad_type.gdshader"
    unsup_type.write_text("#if 0\nshader_type bogus_inactive;\n#endif\nshader_type bogus_mode;\nvoid fragment() {}\n")
    res_ut, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/bad_type.gdshader"], env)
    assert res_ut.returncode == 1
    fut = json.loads(res_ut.stdout.strip())["failures"][0]
    assert fut["stage"] == "shader_type" and fut["line"] == 4 and fut["location_available"] is True, fut
    unsup_type.unlink()

    # Inactive #if 0 branch containing missing confined .gdshaderinc defers to ShaderPreprocessor (passes),
    # while non-.gdshaderinc include inside #if 0 is unconditionally rejected fail-closed!
    inactive_inc = proj / "shaders" / "inactive_inc.gdshader"
    inactive_inc.write_text('shader_type spatial;\n#if 0\n#include "missing_unused.gdshaderinc"\n#endif\nvoid fragment() { ALBEDO = vec3(1.0); }\n')
    res_inact, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/inactive_inc.gdshader"], env)
    assert res_inact.returncode == 0 and json.loads(res_inact.stdout.strip())["ok"] is True, res_inact.stdout
    inactive_inc.unlink()

    inactive_tres = proj / "shaders" / "inactive_tres.gdshader"
    inactive_tres.write_text('shader_type spatial;\n#if 0\n#include "unused.tres"\n#endif\nvoid fragment() { ALBEDO = vec3(1.0); }\n')
    res_inact_t, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/inactive_tres.gdshader"], env)
    assert res_inact_t.returncode == 1 and json.loads(res_inact_t.stdout.strip())["failures"][0]["stage"] == "include_confinement", res_inact_t.stdout
    inactive_tres.unlink()

    # 6) 2-level nested #include error reports exact leaf file + line + root_line on BOTH stdout & --error-fd!
    lvl2 = proj / "shaders" / "lvl2.gdshaderinc"
    lvl2.write_text("vec3 h1() { return vec3(1.0); }\nvec3 h2() { return vec3(0.5); }\nvec3 broken_fn() { return nope_var; }\n")
    lvl1 = proj / "shaders" / "lvl1.gdshaderinc"
    lvl1.write_text('#include "lvl2.gdshaderinc"\nvec3 call_lvl2() { return broken_fn(); }\n')
    inc_root = proj / "shaders" / "uses_nested_inc.gdshader"
    inc_root.write_text('shader_type spatial;\n#include "lvl1.gdshaderinc"\nvoid fragment() { ALBEDO = call_lvl2(); }\n')
    res_i, recs_i = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/uses_nested_inc.gdshader"], env)
    assert res_i.returncode == 1
    fi = json.loads(res_i.stdout.strip())["failures"][0]
    assert fi["file"] == "res://shaders/lvl2.gdshaderinc" and fi["line"] == 3 and fi.get("root_line") == 2, fi
    sv_i = [r for r in recs_i if r.get("type") == "shader_validation"]
    assert len(sv_i) == 1 and sv_i[0]["file"] == "res://shaders/lvl2.gdshaderinc" and sv_i[0]["line"] == 3 and sv_i[0].get("root_line") == 2, sv_i
    lvl2.unlink()
    lvl1.unlink()
    inc_root.unlink()

    # 7) Cyclic #include fails cleanly without hanging.
    cyc_a = proj / "shaders" / "cyc_a.gdshaderinc"
    cyc_b = proj / "shaders" / "cyc_b.gdshaderinc"
    cyc_root = proj / "shaders" / "uses_cyc.gdshader"
    cyc_a.write_text('#include "cyc_b.gdshaderinc"\n')
    cyc_b.write_text('#include "cyc_a.gdshaderinc"\n')
    cyc_root.write_text('shader_type spatial;\n#include "cyc_a.gdshaderinc"\nvoid fragment() {}\n')
    res_cyc, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/uses_cyc.gdshader"], env, timeout=15.0)
    assert res_cyc.returncode == 1
    assert json.loads(res_cyc.stdout.strip())["failures"][0]["stage"] == "preprocess"
    cyc_a.unlink()
    cyc_b.unlink()
    cyc_root.unlink()

    # 8) Shared-header diamond DAG (depth 20 => 2^20 paths without memoization) MUST finish fast in linear time!
    dag_dir = proj / "shaders" / "dag"
    dag_dir.mkdir(parents=True)
    (dag_dir / "d0.gdshaderinc").write_text("float dag_base() { return 0.5; }\n")
    for lvl in range(1, 21):
        (dag_dir / f"d{lvl}.gdshaderinc").write_text(
            f'#include "d{lvl - 1}.gdshaderinc"\n#include "d{lvl - 1}.gdshaderinc"\nfloat dag_f{lvl}() {{ return dag_base(); }}\n'
        )
    dag_root = dag_dir / "dag_root.gdshader"
    dag_root.write_text('shader_type spatial;\n#include "d20.gdshaderinc"\nvoid fragment() { ALBEDO = vec3(dag_f20()); }\n')
    t0 = time.monotonic()
    res_dag, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/dag/dag_root.gdshader"], env, timeout=15.0)
    dag_dt = time.monotonic() - t0
    assert res_dag.returncode == 0, f"Diamond DAG failed: {res_dag.stdout} {res_dag.stderr}"
    assert dag_dt < 10.0, f"Diamond DAG took too long ({dag_dt:.2f}s) — possible exponential traversal!"
    shutil.rmtree(dag_dir)

    # 9) #include confinement bypass regressions (newline-split, multiline-string comment trick, non-.gdshaderinc, .remap, real symlink!).
    with tempfile.NamedTemporaryFile("w", suffix=".gdshaderinc", delete=False) as ext_f:
        ext_f.write("vec3 leaked() { return vec3(1.0); }\n")
        ext_path = pathlib.Path(ext_f.name)
    try:
        # 9a) Real symlink escape as direct target AND as #include target AND skipped in dir scan.
        sym_sh = proj / "shaders" / "sym_escape.gdshader"
        sym_sh.symlink_to(ext_path)
        res_sym_dir, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders"], env)
        assert res_sym_dir.returncode == 0 and json.loads(res_sym_dir.stdout.strip())["skipped_symlinks"] >= 1
        res_sym_direct, recs_sym = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/sym_escape.gdshader"], env)
        assert res_sym_direct.returncode == 1
        assert json.loads(res_sym_direct.stdout.strip())["failures"][0]["stage"] == "target"
        assert any(r.get("type") == "shader_validation" and r.get("stage") == "target" for r in recs_sym)
        sym_sh.unlink()

        sym_inc = proj / "shaders" / "sym_inc.gdshaderinc"
        sym_inc.symlink_to(ext_path)
        uses_sym = proj / "shaders" / "uses_sym.gdshader"
        uses_sym.write_text('shader_type spatial;\n#include "sym_inc.gdshaderinc"\nvoid fragment() {}\n')
        res_si, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/uses_sym.gdshader"], env)
        assert res_si.returncode == 1
        assert json.loads(res_si.stdout.strip())["failures"][0]["stage"] == "include_confinement"
        sym_inc.unlink()
        uses_sym.unlink()

        # 9b) Newline-split #include bypass.
        nl_bypass = proj / "shaders" / "nl_bypass.gdshader"
        nl_bypass.write_text(f'shader_type spatial;\n#include\n"{ext_path}"\nvoid fragment() {{}}\n')
        res_nl, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/nl_bypass.gdshader"], env)
        assert res_nl.returncode == 1 and json.loads(res_nl.stdout.strip())["failures"][0]["stage"] == "include_confinement"
        nl_bypass.unlink()

        # 9c) Multiline-quote comment bypass (#define Q " /* #include "..." */).
        mq_bypass = proj / "shaders" / "mq_bypass.gdshader"
        mq_bypass.write_text(f'shader_type spatial;\n#define Q "\n/*\n#include "{ext_path}"\n*/\nvoid fragment() {{}}\n')
        res_mq, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/mq_bypass.gdshader"], env)
        assert res_mq.returncode == 1 and json.loads(res_mq.stdout.strip())["failures"][0]["stage"] == "include_confinement"
        mq_bypass.unlink()

        # 9d) Non-.gdshaderinc (.tres), .remap, backslash-newline, trailing-space continuation, and translation-remap bypasses!
        tres_bypass = proj / "shaders" / "tres_bypass.gdshader"
        tres_bypass.write_text('shader_type spatial;\n#include "evil.tres"\nvoid fragment() {}\n')
        res_tr, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/tres_bypass.gdshader"], env)
        assert res_tr.returncode == 1 and json.loads(res_tr.stdout.strip())["failures"][0]["stage"] == "include_confinement"
        tres_bypass.unlink()

        bs_bypass = proj / "shaders" / "bs_bypass.gdshader"
        bs_bypass.write_text(f'shader_type spatial;\\\n#include "{ext_path}"\nvoid fragment() {{}}\n')
        res_bs, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/bs_bypass.gdshader"], env)
        assert res_bs.returncode == 1 and json.loads(res_bs.stdout.strip())["failures"][0]["stage"] == "include_confinement", res_bs.stdout
        bs_bypass.unlink()

        sp_bypass = proj / "shaders" / "sp_bypass.gdshader"
        sp_bypass.write_text(f'shader_type spatial;\n#define X \\ \n#include "{ext_path}"\nvoid fragment() {{}}\n')
        res_sp, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/sp_bypass.gdshader"], env)
        assert res_sp.returncode == 1 and json.loads(res_sp.stdout.strip())["failures"][0]["stage"] == "include_confinement", res_sp.stdout
        sp_bypass.unlink()

        remap_file = proj / "shaders" / "remapped.gdshaderinc.remap"
        remap_file.write_text(f'[remap]\npath="{ext_path}"\n')
        remap_sh = proj / "shaders" / "uses_remap.gdshader"
        remap_sh.write_text('shader_type spatial;\n#include "remapped.gdshaderinc"\nvoid fragment() {}\n')
        res_rm, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/uses_remap.gdshader"], env)
        assert res_rm.returncode == 1 and json.loads(res_rm.stdout.strip())["failures"][0]["stage"] == "include_confinement"
        remap_file.unlink()
        remap_sh.unlink()

        # 9e) Translation-remap bypass attempt (must NOT redirect clean_spatial's common.gdshaderinc to ext_path!).
        tr_proj = QA_DIR / "shader_tr_remap_proj"
        if tr_proj.exists():
            shutil.rmtree(tr_proj)
        (tr_proj / "shaders").mkdir(parents=True)
        (tr_proj / "project.godot").write_text(
            'config_version=5\n\n'
            '[application]\nconfig/name="FlintwakeTrRemap"\n\n'
            '[internationalization]\n'
            'locale/test="en"\n'
            f'locale/translation_remaps={{"res://shaders/inc.gdshaderinc": PackedStringArray("{ext_path}:en")}}\n'
        )
        (tr_proj / "shaders" / "inc.gdshaderinc").write_text("vec3 safe_fn() { return vec3(0.2); }\n")
        # Calls leaked() which ONLY exists in ext_path — if translation remaps were cleared, compilation MUST fail!
        (tr_proj / "shaders" / "probe.gdshader").write_text(
            'shader_type spatial;\n#include "inc.gdshaderinc"\nvoid fragment() { ALBEDO = leaked(); }\n'
        )
        res_trm, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(tr_proj), "--validate-shaders=res://shaders/probe.gdshader"], env)
        assert res_trm.returncode == 1, f"Translation remap leaked outside include! {res_trm.stdout}"
        shutil.rmtree(tr_proj)

        # 9f-9p) v4+v5+v6 #include confinement bypass regressions: embedded newline in quotes (direct & crossed-#),
        # U+FFFF completion cursor inside directive name, drive-style X:/ path with symlink, #define false 1,
        # mid-line #endif, bare #include inside #if 0, EOF unclosed quotes (direct & crossed-#),
        # leading whitespace in #include path, and O(n) linear-time DoS guards!
        drive_sym = proj / "a:"
        if drive_sym.exists() or drive_sym.is_symlink():
            drive_sym.unlink()
        drive_sym.symlink_to("/")
        lead_space_inc = proj / "shaders" / " inc.gdshaderinc"
        lead_space_inc.write_text(f'#include "{ext_path}"\n')
        try:
            v6_bypasses = {
                "nl_in_quote.gdshader": 'shader_type spatial;\n#include "/tmp/a\n/../outside.gdshaderinc"\nvoid fragment() {}\n',
                "crossed_nl_in_quote.gdshader": 'shader_type spatial;\n#include #"/tmp/a\n/../evil.tres"\nvoid fragment() {}\n',
                "cursor_u_ffff.gdshader": f'shader_type spatial;\n#inc\ufffflude "{ext_path}"\nvoid fragment() {{}}\n',
                "drive_style_path.gdshader": f'shader_type spatial;\n#include "a:{ext_path}"\nvoid fragment() {{}}\n',
                "redef_false.gdshader": f'shader_type spatial;\n#define false 1\n#if false\n#include "{ext_path}"\n#endif\nvoid fragment() {{}}\n',
                "midline_endif.gdshader": f'shader_type spatial;\n#if 0\nx #endif\n#include "{ext_path}"\nvoid fragment() {{}}\n',
                "bare_inc_if0.gdshader": f'shader_type spatial;\n#if 0\n#include\n#endif\n#include "{ext_path}"\nvoid fragment() {{}}\n',
                "eof_unclosed.gdshader": 'shader_type spatial;\nvoid fragment() {}\n#include "/tmp/evil.tres',
                "eof_crossed_unclosed.gdshader": 'shader_type spatial;\nvoid fragment() {}\n#include #"/tmp/evil.tres',
                "leading_space_inc.gdshader": 'shader_type spatial;\n#include " inc.gdshaderinc"\nvoid fragment() {}\n',
            }
            for bname, bsrc in v6_bypasses.items():
                bp = proj / "shaders" / bname
                bp.write_text(bsrc, encoding="utf-8")
                res_b, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), f"--validate-shaders=res://shaders/{bname}"], env)
                assert res_b.returncode == 1 and json.loads(res_b.stdout.strip())["failures"][0]["stage"] == "include_confinement", f"{bname}: {res_b.stdout}"
                bp.unlink()

            # 9m) O(n) linear-time pre-scan stress guards: 50,000 bare '#include\n' lines + trailing confined/unconfined quote!
            dos_sh = proj / "shaders" / "bare_inc_dos.gdshader"
            dos_sh.write_text("shader_type spatial;\n" + ("#include\n" * 50000) + '#include "common.gdshaderinc"\nvoid fragment() {}\n')
            t_dos = time.monotonic()
            res_dos, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/bare_inc_dos.gdshader"], env, timeout=15.0)
            dos_dt = time.monotonic() - t_dos
            assert res_dos.returncode == 0 and dos_dt < 10.0, f"Bare #include DoS (confined) failed/slow ({dos_dt:.2f}s): {res_dos.stdout}"
            dos_sh.unlink()

            dos_bad = proj / "shaders" / "bare_inc_dos_bad.gdshader"
            dos_bad.write_text("shader_type spatial;\n" + ("#include\n" * 50000) + f'#include "{ext_path}"\nvoid fragment() {{}}\n')
            t_dos2 = time.monotonic()
            res_dos2, _ = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/bare_inc_dos_bad.gdshader"], env, timeout=15.0)
            dos_dt2 = time.monotonic() - t_dos2
            assert res_dos2.returncode == 1 and json.loads(res_dos2.stdout.strip())["failures"][0]["stage"] == "include_confinement" and dos_dt2 < 10.0, (
                f"Bare #include DoS (unconfined) failed/slow ({dos_dt2:.2f}s): {res_dos2.stdout}"
            )
            dos_bad.unlink()
        finally:
            drive_sym.unlink(missing_ok=True)
            lead_space_inc.unlink(missing_ok=True)
    finally:
        ext_path.unlink(missing_ok=True)

    # 10) Path traversal, empty target (both = and positional ""), missing project.godot, and CLI conflicts — ALL emit structured JSON + --error-fd!
    res_trav, recs_trav = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders=res://../etc"], env)
    assert res_trav.returncode == 1 and json.loads(res_trav.stdout.strip())["failures"][0]["stage"] == "target"
    assert any(r.get("type") == "shader_validation" and r.get("ok") is False for r in recs_trav)

    for empty_cmd in (
        [str(bin_path), "--headless", "--path", str(proj), "--validate-shaders="],
        [str(bin_path), "--headless", "--path", str(proj), "--validate-shaders", ""],
    ):
        res_empty, recs_empty = run_with_error_fd(empty_cmd, env)
        assert res_empty.returncode != 0 and json.loads(res_empty.stdout.strip())["ok"] is False, (empty_cmd, res_empty.stdout)
        assert any(r.get("type") == "shader_validation" and r.get("ok") is False for r in recs_empty)

    for conflict_args in (
        ["--editor"],
        ["--check-only"],
        ["--script", "res://noop.gd"],
        ["--test-dotnet", str(proj / "fake.dll")],
        ["--audio-out", str(QA_DIR / "conflict.wav")],
        ["--dump-mcp-schema"],
    ):
        res_conf, recs_conf = run_with_error_fd([str(bin_path), "--headless", "--path", str(proj), "--validate-shaders", *conflict_args], env)
        assert res_conf.returncode != 0, f"Conflict {conflict_args} must fail"
        assert json.loads(res_conf.stdout.strip())["ok"] is False, f"Conflict {conflict_args} must emit JSON summary: {res_conf.stdout}"
        assert any(r.get("type") == "shader_validation" and r.get("ok") is False for r in recs_conf)

    with tempfile.TemporaryDirectory(prefix="fw_noproj_") as noproj:
        res_np, recs_np = run_with_error_fd([str(bin_path), "--headless", "--path", noproj, "--validate-shaders"], env)
        assert res_np.returncode != 0, "Expected fail-closed when project.godot is missing"
        assert json.loads(res_np.stdout.strip())["ok"] is False, res_np.stdout
        assert any(r.get("type") == "shader_validation" and r.get("ok") is False for r in recs_np)

    # 11) If template_release_profile exists, exercise non-TOOLS_ENABLED shader validation path!
    _, profile_rel = find_release_bins()
    if profile_rel is not None:
        res_pr, _ = run_with_error_fd([str(profile_rel), "--headless", "--path", str(proj), "--validate-shaders"], env)
        assert res_pr.returncode == 0 and json.loads(res_pr.stdout.strip())["passed"] == 6, res_pr.stdout
        bad_pr = proj / "shaders" / "broken_prof.gdshader"
        bad_pr.write_text("shader_type spatial;\nvoid fragment() { ALBEDO = nope_symbol; }\n")
        try:
            res_pr_bad, _ = run_with_error_fd([str(profile_rel), "--headless", "--path", str(proj), "--validate-shaders=res://shaders/broken_prof.gdshader"], env)
            assert res_pr_bad.returncode == 1 and json.loads(res_pr_bad.stdout.strip())["failed"] == 1
        finally:
            bad_pr.unlink(missing_ok=True)
        print(f"  OK template_release_profile non-TOOLS_ENABLED shader validation verified ({profile_rel.name})")

    print(
        f"  PASS 2D-SHADERS (6/6 modes, skips>=3, mat3 line=4, 2-lvl include, cycle, 20-lvl DAG in {dag_dt:.2f}s, "
        f"confinement bypasses & CLI conflicts blocked)"
    )


# ---------------------------------------------------------------------------
# 3. MCP Tool #20 replay_tape (Gameplay Time Machine)
# ---------------------------------------------------------------------------
def make_replay_project(proj_dir: pathlib.Path) -> None:
    if proj_dir.exists():
        shutil.rmtree(proj_dir)
    proj_dir.mkdir(parents=True)
    (proj_dir / "project.godot").write_text(
        'config_version=5\n\n'
        '[application]\nconfig/name="FlintwakeReplay"\nrun/main_scene="res://main.tscn"\n\n'
        '[input]\n'
        'boost={\n"deadzone": 0.5,\n"events": []\n}\n'
        'jump={\n"deadzone": 0.5,\n"events": []\n}\n'
    )
    (proj_dir / "main.gd").write_text(
        'extends Node3D\n'
        '@onready var cube: MeshInstance3D = $Cube\n'
        'var mouse_dx_sum: float = 0.0\n'
        '@export_storage var mouse_btn_presses: int = 0\n'
        '@export_storage var boost_press_edges: int = 0\n'
        '@export_storage var focus_transitions: int = 0\n'
        '@export_storage var saw_distinct_phys_q: bool = false\n'
        '@export_storage var phys_q_held_now: bool = false\n'
        '@export_storage var phys_w_held_now: bool = false\n'
        '@export_storage var key_z_held_now: bool = false\n'
        '@export_storage var last_win_w: int = 0\n'
        '@export_storage var kb_identity_ok: bool = false\n'
        '@export_storage var ready_saw_boost: bool = false\n'
        '@export_storage var ready_saw_ui_right: bool = false\n'
        '@export_storage var ready_saw_jump: bool = false\n'
        '@export_storage var saw_just_pressed_after_ready: bool = false\n'
        '@export_storage var saw_ui_right_just_pressed_after_ready: bool = false\n'
        '@export_storage var saw_boost_just_pressed_in_process: bool = false\n'
        '@export_storage var saw_boost_just_released_proc: bool = false\n'
        '@export_storage var saw_boost_just_released_phys: bool = false\n'
        '@export_storage var saw_jump_just_pressed_proc: bool = false\n'
        '@export_storage var saw_jump_just_pressed_phys: bool = false\n'
        '@export_storage var saw_jump_just_pressed_proc_after_ready: bool = false\n'
        '@export_storage var saw_jump_just_pressed_phys_after_ready: bool = false\n'
        '@export_storage var enable_impulse_test: bool = false\n'
        '@export_storage var freeze_next_ready: bool = false\n'
        'var _just_ready: bool = false\n'
        'var _just_ready_proc: bool = false\n'
        'func _ready() -> void:\n'
        '\t# Exercises DisplayServerOffscreen identity overrides (14 -> 0 errors fix).\n'
        '\tkb_identity_ok = (DisplayServer.keyboard_get_label_from_physical(KEY_D) == KEY_D and DisplayServer.keyboard_get_keycode_from_physical(KEY_D) == KEY_D)\n'
        '\tready_saw_boost = Input.is_action_pressed("boost")\n'
        '\tready_saw_ui_right = Input.is_action_pressed("ui_right")\n'
        '\tready_saw_jump = Input.is_action_pressed("jump")\n'
        '\tif freeze_next_ready and has_node("ZeroGBall"):\n'
        '\t\t$ZeroGBall.freeze = true\n'
        '\t_just_ready = true\n'
        '\t_just_ready_proc = true\n'
        'func _process(_delta: float) -> void:\n'
        '\tif _just_ready_proc:\n'
        '\t\t_just_ready_proc = false\n'
        '\t\tif Input.is_action_just_pressed("boost"):\n'
        '\t\t\tsaw_boost_just_pressed_in_process = true\n'
        '\t\tif Input.is_action_just_pressed("jump"):\n'
        '\t\t\tsaw_jump_just_pressed_proc_after_ready = true\n'
        '\tif Input.is_action_just_released("boost"):\n'
        '\t\tsaw_boost_just_released_proc = true\n'
        '\tif Input.is_action_just_pressed("jump"):\n'
        '\t\tsaw_jump_just_pressed_proc = true\n'
        'func _input(event: InputEvent) -> void:\n'
        '\tif event is InputEventMouseMotion:\n'
        '\t\tmouse_dx_sum += event.relative.x\n'
        '\telif event is InputEventMouseButton and event.pressed and event.button_index == MOUSE_BUTTON_LEFT:\n'
        '\t\tmouse_btn_presses += 1\n'
        '\telif event.is_action_pressed("boost"):\n'
        '\t\tboost_press_edges += 1\n'
        'func _unhandled_input(event: InputEvent) -> void:\n'
        '\tif enable_impulse_test and event.is_action_pressed("jump"):\n'
        '\t\t$Ball.linear_velocity.y = 0.0\n'
        '\t\t$Ball.apply_central_impulse(Vector3.UP * 5.0)\n'
        '\t\t$ZeroGBall.linear_velocity.y = 0.0\n'
        '\t\t$ZeroGBall.apply_central_impulse(Vector3.UP * 5.0)\n'
        'func _notification(what: int) -> void:\n'
        '\tif what == NOTIFICATION_APPLICATION_FOCUS_OUT or what == NOTIFICATION_APPLICATION_FOCUS_IN:\n'
        '\t\tfocus_transitions += 1\n'
        'func _physics_process(delta: float) -> void:\n'
        '\tif _just_ready:\n'
        '\t\t_just_ready = false\n'
        '\t\tif Input.is_action_just_pressed("boost"):\n'
        '\t\t\tsaw_just_pressed_after_ready = true\n'
        '\t\tif Input.is_action_just_pressed("ui_right"):\n'
        '\t\t\tsaw_ui_right_just_pressed_after_ready = true\n'
        '\t\tif Input.is_action_just_pressed("jump"):\n'
        '\t\t\tsaw_jump_just_pressed_phys_after_ready = true\n'
        '\tif Input.is_action_just_released("boost"):\n'
        '\t\tsaw_boost_just_released_phys = true\n'
        '\tif Input.is_action_just_pressed("jump"):\n'
        '\t\tsaw_jump_just_pressed_phys = true\n'
        '\tvar dx := 0.0\n'
        '\tvar dy := 0.0\n'
        '\tif Input.is_key_pressed(KEY_D):\n'
        '\t\tdx += 1.8\n'
        '\tif Input.is_key_pressed(KEY_A):\n'
        '\t\tdx -= 1.8\n'
        '\tif Input.is_key_pressed(KEY_W):\n'
        '\t\tdy += 1.4\n'
        '\tphys_q_held_now = Input.is_physical_key_pressed(KEY_Q)\n'
        '\tphys_w_held_now = Input.is_physical_key_pressed(KEY_W)\n'
        '\tkey_z_held_now = Input.is_key_pressed(KEY_Z)\n'
        '\tif phys_q_held_now:\n'
        '\t\tsaw_distinct_phys_q = true\n'
        '\tif Input.is_action_pressed("boost"):\n'
        '\t\tdx *= 1.5\n'
        '\t# Poll Input directly so restored mid-tape baselines stay 100% deterministic with storage-only snapshots.\n'
        '\tdx += Input.get_joy_axis(0, JOY_AXIS_LEFT_X) * 0.9\n'
        '\tif Input.is_joy_button_pressed(0, JOY_BUTTON_A):\n'
        '\t\tdy += 0.6\n'
        '\tcube.position.x += dx * delta + mouse_dx_sum * 0.002\n'
        '\tcube.position.y += dy * delta\n'
        '\tcube.rotation.y += (0.8 if Input.is_key_pressed(KEY_D) else 0.2) * delta\n'
        '\tmouse_dx_sum = 0.0\n'
        '\tlast_win_w = DisplayServer.window_get_size().x\n'
        '\tif enable_impulse_test and Input.is_action_pressed("jump"):\n'
        '\t\t$Ball.linear_velocity.x = 1.25\n'
        '\t\t$ZeroGBall.linear_velocity.x = 1.25\n'
    )
    (proj_dir / "main.tscn").write_text(
        '[gd_scene load_steps=7 format=3]\n\n'
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n\n'
        '[sub_resource type="StandardMaterial3D" id="mat1"]\n'
        'albedo_color = Color(0.85, 0.35, 0.15, 1)\n\n'
        '[sub_resource type="StandardMaterial3D" id="mat_ball"]\n'
        'albedo_color = Color(0.2, 0.75, 0.85, 1)\n\n'
        '[sub_resource type="BoxMesh" id="box1"]\n'
        'material = SubResource("mat1")\n\n'
        '[sub_resource type="SphereMesh" id="sph1"]\n'
        'material = SubResource("mat_ball")\n'
        'radius = 0.35\n'
        'height = 0.7\n\n'
        '[sub_resource type="SphereShape3D" id="shp1"]\n'
        'radius = 0.35\n\n'
        '[node name="Main" type="Node3D"]\n'
        'script = ExtResource("1")\n\n'
        '[node name="Camera3D" type="Camera3D" parent="."]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0.3, 4.5)\n\n'
        '[node name="Sun" type="DirectionalLight3D" parent="."]\n'
        'transform = Transform3D(0.866, -0.354, 0.354, 0, 0.707, 0.707, -0.5, -0.612, 0.612, 0, 4, 2)\n\n'
        '[node name="Cube" type="MeshInstance3D" parent="."]\n'
        'mesh = SubResource("box1")\n\n'
        '[node name="Ball" type="RigidBody3D" parent="."]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, -1.2, 1.4, 0)\n\n'
        '[node name="BallMesh" type="MeshInstance3D" parent="Ball"]\n'
        'mesh = SubResource("sph1")\n\n'
        '[node name="BallCol" type="CollisionShape3D" parent="Ball"]\n'
        'shape = SubResource("shp1")\n\n'
        '[node name="ZeroGBall" type="RigidBody3D" parent="."]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 20)\n'
        'gravity_scale = 0.0\n'
        'can_sleep = false\n\n'
        '[node name="ZeroGCol" type="CollisionShape3D" parent="ZeroGBall"]\n'
        'shape = SubResource("shp1")\n'
    )


def test_replay_tape_time_machine(bin_path: pathlib.Path) -> None:
    print("[2D-REPLAY] verifying replay_tape Time Machine (full inputs, RigidBody3D, mid-rewind, completion, malformed rejections)...")
    env = clean_env()
    proj = QA_DIR / "replay_proj"
    make_replay_project(proj)

    # First verify unpaused MCP rejects record_start cleanly.
    unp_dir = QA_DIR / "run_replay_unpaused"
    if unp_dir.exists():
        shutil.rmtree(unp_dir)
    unp_dir.mkdir(parents=True, mode=0o700)
    unp_sock = unp_dir / "mcp.sock"
    unp_proc = subprocess.Popen(
        [
            str(bin_path),
            "--path", str(proj),
            "--display-driver", "headless",
            "--audio-driver", "Dummy",
            "--mcp-socket", str(unp_sock),
            "--agent-journal", str(unp_dir / "journal"),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_for_socket(unp_sock, unp_proc)
        ucli = FlintwakeMcpClient(str(unp_sock))
        ucli.connect()
        try:
            err_unp = call_err(ucli, "replay_tape", {"op": "record_start"})
            assert "mcp-paused" in json.dumps(err_unp).lower(), err_unp
        finally:
            ucli.close()
    finally:
        stop_engine(unp_proc, expect_clean_sigterm=True)

    run_dir = QA_DIR / "run_replay"
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True, mode=0o700)
    sock = run_dir / "mcp.sock"
    journal = run_dir / "journal"

    proc = subprocess.Popen(
        [
            str(bin_path),
            "--path", str(proj),
            "--display-driver", "offscreen",
            "--audio-driver", "Dummy",
            "--resolution", "320x180",
            "--fixed-fps", "60",
            "--sim-clock",
            "--mcp-socket", str(sock),
            "--mcp-paused",
            "--agent-journal", str(journal),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_for_socket(sock, proc)
        cli = FlintwakeMcpClient(str(sock))
        cli.connect()
        try:
            call_ok(cli, "step_frames", {"count": 2})

            # Verify DisplayServerOffscreen keyboard identity overrides worked with 0 engine errors!
            main_init = call_ok(cli, "node_inspect", {"path": "."})
            assert main_init["properties"].get("kb_identity_ok") is True, main_init
            errs0 = call_ok(cli, "errors_tail", {"since_seq": 0})
            assert len(errs0.get("records", [])) == 0, f"Unexpected engine errors on boot: {errs0}"

            # 1) Pre-recording bookmark.
            bm0 = call_ok(cli, "replay_tape", {"op": "bookmark", "label": "start"})
            assert bm0["bookmark_id"] == "bm_0001" and bm0["tape_step"] == 0 and bm0["unowned_skipped"] == 0, bm0

            # 2) Start recording (adopts pre-recording step-0 bookmark).
            rs = call_ok(cli, "replay_tape", {"op": "record_start"})
            assert rs["recording"] is True and rs["adopted_bookmarks"] == 1 and rs["tape_aligned"] is True, rs

            # Active recording MUST reject node_set / scene_load / snapshot_restore & modifier-combined key names.
            call_err(cli, "node_set", {"path": "Cube", "set": {"position": [0, 0, 0]}})
            call_err(cli, "scene_load", {"path": "res://main.tscn"})
            call_err(cli, "snapshot_restore", {"snapshot_id": bm0["snapshot_id"]})
            call_err(cli, "input_inject", {"kind": "key", "key": "Ctrl+A", "pressed": True})

            # Step 0 multi-event batch: key, action, mouse_motion, mouse_button (kept HELD across mid bookmark!), gamepad, resize!
            call_ok(cli, "input_inject", {"kind": "key", "key": "D", "physical_key": "D", "pressed": True})
            # Unconsumed buffered input BEFORE step_frames MUST reject bookmark creation (Opus P1-1 / Astra Edge P1-5)!
            call_err(cli, "replay_tape", {"op": "bookmark", "label": "bad_unflushed"})

            call_ok(cli, "input_inject", {"kind": "action", "action": "boost", "pressed": True})
            call_ok(cli, "input_inject", {"kind": "mouse_motion", "position": [100, 90]})
            call_ok(cli, "input_inject", {"kind": "mouse_motion", "position": [140, 100]})
            call_ok(cli, "input_inject", {"kind": "mouse_button", "button": 1, "position": [140, 100], "pressed": True})
            call_ok(cli, "input_inject", {"kind": "gamepad", "action": "connect", "device": 0})
            call_ok(cli, "input_inject", {"kind": "gamepad", "action": "axis", "device": 0, "axis": 0, "value": 0.75})
            call_ok(cli, "input_inject", {"kind": "window_resize", "position": [336, 180]})
            call_ok(cli, "step_frames", {"count": 4})

            # Mid-tape bookmark at step 4 (8 events consumed; boost + mouse_button 1 + D + gamepad axis are ALL held across bookmark!).
            bm_mid = call_ok(cli, "replay_tape", {"op": "bookmark", "label": "mid"})
            assert bm_mid["tape_step"] == 4 and bm_mid["next_event_index"] == 8, bm_mid

            # Step 4 inputs: release mouse_button 1, D, boost; focus_out -> focus_in; distinct W/Q; gamepad button; restore resize!
            call_ok(cli, "input_inject", {"kind": "mouse_button", "button": 1, "position": [140, 100], "pressed": False})
            call_ok(cli, "input_inject", {"kind": "key", "key": "D", "physical_key": "D", "pressed": False})
            call_ok(cli, "input_inject", {"kind": "action", "action": "boost", "pressed": False})
            call_ok(cli, "input_inject", {"kind": "focus_out"})
            call_ok(cli, "input_inject", {"kind": "focus_in"})
            call_ok(cli, "input_inject", {"kind": "key", "key": "W", "physical_key": "Q", "pressed": True})
            call_ok(cli, "input_inject", {"kind": "gamepad", "action": "button", "device": 0, "button": 0, "pressed": True})
            call_ok(cli, "input_inject", {"kind": "window_resize", "position": [320, 180]})
            call_ok(cli, "step_frames", {"count": 3})

            # Step 7 releases + trailing frames via capture_frame(step=2).
            call_ok(cli, "input_inject", {"kind": "key", "key": "W", "physical_key": "Q", "pressed": False})
            call_ok(cli, "input_inject", {"kind": "gamepad", "action": "button", "device": 0, "button": 0, "pressed": False})
            call_ok(cli, "input_inject", {"kind": "gamepad", "action": "axis", "device": 0, "axis": 0, "value": 0.0})
            cap_ref = call_ok(cli, "capture_frame", {"step": 2, "name": "tape_ref.png"})
            cube_ref = call_ok(cli, "node_inspect", {"path": "Cube"})
            ball_ref = call_ok(cli, "node_inspect", {"path": "Ball"})
            main_ref = call_ok(cli, "node_inspect", {"path": "."})
            assert main_ref["properties"]["mouse_btn_presses"] == 1, main_ref
            assert main_ref["properties"]["boost_press_edges"] == 1, main_ref
            assert main_ref["properties"]["focus_transitions"] == 2, main_ref
            assert main_ref["properties"]["saw_distinct_phys_q"] is True, main_ref
            assert main_ref["properties"]["last_win_w"] == 320, main_ref
            assert cube_ref["properties"]["position"][0] > 0.1, cube_ref  # proves non-trivial motion

            # Deliberately press a stuck key AFTER capture before stop -> rewind must clear it!
            call_ok(cli, "input_inject", {"kind": "key", "key": "A", "pressed": True})
            rstop = call_ok(cli, "replay_tape", {"op": "record_stop"})
            expected_events = 20
            assert rstop["recording"] is False and rstop["event_count"] == expected_events and rstop["duration_steps"] == 10, rstop
            assert rstop["unconsumed_terminal_events"] == 1, rstop

            # Calling play() immediately after record_stop (cursor at end) MUST fail without rewinding!
            call_err(cli, "replay_tape", {"op": "play"})

            # 3) Save .gdtape (0600, atomic no-overwrite check, overwrite=true check).
            sv = call_ok(cli, "replay_tape", {"op": "save", "name": "run1.gdtape"})
            tape_file = pathlib.Path(sv["path"])
            assert tape_file.is_file() and tape_file.parent == (journal / "tapes")
            assert stat.S_IMODE(tape_file.stat().st_mode) == 0o600, oct(tape_file.stat().st_mode)
            call_err(cli, "replay_tape", {"op": "save", "name": "run1.gdtape"})
            call_ok(cli, "replay_tape", {"op": "save", "name": "run1.gdtape", "overwrite": True})

            # 4) Mutate scene visibly (allowed while idle!) & confirm visual_diff > 0.
            call_ok(cli, "node_set", {"path": "Cube", "set": {"position": [-1.5, -0.6, 0.0]}})
            call_ok(cli, "capture_frame", {"step": 1, "name": "tape_mut.png"})
            diff_mut = call_ok(cli, "visual_diff", {"ref": "tape_ref.png", "test": "tape_mut.png"})
            assert diff_mut["mean_flip"] > 0.01, f"Expected mutated scene to differ visually: {diff_mut}"

            # 5) Rewind to "start" (check op=="rewind" aliasing regression!) & replay through natural completion!
            rw = call_ok(cli, "replay_tape", {"op": "rewind", "bookmark": "start"})
            assert rw["op"] == "rewind", f"Journal dict aliasing clobbered op field: {rw}"
            assert rw["bookmark_id"] == "bm_0001" and rw["tape_step"] == 0 and rw["clock_rewound"] is False, rw
            assert rw.get("physics_phase_matched") is True, rw
            main_after_start = call_ok(cli, "node_inspect", {"path": "."})
            assert main_after_start["properties"]["ready_saw_boost"] is False, main_after_start
            assert main_after_start["properties"]["ready_saw_ui_right"] is False, main_after_start

            pl = call_ok(cli, "replay_tape", {"op": "play"})
            assert pl["playing"] is True and pl["cursor"] == 0, pl

            # External input_inject, overlapping play, and node_set MUST fail during active playback.
            call_err(cli, "input_inject", {"kind": "key", "key": "A", "pressed": True})
            call_err(cli, "replay_tape", {"op": "play"})
            call_err(cli, "node_set", {"path": "Cube", "set": {"position": [0, 0, 0]}})

            # Replay exact 9 steps -> pixel-exact + RigidBody3D transform match!
            call_ok(cli, "step_frames", {"count": 7})
            cap_rep = call_ok(cli, "capture_frame", {"step": 2, "name": "tape_replay.png"})
            cube_rep = call_ok(cli, "node_inspect", {"path": "Cube"})
            ball_rep = call_ok(cli, "node_inspect", {"path": "Ball"})
            main_rep = call_ok(cli, "node_inspect", {"path": "."})
            diff_rep = call_ok(cli, "visual_diff", {"ref": "tape_ref.png", "test": "tape_replay.png"})
            assert diff_rep["mean_flip"] == 0.0, f"Expected pixel-exact FLIP 0.0 on replay, got {diff_rep}"
            assert cap_rep["pixel_sha256"] == cap_ref["pixel_sha256"]
            assert cube_rep["properties"]["position"] == cube_ref["properties"]["position"]
            assert ball_rep["properties"]["position"] == ball_ref["properties"]["position"]
            assert main_rep["properties"]["focus_transitions"] == 2 and main_rep["properties"]["mouse_btn_presses"] == 1

            # Advance final step 10 -> verify natural tape completion!
            call_ok(cli, "step_frames", {"count": 1})
            st_done = call_ok(cli, "replay_tape", {"op": "status"})
            assert st_done["completed"] is True and st_done["playing"] is False, st_done
            assert st_done["cursor"] == 10 and st_done["next_event_index"] == expected_events, st_done

            # 6) Load .gdtape -> bare play MUST fail (unaligned!), then rewind -> play with DIFFERENT chunking (5 + 4 == 9)!
            ld = call_ok(cli, "replay_tape", {"op": "load", "name": "run1.gdtape"})
            assert ld["event_count"] == expected_events and ld["missing_bookmark_snapshots"] == 0, ld
            assert ld["tape_aligned"] is False, ld
            call_err(cli, "replay_tape", {"op": "play"})  # bare play while unaligned MUST fail (Opus P1-A)!
            # Bookmark right after load (unaligned) must be detached pending bookmark, NOT bogus tape_step=0 on loaded tape.
            bm_det = call_ok(cli, "replay_tape", {"op": "bookmark", "label": "detached_test"})
            assert bm_det["tape_id"] == "", bm_det

            # Rewind after load aligns scene & tape cleanly!
            rw_ld = call_ok(cli, "replay_tape", {"op": "rewind", "bookmark": "start"})
            assert rw_ld["tape_aligned"] is True, rw_ld
            call_ok(cli, "replay_tape", {"op": "play"})
            call_ok(cli, "step_frames", {"count": 5})
            cap_ld = call_ok(cli, "capture_frame", {"step": 4, "name": "tape_loaded.png"})
            diff_ld = call_ok(cli, "visual_diff", {"ref": "tape_ref.png", "test": "tape_loaded.png"})
            assert diff_ld["mean_flip"] == 0.0 and cap_ld["pixel_sha256"] == cap_ref["pixel_sha256"], (diff_ld, cap_ld)
            call_ok(cli, "replay_tape", {"op": "play_stop"})

            # 7) Rewind to mid-tape bookmark ("mid", step 4) + verify silent baseline restoration (incl. joystick-bound InputMap ui_right + no double press edges!) + replay 5 steps -> FLIP 0.0!
            rw_mid = call_ok(cli, "replay_tape", {"op": "rewind", "bookmark": "mid"})
            assert rw_mid["op"] == "rewind" and rw_mid["tape_step"] == 4 and rw_mid["next_event_index"] == 8, rw_mid
            assert rw_mid.get("baseline_restored_silently") is True, rw_mid
            main_after_rw = call_ok(cli, "node_inspect", {"path": "."})
            assert main_after_rw["properties"]["ready_saw_boost"] is True, f"_ready() must observe held boost immediately: {main_after_rw}"
            assert main_after_rw["properties"]["ready_saw_ui_right"] is True, f"_ready() must observe joystick-mapped ui_right immediately: {main_after_rw}"
            assert main_after_rw["properties"]["boost_press_edges"] == 1, f"Rewind must NOT double-fire boost press edge: {main_after_rw}"
            assert main_after_rw["properties"]["mouse_btn_presses"] == 1, f"Rewind must NOT double-fire mouse press edge: {main_after_rw}"

            call_ok(cli, "replay_tape", {"op": "play"})
            cap_mid = call_ok(cli, "capture_frame", {"step": 5, "name": "tape_mid_replay.png"})
            main_mid_end = call_ok(cli, "node_inspect", {"path": "."})
            assert main_mid_end["properties"]["saw_just_pressed_after_ready"] is False, f"Rewind must NOT trigger is_action_just_pressed in _physics_process: {main_mid_end}"
            assert main_mid_end["properties"]["saw_ui_right_just_pressed_after_ready"] is False, f"Rewind must NOT trigger ui_right just_pressed: {main_mid_end}"
            assert main_mid_end["properties"]["saw_boost_just_pressed_in_process"] is False, f"Rewind must NOT trigger is_action_just_pressed in _process: {main_mid_end}"
            assert main_mid_end["properties"]["boost_press_edges"] == 1 and main_mid_end["properties"]["mouse_btn_presses"] == 1, main_mid_end
            diff_mid = call_ok(cli, "visual_diff", {"ref": "tape_ref.png", "test": "tape_mid_replay.png"})
            assert diff_mid["mean_flip"] == 0.0 and cap_mid["pixel_sha256"] == cap_ref["pixel_sha256"], (diff_mid, cap_mid)
            call_ok(cli, "replay_tape", {"op": "play_stop"})

            # 7b) Explicit seek play(from_step=...) alignment & detached bookmark checks!
            call_ok(cli, "replay_tape", {"op": "rewind", "bookmark": "mid"})
            pl_seek = call_ok(cli, "replay_tape", {"op": "play", "from_step": 4})
            assert pl_seek["playing"] is True and pl_seek["cursor"] == 4 and pl_seek["tape_aligned"] is True, pl_seek
            call_ok(cli, "step_frames", {"count": 2})
            call_ok(cli, "replay_tape", {"op": "play_stop"})

            # Mismatched explicit seek (from_step=0 while rewound to step 4) MUST clear tape_aligned & detach bookmarks!
            call_ok(cli, "replay_tape", {"op": "rewind", "bookmark": "mid"})
            pl_mis = call_ok(cli, "replay_tape", {"op": "play", "from_step": 0})
            assert pl_mis["playing"] is True and pl_mis["cursor"] == 0 and pl_mis["tape_aligned"] is False, pl_mis
            bm_mis = call_ok(cli, "replay_tape", {"op": "bookmark", "label": "detached_seek"})
            assert bm_mis["tape_id"] == "", f"Bookmark during unaligned seek play must stay detached: {bm_mis}"
            call_ok(cli, "replay_tape", {"op": "play_stop"})

            # 7c) Logical-only key release MUST release paired physical_key (W/Q) WITHOUT corrupting unrelated held (Z/W)!
            call_ok(cli, "input_inject", {"kind": "key", "key": "W", "physical_key": "Q", "pressed": True})
            call_ok(cli, "input_inject", {"kind": "key", "key": "Z", "physical_key": "W", "pressed": True})
            call_ok(cli, "step_frames", {"count": 1})
            main_wq_on = call_ok(cli, "node_inspect", {"path": "."})
            assert main_wq_on["properties"]["phys_q_held_now"] is True, main_wq_on
            assert main_wq_on["properties"]["phys_w_held_now"] is True, main_wq_on
            assert main_wq_on["properties"]["key_z_held_now"] is True, main_wq_on
            call_ok(cli, "input_inject", {"kind": "key", "key": "W", "pressed": False})
            call_ok(cli, "step_frames", {"count": 1})
            main_wq_off = call_ok(cli, "node_inspect", {"path": "."})
            assert main_wq_off["properties"]["phys_q_held_now"] is False, f"Logical-only W release left physical Q stuck: {main_wq_off}"
            assert main_wq_off["properties"]["phys_w_held_now"] is True, f"Logical-only W release corrupted unrelated (Z, W) physical W: {main_wq_off}"
            assert main_wq_off["properties"]["key_z_held_now"] is True, f"Logical-only W release corrupted unrelated (Z, W) logical Z: {main_wq_off}"
            call_ok(cli, "input_inject", {"kind": "key", "key": "Z", "physical_key": "W", "pressed": False})
            call_ok(cli, "step_frames", {"count": 1})

            # 7d) capture_frame resize guard (step==0 rejected) + alignment clearing + baseline window restoration!
            call_ok(cli, "replay_tape", {"op": "rewind", "bookmark": "start"})
            call_err(cli, "capture_frame", {"step": 0, "width": 256, "height": 144, "save_png": False})
            call_ok(cli, "capture_frame", {"step": 1, "width": 256, "height": 144, "save_png": False})
            st_rsz = call_ok(cli, "replay_tape", {"op": "status"})
            assert st_rsz["tape_aligned"] is False, f"capture_frame resize must clear tape_aligned: {st_rsz}"
            assert call_ok(cli, "node_inspect", {"path": "."})["properties"]["last_win_w"] == 256
            call_err(cli, "replay_tape", {"op": "play"})
            # Explicit seek to step 0 restores baseline 320px then replays step-0 recorded resize (336px)!
            call_ok(cli, "replay_tape", {"op": "play", "from_step": 0})
            call_ok(cli, "step_frames", {"count": 1})
            main_rsz0 = call_ok(cli, "node_inspect", {"path": "."})
            assert main_rsz0["properties"]["last_win_w"] == 336, f"play(from_step=0) after capture_frame resize failed to replay step-0 resize 336px: {main_rsz0}"
            call_ok(cli, "replay_tape", {"op": "play_stop"})
            # Explicit seek to step 8 (no resize event at step 8; baseline is 320px) MUST restore 320px after capture_frame resize!
            call_ok(cli, "replay_tape", {"op": "rewind", "bookmark": "mid"})
            call_ok(cli, "capture_frame", {"step": 1, "width": 256, "height": 144, "save_png": False})
            assert call_ok(cli, "node_inspect", {"path": "."})["properties"]["last_win_w"] == 256
            call_ok(cli, "replay_tape", {"op": "play", "from_step": 8})
            call_ok(cli, "step_frames", {"count": 1})
            main_rsz8 = call_ok(cli, "node_inspect", {"path": "."})
            assert main_rsz8["properties"]["last_win_w"] == 320, f"play(from_step=8) after capture_frame resize failed to restore baseline 320px: {main_rsz8}"
            call_ok(cli, "replay_tape", {"op": "play_stop"})

            # 8) Security & 8 malformed-tape regressions (incl. P0 missing device OOB & 65 simultaneous held actions!).
            call_err(cli, "replay_tape", {"op": "save", "name": "../escape.gdtape"})
            call_err(cli, "replay_tape", {"op": "save", "name": "bad.json"})
            call_err(cli, "replay_tape", {"op": "status", "bogus_key": 123})

            over_64_actions = json.dumps({
                "format": "flintwake_gdtape",
                "version": 1,
                "duration_steps": 2,
                "events": [
                    {"step": 0, "seq": i, "args": {"kind": "action", "action": f"act_{i}", "pressed": True}}
                    for i in range(65)
                ],
            })
            bad_tapes = {
                "out_of_order.gdtape": '{"format":"flintwake_gdtape","version":1,"events":[{"step":5,"seq":0,"args":{"kind":"key","key":"W","pressed":true}},{"step":2,"seq":1,"args":{"kind":"key","key":"W","pressed":false}}]}',
                "missing_device_oob.gdtape": '{"format":"flintwake_gdtape","version":1,"initial_baseline":{"gamepads":[{"connected":true,"name":"evil"}]},"events":[]}',
                "dup_device.gdtape": '{"format":"flintwake_gdtape","version":1,"initial_baseline":{"gamepads":[{"device":0,"connected":true},{"device":0,"connected":true}]},"events":[]}',
                "missing_version.gdtape": '{"format":"flintwake_gdtape","events":[]}',
                "missing_step.gdtape": '{"format":"flintwake_gdtape","version":1,"events":[{"seq":0,"args":{"kind":"key","key":"W","pressed":true}}]}',
                "dup_bm_id.gdtape": '{"format":"flintwake_gdtape","version":1,"duration_steps":1,"events":[],"bookmarks":[{"id":"bm_0001","snapshot_id":"s1","tape_step":0,"next_event_index":0},{"id":"bm_0001","snapshot_id":"s2","tape_step":0,"next_event_index":0}]}',
                "bad_bm_idx.gdtape": '{"format":"flintwake_gdtape","version":1,"duration_steps":3,"events":[{"step":0,"seq":0,"args":{"kind":"key","key":"W","pressed":true}},{"step":2,"seq":1,"args":{"kind":"key","key":"W","pressed":false}}],"bookmarks":[{"id":"bm_0001","snapshot_id":"s1","tape_step":0,"next_event_index":2}]}',
                "over_64_actions.gdtape": over_64_actions,
            }
            assert len(bad_tapes) == 8
            for fname, body in bad_tapes.items():
                (journal / "tapes" / fname).write_text(body)
                call_err(cli, "replay_tape", {"op": "load", "name": fname})

            # Fixed FPS mismatch tape loads cleanly but MUST reject play() cleanly!
            (journal / "tapes" / "fps120.gdtape").write_text(
                '{"format":"flintwake_gdtape","version":1,"fixed_fps":120,"physics_ticks_per_second":60,"duration_steps":2,"events":[{"step":0,"seq":0,"args":{"kind":"key","key":"D","pressed":true}}]}'
            )
            call_ok(cli, "replay_tape", {"op": "load", "name": "fps120.gdtape"})
            err_fps = call_err(cli, "replay_tape", {"op": "play"})
            assert "fixed_fps" in json.dumps(err_fps).lower(), err_fps

            print(
                f"  PASS 2D-REPLAY (FLIP=0.0, sha256={cap_ref['pixel_sha256'][:12]}, RigidBody3D exact, "
                f"silent baseline restore, natural completion, chunked+mid-bookmark FLIP=0.0, 8 malformed tapes rejected)"
            )
        finally:
            cli.close()
    finally:
        stop_engine(proc, expect_clean_sigterm=True)

    # 9) Non-1:1 SimClock cadence proof (120 FPS / 60 Hz): configured fixed_fps==120 & exact per-step [0,1,0,1] physics trace across odd-step rewind!
    cad_dir = QA_DIR / "run_replay_120_60"
    if cad_dir.exists():
        shutil.rmtree(cad_dir)
    cad_dir.mkdir(parents=True, mode=0o700)
    cad_sock = cad_dir / "mcp.sock"
    cad_proc = subprocess.Popen(
        [
            str(bin_path),
            "--path", str(proj),
            "--display-driver", "headless",
            "--audio-driver", "Dummy",
            "--fixed-fps", "120",
            "--sim-clock",
            "--mcp-socket", str(cad_sock),
            "--mcp-paused",
            "--agent-journal", str(cad_dir / "journal"),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_for_socket(cad_sock, cad_proc)
        ccli = FlintwakeMcpClient(str(cad_sock))
        ccli.connect()
        try:
            call_ok(ccli, "step_frames", {"count": 2})  # lands at phase 0 (live node S_1, server S_2)
            ball_at_p0 = call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]["position"]
            call_ok(ccli, "replay_tape", {"op": "bookmark", "label": "p0"})
            rs120 = call_ok(ccli, "replay_tape", {"op": "record_start"})
            assert rs120["fixed_fps"] == 120 and rs120["physics_ticks_per_second"] == 60, rs120
            # Inject step-0 jump edge and take BOTH a zero-tick mid bookmark ("mid_zt") AND a post-physics mid bookmark ("mid_p1")!
            call_ok(ccli, "input_inject", {"kind": "action", "action": "jump", "pressed": True})
            rec_trace = []
            rec_ball_pos = []
            for step_i in range(4):
                rec_trace.append(call_ok(ccli, "step_frames", {"count": 1})["physics_steps_executed"])
                rec_ball_pos.append(call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]["position"])
                if step_i == 0:
                    bm_zt = call_ok(ccli, "replay_tape", {"op": "bookmark", "label": "mid_zt"})
                    assert bm_zt["tape_step"] == 1 and bm_zt["next_event_index"] == 1 and bm_zt["physics_observed_event_index"] == 0, bm_zt
                elif step_i == 1:
                    bm_p1 = call_ok(ccli, "replay_tape", {"op": "bookmark", "label": "mid_p1"})
                    assert bm_p1["tape_step"] == 2 and bm_p1["next_event_index"] == 1 and bm_p1["physics_observed_event_index"] == 1, bm_p1
            assert rec_trace == [0, 1, 0, 1], f"Unexpected 120/60 recording physics trace: {rec_trace}"
            assert rec_ball_pos[0] == ball_at_p0 and rec_ball_pos[2] == rec_ball_pos[1] and rec_ball_pos[3] != rec_ball_pos[2], rec_ball_pos
            main_rec120 = call_ok(ccli, "node_inspect", {"path": "."})
            assert main_rec120["properties"]["saw_jump_just_pressed_proc"] is True, main_rec120
            assert main_rec120["properties"]["saw_jump_just_pressed_phys"] is True, main_rec120
            call_ok(ccli, "replay_tape", {"op": "record_stop"})

            # Path A: Odd-frame drift -> rewind("p0") -> play ALL 4 steps crossing mid_zt & mid_p1 without re-bookmarking!
            call_ok(ccli, "step_frames", {"count": 1})
            rw120 = call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "p0"})
            assert rw120["physics_phase_matched"] is True and rw120["rewound_physics_phase"] == rw120["bookmark_physics_phase"], rw120
            assert call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]["position"] == ball_at_p0
            call_ok(ccli, "replay_tape", {"op": "play"})
            rep_trace = []
            rep_ball_pos = []
            for _ in range(4):
                rep_trace.append(call_ok(ccli, "step_frames", {"count": 1})["physics_steps_executed"])
                rep_ball_pos.append(call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]["position"])
            assert rep_trace == rec_trace, f"120/60 physics cadence drifted across rewind: rec={rec_trace} rep={rep_trace}"
            assert rep_ball_pos == rec_ball_pos, f"120/60 RigidBody3D diverged across earlier-bookmark playback: rec={rec_ball_pos} rep={rep_ball_pos}"

            # Path B: Direct rewind to zero-tick bookmark ("mid_zt") -> play steps 2..4:
            # MUST preserve exact Ball continuity, pending physics just_pressed("jump"), and NOT double-fire _process just_pressed!
            rw_zt = call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "mid_zt"})
            assert rw_zt["physics_phase_matched"] is True, rw_zt
            assert call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]["position"] == rec_ball_pos[0]
            assert call_ok(ccli, "node_inspect", {"path": "."})["properties"]["ready_saw_jump"] is True
            call_ok(ccli, "replay_tape", {"op": "play"})
            zt_trace = []
            zt_ball_pos = []
            for _ in range(3):
                zt_trace.append(call_ok(ccli, "step_frames", {"count": 1})["physics_steps_executed"])
                zt_ball_pos.append(call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]["position"])
            assert zt_trace == [1, 0, 1], f"Unexpected trace from mid_zt: {zt_trace}"
            assert zt_ball_pos == rec_ball_pos[1:], f"Ball diverged from mid_zt: rec={rec_ball_pos[1:]} got={zt_ball_pos}"
            main_zt = call_ok(ccli, "node_inspect", {"path": "."})
            assert main_zt["properties"]["saw_jump_just_pressed_phys_after_ready"] is True, f"Zero-tick bookmark lost pending physics jump edge: {main_zt}"
            assert main_zt["properties"]["saw_jump_just_pressed_proc_after_ready"] is False, f"Zero-tick bookmark double-fired _process jump edge: {main_zt}"

            # Path C: Direct rewind to post-physics bookmark ("mid_p1") -> play steps 3..4 (incl. immediate 0-tick step 3!):
            rw_p1 = call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "mid_p1"})
            assert rw_p1["physics_phase_matched"] is True, rw_p1
            assert call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]["position"] == rec_ball_pos[1]
            call_ok(ccli, "replay_tape", {"op": "play"})
            p1_trace = []
            p1_ball_pos = []
            for _ in range(2):
                p1_trace.append(call_ok(ccli, "step_frames", {"count": 1})["physics_steps_executed"])
                p1_ball_pos.append(call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]["position"])
            assert p1_trace == [0, 1], f"Unexpected trace from mid_p1: {p1_trace}"
            assert p1_ball_pos == rec_ball_pos[2:], f"Ball diverged from mid_p1 on 0-tick or physics step: rec={rec_ball_pos[2:]} got={p1_ball_pos}"

            # Path D: Explicit play(from_step=0) after a FLUSHED digital baseline mutation (boost held + step_frames(2) keeps phase 0):
            # MUST NOT inflate step 1 physics_steps_executed, MUST NOT leak boost just_released, AND MUST NOT drop step-0 jump just_pressed!
            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "p0"})
            call_ok(ccli, "input_inject", {"kind": "action", "action": "boost", "pressed": True})
            call_ok(ccli, "step_frames", {"count": 2})  # flushes pending_unflushed_inputs while preserving phase 0 & held boost!
            call_ok(ccli, "replay_tape", {"op": "play", "from_step": 0})
            seek_trace = [call_ok(ccli, "step_frames", {"count": 1})["physics_steps_executed"] for _ in range(4)]
            assert seek_trace == [0, 1, 0, 1], f"play(from_step=0) caused phantom physics tick: {seek_trace}"
            main_seek120 = call_ok(ccli, "node_inspect", {"path": "."})
            assert main_seek120["properties"]["saw_boost_just_released_proc"] is False, f"Baseline release leaked just_released into _process: {main_seek120}"
            assert main_seek120["properties"]["saw_boost_just_released_phys"] is False, f"Baseline release leaked just_released into _physics_process: {main_seek120}"
            assert main_seek120["properties"]["saw_jump_just_pressed_proc"] is True, f"play(from_step=0) dropped step-0 jump just_pressed in _process: {main_seek120}"
            assert main_seek120["properties"]["saw_jump_just_pressed_phys"] is True, f"play(from_step=0) dropped step-0 jump just_pressed in _physics_process: {main_seek120}"

            # Path E: Unstepped input matching target bookmark's held state (rewind p0 -> inject jump unstepped -> rewind mid_p1)
            # MUST NOT leak stale just_pressed edge even when baseline diff is empty (Opus Adv P2 #2)!
            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "p0"})
            call_ok(ccli, "input_inject", {"kind": "action", "action": "jump", "pressed": True})
            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "mid_p1"})
            call_ok(ccli, "replay_tape", {"op": "play"})
            call_ok(ccli, "step_frames", {"count": 2})
            main_stale = call_ok(ccli, "node_inspect", {"path": "."})
            assert main_stale["properties"]["saw_jump_just_pressed_proc_after_ready"] is False, f"Unstepped jump leaked _process edge across rewind: {main_stale}"
            assert main_stale["properties"]["saw_jump_just_pressed_phys_after_ready"] is False, f"Unstepped jump leaked _physics_process edge across rewind: {main_stale}"

            # Path F: Aligned resume MUST preserve pending zero-tick physics edge on BOTH
            # rewind(mid_zt) -> play(from_step=1) AND rewind(p0) -> play -> step(1) -> play_stop -> play!
            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "mid_zt"})
            pl_f1 = call_ok(ccli, "replay_tape", {"op": "play", "from_step": 1})
            assert pl_f1["tape_aligned"] is True and pl_f1["cursor"] == 1, pl_f1
            call_ok(ccli, "step_frames", {"count": 1})
            main_f1 = call_ok(ccli, "node_inspect", {"path": "."})
            assert main_f1["properties"]["saw_jump_just_pressed_phys_after_ready"] is True, f"play(from_step=1) after mid_zt lost pending physics edge: {main_f1}"
            assert main_f1["properties"]["saw_jump_just_pressed_proc_after_ready"] is False, f"play(from_step=1) after mid_zt double-fired _process edge: {main_f1}"
            call_ok(ccli, "replay_tape", {"op": "play_stop"})

            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "p0"})
            call_ok(ccli, "replay_tape", {"op": "play"})
            call_ok(ccli, "step_frames", {"count": 1})  # 0 physics ticks; jump is pending physics observation!
            call_ok(ccli, "replay_tape", {"op": "play_stop"})
            pl_f2 = call_ok(ccli, "replay_tape", {"op": "play"})
            assert pl_f2["tape_aligned"] is True and pl_f2["cursor"] == 1, pl_f2
            call_ok(ccli, "step_frames", {"count": 1})  # 1 physics tick!
            main_f2 = call_ok(ccli, "node_inspect", {"path": "."})
            assert main_f2["properties"]["saw_jump_just_pressed_phys"] is True, f"play_stop -> play on zero-tick step lost pending physics edge: {main_f2}"
            call_ok(ccli, "replay_tape", {"op": "play_stop"})

            # Path G: Pre-recording zero-tick pending physics edge MUST reject record_start & idle bookmark until physics ticks!
            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "p0"})
            call_ok(ccli, "input_inject", {"kind": "action", "action": "jump", "pressed": True})
            st_g0 = call_ok(ccli, "step_frames", {"count": 1})
            assert st_g0["physics_steps_executed"] == 0, st_g0
            call_err(ccli, "replay_tape", {"op": "record_start"})
            call_err(ccli, "replay_tape", {"op": "bookmark", "label": "bad_idle_zt"})
            st_g1 = call_ok(ccli, "step_frames", {"count": 1})
            assert st_g1["physics_steps_executed"] == 1, st_g1
            call_ok(ccli, "replay_tape", {"op": "bookmark", "label": "ok_after_phys"})

            # Path H: Deferred physics publish MUST preserve intervening velocity edits (node_set) after rewind!
            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "p0"})
            call_ok(ccli, "node_set", {"path": "Ball", "set": {"linear_velocity": [0.0, 12.0, 0.0]}})
            call_ok(ccli, "step_frames", {"count": 4})  # 2 physics ticks so flush_queries publishes integrated server velocity!
            ball_vel_h = call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]["linear_velocity"]
            assert ball_vel_h[1] > 10.0, f"Deferred physics flush clobbered intervening linear_velocity edit: {ball_vel_h}"

            # Path I: Tampered physics sidecar MUST fail cleanly in snapshot_prepare_restore BEFORE scene swap!
            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "p0"})
            call_ok(ccli, "step_frames", {"count": 2})
            snap_tamp = call_ok(ccli, "snapshot_create", {"label": "tamper_phys"})
            phys_sidecar = cad_dir / "journal" / "snapshots" / f"{snap_tamp['snapshot_id']}.physics.json"
            assert phys_sidecar.is_file(), f"Expected physics sidecar at {phys_sidecar}"
            call_ok(ccli, "node_set", {"path": "Cube", "set": {"position": [2.5, 0.0, 0.0]}})
            phys_sidecar.write_text('{"version":1,"bodies":[{"path":"Ball","dim":"3d","real_bytes":99,"state_hex":"00","sleeping":false}]}')
            call_err(ccli, "snapshot_restore", {"snapshot_id": snap_tamp["snapshot_id"]})
            cube_after_fail = call_ok(ccli, "node_inspect", {"path": "Cube"})["properties"]["position"]
            assert abs(cube_after_fail[0] - 2.5) < 1e-4, f"Failed physics restore unexpectedly swapped scene: {cube_after_fail}"

            # Path J: Reset-y + apply_central_impulse + _physics_process write-back on BOTH falling Ball AND awake-at-rest ZeroGBall!
            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "p0"})
            call_ok(ccli, "node_set", {"path": ".", "set": {"enable_impulse_test": True}})
            call_ok(ccli, "step_frames", {"count": 2})
            call_ok(ccli, "replay_tape", {"op": "bookmark", "label": "imp0"})
            call_ok(ccli, "replay_tape", {"op": "record_start"})
            call_ok(ccli, "input_inject", {"kind": "action", "action": "jump", "pressed": True})
            call_ok(ccli, "step_frames", {"count": 4})
            rec_imp_ball = call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]
            rec_imp_zg = call_ok(ccli, "node_inspect", {"path": "ZeroGBall"})["properties"]
            assert rec_imp_ball["linear_velocity"][1] > 4.0 and abs(rec_imp_ball["linear_velocity"][0] - 1.25) < 1e-4, rec_imp_ball
            assert rec_imp_zg["linear_velocity"][1] > 4.5 and abs(rec_imp_zg["linear_velocity"][0] - 1.25) < 1e-4, rec_imp_zg
            call_ok(ccli, "replay_tape", {"op": "record_stop"})

            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "imp0"})
            call_ok(ccli, "replay_tape", {"op": "play"})
            call_ok(ccli, "step_frames", {"count": 4})
            rep_imp_ball = call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]
            rep_imp_zg = call_ok(ccli, "node_inspect", {"path": "ZeroGBall"})["properties"]
            assert rep_imp_ball["linear_velocity"] == rec_imp_ball["linear_velocity"], f"Falling Ball reset-y+impulse+writeback diverged: {rec_imp_ball['linear_velocity']} vs {rep_imp_ball['linear_velocity']}"
            assert rep_imp_ball["position"] == rec_imp_ball["position"], f"Falling Ball position diverged: {rec_imp_ball['position']} vs {rep_imp_ball['position']}"
            assert rep_imp_zg["linear_velocity"] == rec_imp_zg["linear_velocity"], f"Awake-at-rest ZeroGBall impulse+writeback diverged: {rec_imp_zg['linear_velocity']} vs {rep_imp_zg['linear_velocity']}"
            assert rep_imp_zg["position"] == rec_imp_zg["position"], f"Awake-at-rest ZeroGBall position diverged: {rec_imp_zg['position']} vs {rep_imp_zg['position']}"

            # Path K: Body becoming frozen inside restored _ready() MUST fail closed on rewind, drop tape_aligned (True -> False), and journal failure!
            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "imp0"})
            call_ok(ccli, "node_set", {"path": ".", "set": {"freeze_next_ready": True}})
            call_ok(ccli, "replay_tape", {"op": "bookmark", "label": "freeze_on_ready"})
            # Re-align to imp0 FIRST so tape_aligned is proven True before triggering the failure path!
            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "imp0"})
            st_pre_frz = call_ok(ccli, "replay_tape", {"op": "status"})
            assert st_pre_frz["tape_aligned"] is True, f"Expected tape_aligned=True before failure test: {st_pre_frz}"
            pre_fail_count = (cad_dir / "journal" / "journal.jsonl").read_text().count("scene_swap_physics_restore_failed")
            err_frz = call_err(ccli, "replay_tape", {"op": "rewind", "bookmark": "freeze_on_ready"})
            assert "frozen" in json.dumps(err_frz).lower() and "replaced" in json.dumps(err_frz).lower(), err_frz
            st_frz = call_ok(ccli, "replay_tape", {"op": "status"})
            assert st_frz["tape_aligned"] is False, st_frz
            post_fail_count = (cad_dir / "journal" / "journal.jsonl").read_text().count("scene_swap_physics_restore_failed")
            assert post_fail_count == pre_fail_count + 1, f"Expected +1 scene_swap_physics_restore_failed in journal.jsonl ({pre_fail_count} -> {post_fail_count})"

            # Path L (Path J0): Zero-physics-tick fresh scene MUST NOT emit synthetic .physics.json sidecar (at step 0 OR after 1 zero-tick frame),
            # and tick-1 impulse + _physics_process write-back on fresh Ball & ZeroGBall MUST replay bit-exact!
            call_ok(ccli, "scene_load", {"path": "res://main.tscn"})
            call_ok(ccli, "node_set", {"path": ".", "set": {"enable_impulse_test": True}})
            bm_f0 = call_ok(ccli, "replay_tape", {"op": "bookmark", "label": "fresh0"})
            assert not (cad_dir / "journal" / "snapshots" / f"{bm_f0['snapshot_id']}.physics.json").exists(), bm_f0
            st_f0 = call_ok(ccli, "step_frames", {"count": 1})
            assert st_f0["physics_steps_executed"] == 0, st_f0
            bm_f1 = call_ok(ccli, "replay_tape", {"op": "bookmark", "label": "fresh_zt"})
            assert not (cad_dir / "journal" / "snapshots" / f"{bm_f1['snapshot_id']}.physics.json").exists(), bm_f1
            rs_f1 = call_ok(ccli, "replay_tape", {"op": "record_start"})
            assert rs_f1["adopted_bookmarks"] == 1, rs_f1
            call_ok(ccli, "input_inject", {"kind": "action", "action": "jump", "pressed": True})
            call_ok(ccli, "step_frames", {"count": 4})
            rec_f_ball = call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]
            rec_f_zg = call_ok(ccli, "node_inspect", {"path": "ZeroGBall"})["properties"]
            # Stock GodotPhysics3D hasn't placed a fresh unstepped body on state_query_list before tick 1,
            # so _physics_process's .linear_velocity.x = 1.25 writes cached y=0 back to the server.
            # Keeping exact equality below proves replay emits NO stray synthetic tick-1 flush (which would yield y=5)!
            assert abs(rec_f_zg["linear_velocity"][1]) < 1e-4 and abs(rec_f_zg["linear_velocity"][0] - 1.25) < 1e-4, rec_f_zg
            call_ok(ccli, "replay_tape", {"op": "record_stop"})

            call_ok(ccli, "replay_tape", {"op": "rewind", "bookmark": "fresh_zt"})
            call_ok(ccli, "replay_tape", {"op": "play"})
            call_ok(ccli, "step_frames", {"count": 4})
            rep_f_ball = call_ok(ccli, "node_inspect", {"path": "Ball"})["properties"]
            rep_f_zg = call_ok(ccli, "node_inspect", {"path": "ZeroGBall"})["properties"]
            assert rep_f_ball["linear_velocity"] == rec_f_ball["linear_velocity"], f"Fresh tick-0 Ball diverged: {rec_f_ball['linear_velocity']} vs {rep_f_ball['linear_velocity']}"
            assert rep_f_ball["position"] == rec_f_ball["position"], f"Fresh tick-0 Ball pos diverged: {rec_f_ball['position']} vs {rep_f_ball['position']}"
            assert rep_f_zg["linear_velocity"] == rec_f_zg["linear_velocity"], f"Fresh tick-0 ZeroGBall diverged: {rec_f_zg['linear_velocity']} vs {rep_f_zg['linear_velocity']}"
            assert rep_f_zg["position"] == rec_f_zg["position"], f"Fresh tick-0 ZeroGBall pos diverged: {rec_f_zg['position']} vs {rep_f_zg['position']}"

            print(
                f"  PASS 2D-REPLAY-120/60 (fixed_fps=120, 3-path Ball continuity, mid_zt & aligned-resume edges, "
                f"pre-rec zt guard, fresh-scene zero-phys-tick & stepped reset-y+impulse+writeback, frozen-in-_ready fail-closed)"
            )
        finally:
            ccli.close()
    finally:
        stop_engine(cad_proc, expect_clean_sigterm=True)


# ---------------------------------------------------------------------------
# 4. MCP Tool #21 render_inspect (safe + separate render threads + syncval)
# ---------------------------------------------------------------------------
def make_render_inspect_project(proj_dir: pathlib.Path) -> None:
    if proj_dir.exists():
        shutil.rmtree(proj_dir)
    proj_dir.mkdir(parents=True)
    (proj_dir / "project.godot").write_text(
        'config_version=5\n\n'
        '[application]\nconfig/name="FlintwakeRenderInspect"\nrun/main_scene="res://main.tscn"\n'
    )
    (proj_dir / "main.tscn").write_text(
        '[gd_scene load_steps=11 format=3]\n\n'
        '[sub_resource type="Environment" id="env1"]\n'
        'background_mode = 1\n'
        'background_color = Color(0.12, 0.16, 0.24, 1)\n'
        'tonemap_mode = 4\n'
        'tonemap_exposure = 1.25\n'
        'ssao_enabled = true\n'
        'glow_enabled = true\n'
        'fog_enabled = true\n'
        'fog_density = 0.02\n\n'
        '[sub_resource type="StandardMaterial3D" id="mat_red"]\n'
        'albedo_color = Color(0.85, 0.2, 0.2, 1)\n'
        'roughness = 0.4\n\n'
        '[sub_resource type="StandardMaterial3D" id="mat_floor"]\n'
        'albedo_color = Color(0.45, 0.5, 0.55, 1)\n'
        'roughness = 0.8\n\n'
        '[sub_resource type="BoxMesh" id="box1"]\n'
        'material = SubResource("mat_red")\n'
        'size = Vector3(1.2, 1.2, 1.2)\n\n'
        '[sub_resource type="SphereMesh" id="sph1"]\n'
        'material = SubResource("mat_red")\n'
        'radius = 0.6\n'
        'height = 1.2\n\n'
        '[sub_resource type="PlaneMesh" id="floor1"]\n'
        'material = SubResource("mat_floor")\n'
        'size = Vector2(10, 10)\n\n'
        '[sub_resource type="World3D" id="priv_world"]\n\n'
        '[sub_resource type="World3D" id="dis_world"]\n\n'
        '[node name="Main" type="Node3D"]\n\n'
        '[node name="WorldEnvironment" type="WorldEnvironment" parent="."]\n'
        'environment = SubResource("env1")\n\n'
        '[node name="Camera3D" type="Camera3D" parent="."]\n'
        'transform = Transform3D(1, 0, 0, 0, 0.94, 0.34, 0, -0.34, 0.94, 0, 1.8, 4.2)\n\n'
        '[node name="Sun" type="DirectionalLight3D" parent="."]\n'
        'transform = Transform3D(0.866, -0.354, 0.354, 0, 0.707, 0.707, -0.5, -0.612, 0.612, 0, 5, 2)\n'
        'shadow_enabled = true\n\n'
        '[node name="FillOmni" type="OmniLight3D" parent="."]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, -2, 2, 1)\n'
        'shadow_enabled = false\n\n'
        '[node name="HiddenSpot" type="SpotLight3D" parent="."]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 2, 2, 1)\n'
        'visible = false\n'
        'shadow_enabled = true\n\n'
        '[node name="Floor" type="MeshInstance3D" parent="."]\n'
        'mesh = SubResource("floor1")\n\n'
        '[node name="Cube" type="MeshInstance3D" parent="."]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, -0.9, 0.6, 0)\n'
        'mesh = SubResource("box1")\n\n'
        '[node name="Sphere" type="MeshInstance3D" parent="."]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 0.9, 0.6, 0)\n'
        'mesh = SubResource("sph1")\n\n'
        '[node name="HudSwatch" type="ColorRect" parent="."]\n'
        'offset_right = 12.0\n'
        'offset_bottom = 12.0\n'
        'color = Color(0.9, 0.9, 0.2, 0.8)\n\n'
        '[node name="PrivateSVP" type="SubViewport" parent="."]\n'
        'own_world_3d = true\n'
        'world_3d = SubResource("priv_world")\n'
        'size = Vector2i(128, 128)\n'
        'render_target_update_mode = 4\n\n'
        '[node name="SVPCam" type="Camera3D" parent="PrivateSVP"]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 3)\n\n'
        '[node name="SVPLight" type="OmniLight3D" parent="PrivateSVP"]\n'
        'transform = Transform3D(1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 1, 1)\n\n'
        '[node name="SVPCube" type="MeshInstance3D" parent="PrivateSVP"]\n'
        'mesh = SubResource("box1")\n\n'
        '[node name="DisabledSVP" type="SubViewport" parent="."]\n'
        'own_world_3d = true\n'
        'world_3d = SubResource("dis_world")\n'
        'size = Vector2i(64, 64)\n'
        'render_target_update_mode = 0\n\n'
        '[node name="ChildOfDisabledSVP" type="SubViewport" parent="DisabledSVP"]\n'
        'size = Vector2i(32, 32)\n'
        'render_target_update_mode = 3\n'
    )


def test_render_inspect_syncval(bin_path: pathlib.Path) -> None:
    print("[2D-INSPECT] verifying render_inspect (all 13 modes x safe+separate, passes, save-guard, disabled SVP, 0 syncval hazards)...")
    base_env = layers_env(clean_env())
    proj = QA_DIR / "inspect_proj"
    make_render_inspect_project(proj)

    for render_mode in ("safe", "separate"):
        run_dir = QA_DIR / f"run_inspect_{render_mode}"
        if run_dir.exists():
            shutil.rmtree(run_dir)
        run_dir.mkdir(parents=True, mode=0o700)
        sock = run_dir / "mcp.sock"
        journal = run_dir / "journal"
        ev_log = run_dir / "events.jsonl"

        with ev_log.open("wb") as evf:
            fd = evf.fileno()
            os.set_inheritable(fd, True)
            proc = subprocess.Popen(
                [
                    str(bin_path),
                    "--path", str(proj),
                    "--display-driver", "offscreen",
                    "--audio-driver", "Dummy",
                    "--rendering-driver", "vulkan",
                    "--render-thread", render_mode,
                    "--gpu-validation=sync",
                    f"--error-fd={fd}",
                    "--resolution", "320x180",
                    "--fixed-fps", "60",
                    "--sim-clock",
                    "--mcp-socket", str(sock),
                    "--mcp-paused",
                    "--agent-journal", str(journal),
                ],
                env=base_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                pass_fds=(fd,),
            )

        try:
            wait_for_socket(sock, proc, timeout=40.0)
            cli = FlintwakeMcpClient(str(sock))
            cli.connect()
            try:
                # Warm up frame ring + profiling (step=4 guarantees Vulkan timestamp query pool readback).
                base_info = call_ok(cli, "render_inspect", {"profile": True, "step": 4})
                cap_base = call_ok(cli, "capture_frame", {"step": 0, "name": f"base_{render_mode}.png"})

                # Verify render_info counters (visible + shadow + canvas + global).
                ri = base_info["render_info"]
                assert ri["visible"]["draw_calls"] > 0, ri
                assert ri["visible"]["primitives"] > 0, ri
                assert ri["visible"]["objects"] > 0, ri
                assert ri["shadow"]["draw_calls"] > 0, ri
                assert ri["shadow"]["primitives"] > 0, ri
                assert ri["canvas"]["draw_calls"] > 0, ri
                assert ri["global"]["total_draw_calls"] >= ri["visible"]["draw_calls"], ri
                assert ri["global"]["video_mem_bytes"] > 0 or ri["global"]["texture_mem_bytes"] > 0, ri
                assert base_info["render_info_fresh"] is True, base_info

                # Verify live GPU/CPU pass timings (positive finite GPU/CPU values + target viewport markers!).
                assert base_info["profile_ready"] is True, base_info
                assert base_info["target_viewport_profiled"] is True, base_info
                assert base_info["viewport_timing_ready"] is True, base_info
                assert base_info["pass_count"] > 0 and len(base_info["passes"]) > 0, base_info
                assert base_info["unmatched_markers"] == 0 and base_info["invalid_deltas"] == 0, base_info
                assert base_info["total_gpu_ms"] > 0.0 and base_info["viewport_gpu_ms"] > 0.0, base_info
                assert base_info["viewport_cpu_ms"] > 0.0 and base_info["frame_setup_cpu_ms"] >= 0.0, base_info
                assert any(p.get("in_target_viewport") is True for p in base_info["passes"]), base_info["passes"][:5]

                # Verify profile=False suppresses cached global passes AND viewport timings AND disables bridge profiling!
                no_prof = call_ok(cli, "render_inspect", {"profile": False, "step": 0})
                assert no_prof["profile_ready"] is False and no_prof["pass_count"] == 0 and no_prof["passes"] == [], no_prof
                assert no_prof["total_gpu_ms"] == 0.0 and no_prof["viewport_gpu_ms"] == 0.0 and no_prof["viewport_cpu_ms"] == 0.0, no_prof
                assert no_prof["viewport_timing_ready"] is False and no_prof["bridge_profiling_active"] is False, no_prof

                # Re-enable profile=True and confirm profile_frame advances cleanly!
                re_prof = call_ok(cli, "render_inspect", {"profile": True, "step": 2})
                assert re_prof["profile_ready"] is True and re_prof["bridge_profiling_active"] is True, re_prof
                assert re_prof["profile_frame"] > base_info["profile_frame"], (re_prof["profile_frame"], base_info["profile_frame"])

                # Verify active World3D Environment summary.
                env_s = base_info["environment"]
                assert env_s["active"] is True and env_s["source"] == "world_3d", env_s
                assert env_s["tonemapper"] == "agx", env_s
                assert abs(env_s["exposure"] - 1.25) < 1e-4, env_s
                assert env_s["fog_enabled"] is True and env_s["glow_enabled"] is True and env_s["ssao_enabled"] is True, env_s
                assert env_s["ssr_enabled"] is False and env_s["ssil_enabled"] is False and env_s["sdfgi_enabled"] is False, env_s

                # Verify World3D-scoped Light3D summary (root excludes PrivateSVP's light!).
                ls = base_info["lights"]
                assert ls["total"] == 3 and ls["visible"] == 2, ls
                assert ls["shadow_casting"] == 2 and ls["visible_shadow_casting"] == 1, ls
                assert ls["by_type"]["directional"] == 1 and ls["by_type"]["omni"] == 1 and ls["by_type"]["spot"] == 1, ls
                assert ls["visible_by_type"]["spot"] == 0, ls

                # Verify active SubViewport inspection sees isolated World3D (1 light, non-zero draws, fresh).
                svp_info = call_ok(cli, "render_inspect", {"viewport": "PrivateSVP", "profile": True, "step": 2})
                assert svp_info["lights"]["total"] == 1 and svp_info["lights"]["by_type"]["omni"] == 1, svp_info["lights"]
                assert svp_info["render_info"]["visible"]["draw_calls"] > 0, svp_info["render_info"]
                assert svp_info["render_info_fresh"] is True and svp_info["viewport_timing_ready"] is True, svp_info

                # Verify disabled SubViewport AND UPDATE_WHEN_PARENT_VISIBLE child under DisabledSVP honestly report non-fresh!
                dis_info = call_ok(cli, "render_inspect", {"viewport": "DisabledSVP", "profile": True, "step": 1})
                assert dis_info["update_mode"] == "disabled", dis_info
                assert dis_info["render_info_fresh"] is False, dis_info
                assert dis_info["target_viewport_profiled"] is False and dis_info["viewport_timing_ready"] is False, dis_info

                for prof_flag in (False, True):
                    ch_info = call_ok(cli, "render_inspect", {"viewport": "DisabledSVP/ChildOfDisabledSVP", "profile": prof_flag, "step": 1})
                    assert ch_info["update_mode"] == "when_parent_visible", ch_info
                    assert ch_info["render_info_fresh"] is False, f"ChildOfDisabledSVP (profile={prof_flag}) must not claim fresh: {ch_info}"
                    assert ch_info["viewport_timing_ready"] is False, f"ChildOfDisabledSVP (profile={prof_flag}) must not claim timing ready: {ch_info}"

                # Verify ScopedRestoreDebugDraw guard: temporary wireframe on PrivateSVP MUST NOT leak into scene_save!
                call_ok(cli, "render_inspect", {"viewport": "PrivateSVP", "debug_draw": "wireframe", "step": 1})
                saved_copy = proj / f"saved_guard_{render_mode}.tscn"
                call_ok(cli, "scene_save", {"path": f"res://saved_guard_{render_mode}.tscn", "force": True})
                saved_text = saved_copy.read_text()
                assert "debug_draw =" not in saved_text, f"Temporary debug_draw leaked into saved .tscn!\n{saved_text}"
                saved_copy.unlink()
                call_ok(cli, "render_inspect", {"viewport": "PrivateSVP", "debug_draw": "disabled", "step": 1})

                # Verify consecutive step=0 stale_debug_draw tracking!
                st0a = call_ok(cli, "render_inspect", {"debug_draw": "wireframe", "step": 0})
                assert st0a["stale_debug_draw"] is True, st0a
                st0b = call_ok(cli, "render_inspect", {"step": 0})
                assert st0b["stale_debug_draw"] is True, f"Second step=0 must remain stale until frame steps: {st0b}"
                st1 = call_ok(cli, "render_inspect", {"step": 1})
                assert st1["stale_debug_draw"] is False, st1

                # Switch across key visual debug modes and confirm visual change + zero sync hazards!
                for mode in ("overdraw", "wireframe", "normal_buffer", "unshaded"):
                    mi = call_ok(cli, "render_inspect", {"debug_draw": mode, "step": 2})
                    assert mi["debug_draw"] == mode and mi["stale_debug_draw"] is False, mi
                    call_ok(cli, "capture_frame", {"step": 0, "name": f"dd_{mode}_{render_mode}.png"})
                    diff_m = call_ok(cli, "visual_diff", {"ref": f"base_{render_mode}.png", "test": f"dd_{mode}_{render_mode}.png"})
                    assert diff_m["mean_flip"] > 0.01, f"debug_draw={mode} produced no visual change: {diff_m}"

                # Exercise ALL remaining debug_draw modes on BOTH safe and separate render threads under syncval!
                for mode in (
                    "lighting", "motion_vectors", "internal_buffer", "decal_atlas",
                    "cluster_omni_lights", "cluster_spot_lights", "voxel_gi_albedo", "voxel_gi_lighting",
                ):
                    mi = call_ok(cli, "render_inspect", {"debug_draw": mode, "step": 1})
                    assert mi["debug_draw"] == mode, mi

                # Clean restore to disabled + verify pixel-exact return to baseline!
                rest = call_ok(cli, "render_inspect", {"debug_draw": "disabled", "step": 2})
                assert rest["debug_draw"] == "disabled", rest
                cap_rest = call_ok(cli, "capture_frame", {"step": 0, "name": f"restored_{render_mode}.png"})
                diff_rest = call_ok(cli, "visual_diff", {"ref": f"base_{render_mode}.png", "test": f"restored_{render_mode}.png"})
                assert diff_rest["mean_flip"] == 0.0 and cap_rest["pixel_sha256"] == cap_base["pixel_sha256"], (diff_rest, cap_rest)

                # Validation guards (bad mode, unknown arg, non-Viewport node, property subname).
                call_err(cli, "render_inspect", {"debug_draw": "bogus_mode"})
                call_err(cli, "render_inspect", {"unknown_arg": True})
                call_err(cli, "render_inspect", {"viewport": "Cube"})
                call_err(cli, "render_inspect", {"viewport": "PrivateSVP:size"})

                # Leave wireframe active across SIGTERM to prove AgentRenderInspect::reset() tears down cleanly!
                call_ok(cli, "render_inspect", {"debug_draw": "wireframe", "step": 1})
            finally:
                cli.close()
        finally:
            stop_engine(proc, expect_clean_sigterm=True)

        assert_clean_syncval_log(ev_log, f"render_inspect({render_mode})")
        print(
            f"  PASS 2D-INSPECT[{render_mode}] (draws={ri['visible']['draw_calls']}+shadow:{ri['shadow']['draw_calls']}+canvas:{ri['canvas']['draw_calls']}, "
            f"passes={base_info['pass_count']}, gpu={base_info['total_gpu_ms']:.2f}ms, 13/13 modes, 0 sync hazards)"
        )


def main() -> int:
    if sys.flags.optimize:
        raise RuntimeError("Refusing to run verification with Python -O/-OO (assertions are mandatory)")

    QA_DIR.mkdir(parents=True, exist_ok=True)
    bin_path = find_editor_bin()

    # Non-GPU tests first (fast, no lock needed).
    test_schema_and_classdb_budget(bin_path)
    test_validate_shaders_cli(bin_path)

    # Live RTX 4060 GPU tests under exclusive GPU lock.
    GPU_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with GPU_LOCK.open("a+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            test_replay_tape_time_machine(bin_path)
            test_render_inspect_syncval(bin_path)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    print("PHASE2D_AGENTIC_ALL_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
