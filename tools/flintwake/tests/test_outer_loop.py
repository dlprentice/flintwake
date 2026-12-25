"""Comprehensive test suite for Flintwake outer-loop Forge, Decision-2, Blender daemon, MaterialBench, scaffold, and defect hunter.

Covers every Round-1 Dual-Council P0/P1 regression; all fixtures live in pytest `tmp_path` (`0` skipped).
Tests run cleanly without external API keys (loopback HTTP server proves persistent keep-alive reuse,
no POST retry double-bill, and real usage-token budget reconciliation; CLI fallback uses a stub binary;
Blender 5.3.0, `bash -n`, and `dotnet build` run live against the installed host toolchain).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.server
import json
import math
import os
import pathlib
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.flintwake.forge.blender_worker import BlenderWorkerClient  # noqa: E402
from tools.flintwake.forge.defect_hunter import _look_at_transform, _rgba8_pixel_sha256, hunt_defects  # noqa: E402
from tools.flintwake.forge.material_bench import MATERIAL_BENCH_MARKER, _scene_lint_has_errors, check_pbr_maps_deterministic, run_material_bench  # noqa: E402
from tools.flintwake.forge import orchestrator as fw_orchestrator  # noqa: E402
from tools.flintwake.forge.orchestrator import FlintwakeSession  # noqa: E402
from tools.flintwake.forge.providers import AssetValidationError, BudgetConfig, BudgetLedger, ProviderUnavailableError  # noqa: E402
from tools.flintwake.forge.providers.pbr import encode_exr_gray  # noqa: E402
from tools.flintwake.forge.providers.visual import decode_png, encode_png_gray16, encode_png_rgba  # noqa: E402
from tools.flintwake.forge.qa_gate import (  # noqa: E402
    DEFAULT_ACCEPT_MAX_RISK,
    DEFAULT_ESTIMATED_MAX_USD,
    DEFAULT_HIGH_PRIORITY_RISK,
    DEFAULT_VISUAL_RUBRIC,
    DecisionScore,
    GeminiDecision2Adapter,
    LocalEvidenceBundle,
    MAX_DECISION_QUESTIONS,
    VisualQARouter,
    estimate_max_decision_usd,
)
from tools.flintwake.forge.scaffold import scaffold_new_game  # noqa: E402
from tools.flintwake.tests import calibrate_decision2 as cal_mod  # noqa: E402
from tools.flintwake.tests.calibrate_decision2 import run_calibration  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers: synthetic PBR textures + mock decision adapter + loopback servers
# ---------------------------------------------------------------------------

def _make_clean_png(path: pathlib.Path, w: int = 32, h: int = 32, rgba: tuple[int, int, int, int] = (120, 140, 100, 255)) -> pathlib.Path:
    buf = bytes(rgba) * (w * h)
    path.write_bytes(encode_png_rgba(w, h, buf))
    return path


def _png_rgba8_sha256(path: pathlib.Path) -> str:
    sha = _rgba8_pixel_sha256(decode_png(path, decode_pixels=True))
    assert sha is not None
    return sha


def _make_dome_pbr_set(
    out_dir: pathlib.Path,
    size: int = 64,
    *,
    flip_normal_y: bool = False,
    flat_roughness: bool = False,
    use_exr_height: bool = False,
) -> dict[str, pathlib.Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    heights_f = [0.0] * (size * size)
    albedo = bytearray(size * size * 4)
    normal = bytearray(size * size * 4)
    rough = bytearray(size * size * 4)
    ao = bytearray(size * size * 4)

    for y in range(size):
        vy = 2.0 * math.pi * y / size
        for x in range(size):
            vx = 2.0 * math.pi * x / size
            h_val = 0.5 + 0.45 * math.cos(vx - math.pi) * math.cos(vy - math.pi)
            heights_f[y * size + x] = max(0.0, min(1.0, h_val))

    for y in range(size):
        ym = (y - 1) % size
        yp = (y + 1) % size
        for x in range(size):
            xm = (x - 1) % size
            xp = (x + 1) % size
            hv = heights_f[y * size + x]
            dh_dx = (heights_f[y * size + xp] - heights_f[y * size + xm]) * 3.0
            dh_dy_img = (heights_f[yp * size + x] - heights_f[ym * size + x]) * 3.0
            nx, ny, nz = -dh_dx, (dh_dy_img if not flip_normal_y else -dh_dy_img), 1.0
            inv_len = 1.0 / math.sqrt(nx * nx + ny * ny + nz * nz)
            off = (y * size + x) * 4

            r8 = int(round(max(0.0, min(1.0, nx * inv_len * 0.5 + 0.5)) * 255.0))
            g8 = int(round(max(0.0, min(1.0, ny * inv_len * 0.5 + 0.5)) * 255.0))
            b8 = int(round(max(0.0, min(1.0, nz * inv_len * 0.5 + 0.5)) * 255.0))
            normal[off : off + 4] = bytes((r8, g8, b8, 255))

            base = int(round((0.35 + 0.30 * hv) * 255.0))
            albedo[off : off + 4] = bytes((base, min(255, base + 12), max(0, base - 8), 255))

            rv = 128 if flat_roughness else int(round((0.30 + 0.55 * (1.0 - hv)) * 255.0))
            rough[off : off + 4] = bytes((rv, rv, rv, 255))

            av = int(round((0.55 + 0.42 * hv) * 255.0))
            ao[off : off + 4] = bytes((av, av, av, 255))

    p_albedo = out_dir / "albedo.png"
    p_normal = out_dir / "normal.png"
    p_rough = out_dir / "roughness.png"
    p_ao = out_dir / "ao.png"
    p_albedo.write_bytes(encode_png_rgba(size, size, bytes(albedo)))
    p_normal.write_bytes(encode_png_rgba(size, size, bytes(normal)))
    p_rough.write_bytes(encode_png_rgba(size, size, bytes(rough)))
    p_ao.write_bytes(encode_png_rgba(size, size, bytes(ao)))
    if use_exr_height:
        p_height = out_dir / "height.exr"
        p_height.write_bytes(encode_exr_gray(size, size, heights_f, pixel_type="float32", channel_name="R"))
    else:
        p_height = out_dir / "height.png"
        p_height.write_bytes(encode_png_gray16(size, size, [int(round(v * 65535.0)) for v in heights_f]))
    return {"albedo": p_albedo, "normal": p_normal, "roughness": p_rough, "ao": p_ao, "height": p_height}


def _clean_evidence(png_path: pathlib.Path) -> LocalEvidenceBundle:
    return LocalEvidenceBundle(
        capture_path=png_path,
        flip_diff={"mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0, "identical": True},
        scene_lint={"geometry_lint_enabled": True, "budget_truncated": False, "invalid_triangles": 0, "findings": []},
        error_fd_summary={
            "type": "run_summary",
            "clean_shutdown": True,
            "summary_count": 1,
            "exit_code": 0,
            "errors": 0,
            "shader_errors": 0,
            "dropped_errors": 0,
            "dropped_telemetry": 0,
            "vk_sync_hazards": 0,
            "trailing_errors": 0,
            "render_valid": True,
            "reader_alive": False,
        },
        errors_tail={"records": []},
        provenance_report={"ok": True, "errors": []},
        process_exit_code=0,
    )


class _FakeDecisionServer:
    """Loopback HTTP/1.1 keep-alive Decisions API mock tracking client ports, drop mode, and missing usage."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.client_ports: list[int] = []
        self.seen_key_headers: list[str] = []
        self.omit_input_tokens = False
        self.drop_next = False
        self.bad_choice_prob_key = False
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                outer.client_ports.append(self.client_address[1])
                outer.seen_key_headers.append(str(self.headers.get("x-goog-api-key", "")))
                payload = json.loads(raw.decode("utf-8"))
                outer.requests.append({"path": self.path, "body": payload})
                if outer.drop_next:
                    outer.drop_next = False
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    self.connection.close()
                    return
                answers: dict[str, Any] = {}
                for qid, q in payload.get("questions", {}).items():
                    qt = q["type"]
                    if qt == "noul":
                        answers[qid] = {"type": "noul", "noul": 0.22, "confidence": 0.78}
                    elif qt == "choice":
                        opts = list(q["criteria"].keys())
                        probs = {o: (0.85 if idx == 0 else round(0.15 / max(1, len(opts) - 1), 6)) for idx, o in enumerate(opts)}
                        if outer.bad_choice_prob_key:
                            probs["hallucinated_opt"] = 0.01
                        answers[qid] = {"type": "choice", "choice": opts[0], "confidence": 0.85, "probabilities": probs}
                    elif qt == "score":
                        lvls = q["criteria"]
                        answers[qid] = {
                            "type": "score",
                            "score": min(2.4, float(len(lvls) - 1)),
                            "confidence": 0.71,
                            "probabilities": {str(i): round(1.0 / len(lvls), 6) for i in range(len(lvls))},
                            "legend": {str(i): txt for i, txt in enumerate(lvls)},
                        }
                usage: dict[str, Any] = {"total_output_tokens": 0}
                if not outer.omit_input_tokens:
                    usage["total_tokens"] = 1200
                    usage["total_input_tokens"] = 1200
                    usage["input_tokens_by_modality"] = [{"modality": "text", "tokens": 1200}]
                resp = json.dumps({"answers": answers, "usage": usage}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(resp)

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_FakeDecisionServer":
        self.thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3.0)


# ---------------------------------------------------------------------------
# 1. qa_gate.py: keep-alive reuse, no POST retry, strict usage/cache, & FLIP veto invariants
# ---------------------------------------------------------------------------

