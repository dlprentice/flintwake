#!/usr/bin/env python3
"""Empirical live calibration benchmark for `gemini-decision-2` against reference 3D frames.

Reads reference screenshots strictly READ-ONLY from `--qa-root` (or `FLINTWAKE_CALIBRATION_DIR`),
runs one multi-question (`noul` + `choice` + `score`) `ultra_high` evaluation per frame with a
hard `$0.05` budget cap, computes precision/recall/F1 across thresholds plus p50/p95 latency and
actual token-derived cost, and writes `/var/tmp/flintwake-qa/outer-loop/decision2_calibration.json`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pathlib
import sys
import tempfile
import time
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.flintwake.forge.providers import BudgetConfig, BudgetLedger, atomic_write_bytes, validate_destination_path  # noqa: E402
from tools.flintwake.forge.qa_gate import (  # noqa: E402
    DEFAULT_DECISION_MODEL,
    GeminiDecision2Adapter,
)

DEFAULT_OUTPUT = pathlib.Path("/var/tmp/flintwake-qa/outer-loop/decision2_calibration.json")

# Ground-truth matched camera pairs (relative to --qa-root / FLINTWAKE_CALIBRATION_DIR).
CALIBRATION_SAMPLES: tuple[dict[str, Any], ...] = (
    # --- DEFECT frames (Stage 0 BASELINE + Round 1 stacked shadow-toe veil) ---
    {
        "id": "plate01_tent_interior_defect",
        "scene": "plate01_tent_interior",
        "label": "defect",
        "expected_category": "crushed_darks_or_emissive",
        "path": "gate1/blind_pack/pair_10_B.png",
        "note": "Stage 0 baseline: crushed near-black tent floor + green doorway reflection stripe on lantern",
    },
    {
        "id": "plate02_tent_sss_defect",
        "scene": "plate02_tent_sss",
        "label": "defect",
        "expected_category": "crushed_darks_or_emissive",
        "path": "gate1/blind_pack/pair_03_B.png",
        "note": "Stage 0 baseline: flat unshadowed orange emissive roof + crushed black floor",
    },
    {
        "id": "plate04_smoke_eave_defect",
        "scene": "plate04_smoke_eave",
        "label": "defect",
        "expected_category": "smoke_or_geometry_artifact",
        "path": "gate1/blind_pack/pair_05_B.png",
        "note": "Stage 0 baseline: un-deflected smoke near tent eave + bare tent interior",
    },
    {
        "id": "plate06_behind_spawn_defect",
        "scene": "plate06_behind_spawn",
        "label": "defect",
        "expected_category": "bare_empty_backdrop",
        "path": "gate1/blind_pack/pair_08_A.png",
        "note": "Stage 0 baseline: sparse sunlit bare hillside behind spawn",
    },
    {
        "id": "plate05_far_islands_defect",
        "scene": "plate05_far_islands",
        "label": "defect",
        "expected_category": "washed_distant_haze",
        "path": "gate1/blind_pack/pair_02_B.png",
        "note": "Stage 0 baseline: cyan/washed alpha-card haze on distant islands",
    },
    {
        "id": "dusk_tent_doorway_defect",
        "scene": "dusk_tent_doorway",
        "label": "defect",
        "expected_category": "crushed_darks_or_emissive",
        "path": "gate1/blind_pack/pair_09_B.png",
        "note": "Stage 0 baseline: blown-out flat orange emissive tent roof wash",
    },
    {
        "id": "pano_after_rain_r1_defect",
        "scene": "pano_after_rain",
        "label": "defect",
        "expected_category": "milky_washed_veil",
        "path": "gate1/blind_pack/pair_01_B.png",
        "note": "Round 1: stacked shadow-toe lift softening blacks into milky veil",
    },
    {
        "id": "pano_last_light_r1_defect",
        "scene": "pano_last_light",
        "label": "defect",
        "expected_category": "milky_washed_veil",
        "path": "gate1/blind_pack/pair_04_A.png",
        "note": "Round 1: mild stacked shadow-toe lift softening deepest right-side spruce shadows",
    },
    # --- GOOD frames (Gate 1 R2 / R3 unanimous-pass matched views) ---
    {
        "id": "plate01_tent_interior_good",
        "scene": "plate01_tent_interior",
        "label": "good",
        "expected_category": "none",
        "path": "gate1_r2/blind_pack/pair_02_A.png",
        "note": "Round 2 good: readable floor, props, woven runner, clean cobalt lantern, dappled roof",
    },
    {
        "id": "plate02_tent_sss_good",
        "scene": "plate02_tent_sss",
        "label": "good",
        "expected_category": "none",
        "path": "gate1_r2/blind_pack/pair_09_B.png",
        "note": "Round 2 good: 4096-shadowed foliage dapple + campfire lower glow + readable floor",
    },
    {
        "id": "plate04_smoke_eave_good",
        "scene": "plate04_smoke_eave",
        "label": "good",
        "expected_category": "none",
        "path": "gate1_r2/blind_pack/pair_10_A.png",
        "note": "Round 2 good: curling cool blue-grey woodsmoke past eave + upgraded tent interior",
    },
    {
        "id": "plate06_behind_spawn_good",
        "scene": "plate06_behind_spawn",
        "label": "good",
        "expected_category": "none",
        "path": "gate1_r2/blind_pack/pair_08_B.png",
        "note": "Round 2 good: receding pine woodland + cedar deadfall + granite outcrops + ferns",
    },
    {
        "id": "plate05_far_islands_good",
        "scene": "plate05_far_islands",
        "label": "good",
        "expected_category": "none",
        "path": "gate1_r2/blind_pack/pair_03_A.png",
        "note": "Round 2 good: crisp 3D skyline pines, birch trunks, clean Rayleigh haze",
    },
    {
        "id": "dusk_tent_doorway_good",
        "scene": "dusk_tent_doorway",
        "label": "good",
        "expected_category": "none",
        "path": "gate1_r2/blind_pack/pair_11_A.png",
        "note": "Round 2 good: balanced warm lantern bounce + readable floor & props + wet canoe dusk",
    },
    {
        "id": "pano_after_rain_r3_good",
        "scene": "pano_after_rain",
        "label": "good",
        "expected_category": "none",
        "path": "gate1_r3/blind_pack/pair_01_A.png",
        "note": "Round 3 good: crisp indigo dusk contrast + smoke + far shore haze",
    },
    {
        "id": "pano_last_light_r3_good",
        "scene": "pano_last_light",
        "label": "good",
        "expected_category": "none",
        "path": "gate1_r3/blind_pack/pair_05_A.png",
        "note": "Round 3 good: golden-hour shadow depth + crisp highlight rolloff + visible smoke",
    },
)

CALIBRATION_QUESTIONS: tuple[dict[str, Any], ...] = (
    {
        "id": "defect_any",
        "type": "noul",
        "polarity": "defect",
        "instructions": (
            "Is there a notable visual, lighting, shading, or set-dressing defect in this 3D lakeside campsite render "
            "(such as crushed near-black unreadable interior floors, flat unshadowed orange emissive canvas wash, "
            "milky washed-out shadow blacks lacking contrast, sparse bare empty hillside behind a trail, green color "
            "bleed on a blue lantern, clipped smoke intersecting tent geometry, or flat cyan washed-out distant trees)?"
        ),
        "true_description": "At least one clear visual, lighting, contrast, material, smoke, or bare-backdrop defect is present.",
        "false_description": "Lighting, shadows, foliage depth, tent interior readability, and contrast look natural and cohesive.",
    },
    {
        "id": "quality_pass",
        "type": "noul",
        "polarity": "success",
        "instructions": (
            "Does this frame meet a strong photorealistic indie-game campsite standard with rich black-to-highlight contrast, "
            "readable shadowed details, convincing woodland depth, coherent distant haze, and natural material lighting?"
        ),
        "true_description": "Frame is cohesive, readable, crisp in contrast, and visually convincing.",
        "false_description": "Frame suffers from flat wash, crushed unreadable darks, milky veil, bare backdrop, or shader/geometry flaws.",
    },
    {
        "id": "dominant_issue",
        "type": "choice",
        "instructions": "Classify the single most prominent issue in this 3D campsite screenshot, or 'none' if it looks strong.",
        "criteria": {
            "none": "No major defect; lighting, contrast, materials, and backdrop look cohesive.",
            "crushed_darks_or_emissive": "Crushed unreadable black interior floor/shadow OR flat unshadowed orange emissive wash.",
            "milky_washed_veil": "Lifted foggy shadow floor / milky veil reducing deep shadow contrast across the scene.",
            "bare_empty_backdrop": "Sparse bare sunlit hillside or empty stage-edge backdrop lacking forest depth.",
            "smoke_or_geometry_artifact": "Awkward/clipped campfire smoke, bare tent props, or visible geometry artifact.",
            "washed_distant_haze": "Cyan/washed flat alpha-card haze on distant island trees.",
        },
    },
    {
        "id": "realism_score",
        "type": "score",
        "instructions": "Rate overall photographic lighting, material, and scene realism of this 3D campsite render.",
        "criteria": [
            "Broken or unreadable render with severe artifacts.",
            "Weak: major obvious lighting wash, crushed unreadable darks, or bare empty area.",
            "Fair: recognizable scene but noticeable veil, haze, or flat interior lighting flaw.",
            "Good: cohesive lighting, readable shadow detail, convincing forest and water.",
            "Excellent: crisp photographic contrast, natural dappled light, rich believable detail.",
        ],
    },
)


def _percentile(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    pos = q * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = min(len(s) - 1, lo + 1)
    frac = pos - lo
    return s[lo] * (1.0 - frac) + s[hi] * frac


def _sweep_thresholds(rows: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    grid = []
    for t_i in range(1, 20):
        thr = round(t_i * 0.05, 2)
        tp = fp = tn = fn = 0
        for r in rows:
            pred_defect = float(r[key]) >= thr
            is_defect = r["label"] == "defect"
            if pred_defect and is_defect:
                tp += 1
            elif pred_defect and not is_defect:
                fp += 1
            elif not pred_defect and not is_defect:
                tn += 1
            else:
                fn += 1
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
        grid.append({
            "threshold": thr,
            "tp": tp, "fp": fp, "tn": tn, "fn": fn,
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
        })
    return grid


def run_calibration(
    *,
    model: str = DEFAULT_DECISION_MODEL,
    image_resolution: str = "ultra_high",
    output_path: pathlib.Path = DEFAULT_OUTPUT,
    max_usd: float = 0.05,
    max_requests: int = 20,
    dry_run: bool = False,
    overwrite: bool = False,
    samples: tuple[dict[str, Any], ...] | list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ledger_path: pathlib.Path | None = None
    run_dir: pathlib.Path | None = None
    if not dry_run:
        # Fully validate destination path, symlinked parent, and non-file conflicts BEFORE creating paid adapter!
        validate_destination_path(output_path)
        if output_path.parent.is_symlink():
            raise FileExistsError(f"Refusing symlink parent directory for calibration output: {output_path.parent}")
        if output_path.is_symlink() or (output_path.exists() and not output_path.is_file()):
            raise FileExistsError(f"Refusing non-regular calibration output path: {output_path}")
        if output_path.exists() and not overwrite:
            raise FileExistsError(f"Refusing to overwrite existing calibration output: {output_path} (pass --overwrite)")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        run_dir = pathlib.Path(tempfile.mkdtemp(prefix="cal_run_", dir=str(output_path.parent)))
        ledger_path = run_dir / "calibration_ledger.json"
    budget = BudgetLedger(
        BudgetConfig(
            max_usd=max_usd,
            max_requests=max_requests,
            allow_paid_api=not dry_run,
            offline_only=dry_run,
            ledger_path=str(ledger_path) if ledger_path is not None else None,
        )
    )
    adapter = GeminiDecision2Adapter(model=model, budget=budget, transport="auto")
    rows: list[dict[str, Any]] = []
    latencies: list[float] = []
    total_input_tokens = 0
    total_cost_usd = 0.0
    transports_seen: set[str] = set()
    try:
        raw_samples = samples
        if raw_samples is None:
            qa_root_str = os.environ.get("FLINTWAKE_CALIBRATION_DIR", "").strip()
            if not qa_root_str:
                raise ValueError("Set FLINTWAKE_CALIBRATION_DIR (or pass --qa-root) when using default CALIBRATION_SAMPLES.")
            qa_root = pathlib.Path(qa_root_str)
            raw_samples = [dict(s, path=str(qa_root / str(s["path"]))) for s in CALIBRATION_SAMPLES]
        for sample in raw_samples:
            img_path = pathlib.Path(sample["path"])
            if not img_path.is_file():
                raise FileNotFoundError(f"Calibration image missing: {img_path}")
            sha = hashlib.sha256(img_path.read_bytes()).hexdigest()[:16]
            t0 = time.monotonic()
            resp = adapter.evaluate(
                text_input=f"Reference 3D campsite QA frame ({sample['scene']}).",
                image_paths=[img_path],
                questions=CALIBRATION_QUESTIONS,
                image_resolution=image_resolution,
                dry_run=dry_run,
            )
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            if dry_run:
                rows.append({"id": sample["id"], "label": sample["label"], "scene": sample["scene"], "sha16": sha, "dry_run": True})
                continue

            latencies.append(elapsed_ms)
            transports_seen.add(str(resp.get("transport", "unknown")))
            usage = resp.get("usage", {})
            in_tok = int(usage.get("total_input_tokens", 0))
            cost = float(resp.get("cost_usd", 0.0))
            total_input_tokens += in_tok
            total_cost_usd += cost

            by_id = {s["question_id"]: s for s in resp.get("scores", [])}
            choices = {c["question_id"]: c for c in resp.get("choices", [])}
            sc_map = {sc["question_id"]: sc for sc in resp.get("score_answers", [])}
            d_risk = float(by_id["defect_any"]["risk"])
            q_risk = float(by_id["quality_pass"]["risk"])
            dom = choices.get("dominant_issue", {})
            rscore = sc_map.get("realism_score", {})

            rows.append({
                "id": sample["id"],
                "scene": sample["scene"],
                "label": sample["label"],
                "expected_category": sample["expected_category"],
                "path": sample["path"],
                "sha16": sha,
                "latency_ms": elapsed_ms,
                "transport": resp.get("transport"),
                "input_tokens": in_tok,
                "output_tokens": int(usage.get("total_output_tokens", -1)),
                "cost_usd": cost,
                "defect_any_risk": round(d_risk, 6),
                "quality_pass_risk": round(q_risk, 6),
                "max_risk": round(max(d_risk, q_risk), 6),
                "mean_risk": round(0.5 * (d_risk + q_risk), 6),
                "dominant_issue": dom.get("choice"),
                "dominant_issue_conf": dom.get("confidence"),
                "dominant_issue_probs": dom.get("probabilities"),
                "realism_score": rscore.get("score"),
                "realism_score_conf": rscore.get("confidence"),
            })
            print(
                f"  {sample['id']:30s} label={sample['label']:6s} "
                f"defect={d_risk:.3f} qrisk={q_risk:.3f} score={rscore.get('score', 0):.2f} "
                f"choice={dom.get('choice')} tok={in_tok} {elapsed_ms:.0f}ms ({resp.get('transport')})",
                flush=True,
            )
    finally:
        adapter.close()

    summary: dict[str, Any] = {
        "model": model,
        "image_resolution": image_resolution,
        "dry_run": dry_run,
        "sample_count": len(rows),
        "transports": sorted(transports_seen),
        "total_input_tokens": total_input_tokens,
        "total_cost_usd": round(total_cost_usd, 6),
        "ledger_spent_usd": budget.spent_usd,
        "ledger_requests_used": budget.requests_used,
        "latency_ms": {
            "min": round(min(latencies), 2) if latencies else 0.0,
            "p50": round(_percentile(latencies, 0.50), 2),
            "p95": round(_percentile(latencies, 0.95), 2),
            "max": round(max(latencies), 2) if latencies else 0.0,
        },
        "samples": rows,
    }

    if not dry_run and rows:
        def _mean(vals: list[float]) -> float:
            return round(sum(vals) / len(vals), 4) if vals else 0.0

        def_rows = [r for r in rows if r["label"] == "defect"]
        good_rows = [r for r in rows if r["label"] == "good"]
        # Pairwise ranking accuracy on matched scenes (defect frame risk > good frame risk, good score > defect score).
        scenes = sorted({r["scene"] for r in rows})
        pair_risk_wins = 0
        pair_score_wins = 0
        pair_details = []
        for sc in scenes:
            dr = next(r for r in def_rows if r["scene"] == sc)
            gr = next(r for r in good_rows if r["scene"] == sc)
            r_win = dr["mean_risk"] > gr["mean_risk"]
            s_win = float(gr["realism_score"]) > float(dr["realism_score"])
            pair_risk_wins += int(r_win)
            pair_score_wins += int(s_win)
            pair_details.append({
                "scene": sc,
                "defect_mean_risk": dr["mean_risk"],
                "good_mean_risk": gr["mean_risk"],
                "risk_delta": round(dr["mean_risk"] - gr["mean_risk"], 4),
                "defect_score": dr["realism_score"],
                "good_score": gr["realism_score"],
                "score_delta": round(float(gr["realism_score"]) - float(dr["realism_score"]), 4),
                "risk_ordered": r_win,
                "score_ordered": s_win,
            })

        sweep_mean = _sweep_thresholds(rows, "mean_risk")
        sweep_max = _sweep_thresholds(rows, "max_risk")
        sweep_defect = _sweep_thresholds(rows, "defect_any_risk")
        best_mean = max(sweep_mean, key=lambda x: (x["f1"], x["precision"], -x["threshold"]))
        best_defect = max(sweep_defect, key=lambda x: (x["f1"], x["precision"], -x["threshold"]))
        best_max = max(sweep_max, key=lambda x: (x["f1"], x["precision"], -x["threshold"]))

        # Choice accuracy: defect!=none for defects, good==none for goods.
        choice_tp = sum(1 for r in def_rows if r["dominant_issue"] != "none")
        choice_fp = sum(1 for r in good_rows if r["dominant_issue"] != "none")
        choice_tn = sum(1 for r in good_rows if r["dominant_issue"] == "none")
        choice_fn = sum(1 for r in def_rows if r["dominant_issue"] == "none")
        choice_prec = choice_tp / (choice_tp + choice_fp) if (choice_tp + choice_fp) else 0.0
        choice_rec = choice_tp / (choice_tp + choice_fn) if (choice_tp + choice_fn) else 0.0
        choice_exact_cat = sum(1 for r in def_rows if r["dominant_issue"] == r["expected_category"])

        summary["distributions"] = {
            "defect_mean_risk_avg": _mean([r["mean_risk"] for r in def_rows]),
            "good_mean_risk_avg": _mean([r["mean_risk"] for r in good_rows]),
            "defect_max_risk_avg": _mean([r["max_risk"] for r in def_rows]),
            "good_max_risk_avg": _mean([r["max_risk"] for r in good_rows]),
            "defect_realism_score_avg": _mean([float(r["realism_score"]) for r in def_rows]),
            "good_realism_score_avg": _mean([float(r["realism_score"]) for r in good_rows]),
            "avg_input_tokens_per_call": round(total_input_tokens / len(rows), 1),
            "avg_cost_usd_per_call": round(total_cost_usd / len(rows), 6),
        }
        summary["matched_pairs"] = {
            "count": len(scenes),
            "risk_pairwise_accuracy": round(pair_risk_wins / len(scenes), 4),
            "score_pairwise_accuracy": round(pair_score_wins / len(scenes), 4),
            "details": pair_details,
        }
        summary["choice_triage"] = {
            "tp": choice_tp, "fp": choice_fp, "tn": choice_tn, "fn": choice_fn,
            "precision": round(choice_prec, 4),
            "recall": round(choice_rec, 4),
            "exact_defect_category_hits": choice_exact_cat,
            "defect_total": len(def_rows),
        }
        summary["best_thresholds"] = {
            "mean_risk": best_mean,
            "defect_any_risk": best_defect,
            "max_risk": best_max,
        }
        summary["threshold_sweeps"] = {
            "mean_risk": sweep_mean,
            "max_risk": sweep_max,
            "defect_any_risk": sweep_defect,
        }

    # Dry-run MUST never write or overwrite output_path (returns preview strictly in memory/stdout)!
    if dry_run:
        return summary
    payload_bytes = (json.dumps(summary, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if run_dir is not None:
        atomic_write_bytes(run_dir / "decision2_calibration.json", payload_bytes)
    if overwrite:
        atomic_write_bytes(output_path, payload_bytes)
    else:
        # Stage + fsync + os.link() guarantees atomic, race-free exclusive publish (never exposes partial JSON).
        output_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_cal_", suffix=".json", dir=str(output_path.parent))
        tmp_path = pathlib.Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload_bytes)
                os.fchmod(fh.fileno(), 0o644)
                fh.flush()
                os.fsync(fh.fileno())
            os.link(str(tmp_path), str(output_path))
            dfd = os.open(str(output_path.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        finally:
            tmp_path.unlink(missing_ok=True)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=DEFAULT_DECISION_MODEL)
    parser.add_argument("--resolution", default="ultra_high", choices=("low", "medium", "high", "ultra_high"))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--max-usd", type=float, default=0.05)
    parser.add_argument("--qa-root", default="", help="Root dir for default CALIBRATION_SAMPLES (or set FLINTWAKE_CALIBRATION_DIR)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    if args.qa_root:
        os.environ["FLINTWAKE_CALIBRATION_DIR"] = args.qa_root
    res = run_calibration(
        model=args.model,
        image_resolution=args.resolution,
        output_path=pathlib.Path(args.output),
        max_usd=args.max_usd,
        dry_run=args.dry_run,
        overwrite=args.overwrite,
    )
    print(json.dumps({k: v for k, v in res.items() if k not in ("samples", "threshold_sweeps")}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