def test_qa_gate_multi_type_keepalive_and_usage_reconciliation(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLINTWAKE_FORGE_OFFLINE", "0")
    img = _make_clean_png(tmp_path / "shot.png", 64, 64)
    ledger_path = tmp_path / "ledger.json"
    budget = BudgetLedger(BudgetConfig(max_usd=0.05, max_requests=20, allow_paid_api=True, offline_only=False, ledger_path=str(ledger_path)))
    fake_key = "test_key_placeholder_1234567890"

    questions = [
        {"id": "defect_noul", "type": "noul", "polarity": "defect", "instructions": "Any defect?"},
        {"id": "pass_noul", "type": "noul", "polarity": "success", "instructions": "Looks good?"},
        {"id": "dom_choice", "type": "choice", "instructions": "Pick one", "criteria": {"ok": "Clean", "clip": "Clipping", "dark": "Too dark"}},
        {"id": "qual_score", "type": "score", "instructions": "Rate 0..3", "criteria": ["Broken", "Weak", "Good", "Great"]},
    ]
    with _FakeDecisionServer() as srv:
        cache_dir = tmp_path / "cache"
        with GeminiDecision2Adapter(
            api_base=f"http://127.0.0.1:{srv.port}/v1beta",
            api_key=fake_key,
            transport="https",
            budget=budget,
            cache_dir=cache_dir,
            allow_http_localhost=True,
            timeout_sec=5.0,
        ) as adapter:
            est = estimate_max_decision_usd(text_input="hi", image_paths=[img], questions=questions)
            assert DEFAULT_ESTIMATED_MAX_USD <= est < 0.002

            res1 = adapter.evaluate(text_input="Check shot", image_paths=[img], questions=questions)
            assert res1["transport"] == "https"
            assert res1["cost_usd"] == pytest.approx(0.00012)
            assert budget.spent_usd == pytest.approx(0.00012)
            assert budget.reserved_usd == 0.0
            assert fake_key not in repr(adapter)

            # Identical call hits validated cache.
            res2 = adapter.evaluate(text_input="Check shot", image_paths=[img], questions=questions)
            assert res2["cache_hit"] is True
            assert len(srv.requests) == 1

            # Distinct call reuses the SAME TCP client port (real keep-alive proof!).
            res3 = adapter.evaluate(text_input="Check shot v2", image_paths=[img], questions=questions)
            assert res3["cache_hit"] is False
            assert len(srv.requests) == 2
            assert srv.client_ports[0] == srv.client_ports[1]
            assert budget.spent_usd == pytest.approx(0.00024)

            # Reject invalid estimated_max_usd values.
            for bad_est in (0.0, -0.01, float("nan"), float("inf")):
                with pytest.raises(ValueError):
                    adapter.evaluate(text_input="bad est", questions=questions, estimated_max_usd=bad_est)

            # Reject > 40 questions and duplicate IDs.
            too_many = [{"id": f"q{i}", "type": "noul", "instructions": "x?"} for i in range(MAX_DECISION_QUESTIONS + 1)]
            with pytest.raises(AssetValidationError, match="40"):
                adapter.build_decision_request(text_input="x", questions=too_many)
            with pytest.raises(AssetValidationError, match="Duplicate"):
                adapter.build_decision_request(
                    text_input="x",
                    questions=[{"id": "dup", "type": "noul", "instructions": "a"}, {"id": "dup", "type": "noul", "instructions": "b"}],
                )

            # Unknown choice probability key is rejected (reconciles actual usage, NOT full uncertain reservation!).
            srv.bad_choice_prob_key = True
            spent_before = budget.spent_usd
            with pytest.raises(AssetValidationError, match="Unknown probability key"):
                adapter.evaluate(text_input="bad choice prob", questions=questions)
            srv.bad_choice_prob_key = False
            assert budget.spent_usd == pytest.approx(spent_before + 0.00012)

            # Missing total_input_tokens fails closed retaining reservation (never refunds $0!).
            srv.omit_input_tokens = True
            spent_before = budget.spent_usd
            with pytest.raises(AssetValidationError, match="total_input_tokens"):
                adapter.evaluate(text_input="missing in tok", questions=questions)
            srv.omit_input_tokens = False
            assert budget.spent_usd >= spent_before + DEFAULT_ESTIMATED_MAX_USD - 1e-9

            # Dropped POST connection is NOT retried (prevents double-bill under one reservation!).
            reqs_before = len(srv.requests)
            srv.drop_next = True
            with pytest.raises(ProviderUnavailableError, match="dropped"):
                adapter.evaluate(text_input="drop test", questions=questions)
            assert len(srv.requests) == reqs_before + 1


def test_qa_gate_cli_fallback_and_immutable_hard_vetoes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLINTWAKE_FORGE_OFFLINE", "0")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "empty_home"))
    (tmp_path / "empty_home").mkdir()

    fake_cli = tmp_path / "gemini-api"
    fake_cli.write_text(
        """#!/usr/bin/env python3
import json
print(json.dumps({
    "answers": {
        "q1": {"type": "noul", "noul": 0.04, "confidence": 0.96},
        "q2": {"type": "choice", "choice": "a", "confidence": 0.9, "probabilities": {"a": 0.9, "b": 0.1}},
        "q3": {"type": "score", "score": 1.8, "confidence": 0.8, "probabilities": {"0": 0.1, "1": 0.1, "2": 0.8}, "legend": {"0":"low","1":"mid","2":"high"}}
    },
    "usage": {"total_tokens": 500, "total_input_tokens": 500, "total_output_tokens": 0}
}))
""",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ.get('PATH', '')}")

    budget = BudgetLedger(BudgetConfig(max_usd=0.01, max_requests=5, allow_paid_api=True, offline_only=False))
    with GeminiDecision2Adapter(transport="auto", budget=budget) as adapter:
        out = adapter.evaluate(
            text_input="fallback check",
            questions=[
                {"id": "q1", "type": "noul", "polarity": "defect", "instructions": "bad?"},
                {"id": "q2", "type": "choice", "instructions": "which?", "criteria": {"a": "A", "b": "B"}},
                {"id": "q3", "type": "score", "instructions": "rate", "criteria": ["low", "mid", "high"]},
            ],
        )
        assert out["transport"] == "cli"
        assert out["cost_usd"] == pytest.approx(0.00005)
        assert budget.spent_usd == pytest.approx(0.00005)

    assert DEFAULT_ACCEPT_MAX_RISK == 0.10
    assert DEFAULT_HIGH_PRIORITY_RISK == 0.55

    png = _make_clean_png(tmp_path / "good.png", 32, 32)
    router = VisualQARouter(mode="advisory", review_queue_dir=tmp_path / "queue")

    # 1. Hard veto overrides perfect 0.0 advisory risk!
    bad_ev = _clean_evidence(png)
    bad_ev.scene_lint = {
        "geometry_lint_enabled": True,
        "budget_truncated": False,
        "invalid_triangles": 0,
        "findings": [{"code": "mesh_clipping", "severity": "warning", "node_path": "/World/Rock"}],
    }
    v_clip = router.evaluate(bad_ev, mock_advisory_scores=[DecisionScore("q", "defect", 0.0, 0.0)])
    assert v_clip["route"] == "AUTO_REJECT"

    # 2. aa_baseline_max_flip=inf rejected!
    ev_inf = _clean_evidence(png)
    ev_inf.aa_baseline_max_flip = float("inf")
    ev_inf.flip_diff = {"mean_flip": 0.9, "max_flip": 1.0, "p99_flip": 0.95, "identical": False}
    assert router.evaluate(ev_inf, mock_advisory_scores=[DecisionScore("q", "defect", 0.0, 0.0)])["route"] == "AUTO_REJECT"

    # 3. intentional_edit=True + flip_diff=None + require_flip=False still enforces protected_flip_diff!
    ev_prot = _clean_evidence(png)
    ev_prot.intentional_edit = True
    ev_prot.flip_diff = None
    ev_prot.require_flip = False
    ev_prot.protected_flip_diff = {"mean_flip": 0.25, "max_flip": 0.5, "p99_flip": 0.4, "identical": False}
    assert router.evaluate(ev_prot, mock_advisory_scores=[DecisionScore("q", "defect", 0.0, 0.0)])["route"] == "AUTO_REJECT"

    # 4. Missing p99_flip rejected!
    ev_p99 = _clean_evidence(png)
    ev_p99.flip_diff = {"mean_flip": 0.001, "max_flip": 0.01, "identical": False}
    assert router.evaluate(ev_p99, mock_advisory_scores=[DecisionScore("q", "defect", 0.0, 0.0)])["route"] == "AUTO_REJECT"

    # 5. Disabling all 4 mandatory gates fails closed (never AUTO_ACCEPT)!
    ev_all_off = _clean_evidence(png)
    ev_all_off.require_flip = False
    ev_all_off.require_error_fd = False
    ev_all_off.require_provenance = False
    ev_all_off.require_capture = False
    assert router.evaluate(ev_all_off, mock_advisory_scores=[DecisionScore("q", "defect", 0.0, 0.0)])["route"] == "HUMAN_REVIEW_QUEUE"

    # 6. Empty/choice-only advisory result NEVER silently AUTO_ACCEPTs!
    v_empty = router.evaluate(_clean_evidence(png), mock_advisory_scores=[])
    assert v_empty["route"] == "HUMAN_REVIEW_QUEUE"
    assert v_empty["promotion_blocked"] is True


def test_calibrate_dry_run_preserves_existing_ledger(tmp_path: pathlib.Path) -> None:
    out_json = tmp_path / "decision2_calibration.json"
    existing_ledger = tmp_path / "calibration_ledger.json"
    sentinel = '{"keep": "precious_spend_history"}\n'
    existing_ledger.write_text(sentinel, encoding="utf-8")
    sample_png = _make_clean_png(tmp_path / "sample.png", 32, 32)
    fake_samples = [{"id": "s1", "scene": "test", "label": "defect", "expected_category": "none", "path": str(sample_png)}]
    res = run_calibration(output_path=out_json, dry_run=True, samples=fake_samples)
    assert res["dry_run"] is True
    assert existing_ledger.read_text(encoding="utf-8") == sentinel


# ---------------------------------------------------------------------------
# 2. Persistent headless Blender 5.3.0 daemon (live!)
# ---------------------------------------------------------------------------

def test_live_blender_persistent_daemon_speed_contact_and_glb(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "blender_ws"
    root.mkdir()
    escape_script = tmp_path / "outside.py"
    escape_script.write_text("result = 'escaped'\n", encoding="utf-8")
    symlink_script = root / "link.py"
    symlink_script.symlink_to(escape_script)
    outside_glb = tmp_path / "victim.glb"
    outside_glb.write_bytes(b"KEEP")
    symlink_glb = root / "exports" / "prop.glb"
    symlink_glb.parent.mkdir(parents=True, exist_ok=True)
    symlink_glb.symlink_to(outside_glb)

    with BlenderWorkerClient(root, idle_timeout_sec=30.0) as bw:
        assert stat.S_IMODE(bw.sock_path.stat().st_mode) == 0o600
        pid = bw.pid
        assert pid is not None
        assert bw.ping()["blender_version"].startswith("5.")

        # Double start() fails cleanly.
        with pytest.raises(RuntimeError, match="already started"):
            bw.start()

        # Non-overlapping unit box UVs + BVHTree contact math (separated spheres w/ overlapping AABBs!).
        b1 = bw.build(
            [
                {"type": "cube", "name": "Floor", "size": [4.0, 4.0, 0.2], "location": [0.0, 0.0, -0.1]},
                {"type": "bevel_box", "name": "Crate", "size": [0.8, 0.8, 0.8], "location": [0.0, 0.0, 0.4]},
                {"type": "cube", "name": "ClipBox", "size": [0.4, 0.4, 0.4], "location": [1.0, 0.0, 0.15]},
                # Two spheres r=0.5 placed diagonally sqrt(3)*0.6 = 1.039m apart: AABBs overlap, surfaces do NOT!
                {"type": "sphere", "name": "SphA", "radius": 0.5, "location": [5.0, 0.0, 2.0]},
                {"type": "sphere", "name": "SphB", "radius": 0.5, "location": [5.6, 0.6, 2.6]},
            ],
            reset_first=True,
        )
        assert b1["object_count"] == 5
        b2 = bw.build([{"type": "transform", "name": "Crate", "location": [0.0, 0.0, 0.405]}])
        assert b2["client_rtt_ms"] < 25.0
        assert bw.startup_ms > b2["client_rtt_ms"] * 10.0

        # Bad op with reset_first=True MUST NOT wipe the existing 5 objects!
        with pytest.raises(RuntimeError):
            bw.build([{"type": "bogus_op", "name": "Nope"}], reset_first=True)
        assert bw.inspect_scene()["objects"][0]["vertices"] > 0
        assert len(bw.inspect_scene()["objects"]) == 5

        insp = bw.inspect_scene()
        obj_map = {o["name"]: o for o in insp["objects"]}
        assert obj_map["Floor"]["uv_overlap_pairs"] == 0
        pair_map = {(c["a"], c["b"]): c for c in insp["contacts"]}
        crate_floor = pair_map.get(("Floor", "Crate")) or pair_map[("Crate", "Floor")]
        clip_floor = pair_map.get(("Floor", "ClipBox")) or pair_map[("ClipBox", "Floor")]
        sph_pair = pair_map.get(("SphA", "SphB")) or pair_map[("SphB", "SphA")]

        assert crate_floor["state"] == "floating"
        assert crate_floor["aabb_gap_mm"] == pytest.approx(5.0, abs=0.2)
        assert clip_floor["state"] == "intersecting"
        assert clip_floor["bvh_overlap_pairs"] > 0
        # Crucial Round-2 check: spheres have overlapping AABBs yet BVHTree confirms NO intersection!
        assert sph_pair["aabb_penetration_mm"] > 100.0
        assert sph_pair["bvh_overlap_pairs"] == 0
        assert sph_pair["state"] == "floating"
        assert sph_pair["surface_min_dist_mm"] > 20.0

        # Real .glb export & strict suffix + symlink rejection (auto-append bypass closed!).
        exp = bw.export_glb("exports/props.glb")
        glb_path = pathlib.Path(exp["glb_path"])
        assert glb_path.is_file() and exp["size_bytes"] > 100 and glb_path.read_bytes()[:4] == b"glTF"

        with pytest.raises(ValueError, match=r"\.glb"):
            bw.export_glb("exports/prop")
        with pytest.raises(ValueError, match="Symlink"):
            bw.export_glb("exports/prop.glb")
        assert outside_glb.read_bytes() == b"KEEP"

        with pytest.raises(ValueError, match="escapes"):
            bw.export_glb("../escape.glb")
        with pytest.raises(ValueError, match="Symlink"):
            bw.exec_script(symlink_script)
        with pytest.raises(RuntimeError, match="disabled"):
            bw._call("exec_inline", {"code": "result = 1"})

        # Abrupt raw client disconnect must NOT crash daemon!
        raw_s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw_s.connect(str(bw.sock_path))
        raw_s.close()
        assert bw.ping()["ok"] is True

    assert not bw.sock_path.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


# ---------------------------------------------------------------------------
# 3. MaterialBench generation, EXR payload checks & polarity
# ---------------------------------------------------------------------------

def test_material_bench_positive_and_negative_channels(tmp_path: pathlib.Path) -> None:
    good_maps = _make_dome_pbr_set(tmp_path / "good_maps", size=64)
    res_ok = run_material_bench(good_maps, tmp_path / "bench_ok", material_name="granite_dome", live_render=False)
    assert res_ok["ok"] is True
    assert res_ok["channels"]["normal"]["metrics"]["height_green_corr"] > 0.5
    pdir = pathlib.Path(res_ok["project_dir"])
    assert (pdir / "bench.gd").is_file()
    assert (pdir / ".flintwake_material_bench").is_file()
    # Confirm UV-safe PlaneMesh geometry + pole-safe cube-sphere ArrayMesh (zero BoxMesh/SphereMesh!).
    tscn = (pdir / "main.tscn").read_text(encoding="utf-8")
    bench_gd = (pdir / "bench.gd").read_text(encoding="utf-8")
    assert 'type="PlaneMesh"' in tscn and "size = Vector2(4, 4)" in tscn and "size = Vector2(1.8, 3.6)" in tscn
    assert "BoxMesh" not in tscn and "SphereMesh" not in tscn
    assert "_build_cube_sphere(" in bench_gd
    # Confirm runtime loader (zero unimported raw PNG ExtResource!).
    assert 'type="Texture2D"' not in tscn

    # Pure-stdlib OpenEXR "R" height passes AND checks normal polarity directly against EXR pixels!
    exr_maps = _make_dome_pbr_set(tmp_path / "exr_maps", size=32, use_exr_height=True)
    exr_ch = check_pbr_maps_deterministic(exr_maps)
    assert exr_ch["height"]["ok"] is True and exr_ch["height"]["metrics"]["channels"] == ["R"]
    assert exr_ch["normal"]["metrics"]["height_green_corr"] > 0.5

    # Header-only / truncated EXR MUST fail closed!
    trunc_exr = tmp_path / "trunc.exr"
    trunc_exr.write_bytes(exr_maps["height"].read_bytes()[:180])
    exr_bad = dict(exr_maps, height=trunc_exr)
    assert check_pbr_maps_deterministic(exr_bad)["height"]["ok"] is False

    # Flipped DirectX -Y normal fails OpenGL +Y polarity check!
    flipped_maps = _make_dome_pbr_set(tmp_path / "flip_maps", size=64, flip_normal_y=True)
    res_flip = check_pbr_maps_deterministic(flipped_maps, expected_normal_y="up")
    assert res_flip["normal"]["ok"] is False and any("normal_y_polarity_mismatch" in f for f in res_flip["normal"]["findings"])

    # Flat constant roughness fails variance check!
    flat_maps = _make_dome_pbr_set(tmp_path / "flat_maps", size=64, flat_roughness=True)
    res_flat = check_pbr_maps_deterministic(flat_maps)
    assert res_flat["roughness"]["ok"] is False and any("roughness_flat" in f for f in res_flat["roughness"]["findings"])

    # Traversal / injection material_name & foreign non-empty dir overwrite rejected!
    with pytest.raises(AssetValidationError):
        run_material_bench(good_maps, tmp_path / "bad_name", material_name="../../evil")
    with pytest.raises(AssetValidationError):
        run_material_bench(good_maps, tmp_path / "bad_inj", material_name='a"\nfoo=bar')
    foreign = tmp_path / "foreign_mb"
    (foreign / "project").mkdir(parents=True)
    (foreign / "project" / "keep.txt").write_text("do not delete", encoding="utf-8")
    with pytest.raises(FileExistsError):
        run_material_bench(good_maps, foreign, material_name="safe", overwrite=True)


# ---------------------------------------------------------------------------
# 4. One-command `forge new-game` scaffold + bash -n + real `dotnet build`
# ---------------------------------------------------------------------------

def test_scaffold_new_game_structure_and_csharp_build(tmp_path: pathlib.Path) -> None:
    game_dir = tmp_path / "moss-cove"
    t0 = time.monotonic()
    res = scaffold_new_game("moss-cove", game_dir, build_check=True)
    elapsed = time.monotonic() - t0
    assert res["ok"] is True, res.get("build_check")
    assert elapsed < 15.0
    assert res["assembly_name"] == "MossCove"

    # Both generated shell scripts MUST pass bash -n and use FD-locked direct PID (zero orphan flock!).
    for script_rel in ("scripts/launch_offscreen.sh", "verify.sh"):
        sp = game_dir / script_rel
        chk = subprocess.run(["bash", "-n", str(sp)], capture_output=True, text=True)
        assert chk.returncode == 0, f"bash -n failed for {script_rel}: {chk.stderr}"
    verify_txt = (game_dir / "verify.sh").read_text(encoding="utf-8")
    assert "chmod 700" in verify_txt
    assert "GPU_LOCK=\"${FLINTWAKE_GPU_LOCK:-/var/tmp/godot-gpu.lock}\"" in verify_txt
    assert "exec 8>\"$GPU_LOCK.gate\" 9>\"$GPU_LOCK\"" in verify_txt
    assert "flock /var/tmp/godot-gpu.lock \"$FLINTWAKE_BIN\"" not in verify_txt

    # replay_smoke.json matches Flintwake flintwake_gdtape v1 schema!
    tape = json.loads((game_dir / "replay_smoke.json").read_text(encoding="utf-8"))
    assert tape["format"] == "flintwake_gdtape" and tape["version"] == 1

    restored = game_dir / "local-data" / "nuget-packages" / "godotsharp" / res["godot_sharp_version"]
    assert restored.is_dir()

    # Reserved C# namespace slug safely suffixed; non-empty foreign dir protected.
    res_sys = scaffold_new_game("system", tmp_path / "sys-game", build_check=False)
    assert res_sys["assembly_name"] == "SystemGame"
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("hi", encoding="utf-8")
    with pytest.raises(FileExistsError):
        scaffold_new_game("moss-cove", foreign, overwrite=True)


# ---------------------------------------------------------------------------
# 5. 360-degree `hunt-defects` confinement, dry-run, fail-closed & tile-pose camera probe
# ---------------------------------------------------------------------------

class _MockHunterAdapter:
    model = "mock-decision-2"

    def __init__(self, flagged_tiles: dict[int, str], *, omit_id: str | None = None) -> None:
        self.flagged_tiles = flagged_tiles
        self.omit_id = omit_id
        self.calls = 0

    def evaluate(self, **kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        scores, choices, score_answers = [], [], []
        for q in kwargs["questions"]:
            qid = q["id"]
            if qid == self.omit_id:
                continue
            tile_idx = int(qid.split("_")[1])
            bad_quad = self.flagged_tiles.get(tile_idx)
            if q["type"] == "noul":
                r = 0.72 if bad_quad else 0.03
                scores.append({"question_id": qid, "polarity": "defect", "p_yes": r, "risk": r})
            elif q["type"] == "choice":
                ch = "none" if (bad_quad == "FORCE_NONE" or not bad_quad) else bad_quad
                choices.append({"question_id": qid, "choice": ch, "confidence": 0.91, "probabilities": {ch: 0.91}})
            elif q["type"] == "score":
                sv = 1.1 if bad_quad else 2.8
                score_answers.append({"question_id": qid, "score": sv, "max_level": 3, "confidence": 0.85, "probabilities": {}, "legend": {}})
        return {"model": self.model, "scores": scores, "choices": choices, "score_answers": score_answers, "cost_usd": 0.0002, "cache_hit": False}

    def evaluate_async(self, **kwargs: Any) -> Any:
        return ThreadPoolExecutor(max_workers=1).submit(self.evaluate, **kwargs)


def test_hunt_defects_confinement_dryrun_and_tile_pose_probe(tmp_path: pathlib.Path) -> None:
    sweep_dir = tmp_path / "sweep"
    sweep_dir.mkdir()
    outside_png = _make_clean_png(tmp_path / "outside.png", 32, 32)
    sheet = _make_clean_png(sweep_dir / "contact_sheet.png", 128, 64)
    views = []
    for i in range(14):
        vf = sweep_dir / f"view_{i:02d}.png"
        _make_clean_png(vf, 64, 48, (20 + i * 10, 90, 140, 255))
        col_i, row_i = i % 4, i // 4
        views.append({
            "index": i,
            "name": "../../evil" if i == 2 else f"az_{i * 25:03d}",
            "file": vf.name,
            "pos": [float(i), 2.0, 4.0],
            "look_at": [0.0, 0.5, 0.0],
            "fov": 52.0,
            "width": 64,
            "height": 48,
            "pixel_sha256": _png_rgba8_sha256(vf),
            "tile_rect": {"x": col_i * 32, "y": row_i * 16, "w": 32, "h": 16},
        })
    (sweep_dir / "manifest.json").write_text(
        json.dumps({"dir": str(sweep_dir), "contact_sheet": str(sheet), "cols": 4, "rows": 4, "view_count": 14, "render_valid": True, "shader_error_count": 0, "views": views}),
        encoding="utf-8",
    )

    # 1. Manifest escape paths rejected BEFORE any paid call!
    bad_dir = tmp_path / "bad_sweep"
    bad_dir.mkdir()
    (bad_dir / "manifest.json").write_text(
        json.dumps({"dir": str(bad_dir), "contact_sheet": str(outside_png), "views": views[:1]}),
        encoding="utf-8",
    )
    spy_bad = _MockHunterAdapter({})
    with pytest.raises(AssetValidationError, match="escapes"):
        hunt_defects(sweep_dir=bad_dir, adapter=spy_bad)
    assert spy_bad.calls == 0

    # 2. render_valid=False fails closed with ZERO paid API calls!
    inv_dir = tmp_path / "inv_sweep"
    inv_dir.mkdir()
    _make_clean_png(inv_dir / "contact_sheet.png", 64, 32)
    inv_v0 = _make_clean_png(inv_dir / "view_00.png", 64, 48, (20, 90, 140, 255))
    inv_view = dict(views[0], pixel_sha256=_png_rgba8_sha256(inv_v0))
    (inv_dir / "manifest.json").write_text(
        json.dumps({"dir": str(inv_dir), "contact_sheet": "contact_sheet.png", "render_valid": False, "shader_error_count": 1, "view_count": 1, "views": [inv_view]}),
        encoding="utf-8",
    )
    spy_inv = _MockHunterAdapter({})
    rep_inv = hunt_defects(sweep_dir=inv_dir, adapter=spy_inv)
    assert rep_inv["ok"] is False and spy_inv.calls == 0

    # 3. Missing per-tile answer fails closed!
    rep_miss = hunt_defects(sweep_dir=sweep_dir, out_dir=tmp_path / "t_miss", adapter=_MockHunterAdapter({}, omit_id="tile_00_defect"))
    assert rep_miss["ok"] is False

    # 4. Offline sweep: sanitized crop name stays inside crops_dir; FORCE_NONE stays quadrant="none"!
    rep = hunt_defects(sweep_dir=sweep_dir, out_dir=tmp_path / "tickets", adapter=_MockHunterAdapter({2: "TR", 9: "FORCE_NONE"}))
    assert rep["ok"] is True and rep["batches"] == 2 and rep["views_flagged"] == 2
    by_tile = {t["tile"]: t for t in rep["tickets"]}
    crop2 = pathlib.Path(by_tile[2]["crop_png"]).resolve()
    assert crop2.is_relative_to((tmp_path / "tickets" / "crops").resolve())
    assert by_tile[9]["quadrant"] == "none"

    # 5. dry_run=True with socket_path makes ZERO socket calls and writes NO files!
    rep_dry = hunt_defects(socket_path=str(tmp_path / "does_not_exist.sock"), dry_run=True)
    assert rep_dry["dry_run"] is True and rep_dry["views_inspected"] == 0

    # 6. Live MCP mock verifies global_transform move -> read-back -> probe(step=1) -> exact restore + redraw!
    sock_path = tmp_path / "mock_mcp.sock"
    node_sets: list[dict[str, Any]] = []
    node_inspects: list[dict[str, Any]] = []
    probed_args: list[dict[str, Any]] = []
    redraw_args: list[dict[str, Any]] = []
    stop_evt = threading.Event()
    orig_local_xf = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 1.6, 5.0]
    orig_global_xf = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 10.0, 1.6, 5.0]
    cam_state: dict[str, Any] = {"transform": list(orig_local_xf), "global_transform": list(orig_global_xf), "fov": 58.0, "projection": 0}

    def _mcp_server() -> None:
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(1)
        srv.settimeout(0.2)
        try:
            conn = None
            while not stop_evt.is_set() and conn is None:
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
            if conn is None:
                return
            buf = b""
            with conn:
                conn.settimeout(0.2)
                while not stop_evt.is_set():
                    try:
                        chunk = conn.recv(65536)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        req = json.loads(raw.decode("utf-8"))
                        if "id" not in req:
                            continue
                        method = req.get("method")
                        if method == "initialize":
                            res = {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "mock", "version": "0"}}
                        elif method == "tools/call":
                            tname = req["params"]["name"]
                            targs = req["params"]["arguments"]
                            if tname == "orbit_sweep":
                                body = {
                                    "dir": str(sweep_dir),
                                    "contact_sheet": str(sheet),
                                    "cols": 4,
                                    "rows": 4,
                                    "view_count": 4,
                                    "render_valid": True,
                                    "shader_error_count": 0,
                                    "views": views[:4],
                                    "diag_viewports": {"viewports": [{"active_camera_3d": "/Main/Rig/Camera3D"}]},
                                }
                            elif tname == "node_inspect":
                                node_inspects.append(targs)
                                body = {"properties": dict(cam_state)}
                            elif tname == "node_set":
                                node_sets.append(targs)
                                for k, v in targs["set"].items():
                                    cam_state[k] = list(v) if isinstance(v, list) else v
                                if targs["set"].get("transform") == orig_local_xf:
                                    cam_state["global_transform"] = list(orig_global_xf)
                                body = {"ok": True}
                            elif tname == "render_pixel_probe":
                                probed_args.append(targs)
                                cur_gt = cam_state["global_transform"]
                                body = {
                                    "render_valid": True,
                                    "camera": {
                                        "path": "/Main/Rig/Camera3D",
                                        "origin": list(cur_gt[9:12]),
                                        "forward": [-cur_gt[6], -cur_gt[7], -cur_gt[8]],
                                        "fov": float(cam_state["fov"]),
                                        "is_orthogonal": False,
                                        "has_custom_projection": False,
                                    },
                                    "hits": [{"world_pos": [1.2, 0.4, -3.5], "node_path": "/Camp/BadRock", "material_path": "res://mats/rock.tres"}],
                                }
                            elif tname == "capture_frame":
                                redraw_args.append(targs)
                                body = {"ok": True, "render_valid": True}
                            else:
                                body = {}
                            res = {"content": [{"type": "text", "text": json.dumps(body)}], "isError": False}
                        else:
                            res = {}
                        conn.sendall((json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}) + "\n").encode("utf-8"))
        finally:
            srv.close()

    t = threading.Thread(target=_mcp_server, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not sock_path.exists():
            time.sleep(0.01)
        rep_live = hunt_defects(socket_path=str(sock_path), out_dir=tmp_path / "tickets_live", adapter=_MockHunterAdapter({2: "BR"}))
        assert rep_live["ok"] is True
        assert rep_live["promotion_blocked"] is True
        assert rep_live["views_flagged"] == 1
        assert all(ni.get("include_defaults") is True for ni in node_inspects)
        assert len(probed_args) == 1 and probed_args[0]["step"] == 1 and (probed_args[0]["x"], probed_args[0]["y"]) == (48, 36)
        assert len(node_sets) == 2  # Move via global_transform, then restore local transform + fov!
        assert node_sets[0]["set"]["global_transform"][9:12] == [2.0, 2.0, 4.0]
        assert node_sets[1]["set"]["transform"] == orig_local_xf
        assert node_sets[1]["set"]["fov"] == 58.0
        assert redraw_args == [{"step": 1, "save_png": False}]
        assert rep_live["tickets"][0]["probe_camera_matched"] is True
        assert rep_live["tickets"][0]["world_pos"] == [1.2, 0.4, -3.5]
        assert rep_live["tickets"][0]["material_path"] == "res://mats/rock.tres"
    finally:
        stop_evt.set()
        t.join(timeout=3.0)


def test_hunt_defects_looks_through_the_viewport_that_was_swept(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_clean_png(tmp_path / "contact_sheet.png", 64, 32)
    vf = _make_clean_png(tmp_path / "view_00.png", 64, 48)
    view = {"index": 0, "file": vf.name, "pos": [0.0, 2.0, 4.0], "look_at": [0.0, 0.0, 0.0], "width": 64, "height": 48,
            "pixel_sha256": _png_rgba8_sha256(vf), "tile_rect": {"x": 0, "y": 0, "w": 32, "h": 16}}
    swept = "/root/Main/Screen"
    viewports = [{"path": "/root", "active_camera_3d": "/root/Main/Camera"}, {"path": swept, "active_camera_3d": swept + "/Camera"}]
    (tmp_path / "manifest.json").write_text(json.dumps({"viewport": swept, "contact_sheet": "contact_sheet.png", "render_valid": True, "shader_error_count": 0,
                                                        "view_count": 1, "views": [view], "diag_viewports": {"viewports": viewports}}))
    calls: list[tuple[str, dict[str, Any]]] = []

    class Game:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.camera = {"projection": 0, "fov": 65.0, "global_transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]}

        def connect(self) -> None:
            pass

        close = connect

        def request(self, *_args: Any) -> dict[str, Any]:  # An engine that can place a camera for one probe.
            return {"tools": [{"name": "render_pixel_probe", "inputSchema": {"properties": {"camera_pos": {}, "camera_look_at": {}}}}]}

        def call_tool(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool, list[Any]]:
            calls.append((name, args))
            if name == "node_set":
                self.camera.update(args["set"])
            return {"properties": dict(self.camera), "render_valid": True}, False, []

    monkeypatch.setattr("tools.flintwake.forge.defect_hunter.FlintwakeMcpClient", Game)
    assert hunt_defects(sweep_dir=tmp_path, socket_path="game.sock", adapter=_MockHunterAdapter({0: "TR"}))["ok"]
    probes = [args for name, args in calls if name == "render_pixel_probe"]
    assert [(p.get("viewport"), "camera_pos" in p) for p in probes] == [(swept, False)], probes
    assert {args["path"] for name, args in calls if name == "node_set"} == {swept + "/Camera"}


def test_hunt_defects_prefers_direct_probe_camera_override(tmp_path: pathlib.Path) -> None:
    """When tools/list advertises camera_pos/camera_look_at/camera_fov, hunt_defects uses step=0 override with zero node_set calls."""
    sweep_dir = tmp_path / "sweep_ov"
    sweep_dir.mkdir()
    sheet = _make_clean_png(sweep_dir / "contact_sheet.png", 64, 32)
    vf = _make_clean_png(sweep_dir / "view_00.png", 64, 48, (40, 120, 90, 255))
    view = {
        "index": 0,
        "name": "locked_player_cam",
        "file": vf.name,
        "pos": [12.0, 2.0, 6.0],
        "look_at": [10.0, 0.5, 0.0],
        "fov": 52.0,
        "width": 64,
        "height": 48,
        "pixel_sha256": _png_rgba8_sha256(vf),
        "tile_rect": {"x": 0, "y": 0, "w": 32, "h": 16},
    }
    sock_path = tmp_path / "mock_override_mcp.sock"
    node_sets: list[dict[str, Any]] = []
    probed_args: list[dict[str, Any]] = []
    stop_evt = threading.Event()

    def _mcp_server() -> None:
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(1)
        srv.settimeout(0.2)
        try:
            conn = None
            while not stop_evt.is_set() and conn is None:
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
            if conn is None:
                return
            buf = b""
            with conn:
                conn.settimeout(0.2)
                while not stop_evt.is_set():
                    try:
                        chunk = conn.recv(65536)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        req = json.loads(raw.decode("utf-8"))
                        if "id" not in req:
                            continue
                        method = req.get("method")
                        if method == "initialize":
                            res: dict[str, Any] = {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "mock", "version": "0"}}
                        elif method == "tools/list":
                            res = {
                                "tools": [
                                    {
                                        "name": "render_pixel_probe",
                                        "inputSchema": {
                                            "type": "object",
                                            "properties": {
                                                "x": {"type": "integer"},
                                                "y": {"type": "integer"},
                                                "camera_pos": {"type": "array"},
                                                "camera_look_at": {"type": "array"},
                                                "camera_fov": {"type": "number"},
                                            },
                                        },
                                    }
                                ]
                            }
                        elif method == "tools/call":
                            tname = req["params"]["name"]
                            targs = req["params"]["arguments"]
                            if tname == "orbit_sweep":
                                body = {
                                    "dir": str(sweep_dir),
                                    "contact_sheet": str(sheet),
                                    "cols": 2,
                                    "rows": 2,
                                    "view_count": 1,
                                    "render_valid": True,
                                    "shader_error_count": 0,
                                    "views": [view],
                                    "diag_viewports": {"viewports": [{"active_camera_3d": "/root/Game/LockedCam"}]},
                                }
                            elif tname == "node_inspect":
                                body = {"properties": {"projection": 0, "fov": 65.0, "global_transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]}}
                            elif tname == "node_set":
                                node_sets.append(targs)
                                body = {"ok": True}
                            elif tname == "render_pixel_probe":
                                probed_args.append(targs)
                                gt = _look_at_transform(targs["camera_pos"], targs["camera_look_at"])
                                body = {
                                    "render_valid": True,
                                    "camera": {
                                        "path": "/root/__flintwake_probe_cam",
                                        "origin": list(targs["camera_pos"]),
                                        "forward": [-gt[6], -gt[7], -gt[8]],
                                        "fov": float(targs["camera_fov"]),
                                        "is_orthogonal": False,
                                        "has_custom_projection": False,
                                        "override": True,
                                    },
                                    "hits": [{"world_pos": [10.0, 0.5, 0.0], "node_path": "/root/Game/Target", "material_path": "res://mats/target.tres"}],
                                }
                            else:
                                body = {}
                            res = {"content": [{"type": "text", "text": json.dumps(body)}], "isError": False}
                        else:
                            res = {}
                        conn.sendall((json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}) + "\n").encode("utf-8"))
        finally:
            srv.close()

    t = threading.Thread(target=_mcp_server, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not sock_path.exists():
            time.sleep(0.01)
        rep = hunt_defects(socket_path=str(sock_path), out_dir=tmp_path / "tickets_ov", adapter=_MockHunterAdapter({0: "TR"}))
        assert rep["ok"] is True
        assert node_sets == [], f"direct override must not mutate player camera via node_set: {node_sets}"
        assert len(probed_args) == 1
        pa = probed_args[0]
        assert pa["step"] == 0
        assert pa["camera_pos"] == [12.0, 2.0, 6.0]
        assert pa["camera_look_at"] == [10.0, 0.5, 0.0]
        assert pa["camera_fov"] == 52.0
        t0 = rep["tickets"][0]
        assert t0["probe_camera_matched"] is True
        assert t0["world_pos"] == [10.0, 0.5, 0.0]
        assert t0["node_path"] == "/root/Game/Target"
        assert t0["material_path"] == "res://mats/target.tres"
    finally:
        stop_evt.set()
        t.join(timeout=3.0)


def test_hunt_defects_probe_override_edge_cases(tmp_path: pathlib.Path) -> None:
    """Partial tools/list falls back to legacy; bad override/viewport_size fails closed; RPC error falls back while TimeoutError propagates."""
    sweep_dir = tmp_path / "sweep_edge"
    sweep_dir.mkdir()
    sheet = _make_clean_png(sweep_dir / "contact_sheet.png", 64, 32)
    vf = _make_clean_png(sweep_dir / "view_00.png", 64, 48, (40, 120, 90, 255))
    view = {
        "index": 0,
        "name": "edge",
        "file": vf.name,
        "pos": [12.0, 2.0, 6.0],
        "look_at": [10.0, 0.5, 0.0],
        "fov": 52.0,
        "width": 64,
        "height": 48,
        "pixel_sha256": _png_rgba8_sha256(vf),
        "tile_rect": {"x": 0, "y": 0, "w": 32, "h": 16},
    }
    orig_local_xf = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 1.6, 5.0]
    orig_global_xf = list(orig_local_xf)

    def _run_case(case: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]], Exception | None]:
        sock_path = tmp_path / f"edge_{case}.sock"
        node_sets: list[dict[str, Any]] = []
        probed: list[dict[str, Any]] = []
        cam_state: dict[str, Any] = {"transform": list(orig_local_xf), "global_transform": list(orig_global_xf), "fov": 60.0, "projection": 0}
        stop_evt = threading.Event()
        ready = threading.Event()

        def _srv() -> None:
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(1)
            srv.settimeout(0.2)
            ready.set()
            try:
                conn = None
                while not stop_evt.is_set() and conn is None:
                    try:
                        conn, _ = srv.accept()
                    except socket.timeout:
                        continue
                if conn is None:
                    return
                buf = b""
                with conn:
                    conn.settimeout(0.2)
                    while not stop_evt.is_set():
                        try:
                            chunk = conn.recv(65536)
                        except socket.timeout:
                            continue
                        if not chunk:
                            break
                        buf += chunk
                        while b"\n" in buf:
                            raw, buf = buf.split(b"\n", 1)
                            req = json.loads(raw.decode("utf-8"))
                            if "id" not in req:
                                continue
                            m = req.get("method")
                            if m == "initialize":
                                msg = {"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "e", "version": "0"}}}
                            elif m == "tools/list":
                                if case == "rpc_error":
                                    msg = {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32601, "message": "not found"}}
                                elif case == "transport_eof":
                                    return
                                elif case == "partial_schema":
                                    msg = {"jsonrpc": "2.0", "id": req["id"], "result": {"tools": [{"name": "render_pixel_probe", "inputSchema": {"properties": {"camera_pos": {}, "camera_look_at": {}}}}]}}
                                else:
                                    msg = {"jsonrpc": "2.0", "id": req["id"], "result": {"tools": [{"name": "render_pixel_probe", "inputSchema": {"properties": {"camera_pos": {}, "camera_look_at": {}, "camera_fov": {}}}}]}}
                            elif m == "tools/call":
                                tn = req["params"]["name"]
                                ta = req["params"]["arguments"]
                                if tn == "orbit_sweep":
                                    body = {"dir": str(sweep_dir), "contact_sheet": str(sheet), "cols": 2, "rows": 2, "view_count": 1, "render_valid": True, "shader_error_count": 0, "views": [view], "diag_viewports": {"viewports": [{"active_camera_3d": "/Cam"}]}}
                                elif tn == "node_inspect":
                                    body = {"properties": dict(cam_state)}
                                elif tn == "node_set":
                                    node_sets.append(ta)
                                    for k, val in ta["set"].items():
                                        cam_state[k] = list(val) if isinstance(val, list) else val
                                    if ta["set"].get("transform") == orig_local_xf:
                                        cam_state["global_transform"] = list(orig_global_xf)
                                    body = {"ok": True}
                                elif tn == "capture_frame":
                                    body = {"ok": True, "render_valid": True}
                                elif tn == "render_pixel_probe":
                                    probed.append(ta)
                                    gt = _look_at_transform(view["pos"], view["look_at"])
                                    vp_sz = [99, 99] if case == "bad_vp" else [64, 48]
                                    body = {
                                        "render_valid": True,
                                        "viewport_size": vp_sz,
                                        "camera": {
                                            "path": "/root/__flintwake_probe_cam" if "camera_pos" in ta else "/Cam",
                                            "origin": list(view["pos"]),
                                            "forward": [-gt[6], -gt[7], -gt[8]],
                                            "fov": 52.0,
                                            "is_orthogonal": False,
                                            "has_custom_projection": False,
                                            "override": False if case == "override_false" else ("camera_pos" in ta),
                                        },
                                        "hits": [{"world_pos": [1, 2, 3], "node_path": "/Hit", "material_path": "res://m.tres"}],
                                    }
                                else:
                                    body = {}
                                msg = {"jsonrpc": "2.0", "id": req["id"], "result": {"content": [{"type": "text", "text": json.dumps(body)}], "isError": False}}
                            else:
                                msg = {"jsonrpc": "2.0", "id": req["id"], "result": {}}
                            conn.sendall((json.dumps(msg) + "\n").encode("utf-8"))
            finally:
                srv.close()

        th = threading.Thread(target=_srv, daemon=True)
        th.start()
        rep: dict[str, Any] | None = None
        err: Exception | None = None
        try:
            assert ready.wait(timeout=3.0)
            rep = hunt_defects(socket_path=str(sock_path), out_dir=tmp_path / f"tickets_{case}", adapter=_MockHunterAdapter({0: "TR"}))
        except Exception as exc:
            err = exc
        finally:
            stop_evt.set()
            th.join(timeout=3.0)
        return rep, node_sets, probed, err

    # Partial schema (no camera_fov) + RPC error both fall back cleanly to legacy node_set + step=1.
    for fb_case in ("partial_schema", "rpc_error"):
        rep, nsets, probed, err = _run_case(fb_case)
        assert err is None and rep is not None and rep["ok"] is True
        assert len(nsets) == 2 and probed[0]["step"] == 1
        assert rep["tickets"][0]["probe_camera_matched"] is True

    # override=False and mismatched viewport_size both fail closed without node_set mutation.
    for bad_case in ("override_false", "bad_vp"):
        rep, nsets, probed, err = _run_case(bad_case)
        assert err is None and rep is not None and rep["ok"] is True
        assert nsets == [] and probed[0]["step"] == 0
        assert rep["tickets"][0]["probe_camera_matched"] is False and rep["tickets"][0]["world_pos"] is None

    # Transport EOF/error on tools/list MUST propagate (never silently swallowed into camera mutation!).
    rep, nsets, _probed, err = _run_case("transport_eof")
    assert rep is None and err is not None and nsets == []


# ---------------------------------------------------------------------------
# 6. Round-3 Dual-Council Regressions (R2-F1..R2-F9)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("at_creation, at_dispatch", [("1", "1"), ("1", "0"), ("0", "1")])
def test_offline_cannot_turn_a_required_review_into_an_approval(tmp_path, monkeypatch, at_creation, at_dispatch):
    png = _make_clean_png(tmp_path / "review.png", 32, 32)

    class NoDispatch:
        def evaluate_async(self, **kwargs):
            pytest.fail("A review was dispatched with the offline switch set")

    monkeypatch.setenv("FLINTWAKE_FORGE_OFFLINE", at_creation)
    router = VisualQARouter(mode="advisory", decision_adapter=NoDispatch(), review_queue_dir=tmp_path / "tickets")
    monkeypatch.setenv("FLINTWAKE_FORGE_OFFLINE", at_dispatch)
    result = router.evaluate(_clean_evidence(png))
    assert result["route"] == "HUMAN_REVIEW_QUEUE" and result["promotion_blocked"]
    assert result["advisory_mode"] == "advisory" and result["advisory_error"] == "offline"
    assert pathlib.Path(result["review_ticket_path"]).is_file()
    local = VisualQARouter(mode="offline").evaluate(_clean_evidence(png))
    assert local["route"] == "AUTO_ACCEPT" and local["advisory_mode"] == "local_only"


def test_round3_qa_gate_and_calibration_regressions(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    png = _make_clean_png(tmp_path / "r3.png", 32, 32)
    router = VisualQARouter(mode="advisory", review_queue_dir=tmp_path / "queue")

    # R2-F1a: protected_flip_diff MUST fire even when intentional_edit=False, flip_diff=None, require_flip=False!
    ev_prot = _clean_evidence(png)
    ev_prot.intentional_edit = False
    ev_prot.flip_diff = None
    ev_prot.require_flip = False
    ev_prot.protected_flip_diff = {"mean_flip": 0.25, "max_flip": 0.5, "p99_flip": 0.4, "identical": False}
    assert router.evaluate(ev_prot, mock_advisory_scores=[DecisionScore("q", "defect", 0.0, 0.0)])["route"] == "AUTO_REJECT"

    # R2-F1b: rollback MUST reject missing p99_flip AND contradictory p99_flip != 0.0 (even tiny 0.001)!
    ev_rb_miss = _clean_evidence(png)
    ev_rb_miss.is_rollback_check = True
    ev_rb_miss.flip_diff = {"mean_flip": 0.0, "max_flip": 0.0, "identical": True}
    assert router.evaluate(ev_rb_miss, mock_advisory_scores=[DecisionScore("q", "defect", 0.0, 0.0)])["route"] == "AUTO_REJECT"

    ev_rb_bad = _clean_evidence(png)
    ev_rb_bad.is_rollback_check = True
    ev_rb_bad.flip_diff = {"mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.001, "identical": True}
    assert router.evaluate(ev_rb_bad, mock_advisory_scores=[DecisionScore("q", "defect", 0.0, 0.0)])["route"] == "AUTO_REJECT"

    ev_rb_ok = _clean_evidence(png)
    ev_rb_ok.is_rollback_check = True
    ev_rb_ok.flip_diff = {"mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.0, "identical": True}
    assert router.evaluate(ev_rb_ok, mock_advisory_scores=[DecisionScore("q", "defect", 0.0, 0.0)])["route"] == "AUTO_ACCEPT"

    # R2-F2a: NaN mock_advisory_scores rejected!
    assert router.evaluate(_clean_evidence(png), mock_advisory_scores=[DecisionScore("q", "defect", math.nan, math.nan)])["route"] != "AUTO_ACCEPT"

    # R2-F2b: live advisory payload scores=[{}], max_risk=0 MUST NOT AUTO_ACCEPT!
    class _EmptyScoresAdapter:
        model = "fake"

        def evaluate(self, **_kwargs: Any) -> dict[str, Any]:
            return {"scores": [{}], "max_risk": 0.0, "cost_usd": 0.0}

        def evaluate_async(self, **kwargs: Any) -> Any:
            return ThreadPoolExecutor(max_workers=1).submit(self.evaluate, **kwargs)

    # Exercise the malformed response even if the parent runner is offline.
    monkeypatch.setenv("FLINTWAKE_FORGE_OFFLINE", "0")
    v_fake = VisualQARouter(mode="advisory", decision_adapter=_EmptyScoresAdapter(), review_queue_dir=tmp_path / "q2").evaluate(
        _clean_evidence(png)
    )
    assert v_fake["route"] == "HUMAN_REVIEW_QUEUE"
    assert v_fake["promotion_blocked"] is True
    assert v_fake["advisory_error"] == "incomplete_or_invalid_noul_scores"

    # R2-F2c: 3-way wire-ID collision produces 3 unique wire IDs!
    with GeminiDecision2Adapter(api_key="test_key_placeholder_1234567890", transport="https", cache_dir=tmp_path / "c3") as ad:
        req, mapped = ad.build_decision_request(
            text_input="collide",
            questions=[
                {"id": "a b", "type": "noul", "instructions": "1"},
                {"id": "a_b", "type": "noul", "instructions": "2"},
                {"id": "a-b", "type": "noul", "instructions": "3"},
            ],
        )
        wire_ids = [w for _o, w, _q in mapped]
        assert len(set(wire_ids)) == 3 and len(req["questions"]) == 3

        # score.probabilities validator parity (live + cache) rejects non-dict / unknown key / <2 levels!
        q_score = [("s", "sw", {"type": "score", "criteria": ["low", "high"]})]
        good_cached = {
            "cache_key": "k",
            "model": ad.model,
            "rubric_version": ad.rubric_version,
            "output_tokens": 0,
            "max_risk": 0.0,
            "scores": [],
            "choices": [],
            "score_answers": [{"question_id": "s", "score": 1.0, "max_level": 1, "confidence": 0.9, "probabilities": {"0": 0.2, "1": 0.8}, "legend": {}}],
        }
        assert ad._is_valid_cached_result(good_cached, "k", q_score) is True
        bad_nondict = dict(good_cached, score_answers=[dict(good_cached["score_answers"][0], probabilities="oops")])
        bad_key = dict(good_cached, score_answers=[dict(good_cached["score_answers"][0], probabilities={"9": 1.0})])
        assert ad._is_valid_cached_result(bad_nondict, "k", q_score) is False
        assert ad._is_valid_cached_result(bad_key, "k", q_score) is False
        assert ad._is_valid_cached_result(good_cached, "k", [("s", "sw", {"type": "score", "criteria": ["only_one"]})]) is False

        # Runaway CLI stdout killed by _run_cli_bounded byte cap!
        spam_cli = tmp_path / "spam_cli.py"
        spam_cli.write_text("#!/usr/bin/env python3\nimport sys\nsys.stdout.write('A' * 300000)\n", encoding="utf-8")
        spam_cli.chmod(0o755)
        with pytest.raises(ProviderUnavailableError, match="cap"):
            ad._run_cli_bounded([str(spam_cli)], env={}, timeout=5.0, max_bytes=4096)

    # R2-F2d: zero input tokens with image attached rejected (reservation held) + stale keep-alive socket reconnects cleanly!
    monkeypatch.setenv("FLINTWAKE_FORGE_OFFLINE", "0")
    ledger = BudgetLedger(BudgetConfig(max_usd=0.05, max_requests=20, allow_paid_api=True, offline_only=False))
    with _FakeDecisionServer() as srv:
        with GeminiDecision2Adapter(
            api_base=f"http://127.0.0.1:{srv.port}/v1beta",
            api_key="test_key_placeholder_1234567890",
            transport="https",
            budget=ledger,
            allow_http_localhost=True,
            timeout_sec=5.0,
        ) as ad2:
            # First call opens keep-alive socket; simulate server closing idle socket before next POST.
            ad2.evaluate(text_input="warm", questions=[{"id": "q", "type": "noul", "instructions": "x?"}])
            srv.httpd.socket.settimeout(0.1)
            # Trigger server FIN by calling shutdown on accepted conn indirectly via raw spoof on client? Better: monkeypatch _is_idle_socket_stale!
            old_conn = ad2._conn
            monkeypatch.setattr(ad2, "_is_idle_socket_stale", lambda _c: True)
            res_ok = ad2.evaluate(text_input="after stale", questions=[{"id": "q", "type": "noul", "instructions": "x?"}])
            assert res_ok["transport"] == "https" and ad2._conn is not old_conn
            monkeypatch.undo()
            monkeypatch.setenv("FLINTWAKE_FORGE_OFFLINE", "0")

            # Zero input tokens with image attached fails closed!
            orig_post = ad2._post_https_keepalive
            ad2._post_https_keepalive = lambda _b, _k: {  # type: ignore[method-assign]
                "answers": {"q": {"type": "noul", "noul": 0.1, "confidence": 0.9}},
                "usage": {"total_input_tokens": 0, "total_output_tokens": 0, "total_tokens": 0},
            }
            spent_before = ledger.spent_usd
            with pytest.raises(AssetValidationError, match="input tokens|total_input_tokens"):
                ad2.evaluate(text_input="img", image_paths=[png], questions=[{"id": "q", "type": "noul", "instructions": "x?"}])
            assert ledger.spent_usd >= spent_before + DEFAULT_ESTIMATED_MAX_USD - 1e-9
            ad2._post_https_keepalive = orig_post  # type: ignore[method-assign]

    # R4-F6: duplicate advisory question_id test using COMPLETE DEFAULT_VISUAL_RUBRIC IDs + positive control!
    rubric_noul_ids = [str(q["id"]) for q in DEFAULT_VISUAL_RUBRIC if str(q.get("type", "noul")).lower() == "noul"]
    assert len(rubric_noul_ids) >= 1

    class _RubricAdapter:
        model = "rubric-test"

        def __init__(self, duplicate: bool) -> None:
            self.duplicate = duplicate

        def evaluate(self, **_kwargs: Any) -> dict[str, Any]:
            scores = [{"question_id": qid, "risk": 0.02} for qid in rubric_noul_ids]
            if self.duplicate:
                scores[0]["risk"] = 0.95
                scores.append({"question_id": rubric_noul_ids[0], "risk": 0.0})
            return {"scores": scores, "max_risk": 0.0}

        def evaluate_async(self, **kwargs: Any) -> Any:
            return ThreadPoolExecutor(max_workers=1).submit(self.evaluate, **kwargs)

    v_ctrl = VisualQARouter(mode="advisory", decision_adapter=_RubricAdapter(False), review_queue_dir=tmp_path / "q_ctrl").evaluate(
        _clean_evidence(png)
    )
    assert v_ctrl["route"] == "AUTO_ACCEPT" and v_ctrl["promotion_blocked"] is False
    v_dup = VisualQARouter(mode="advisory", decision_adapter=_RubricAdapter(True), review_queue_dir=tmp_path / "q_dup").evaluate(
        _clean_evidence(png)
    )
    assert v_dup["route"] == "HUMAN_REVIEW_QUEUE" and v_dup["promotion_blocked"] is True
    assert v_dup["advisory_error"] == "incomplete_or_invalid_noul_scores"

    # R5-F5 / R6-F3: dangling symlink calibration output rejected BEFORE constructing paid adapter!
    dangling_cal = tmp_path / "dangling_cal.json"
    dangling_cal.symlink_to(tmp_path / "nonexistent_target.json")
    def _no_adapter(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("GeminiDecision2Adapter must not be constructed on invalid output path")
    with monkeypatch.context() as mp:
        mp.setattr(cal_mod, "GeminiDecision2Adapter", _no_adapter)
        with pytest.raises((FileExistsError, AssetValidationError)):
            run_calibration(output_path=dangling_cal, dry_run=False, samples=[])
        cal_dir_dest = tmp_path / "cal_is_dir"
        cal_dir_dest.mkdir()
        with pytest.raises(FileExistsError):
            run_calibration(output_path=cal_dir_dest, dry_run=False, overwrite=True, samples=[])

    # R3-F4: rollback propagates to protected_flip_diff + non-rollback FLIP order/range + top-level provider_error!
    ev_rb_prot = _clean_evidence(png)
    ev_rb_prot.is_rollback_check = True
    ev_rb_prot.protected_flip_diff = {"mean_flip": 0.001, "max_flip": 0.001, "p99_flip": 0.001, "identical": False}
    assert router.evaluate(ev_rb_prot, mock_advisory_scores=[DecisionScore("q", "defect", 0.0, 0.0)])["route"] == "AUTO_REJECT"

    for bad_flip in (
        {"mean_flip": 0.002, "max_flip": 0.001, "p99_flip": 0.001, "identical": False},
        {"mean_flip": 0.0, "max_flip": 1.2, "p99_flip": 0.0, "identical": False},
        {"mean_flip": 0.0, "max_flip": 0.0, "p99_flip": 0.001, "identical": True},
    ):
        ev_bf = _clean_evidence(png)
        ev_bf.flip_diff = bad_flip
        assert router.evaluate(ev_bf, mock_advisory_scores=[DecisionScore("q", "defect", 0.0, 0.0)])["route"] == "AUTO_REJECT"

    ev_pe = _clean_evidence(png)
    ev_pe.scene_lint = {"geometry_lint_enabled": True, "budget_truncated": False, "provider_error": "boom", "findings": []}
    assert router.evaluate(ev_pe, mock_advisory_scores=[DecisionScore("q", "defect", 0.0, 0.0)])["route"] == "AUTO_REJECT"

    # R3-F4: cached image result with total_input_tokens == 0 rejected!
    with GeminiDecision2Adapter(api_key="test_key_placeholder_1234567890", transport="https") as ad3:
        zero_img_cache = {
            "cache_key": "ck",
            "output_tokens": 0,
            "max_risk": 0.0,
            "scores": [],
            "choices": [],
            "score_answers": [],
            "usage": {"total_input_tokens": 0, "total_output_tokens": 0},
        }
        assert ad3._is_valid_cached_result(zero_img_cache, "ck", [], require_nonzero_input_tokens=True) is False

    # R2-F3: calibrate_decision2 --dry-run preserves BOTH existing ledger AND existing summary JSON, and live refuses overwrite!
    out_json = tmp_path / "cal_summary.json"
    out_json.write_text('{"keep": "summary"}\n', encoding="utf-8")
    cal_ledger = tmp_path / "calibration_ledger.json"
    cal_ledger.write_text('{"keep": "ledger"}\n', encoding="utf-8")
    samples = [{"id": "s1", "scene": "t", "label": "defect", "expected_category": "none", "path": str(png)}]
    assert run_calibration(output_path=out_json, dry_run=True, samples=samples)["dry_run"] is True
    assert out_json.read_text(encoding="utf-8") == '{"keep": "summary"}\n'
    assert cal_ledger.read_text(encoding="utf-8") == '{"keep": "ledger"}\n'
    with pytest.raises(FileExistsError):
        run_calibration(output_path=out_json, dry_run=False, samples=samples)


def test_round3_defect_hunter_material_bench_scaffold_and_blender(tmp_path: pathlib.Path) -> None:
    # --- R2-F4: defect_hunter strict manifest + camera restore failure ---
    sd = tmp_path / "dh_sweep"
    sd.mkdir()
    sheet = _make_clean_png(sd / "contact_sheet.png", 64, 32)
    v0 = _make_clean_png(sd / "view_00.png", 32, 32)
    base_view = {
        "index": 0, "name": "v0", "file": v0.name, "pos": [0.0, 1.0, 3.0], "look_at": [0.0, 0.0, 0.0],
        "fov": 50.0, "width": 32, "height": 32, "pixel_sha256": _png_rgba8_sha256(v0),
        "tile_rect": {"x": 0, "y": 0, "w": 32, "h": 32},
    }
    spy = _MockHunterAdapter({})
    for bad_manifest, err_sub in [
        ({"dir": str(sd), "contact_sheet": "contact_sheet.png", "shader_error_count": 0, "view_count": 1, "views": [base_view]}, "render_invalid"),
        ({"dir": str(sd), "contact_sheet": "contact_sheet.png", "render_valid": True, "view_count": 1, "views": [base_view]}, "shader_error_count"),
        ({"dir": str(sd), "contact_sheet": "contact_sheet.png", "render_valid": True, "shader_error_count": 0, "views": [base_view]}, "view_count"),
        ({"dir": str(sd), "contact_sheet": "contact_sheet.png", "render_valid": True, "shader_error_count": 0, "view_count": 1, "views": ["not_a_dict"]}, "malformed_view_index"),
        ({"dir": str(sd), "contact_sheet": "contact_sheet.png", "render_valid": True, "shader_error_count": 0, "view_count": 1, "views": [dict(base_view, pixel_sha256="NOT_HEX")]}, "pixel_sha256"),
        ({"dir": str(sd), "contact_sheet": "contact_sheet.png", "render_valid": True, "shader_error_count": 0, "view_count": 1, "views": [dict(base_view, pixel_sha256="b" * 64)]}, "pixel_sha256_mismatch"),
        ({"dir": str(sd), "contact_sheet": "contact_sheet.png", "render_valid": True, "shader_error_count": 0, "view_count": 2, "views": [base_view, dict(base_view, index=1, tile_rect={"x": 16, "y": 0, "w": 32, "h": 32})]}, "overlap"),
    ]:
        (sd / "manifest.json").write_text(json.dumps(bad_manifest), encoding="utf-8")
        r = hunt_defects(sweep_dir=sd, out_dir=tmp_path / "dh_out", adapter=spy)
        assert r["ok"] is False and any(err_sub in e for e in r["errors"]), (err_sub, r)
    assert spy.calls == 0

    # R4-F6: off-YZ-plane 85 deg zenith test (fails under 0.99 cutoff, passes under 0.999f matching agent_orbit_sweep.cpp!).
    rad85 = math.radians(85.0)
    az30 = math.radians(30.0)
    xf85 = _look_at_transform(
        [5.0 * math.cos(rad85) * math.sin(az30), 5.0 * math.sin(rad85), 5.0 * math.cos(rad85) * math.cos(az30)],
        [0.0, 0.0, 0.0],
    )
    # With up_hint=(0,1,0), bx = norm((0,1,0) x bz) lies strictly in XZ plane so bx.y == 0!
    assert abs(xf85[1]) < 1e-9

    # Non-bare view filename rejected!
    (sd / "sub").mkdir()
    _make_clean_png(sd / "sub" / "v.png", 32, 32)
    (sd / "manifest.json").write_text(json.dumps({
        "dir": str(sd), "contact_sheet": "contact_sheet.png", "render_valid": True, "shader_error_count": 0, "view_count": 1,
        "views": [dict(base_view, file="sub/v.png")],
    }), encoding="utf-8")
    with pytest.raises(AssetValidationError):
        hunt_defects(sweep_dir=sd, adapter=spy)

    # Also verify ortho/custom-proj/offset/keep_aspect refusal, nested probe camera mismatch, restore read-back mismatch, and invalid redraw!
    for dh_case, expected_ok, expected_err in (
        ("ortho", True, None),
        ("custom_proj_meta", True, None),
        ("h_offset", True, None),
        ("keep_aspect", True, None),
        ("probe_cam_missing", True, None),
        ("probe_cam_custom", True, None),
        ("probe_cam_ortho", True, None),
        ("probe_cam_fov_bad", True, None),
        ("probe_cam_path_bad", True, None),
        ("probe_cam_fwd_missing", True, None),
        ("probe_cam_fwd_bad", True, None),
        ("probe_cam_origin_bad", True, None),
        ("probe_cam_good", True, None),
        ("rb_mismatch", False, "camera_restore_readback_mismatch"),
        ("redraw_invalid", False, "camera_restore_redraw_failed"),
        ("exc_restore", False, "exc_probe"),
    ):
        case_sock = tmp_path / f"dh_{dh_case}.sock"
        stop_c = threading.Event()
        ready_c = threading.Event()
        moved_c = 0
        c_gt_exp = _look_at_transform(base_view["pos"], base_view["look_at"])
        c_fwd_exp = [-c_gt_exp[6], -c_gt_exp[7], -c_gt_exp[8]]

        def _case_srv(
            mode: str = dh_case,
            sp: pathlib.Path = case_sock,
            se: threading.Event = stop_c,
            re_evt: threading.Event = ready_c,
            gt_exp: list[float] = c_gt_exp,
            fwd_exp: list[float] = c_fwd_exp,
        ) -> None:
            nonlocal moved_c
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sp))
            srv.listen(1)
            re_evt.set()
            srv.settimeout(0.2)
            try:
                conn = None
                while not se.is_set() and conn is None:
                    try:
                        conn, _ = srv.accept()
                    except socket.timeout:
                        continue
                if conn is None:
                    return
                buf = b""
                nset = 0
                with conn:
                    conn.settimeout(0.2)
                    while not se.is_set():
                        try:
                            chunk = conn.recv(65536)
                        except socket.timeout:
                            continue
                        if not chunk:
                            break
                        buf += chunk
                        while b"\n" in buf:
                            raw, buf = buf.split(b"\n", 1)
                            req = json.loads(raw.decode("utf-8"))
                            if "id" not in req:
                                continue
                            if req["method"] == "initialize":
                                res = {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "c", "version": "0"}}
                            elif req["method"] == "tools/list":
                                res = {"tools": []}
                            else:
                                tn = req["params"]["name"]
                                if tn == "orbit_sweep":
                                    body = {"dir": str(sd), "contact_sheet": "contact_sheet.png", "cols": 2, "rows": 1, "view_count": 1, "render_valid": True, "shader_error_count": 0, "views": [base_view], "diag_viewports": {"viewports": [{"active_camera_3d": "/Cam"}]}}
                                elif tn == "node_inspect":
                                    proj = 1 if mode == "ortho" else 0
                                    if mode == "rb_mismatch" and nset >= 2:
                                        gx = [1,0,0,0,1,0,0,0,1,9,9,9]
                                    elif (mode.startswith("probe_cam_") or mode == "exc_restore") and nset == 1:
                                        gx = list(gt_exp)
                                    else:
                                        gx = [1,0,0,0,1,0,0,0,1,0,0,0]
                                    props: dict[str, Any] = {"transform": [1,0,0,0,1,0,0,0,1,0,0,0], "global_transform": gx, "fov": 50.0, "projection": proj}
                                    if mode == "custom_proj_meta":
                                        props["metadata/flintwake_custom_projection"] = True
                                    elif mode == "h_offset":
                                        props["h_offset"] = 0.25
                                    elif mode == "keep_aspect":
                                        props["keep_aspect"] = 0
                                    body = {"properties": props}
                                elif tn == "node_set":
                                    nset += 1
                                    moved_c = nset
                                    body = {"ok": True}
                                elif tn == "capture_frame":
                                    body = {"ok": True, "render_valid": mode not in ("redraw_invalid", "exc_restore")}
                                elif tn == "render_pixel_probe":
                                    if mode == "exc_restore":
                                        # Abrupt EOF after camera mutated forces except BaseException restore path!
                                        conn.sendall((json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"content": [{"type": "text", "text": "not-json"}], "isError": False}}) + "\n").encode("utf-8"))
                                        continue
                                    cam_obj: dict[str, Any] = {
                                        "path": "/WrongCam" if mode == "probe_cam_path_bad" else "/Cam",
                                        "origin": [99.0, 0.0, 0.0] if mode == "probe_cam_origin_bad" else list(base_view["pos"]),
                                        "forward": [0.0, 1.0, 0.0] if mode == "probe_cam_fwd_bad" else list(fwd_exp),
                                        "fov": 65.0 if mode == "probe_cam_fov_bad" else 50.0,
                                        "is_orthogonal": mode == "probe_cam_ortho",
                                        "has_custom_projection": mode == "probe_cam_custom",
                                    }
                                    if mode == "probe_cam_fwd_missing":
                                        del cam_obj["forward"]
                                    body = {"render_valid": True, "hits": []}
                                    if mode != "probe_cam_missing":
                                        body["camera"] = cam_obj
                                else:
                                    body = {"render_valid": True, "hits": []}
                                res = {"content": [{"type": "text", "text": json.dumps(body)}], "isError": False}
                            conn.sendall((json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}) + "\n").encode("utf-8"))
            finally:
                srv.close()

        ct = threading.Thread(target=_case_srv, daemon=True)
        ct.start()
        try:
            assert ready_c.wait(timeout=3.0)
            if dh_case == "exc_restore":
                with pytest.raises(json.JSONDecodeError) as exc_info:
                    hunt_defects(socket_path=str(case_sock), out_dir=tmp_path / f"dh_out_{dh_case}", adapter=_MockHunterAdapter({0: "TL"}))
                assert moved_c == 2 and any("camera_restore_error=camera_restore_redraw_failed" in n for n in getattr(exc_info.value, "__notes__", []))
            else:
                crep = hunt_defects(socket_path=str(case_sock), out_dir=tmp_path / f"dh_out_{dh_case}", adapter=_MockHunterAdapter({0: "TL"}))
                assert crep["ok"] is expected_ok, (dh_case, crep)
                if dh_case in ("ortho", "custom_proj_meta", "h_offset", "keep_aspect"):
                    assert moved_c == 0 and crep["tickets"][0]["probe_camera_matched"] is False
                elif dh_case == "probe_cam_good":
                    assert crep["tickets"][0]["probe_camera_matched"] is True, (dh_case, crep)
                elif dh_case.startswith("probe_cam_"):
                    assert crep["tickets"][0]["probe_camera_matched"] is False, (dh_case, crep)
                else:
                    assert crep["promotion_blocked"] is True and expected_err in crep["errors"], (dh_case, crep)
        finally:
            stop_c.set()
            ct.join(timeout=3.0)

    # Restore RPC failure MUST flip ok=False and promotion_blocked=True in returned report + repair_tickets.json!
    (sd / "manifest.json").write_text(json.dumps({
        "dir": str(sd), "contact_sheet": "contact_sheet.png", "render_valid": True, "shader_error_count": 0, "view_count": 1, "views": [base_view],
    }), encoding="utf-8")
    rf_sock = tmp_path / "rf_mcp.sock"
    stop_evt = threading.Event()
    set_calls = 0

    def _rf_server() -> None:
        nonlocal set_calls
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(rf_sock))
        srv.listen(1)
        srv.settimeout(0.2)
        try:
            conn = None
            while not stop_evt.is_set() and conn is None:
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
            if conn is None:
                return
            buf = b""
            with conn:
                conn.settimeout(0.2)
                while not stop_evt.is_set():
                    try:
                        chunk = conn.recv(65536)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        req = json.loads(raw.decode("utf-8"))
                        if "id" not in req:
                            continue
                        if req["method"] == "initialize":
                            res = {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "rf", "version": "0"}}
                        elif req["method"] == "tools/list":
                            res = {"tools": []}
                        else:
                            tn = req["params"]["name"]
                            if tn == "orbit_sweep":
                                body = {"dir": str(sd), "contact_sheet": "contact_sheet.png", "cols": 2, "rows": 1, "view_count": 1, "render_valid": True, "shader_error_count": 0, "views": [base_view], "diag_viewports": {"viewports": [{"active_camera_3d": "/Cam"}]}}
                                res = {"content": [{"type": "text", "text": json.dumps(body)}], "isError": False}
                            elif tn == "node_inspect":
                                res = {"content": [{"type": "text", "text": json.dumps({"properties": {"transform": [1,0,0,0,1,0,0,0,1,0,0,0], "global_transform": [1,0,0,0,1,0,0,0,1,0,0,0], "fov": 50.0, "projection": 0}})}], "isError": False}
                            elif tn == "node_set":
                                set_calls += 1
                                res = {"content": [{"type": "text", "text": json.dumps({"ok": set_calls == 1})}], "isError": set_calls > 1}
                            else:
                                res = {"content": [{"type": "text", "text": json.dumps({"render_valid": True, "hits": []})}], "isError": False}
                        conn.sendall((json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}) + "\n").encode("utf-8"))
        finally:
            srv.close()

    th = threading.Thread(target=_rf_server, daemon=True)
    th.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not rf_sock.exists():
            time.sleep(0.01)
        rf_out = tmp_path / "rf_tickets"
        rf_rep = hunt_defects(socket_path=str(rf_sock), out_dir=rf_out, adapter=_MockHunterAdapter({0: "TL"}))
        assert rf_rep["ok"] is False and rf_rep["promotion_blocked"] is True
        assert "camera_restore_failed" in rf_rep["errors"]
        disk_rep = json.loads((rf_out / "repair_tickets.json").read_text(encoding="utf-8"))
        assert disk_rep["ok"] is False
    finally:
        stop_evt.set()
        th.join(timeout=3.0)

    # --- R2-F5: MaterialBench newline name, normal_height_corr_unavailable, failed channel absent project/, EXR header checks ---
    good_maps = _make_dome_pbr_set(tmp_path / "mb_good", size=32)
    with pytest.raises(AssetValidationError):
        run_material_bench(good_maps, tmp_path / "mb_nl", material_name="stone\n")

    flat_h = tmp_path / "flat_h.png"
    flat_h.write_bytes(encode_png_gray16(32, 32, [32768] * (32 * 32)))
    flat_h_maps = dict(good_maps, height=flat_h)
    mb_fail_dir = tmp_path / "mb_fail_absent"
    mb_fail_rep = run_material_bench(flat_h_maps, mb_fail_dir, material_name="flat_h_mat", live_render=False)
    assert mb_fail_rep["ok"] is False
    assert mb_fail_rep["channels"]["normal"]["ok"] is False
    assert "normal_height_corr_unavailable" in mb_fail_rep["channels"]["normal"]["findings"]
    assert not (mb_fail_dir / "project").exists()
    assert (mb_fail_dir / "material_bench_report.json").is_file()

    # Tiled EXR flag (0x200) and xSampling=2 and overlapping scanline offset rejected!
    exr_maps = _make_dome_pbr_set(tmp_path / "mb_exr", size=16, use_exr_height=True)
    raw_exr = bytearray(exr_maps["height"].read_bytes())
    tiled_exr = tmp_path / "tiled.exr"
    b_tiled = bytearray(raw_exr)
    struct.pack_into("<I", b_tiled, 4, 2 | 0x200)
    tiled_exr.write_bytes(bytes(b_tiled))
    assert check_pbr_maps_deterministic(dict(exr_maps, height=tiled_exr))["height"]["ok"] is False

    xsamp_exr = tmp_path / "xsamp2.exr"
    b_xs = bytearray(raw_exr)
    # Patch channel list xSampling (right after "R\x00" + pixel_type(4) + pLinear(1) + reserved(3)).
    r_idx = b_xs.index(b"channels\x00")
    ch_off = r_idx + len(b"channels\x00chlist\x00") + 4 + len(b"R\x00") + 4 + 1 + 3
    struct.pack_into("<i", b_xs, ch_off, 2)
    xsamp_exr.write_bytes(bytes(b_xs))
    assert check_pbr_maps_deterministic(dict(exr_maps, height=xsamp_exr))["height"]["ok"] is False

    # Walk EXR header attributes cleanly to the real terminating NUL byte (NOT inside an attribute length!).
    ov_exr = tmp_path / "overlap_off.exr"
    b_ov = bytearray(raw_exr)
    ep = 8
    while ep < len(b_ov):
        if b_ov[ep] == 0:
            ep += 1
            break
        ep = b_ov.index(0, ep) + 1  # attr name
        ep = b_ov.index(0, ep) + 1  # attr type
        alen = struct.unpack_from("<I", b_ov, ep)[0]
        ep += 4 + alen
    row0_off = struct.unpack_from("<Q", b_ov, ep)[0]
    row1_off = row0_off + 8
    struct.pack_into("<Q", b_ov, ep + 8, row1_off)
    struct.pack_into("<ii", b_ov, row1_off, 1, 16 * 4)
    ov_exr.write_bytes(bytes(b_ov))
    ov_res = check_pbr_maps_deterministic(dict(exr_maps, height=ov_exr))["height"]
    assert ov_res["ok"] is False and any("overlap" in f.lower() for f in ov_res["findings"]), ov_res

    # R4-F4 / R5-F5: rebase scanline offsets on dup_par_exr + assert "duplicate"; reject lineOrder=2 & chlist trailing bytes!
    dup_par_exr = tmp_path / "dup_par.exr"
    b_dp = bytearray(raw_exr)
    par_attr = b"pixelAspectRatio\x00float\x00" + struct.pack("<If", 4, 1.0)
    b_dp_new = bytearray(b_dp[: ep - 1]) + par_attr + bytearray(b_dp[ep - 1 :])
    ep_new = ep + len(par_attr)
    for r_i in range(16):
        old_o = struct.unpack_from("<Q", b_dp_new, ep_new + r_i * 8)[0]
        struct.pack_into("<Q", b_dp_new, ep_new + r_i * 8, old_o + len(par_attr))
    dup_par_exr.write_bytes(bytes(b_dp_new))
    dp_res = check_pbr_maps_deterministic(dict(exr_maps, height=dup_par_exr))["height"]
    assert dp_res["ok"] is False and any("duplicate" in f.lower() for f in dp_res["findings"]), dp_res

    bad_lo_exr = tmp_path / "bad_lo.exr"
    b_lo = bytearray(raw_exr)
    lo_idx = b_lo.index(b"lineOrder\x00lineOrder\x00") + len(b"lineOrder\x00lineOrder\x00") + 4
    b_lo[lo_idx] = 2  # RANDOM_Y is tiled-only!
    bad_lo_exr.write_bytes(bytes(b_lo))
    lo_res = check_pbr_maps_deterministic(dict(exr_maps, height=bad_lo_exr))["height"]
    assert lo_res["ok"] is False and any("lineorder" in f.lower() for f in lo_res["findings"]), lo_res

    bad_ch_exr = tmp_path / "bad_ch_trail.exr"
    b_ch = bytearray(raw_exr)
    ch_len_off = b_ch.index(b"channels\x00chlist\x00") + len(b"channels\x00chlist\x00")
    old_ch_len = struct.unpack_from("<I", b_ch, ch_len_off)[0]
    struct.pack_into("<I", b_ch, ch_len_off, old_ch_len + 1)
    ch_end = ch_len_off + 4 + old_ch_len
    b_ch_new = bytearray(b_ch[:ch_end]) + b"\x00" + bytearray(b_ch[ch_end:])
    bad_ch_exr.write_bytes(bytes(b_ch_new))
    ch_res = check_pbr_maps_deterministic(dict(exr_maps, height=bad_ch_exr))["height"]
    assert ch_res["ok"] is False and any("trailing" in f.lower() for f in ch_res["findings"]), ch_res

    # R3-F1: MaterialBench empty pre-existing dest succeeds; symlinked marker rejected; top-level provider_error vetoed!
    mb_empty = tmp_path / "mb_empty_ok"
    (mb_empty / "project").mkdir(parents=True)
    assert run_material_bench(good_maps, mb_empty, material_name="empty_ok", live_render=False)["ok"] is True

    mb_sym_mk = tmp_path / "mb_sym_mk"
    (mb_sym_mk / "project").mkdir(parents=True)
    real_mk = tmp_path / "real_mk"
    real_mk.write_text("fake\n", encoding="utf-8")
    (mb_sym_mk / "project" / MATERIAL_BENCH_MARKER).symlink_to(real_mk)
    with pytest.raises(FileExistsError):
        run_material_bench(good_maps, mb_sym_mk, material_name="sym_mk", overwrite=True)

    assert _scene_lint_has_errors({"geometry_lint_enabled": True, "budget_truncated": False, "provider_error": "boom", "findings": []}) is True

    # R3-F2 / R4-F6: orchestrator newly created isolated_xdg_dir gets mode 0700 even under umask 0002 (temp GPU lock!).
    old_umask = os.umask(0o002)
    old_lock = fw_orchestrator.NVIDIA_GPU_LOCK
    fw_orchestrator.NVIDIA_GPU_LOCK = tmp_path / "test_umask_gpu.lock"
    try:
        xdg_fresh = tmp_path / "fresh_xdg_umask"
        noop_bin = tmp_path / "noop_eng"
        noop_bin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        noop_bin.chmod(0o755)
        try:
            with FlintwakeSession(tmp_path, editor_bin=noop_bin, run_dir=tmp_path / "noop_run", isolated_xdg_dir=xdg_fresh):
                pass
        except Exception:
            pass
        assert xdg_fresh.is_dir() and stat.S_IMODE(xdg_fresh.stat().st_mode) == 0o700
    finally:
        fw_orchestrator.NVIDIA_GPU_LOCK = old_lock
        os.umask(old_umask)

    # R4-F3: scaffold overwrite=True works on fresh dir AND refuses symlinked generated subdir under dest!
    fresh_ow = tmp_path / "fresh_ow_game"
    assert scaffold_new_game("fresh-ow", fresh_ow, overwrite=True, build_check=False)["ok"] is True
    assert scaffold_new_game("fresh-ow", fresh_ow, overwrite=True, build_check=False)["ok"] is True
    sym_sc = tmp_path / "sym_sc_game"
    scaffold_new_game("sym-sc", sym_sc, build_check=False)
    outside_sub = tmp_path / "outside_src"
    outside_sub.mkdir()
    (sym_sc / "src" / "Main.cs").unlink()
    (sym_sc / "src").rmdir()
    (sym_sc / "src").symlink_to(outside_sub)
    with pytest.raises(ValueError, match="symlink"):
        scaffold_new_game("sym-sc", sym_sc, overwrite=True, build_check=False)

    # R5-F4: symlinked local-data/qa rejected on overwrite=True; symlinked verify.sh leaves earlier files unchanged!
    sym_qa = tmp_path / "sym_qa_game"
    scaffold_new_game("sym-qa", sym_qa, build_check=False)
    (sym_qa / "local-data" / "qa").rmdir()
    (sym_qa / "local-data" / "qa").symlink_to(tmp_path / "outside_src")
    with pytest.raises(ValueError, match="symlink"):
        scaffold_new_game("sym-qa", sym_qa, overwrite=True, build_check=False)

    sym_vf = tmp_path / "sym_vf_game"
    scaffold_new_game("sym-vf", sym_vf, build_check=False)
    (sym_vf / "project.godot").write_text("; sentinel\n", encoding="utf-8")
    (sym_vf / "verify.sh").unlink()
    (sym_vf / "verify.sh").symlink_to(tmp_path / "outside_src" / "verify.sh")
    with pytest.raises(ValueError, match="symlink"):
        scaffold_new_game("sym-vf", sym_vf, overwrite=True, build_check=False)
    assert (sym_vf / "project.godot").read_text(encoding="utf-8") == "; sentinel\n"
    assert "FLINTWAKE_GPU_LOCK" in (sym_qa / "scripts" / "launch_offscreen.sh").read_text(encoding="utf-8")

    # --- R2-F6 / R3-F5: scaffold reserved slugs, newline slug rejection, temp GPU lock & verify.sh suite ---
    assert scaffold_new_game("godot-sharp", tmp_path / "gs_game", build_check=False)["assembly_name"] == "GodotSharpGame"
    assert scaffold_new_game("godot-sharp-editor", tmp_path / "gse_game", build_check=False)["assembly_name"] == "GodotSharpEditorGame"
    assert scaffold_new_game("godot-plugins", tmp_path / "gp_game", build_check=False)["assembly_name"] == "GodotPluginsGame"
    with pytest.raises(ValueError):
        scaffold_new_game("bad-slug\n", tmp_path / "bad_nl_slug", build_check=False)
    # Linux limits a pathname Unix socket to 107 bytes. The checkout can be much deeper.
    sc_dir = tmp_path / ("verify_exec_game_" + "x" * 110)
    scaffold_new_game("verify-exec", sc_dir, build_check=False)
    fake_bin_dir = tmp_path / "fake_tools"
    fake_bin_dir.mkdir()
    fake_dotnet = fake_bin_dir / "dotnet"
    fake_dotnet.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_dotnet.chmod(0o755)
    fake_fw = fake_bin_dir / "flintwake_stub"
    fake_fw.write_text(
        """#!/usr/bin/env python3
import json, os, pathlib, signal, socket, sys
args = sys.argv[1:]
if "--validate-shaders" in args:
    raise SystemExit(0)
mode = os.environ.get("FW_STUB_MODE", "ok")
sock = err_fd = None
for a in args:
    if a.startswith("--mcp-socket="): sock = pathlib.Path(a.split("=", 1)[1])
    elif a.startswith("--error-fd="): err_fd = int(a.split("=", 1)[1])
pathlib.Path(__file__).with_name("socket-path").write_text(str(sock))
stop = False
signal.signal(signal.SIGTERM, lambda *_: globals().update(stop=True))
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(str(sock))
os.chmod(sock, 0o600)
srv.listen(1)
srv.settimeout(0.1)
while not stop:
    try:
        conn, _ = srv.accept()
    except socket.timeout:
        continue
    with conn:
        conn.settimeout(0.1)
        buf = b""
        while not stop:
            try:
                ch = conn.recv(65536)
            except socket.timeout:
                continue
            if not ch: break
            buf += ch
            while b"\\n" in buf:
                ln, buf = buf.split(b"\\n", 1)
                req = json.loads(ln.decode())
                if "id" not in req: continue
                if req["method"] == "initialize":
                    res = {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "stub", "version": "0"}}
                else:
                    tn = req["params"]["name"]
                    if tn == "step_frames":
                        if mode == "empty_content":
                            res = {"content": [], "isError": False}
                        elif mode == "empty_step":
                            res = {"content": [{"type": "text", "text": "{}"}], "isError": False}
                        else:
                            res = {"content": [{"type": "text", "text": json.dumps({"process_frames_stepped": 2})}], "isError": False}
                    elif tn == "scene_lint":
                        findings = [{"code": "mesh_clipping", "severity": "warning"}] if mode == "warn_clip" else ([{}] if mode == "empty_finding" else [])
                        res = {"content": [{"type": "text", "text": json.dumps({"geometry_lint_enabled": True, "budget_truncated": False, "invalid_triangles": 0, "findings": findings})}], "isError": False}
                    else:
                        res = {"content": [{"type": "text", "text": "{}"}], "isError": False}
                conn.sendall((json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}) + "\\n").encode())
srv.close()
if err_fd is not None:
    recs = [{"type": "vk_validation", "is_sync_hazard": True}] if mode == "bad_summary" else []
    err_val = False if mode == "bool_counter" else 0
    recs.append({"type": "run_summary", "clean_shutdown": mode != "bad_summary", "errors": err_val, "shader_errors": 0, "dropped_errors": 0, "dropped_telemetry": 0,
                 "script_errors": int(mode == "script_error"), "exit_code": 2 if mode == "bad_exit" else 0})
    if mode == "missing_exit":
        del recs[-1]["exit_code"]
    os.write(err_fd, ("\\n".join(json.dumps(r) for r in recs) + "\\n").encode())
""",
        encoding="utf-8",
    )
    fake_fw.chmod(0o755)
    base_env = dict(
        os.environ,
        FLINTWAKE_BIN=str(fake_fw),
        FLINTWAKE_GPU_LOCK=str(tmp_path / "test_gpu.lock"),
        PATH=f"{fake_bin_dir}:{os.environ.get('PATH', '')}",
    )
    # Execute verify.sh from an unrelated cwd (tmp_path) to prove `cd "$ROOT"` keeps dotnet global.json discovery intact!
    ok_run = subprocess.run(["bash", str(sc_dir / "verify.sh")], cwd=str(tmp_path), env=dict(base_env, FW_STUB_MODE="ok"), capture_output=True, text=True, timeout=20)
    assert ok_run.returncode == 0 and "SCAFFOLD_VERIFY_PASS" in ok_run.stdout, ok_run.stderr
    socket_path = pathlib.Path((fake_bin_dir / "socket-path").read_text())
    assert len(os.fsencode(socket_path)) <= 107 and not socket_path.parent.exists()
    assert "cd \"$ROOT\"" in (sc_dir / "verify.sh").read_text(encoding="utf-8")
    for fail_mode, expected_err in (
        ("empty_content", "empty/non-text"),
        ("empty_step", "unexpected step_frames"),
        ("warn_clip", "hard veto findings"),
        ("empty_finding", "hard veto findings"),
        ("bad_summary", "Vulkan sync/validation"),
        ("bool_counter", "invalid terminal run_summary"),
        ("bad_exit", "invalid terminal run_summary"),
        ("missing_exit", "invalid terminal run_summary"),
        ("script_error", "invalid terminal run_summary"),
    ):
        bad_run = subprocess.run(["bash", str(sc_dir / "verify.sh")], cwd=str(tmp_path), env=dict(base_env, FW_STUB_MODE=fail_mode), capture_output=True, text=True, timeout=20)
        assert bad_run.returncode != 0 and expected_err in (bad_run.stderr + bad_run.stdout), (fail_mode, bad_run.stderr, bad_run.stdout)
        assert not pathlib.Path((fake_bin_dir / "socket-path").read_text()).parent.exists()

    # --- R2-F7 / R3-F6: blender_worker containment, open-mesh non-containment, segment cap, client _call drop ---
    broot = tmp_path / "bw_r3"
    broot.mkdir()
    sysexit_py = broot / "try_exit.py"
    sysexit_py.write_text("raise SystemExit(0)\n", encoding="utf-8")
    open_box_py = broot / "make_open_box.py"
    open_box_py.write_text(
        "bm = bmesh.new()\n"
        "bmesh.ops.create_cube(bm, size=4.0)\n"
        "bm.faces.ensure_lookup_table()\n"
        "bm.faces.remove(bm.faces[0])\n"
        "mesh = bpy.data.meshes.new('OpenBox')\n"
        "bm.to_mesh(mesh)\n"
        "bm.free()\n"
        "obj = bpy.data.objects.new('OpenBox', mesh)\n"
        "bpy.context.scene.collection.objects.link(obj)\n",
        encoding="utf-8",
    )
    with BlenderWorkerClient(broot, idle_timeout_sec=30.0) as bw:
        bw.build(
            [
                {"type": "cube", "name": "OuterCube", "size": [4.0, 4.0, 4.0], "location": [0.0, 0.0, 0.0]},
                {"type": "cube", "name": "InnerCube", "size": [1.0, 1.0, 1.0], "location": [0.0, 0.0, 0.0]},
            ],
            reset_first=True,
        )
        insp = bw.inspect_scene()
        cmap = {(c["a"], c["b"]): c for c in insp["contacts"]}
        pair = cmap.get(("OuterCube", "InnerCube")) or cmap[("InnerCube", "OuterCube")]
        assert pair["state"] == "contained" and pair["contained_by"] == "OuterCube"
        # Normalized UVs on 4m cube span inside atlas cells cleanly without clamping overlap!
        outer_obj = next(o for o in insp["objects"] if o["name"] == "OuterCube")
        assert outer_obj["uv_overlap_pairs"] == 0 and outer_obj["uv_out_of_bounds_loops"] == 0

        # Pre-reset numeric/segment validation rejects bad params WITHOUT wiping scene!
        for bad_op in (
            {"type": "cube", "name": "Neg", "size": [-1.0, 1.0, 1.0]},
            {"type": "cube", "name": "StrLoc", "location": ["x", 0.0, 0.0]},
            {"type": "cube", "name": "BadRough", "roughness": 2.0},
            {"type": "cylinder", "name": "HugeSeg", "segments": 10**8},
        ):
            with pytest.raises(RuntimeError):
                bw.build([bad_op], reset_first=True)
        assert len(bw.inspect_scene()["objects"]) == 2

        # Open non-manifold box reports state == "uncertain" (never "contained"/"floating"!).
        bw.build([{"type": "delete", "name": "OuterCube"}])
        bw.exec_script(open_box_py)
        insp_open = bw.inspect_scene()
        om = {(c["a"], c["b"]): c for c in insp_open["contacts"]}
        open_pair = om.get(("OpenBox", "InnerCube")) or om[("InnerCube", "OpenBox")]
        assert open_pair["state"] == "uncertain"

        # Exported GLB has mode 0644 (world-readable).
        exp = bw.export_glb("r3_out.glb")
        assert stat.S_IMODE(pathlib.Path(exp["glb_path"]).stat().st_mode) == 0o644

        # Malformed JSON frame closes offending client cleanly without crashing daemon!
        bw._drop_socket()
        raw_s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw_s.settimeout(3.0)
        raw_s.connect(str(bw.sock_path))
        raw_s.sendall(b"{not-json\n")
        reply = raw_s.recv(4096)
        eof_after = raw_s.recv(4096)
        raw_s.close()
        assert b"JSONDecodeError" in reply and eof_after == b""
        # Reconnect fresh client socket and verify SystemExit inside script does NOT kill daemon!
        fresh = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        fresh.settimeout(5.0)
        fresh.connect(str(bw.sock_path))
        bw._sock = fresh
        with pytest.raises(RuntimeError, match="SystemExit"):
            bw.exec_script(sysexit_py)
        assert bw.ping()["ok"] is True

        # Client _call drops _sock and clears _buf on malformed JSON reply (ValueError) AND EOFError!
        s1, s2 = socket.socketpair()
        try:
            s2.sendall(b"{bad_reply\n")
            orig_sock = bw._sock
            bw._sock = s1
            with pytest.raises(ValueError):
                bw.ping()
            assert bw._sock is None and bw._buf == b""
            bw._sock = orig_sock
        finally:
            s1.close()
            s2.close()

        e1, e2 = socket.socketpair()
        try:
            # Half-close write side on peer so sendall() succeeds and recv() deterministically raises EOFError!
            e2.shutdown(socket.SHUT_WR)
            orig_sock = bw._sock
            bw._sock = e1
            bw._buf = b"partial"
            with pytest.raises(EOFError):
                bw.ping()
            assert bw._sock is None and bw._buf == b""
            bw._sock = orig_sock
        finally:
            e1.close()
            e2.close()

    # R5-F3 / R6-F2: unstarted close() AND live start() probe MUST NOT unlink another live socket!
    shared_dir = tmp_path / "shared_bw_run"
    shared_dir.mkdir()
    decoy_sock = shared_dir / "blender.sock"
    ds = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        ds.bind(str(decoy_sock))
        os.chmod(decoy_sock, 0o600)
        ds.listen(1)
        unstarted = BlenderWorkerClient(broot, run_dir=shared_dir)
        unstarted.close()
        assert decoy_sock.exists()
        contender = BlenderWorkerClient(broot, run_dir=shared_dir)
        with pytest.raises(RuntimeError, match="already bound"):
            contender.start()
        assert decoy_sock.exists()
    finally:
        ds.close()
        decoy_sock.unlink(missing_ok=True)
