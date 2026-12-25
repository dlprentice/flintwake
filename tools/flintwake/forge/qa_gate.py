"""Calibrated `gemini-decision-2` QA gate, semantic diff linter, and fail-closed hard-veto router.

Wired for BOTH:
  (a) **Semantic diff linter** (`SemanticDiffLinter`): triggered on diffs with >15
      substantive changed lines (hunk-count-tracked unified diff parser supporting
      `++i;`/`--i;`, deleted files, binary additions, and AST-verified `version.py`
      checks). Always runs deterministic offline rules first; blocks external dispatch
      if local secret-hygiene findings fire.
  (b) **Async advisory visual/gameplay rubric router** (`VisualQARouter`): fail-closed
      on missing/incomplete/truncated/NaN local evidence; local FLIP, 3D UV/clipping/
      structural `scene_lint`, terminal `--error-fd` `run_summary`, and `*.provenance.json`
      ALWAYS hold an un-overridable `AUTO_REJECT` hard veto!
"""
from __future__ import annotations

import ast
import base64
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass
import hashlib
import http.client
import importlib.util
import json
import math
import mimetypes
import os
import pathlib
import re
import select
import shutil
import signal
import ssl
import subprocess
import tempfile
import threading
import time
from typing import Any, Protocol, runtime_checkable
import unicodedata
import urllib.parse

from .provenance import BANNED_ASSET_EXTENSIONS, _norm_token, get_tier3_markers, is_banned_asset_path
from .providers import (
    _SENSITIVE_KEY_ALT,
    AssetValidationError,
    BudgetConfig,
    BudgetLedger,
    OfflineOnlyError,
    ProviderUnavailableError,
    contains_secret_pattern,
    fsync_dir,
    is_offline_env,
    redact_secrets,
    run_subprocess_bounded,
    utc_now_iso,
    validate_api_key_format,
)
from .providers.visual import decode_png

DECISION_RUBRIC_VERSION = "flintwake.qa.v3"
DEFAULT_DECISION_MODEL = "gemini-decision-2"
FALLBACK_DECISION_MODEL = "gemini-decision-1"
DECISION_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
MAX_DECISION_QUESTIONS = 40
MAX_INLINE_REQUEST_BYTES = 20 * 1024 * 1024
DECISION_INPUT_USD_PER_1M_TOKENS = 0.10  # Official Decisions API rate: $0.10/1M input, $0.00 output.
DEFAULT_ESTIMATED_MAX_USD = 0.0005  # 20x lower floor than legacy $0.01 (34.6x vs measured $0.000289/call).
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
VALID_IMAGE_RESOLUTIONS = frozenset({"low", "medium", "high", "ultra_high"})
DEFAULT_DIFF_TRIGGER_LINES = 15

# Default QA routing thresholds (calibrated empirically via tests/calibrate_decision2.py on n=8 matched
# reference 3D 1080p pairs, in-sample custom prompt/rubric, round confound, CLI keyring transport only:
# mean_risk & max_risk pairwise ordering=8/8, defect_any@0.10 P=0.833 R=0.625 F1=0.714 (5/8 defects),
# max_risk@0.10 P=0.571 R=1.000 F1=0.727 (escalates 6/8 good frames), score pairwise=0.625,
# choice solo=0.125 (1/8 exact). At HIGH_PRIORITY_RISK=0.55, 1/8 severe defect escalates high (0.818 vs
# good max 0.254). Avg 2,887.6 in-tokens = $0.000289/call; estimator ~551 micros on 1080p ultra_high).
DEFAULT_ACCEPT_MAX_RISK = 0.10
DEFAULT_HIGH_PRIORITY_RISK = 0.55

# Local scene_lint codes that ALWAYS trigger a hard veto (matched case-insensitively, even at warning severity).
HARD_VETO_LINT_CODES = frozenset({
    "uv_missing",
    "uv_non_finite",
    "uv_degenerate",
    "uv_stretch",
    "mesh_clipping",
    "empty_mesh_instance",
    "degenerate_scale",
})

# Wire-valid affirmative single-defect rubric questions (`[A-Za-z0-9_-]{1,64}`, `noul` = P(yes)).
DEFAULT_VISUAL_RUBRIC: tuple[dict[str, Any], ...] = (
    {
        "id": "visual_silhouette",
        "polarity": "defect",
        "instructions": "Does the candidate obscure the primary subject or player silhouette against the background?",
        "true_description": "The primary silhouette merges into the background or is obscured by clutter/artifacts.",
        "false_description": "The primary silhouette reads cleanly and distinctly against the background.",
    },
    {
        "id": "visual_material",
        "polarity": "defect",
        "instructions": "Does the candidate exhibit visibly inverted surface relief, broken normals, or flat untextured artifacts under the reference lighting?",
        "true_description": "Surface shading shows inverted lighting relief, black artifacts, or broken material response.",
        "false_description": "Surface shading and material highlights respond coherently to the scene light.",
    },
    {
        "id": "ui_occlusion",
        "polarity": "defect",
        "instructions": "Does any foreground element obscure a required HUD indicator or legible UI region?",
        "true_description": "A HUD or UI label is clipped, overlapped, or obscured.",
        "false_description": "All visible UI elements are unobscured, or no HUD is required in this frame.",
    },
    {
        "id": "intent_fulfilled",
        "polarity": "success",
        "instructions": "Does the candidate satisfy the declared lighting, framing, and material brief?",
        "true_description": "Lighting, framing, and materials align cleanly with the declared brief.",
        "false_description": "The frame contradicts the declared lighting, framing, or material brief.",
    },
)

DEFAULT_DIFF_RUBRIC: tuple[dict[str, Any], ...] = (
    {
        "id": "contract_zero_amnesia",
        "polarity": "defect",
        "instructions": "Does this diff break stock Godot 4.x scene format (.tscn/.tres), public Node/Resource APIs, or C# signatures?",
        "true_description": "The diff removes, renames, or incompatibly alters stock Godot public APIs or scene formats.",
        "false_description": "All changes are internal fixes or strictly additive Flintwake namespaces/tools.",
    },
    {
        "id": "contract_no_reinvention",
        "polarity": "defect",
        "instructions": "Does this diff reinvent an existing Flintwake capability (offscreen renderer, MCP bridge, FLIP diff, Baku rollback, or hygiene validator) instead of reusing the canonical module?",
        "true_description": "The diff duplicates existing Flintwake infrastructure outside its canonical module.",
        "false_description": "The diff composes or extends existing canonical modules cleanly.",
    },
    {
        "id": "contract_adaptive_vram",
        "polarity": "defect",
        "instructions": "Does this diff hardcode a fixed VRAM ceiling (e.g. 6 GiB lockout) instead of using dynamic VK_EXT_memory_budget adaptive residency?",
        "true_description": "The diff introduces a hardcoded fixed VRAM cap or GPU memory lockout.",
        "false_description": "No hardcoded VRAM cap is introduced.",
    },
)

_WIRE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _find_gemini_api_bin() -> str:
    found = shutil.which("gemini-api") or os.path.expanduser("~/.local/bin/gemini-api")
    if not os.path.isfile(found):
        raise ProviderUnavailableError(f"gemini-api CLI not found at {found}")
    return found


def _clean_cli_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    return env


def _resolve_gemini_api_key(explicit_key: str | None = None) -> str | None:
    """Resolve Gemini API key strictly at runtime (env or ~/.config/gemini-api/config.yaml).

    Returns None when credentials live only in the OS keyring so callers cleanly fall back to
    the authenticated `gemini-api` CLI without probing OS keychain stores or logging keys.
    """
    candidates: list[str] = []
    if explicit_key is not None and explicit_key.strip():
        candidates.append(explicit_key.strip())
    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            candidates.append(val)
    if not candidates:
        cfg_path = pathlib.Path.home() / ".config" / "gemini-api" / "config.yaml"
        if cfg_path.is_file():
            try:
                for raw_line in cfg_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith("#") or ":" not in line:
                        continue
                    k, v = line.split(":", 1)
                    if k.strip().lower() in ("api_key", "api-key", "gemini_api_key"):
                        val = v.strip().strip("\"'")
                        if val:
                            candidates.append(val)
                            break
            except OSError:
                pass
    if not candidates:
        return None
    return validate_api_key_format(candidates[0], "GeminiDecision2")


def _validate_decision_origin(api_base: str, *, allow_http_localhost: bool) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(api_base.rstrip("/"))
    is_local = parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")
    is_official = parsed.scheme == "https" and parsed.hostname == "generativelanguage.googleapis.com"
    if not (is_official or (allow_http_localhost and is_local)):
        raise ProviderUnavailableError(f"Unapproved Gemini Decisions origin rejected: {api_base!r}")
    if not parsed.netloc:
        raise ProviderUnavailableError(f"Malformed Gemini Decisions origin: {api_base!r}")
    return parsed


def estimate_max_decision_usd(
    text_input: str = "",
    image_paths: list[pathlib.Path] | None = None,
    questions: tuple[dict[str, Any], ...] | list[dict[str, Any]] = (),
    *,
    image_resolution: str = "ultra_high",
    input_usd_per_1m_tokens: float = DECISION_INPUT_USD_PER_1M_TOKENS,
) -> float:
    """Compute a realistic conservative USD upper-bound reservation (20x floor / 34.6x measured vs legacy $0.01)."""
    text_tokens = max(16, (len(text_input) + 3) // 4)
    q_tokens = sum(max(24, (len(json.dumps(q, sort_keys=True)) + 3) // 4) for q in questions)
    per_img = {"low": 300, "medium": 650, "high": 1200, "ultra_high": 3000}.get(image_resolution, 3000)
    img_tokens = len(image_paths or []) * per_img
    est_tokens = int(math.ceil((text_tokens + q_tokens + img_tokens) * 1.5))
    est_usd = (est_tokens / 1_000_000.0) * max(0.0, float(input_usd_per_1m_tokens))
    # Floor at DEFAULT_ESTIMATED_MAX_USD ($0.0005: 20x below legacy $0.01, ~1.7x above measured $0.000289/call).
    return round(max(DEFAULT_ESTIMATED_MAX_USD, est_usd), 6)


def _map_question_wire_ids(questions: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> list[tuple[str, str, dict[str, Any]]]:
    """Map unique caller question IDs to unique Decisions API wire IDs matching `[A-Za-z0-9_-]{1,64}`."""
    seen_orig: set[str] = set()
    used: set[str] = set()
    mapped: list[tuple[str, str, dict[str, Any]]] = []
    for q in questions:
        orig_id = str(q["id"])
        if not orig_id or orig_id in seen_orig:
            raise AssetValidationError(f"Duplicate or empty decision question ID: {orig_id!r}")
        seen_orig.add(orig_id)
        if _WIRE_ID_RE.fullmatch(orig_id):
            base_wid = orig_id
        else:
            san = re.sub(r"[^A-Za-z0-9_-]+", "_", orig_id).strip("_") or "q"
            base_wid = san[:56]
        wid = base_wid
        salt = 0
        while wid in used:
            digest_src = orig_id if salt == 0 else f"{orig_id}\x00{salt}"
            h = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:6]
            wid = f"{base_wid[:57]}_{h}"
            salt += 1
        used.add(wid)
        mapped.append((orig_id, wid, q))
    return mapped


def _validate_prob_map(
    raw_probs: Any,
    valid_keys: set[str] | frozenset[str],
    *,
    label: str,
    require_non_empty: bool = False,
) -> dict[str, float]:
    if not isinstance(raw_probs, dict):
        raise AssetValidationError(f"{label} missing 'probabilities' object")
    if require_non_empty and not raw_probs:
        raise AssetValidationError(f"{label} has empty 'probabilities' map")
    out: dict[str, float] = {}
    for pk, pv in raw_probs.items():
        pks = str(pk)
        if pks not in valid_keys:
            raise AssetValidationError(f"Unknown probability key {pks!r} for {label}")
        if not _is_finite_num(pv) or not (0.0 <= float(pv) <= 1.0):
            raise AssetValidationError(f"Invalid probability {pks!r}={pv!r} for {label}")
        out[pks] = round(float(pv), 6)
    return out


@dataclass(frozen=True)
class DecisionScore:
    """Single calibrated `gemini-decision-2` noul question result."""

    question_id: str
    polarity: str  # "defect" | "success"
    p_yes: float   # noul P(true) in [0, 1]
    risk: float    # normalized defect risk in [0, 1]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ChoiceAnswer:
    """Single calibrated `gemini-decision-2` categorical `choice` result."""

    question_id: str
    choice: str
    confidence: float
    probabilities: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ScoreAnswer:
    """Single calibrated `gemini-decision-2` discrete rubric `score` (0..N-1) result."""

    question_id: str
    score: float
    max_level: int
    confidence: float
    probabilities: dict[str, float]
    legend: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DecisionUsage:
    """Parsed token and cost telemetry returned by the Decisions API."""

    total_tokens: int
    total_input_tokens: int
    total_output_tokens: int
    input_tokens_by_modality: list[dict[str, Any]]
    estimated_cost_usd: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@runtime_checkable
class DecisionAdapter(Protocol):
    """Modular, injectable decision evaluation interface for QA & defect triage."""

    model: str

    def evaluate(
        self,
        *,
        text_input: str = "",
        image_paths: list[pathlib.Path] | None = None,
        questions: tuple[dict[str, Any], ...] | list[dict[str, Any]],
        image_resolution: str = "ultra_high",
        estimated_max_usd: float | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]: ...

    def evaluate_async(self, **kwargs: Any) -> Future[dict[str, Any]]: ...


def _extract_usage_metrics(
    raw_response: dict[str, Any],
    *,
    input_usd_per_1m_tokens: float = DECISION_INPUT_USD_PER_1M_TOKENS,
    require_input_tokens: bool = False,
) -> DecisionUsage:
    """Validate `usage` strictly (output tokens == integer 0) and compute USD cost."""
    usage = raw_response.get("usage")
    if not isinstance(usage, dict):
        raise AssetValidationError("Decisions API response missing required 'usage' object")
    if "total_output_tokens" in usage:
        out_toks = usage["total_output_tokens"]
    elif "output_tokens" in usage:
        out_toks = usage["output_tokens"]
    else:
        raise AssetValidationError("Decisions API usage missing required 'total_output_tokens'")
    if isinstance(out_toks, bool) or not isinstance(out_toks, int) or out_toks != 0:
        raise AssetValidationError(f"Expected strict integer 0 output tokens from Decisions API, got {out_toks!r}")

    if "total_input_tokens" in usage:
        raw_in = usage["total_input_tokens"]
    elif "input_tokens" in usage:
        raw_in = usage["input_tokens"]
    elif require_input_tokens:
        raise AssetValidationError("Decisions API usage missing required 'total_input_tokens'")
    else:
        raw_in = 0
    if isinstance(raw_in, bool) or not isinstance(raw_in, int) or raw_in < 0:
        raise AssetValidationError(f"Invalid total_input_tokens in Decisions API usage: {raw_in!r}")
    raw_tot = usage.get("total_tokens", raw_in)
    if isinstance(raw_tot, bool) or not isinstance(raw_tot, int) or raw_tot < raw_in:
        raise AssetValidationError(f"Invalid total_tokens in Decisions API usage: {raw_tot!r}")
    raw_mods = usage.get("input_tokens_by_modality", [])
    mods: list[dict[str, Any]] = []
    if isinstance(raw_mods, list):
        for entry in raw_mods:
            if isinstance(entry, dict) and isinstance(entry.get("modality"), str):
                mtok = entry.get("tokens", 0)
                if not isinstance(mtok, bool) and isinstance(mtok, int) and mtok >= 0:
                    mods.append({"modality": entry["modality"], "tokens": mtok})

    raw_usd = (raw_in / 1_000_000.0) * max(0.0, float(input_usd_per_1m_tokens))
    # Preserve at least 1 microdollar when input tokens were billed so ledger reflects real spend.
    if raw_in > 0 and input_usd_per_1m_tokens > 0.0 and raw_usd < 0.000001:
        cost_usd = 0.000001
    else:
        cost_usd = round(raw_usd, 6)
    return DecisionUsage(
        total_tokens=raw_tot,
        total_input_tokens=raw_in,
        total_output_tokens=out_toks,
        input_tokens_by_modality=mods,
        estimated_cost_usd=cost_usd,
    )


class GeminiDecision2Adapter:
    """Calibrated `gemini-decision-2` (v1beta, 0 output tokens, noul/choice/score, keep-alive HTTPS + CLI fallback)."""

    def __init__(
        self,
        *,
        model: str = DEFAULT_DECISION_MODEL,
        budget: BudgetLedger | None = None,
        cache_dir: pathlib.Path | None = None,
        rubric_version: str = DECISION_RUBRIC_VERSION,
        max_workers: int = 2,
        api_base: str = DECISION_API_BASE,
        api_key: str | None = None,
        transport: str = "auto",  # "auto" | "https" | "cli"
        timeout_sec: float = 30.0,
        input_usd_per_1m_tokens: float = DECISION_INPUT_USD_PER_1M_TOKENS,
        allow_http_localhost: bool = False,
    ) -> None:
        if transport not in ("auto", "https", "cli"):
            raise ValueError(f"Unsupported transport {transport!r}; expected 'auto', 'https', or 'cli'")
        self._origin = _validate_decision_origin(api_base, allow_http_localhost=allow_http_localhost)
        self.api_base = api_base.rstrip("/")
        self._explicit_api_key = api_key
        self.transport = transport
        self.timeout_sec = max(1.0, float(timeout_sec))
        self.input_usd_per_1m_tokens = max(0.0, float(input_usd_per_1m_tokens))
        self.model = model
        self.budget = budget or BudgetLedger(BudgetConfig())
        self.cache_dir = cache_dir
        self.rubric_version = rubric_version
        self._executor = ThreadPoolExecutor(max_workers=max(1, max_workers), thread_name_prefix="fw-dec2")
        self._conn_lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None
        self._ssl_ctx = ssl.create_default_context() if self._origin.scheme == "https" else None

    def __repr__(self) -> str:
        return f"GeminiDecision2Adapter(model={self.model!r}, transport={self.transport!r}, api_base={self.api_base!r})"

    def close(self) -> None:
        with self._conn_lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
        self._executor.shutdown(wait=False)

    def __enter__(self) -> "GeminiDecision2Adapter":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def build_decision_request(
        self,
        *,
        text_input: str = "",
        image_paths: list[pathlib.Path] | None = None,
        questions: tuple[dict[str, Any], ...] | list[dict[str, Any]],
        image_resolution: str = "ultra_high",
        inline_images: bool = True,
    ) -> tuple[dict[str, Any], list[tuple[str, str, dict[str, Any]]]]:
        """Build a schema-valid v1beta `CreateDecisionRequest` supporting `noul`, `choice`, and `score`."""
        if not questions:
            raise AssetValidationError("Decisions request requires at least 1 question")
        if len(questions) > MAX_DECISION_QUESTIONS:
            raise AssetValidationError(
                f"Decisions batch has {len(questions)} questions (cap {MAX_DECISION_QUESTIONS} per shared prefix)"
            )
        if image_resolution not in VALID_IMAGE_RESOLUTIONS:
            raise AssetValidationError(
                f"Invalid image_resolution {image_resolution!r}; expected {sorted(VALID_IMAGE_RESOLUTIONS)}"
            )

        input_blocks: list[dict[str, Any]] = []
        if text_input.strip():
            input_blocks.append({"type": "text", "text": redact_secrets(text_input)})
        for img_path in image_paths or []:
            mime, _ = mimetypes.guess_type(str(img_path))
            mime = mime or "image/png"
            block: dict[str, Any] = {
                "type": "image",
                "mime_type": mime,
                "resolution": image_resolution,
            }
            if inline_images and img_path.is_file():
                block["data"] = base64.b64encode(img_path.read_bytes()).decode("ascii")
            else:
                block["uri"] = str(img_path)
            input_blocks.append(block)
        if not input_blocks:
            raise AssetValidationError("Decisions request requires non-empty text_input or image_paths")

        mapped = _map_question_wire_ids(questions)
        q_map: dict[str, Any] = {}
        for orig_id, wire_id, q in mapped:
            q_type = str(q.get("type", "noul")).strip().lower()
            instr = redact_secrets(str(q["instructions"]))
            if q_type == "noul":
                q_entry: dict[str, Any] = {"type": "noul", "instructions": instr}
                crit = q.get("criteria")
                t_desc = crit.get("true_description", "") if isinstance(crit, dict) else q.get("true_description", "")
                f_desc = crit.get("false_description", "") if isinstance(crit, dict) else q.get("false_description", "")
                if t_desc or f_desc:
                    q_entry["criteria"] = {
                        "true_description": redact_secrets(str(t_desc)),
                        "false_description": redact_secrets(str(f_desc)),
                    }
            elif q_type == "choice":
                raw_crit = q.get("criteria")
                if not isinstance(raw_crit, dict) or not (2 <= len(raw_crit) <= 255):
                    raise AssetValidationError(
                        f"choice question {orig_id!r} requires criteria dict with 2..255 options"
                    )
                clean_crit: dict[str, str] = {}
                for opt_k, opt_v in raw_crit.items():
                    if not isinstance(opt_k, str) or not opt_k or opt_k != opt_k.strip() or any(ord(c) < 32 for c in opt_k):
                        raise AssetValidationError(f"Invalid choice option ID {opt_k!r} in question {orig_id!r}")
                    clean_crit[opt_k] = redact_secrets(str(opt_v))
                q_entry = {"type": "choice", "instructions": instr, "criteria": clean_crit}
            elif q_type == "score":
                raw_levels = q.get("criteria")
                if not isinstance(raw_levels, (list, tuple)) or not (2 <= len(raw_levels) <= 255):
                    raise AssetValidationError(
                        f"score question {orig_id!r} requires criteria list with 2..255 rubric levels"
                    )
                clean_levels = [redact_secrets(str(lvl)).strip() for lvl in raw_levels]
                if any(not lvl for lvl in clean_levels):
                    raise AssetValidationError(f"score question {orig_id!r} contains an empty rubric level")
                q_entry = {"type": "score", "instructions": instr, "criteria": clean_levels}
            else:
                raise AssetValidationError(f"Unsupported decision question type {q_type!r} for {orig_id!r}")
            q_map[wire_id] = q_entry

        req_payload = {
            "model": self.model,
            "input": input_blocks if len(input_blocks) != 1 or input_blocks[0]["type"] != "text" else input_blocks[0]["text"],
            "questions": q_map,
        }
        return req_payload, mapped

    def _cache_key(self, req_payload: dict[str, Any], mapped: list[tuple[str, str, dict[str, Any]]]) -> str:
        # Include question type and polarity in cache identity so flipping semantics never reuses stale scores!
        meta = {
            wid: {"type": str(q.get("type", "noul")).lower(), "polarity": str(q.get("polarity", "defect"))}
            for _orig, wid, q in mapped
        }
        blob = json.dumps(
            {"rubric": self.rubric_version, "model": self.model, "meta": meta, "req": req_payload},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    @staticmethod
    def build_cli_command(body_file: pathlib.Path, *, cli_bin: str = "gemini-api", dry_run: bool = False) -> list[str]:
        """Build exact `gemini-api decide` argv (model lives ONLY in `--body`, never duplicated in `-m`)."""
        cmd = [
            cli_bin,
            "decide",
            "--api-version",
            "v1beta",
            "--body",
            f"@{body_file}",
            "--output-format",
            "json",
        ]
        if dry_run:
            cmd.append("--dry-run")
        return cmd

    def _get_or_open_conn(self) -> http.client.HTTPConnection:
        if self._conn is not None:
            return self._conn
        host = self._origin.hostname or ""
        port = self._origin.port
        if self._origin.scheme == "https":
            self._conn = http.client.HTTPSConnection(
                host, port=port or 443, timeout=self.timeout_sec, context=self._ssl_ctx
            )
        else:
            self._conn = http.client.HTTPConnection(host, port=port or 80, timeout=self.timeout_sec)
        return self._conn

    def _reset_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    @staticmethod
    def _run_cli_bounded(
        cmd: list[str],
        *,
        env: dict[str, str],
        timeout: float,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> tuple[int, str, str]:
        """Run CLI subprocess in its own session with strict byte caps on stdout and stderr."""
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []
        overflow = threading.Event()

        def _drain(stream: Any, sink: list[bytes], limit: int) -> None:
            total = 0
            try:
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        overflow.set()
                        break
                    sink.append(chunk)
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        def _kill_proc_tree() -> None:
            if os.name == "posix":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                    return
                except OSError:
                    pass
            proc.kill()

        t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks, max_bytes), daemon=True)
        err_cap = min(max_bytes, 1024 * 1024)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks, err_cap), daemon=True)
        t_out.start()
        t_err.start()
        deadline = time.monotonic() + max(0.5, timeout)
        timed_out = False
        while proc.poll() is None:
            if overflow.is_set() or time.monotonic() >= deadline:
                timed_out = not overflow.is_set()
                _kill_proc_tree()
                break
            time.sleep(0.02)
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            _kill_proc_tree()
            proc.wait(timeout=3.0)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        if overflow.is_set():
            raise ProviderUnavailableError(
                f"CLI subprocess output exceeded byte cap (stdout={max_bytes}, stderr={err_cap}): {cmd[0]}"
            )
        if timed_out:
            raise ProviderUnavailableError(f"CLI subprocess timed out after {timeout:.0f}s: {cmd[0]}")
        return (
            proc.returncode,
            b"".join(out_chunks).decode("utf-8", errors="replace"),
            b"".join(err_chunks).decode("utf-8", errors="replace"),
        )

    @staticmethod
    def _is_idle_socket_stale(conn: http.client.HTTPConnection) -> bool:
        sock = getattr(conn, "sock", None)
        if sock is None:
            return False
        try:
            readable, _, _ = select.select([sock], [], [], 0.0)
            return bool(readable)
        except Exception:
            return True

    def _post_https_keepalive(self, body_bytes: bytes, api_key: str) -> dict[str, Any]:
        """Send Decisions API POST over a persistent keep-alive TLS socket (no redirects, zero key leakage)."""
        base_path = self._origin.path.rstrip("/")
        req_path = f"{base_path}/decisions"
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Connection": "keep-alive",
            "x-goog-api-key": api_key,
        }
        with self._conn_lock:
            if self._conn is not None and self._is_idle_socket_stale(self._conn):
                # Peer closed idle keep-alive socket before send; safely reconnect prior to POST.
                self._reset_conn()
            conn = self._get_or_open_conn()
            try:
                conn.request("POST", req_path, body=body_bytes, headers=headers)
                resp = conn.getresponse()
                raw_data = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw_data) > MAX_RESPONSE_BYTES:
                    self._reset_conn()
                    raise ProviderUnavailableError("Gemini Decisions API response exceeded 16 MiB cap")
                status = resp.status
                if status in (301, 302, 303, 307, 308):
                    self._reset_conn()
                    raise ProviderUnavailableError(f"Blocked HTTP {status} redirect on Gemini Decisions API")
                if status < 200 or status >= 300:
                    snippet = redact_secrets(raw_data.decode("utf-8", errors="replace")[:400])
                    if status >= 500 or resp.will_close:
                        self._reset_conn()
                    raise ProviderUnavailableError(f"Gemini Decisions API HTTP {status}: {snippet}")
                if resp.will_close:
                    self._reset_conn()
                parsed = json.loads(raw_data.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise AssetValidationError("Decisions API response must be a JSON object")
                return parsed
            except (ProviderUnavailableError, AssetValidationError):
                raise
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError, BrokenPipeError) as exc:
                # Never retry a non-idempotent POST after send (avoids double-billing under one reservation).
                self._reset_conn()
                raise ProviderUnavailableError(
                    f"Gemini Decisions HTTPS connection dropped ({type(exc).__name__})"
                ) from None
            except Exception as exc:
                self._reset_conn()
                raise ProviderUnavailableError(
                    f"Gemini Decisions HTTPS request failed ({type(exc).__name__}): {redact_secrets(str(exc))}"
                ) from None

    def _post_via_cli(self, body_bytes: bytes, *, cli_bin: str | None = None) -> dict[str, Any]:
        cli = cli_bin or _find_gemini_api_bin()
        fd, tmp_name = tempfile.mkstemp(prefix="fw_dec_", suffix=".json")
        tmp_path = pathlib.Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(body_bytes)
            os.chmod(tmp_path, 0o600)
            cmd = self.build_cli_command(tmp_path, cli_bin=cli, dry_run=False)
            rc, out, err = self._run_cli_bounded(cmd, env=_clean_cli_env(), timeout=max(30.0, self.timeout_sec + 15.0))
            if rc != 0:
                raise ProviderUnavailableError(
                    f"gemini-api decide exited {rc}: {redact_secrets(err.strip())}"
                )
            parsed = json.loads(out)
            if not isinstance(parsed, dict):
                raise AssetValidationError("Decisions API CLI response must be a JSON object")
            return parsed
        finally:
            tmp_path.unlink(missing_ok=True)

    def validate_with_cli_dry_run(
        self,
        *,
        text_input: str = "",
        image_paths: list[pathlib.Path] | None = None,
        questions: tuple[dict[str, Any], ...] | list[dict[str, Any]],
        image_resolution: str = "ultra_high",
    ) -> tuple[bool, str]:
        """Run the installed `gemini-api decide --dry-run` validator offline (0 network calls)."""
        cli = _find_gemini_api_bin()
        req_payload, _ = self.build_decision_request(
            text_input=text_input,
            image_paths=image_paths,
            questions=questions,
            image_resolution=image_resolution,
            inline_images=True,
        )
        fd, tmp_name = tempfile.mkstemp(prefix="fw_dec_dry_", suffix=".json")
        tmp_path = pathlib.Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(req_payload, fh)
            os.chmod(tmp_path, 0o600)
            cmd = self.build_cli_command(tmp_path, cli_bin=cli, dry_run=True)
            rc, out, err = self._run_cli_bounded(cmd, env=_clean_cli_env(), timeout=30.0, max_bytes=1024 * 1024)
            return rc == 0, redact_secrets((out + "\n" + err).strip())
        finally:
            tmp_path.unlink(missing_ok=True)

    def evaluate_async(self, **kwargs: Any) -> Future[dict[str, Any]]:
        """Dispatch `evaluate()` asynchronously on the bounded advisory worker pool."""
        return self._executor.submit(self.evaluate, **kwargs)

    def evaluate(
        self,
        *,
        text_input: str = "",
        image_paths: list[pathlib.Path] | None = None,
        questions: tuple[dict[str, Any], ...] | list[dict[str, Any]],
        image_resolution: str = "ultra_high",
        estimated_max_usd: float | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Evaluate `noul`/`choice`/`score` questions over a shared input via HTTPS keep-alive or CLI fallback."""
        req_payload, mapped = self.build_decision_request(
            text_input=text_input,
            image_paths=image_paths,
            questions=questions,
            image_resolution=image_resolution,
            inline_images=not dry_run,
        )
        cache_key = self._cache_key(req_payload, mapped)

        if dry_run:
            return {
                "dry_run": True,
                "model": self.model,
                "api_version": "v1beta",
                "output_tokens": 0,
                "image_resolution": image_resolution,
                "cache_key": cache_key,
                "request_preview": req_payload,
                "wire_id_map": {orig: wid for orig, wid, _ in mapped},
                "scores": [],
                "choices": [],
                "score_answers": [],
                "answers": {},
            }

        body_bytes = json.dumps(req_payload, separators=(",", ":")).encode("utf-8")
        if len(body_bytes) > MAX_INLINE_REQUEST_BYTES:
            raise AssetValidationError(
                f"Decisions request payload ({len(body_bytes)} B) exceeds 20 MiB inline limit"
            )

        if self.cache_dir is not None:
            cache_file = self.cache_dir / f"decision_{cache_key}.json"
            if cache_file.is_file():
                try:
                    cached = json.loads(cache_file.read_text(encoding="utf-8"))
                    if self._is_valid_cached_result(
                        cached, cache_key, mapped, require_nonzero_input_tokens=bool(image_paths)
                    ):
                        cached["cache_hit"] = True
                        return cached
                except Exception:
                    pass

        if is_offline_env():
            raise OfflineOnlyError("GeminiDecision2Adapter blocked: FLINTWAKE_FORGE_OFFLINE is enabled")

        if estimated_max_usd is not None:
            if not _is_finite_num(estimated_max_usd) or float(estimated_max_usd) <= 0.0:
                raise ValueError(f"estimated_max_usd must be finite and > 0, got {estimated_max_usd!r}")
            reserve_usd = float(estimated_max_usd)
        else:
            reserve_usd = estimate_max_decision_usd(
                text_input=text_input,
                image_paths=image_paths,
                questions=questions,
                image_resolution=image_resolution,
                input_usd_per_1m_tokens=self.input_usd_per_1m_tokens,
            )
        res = self.budget.reserve(self.model, "v1beta/decisions", reserve_usd, is_paid_api=True)
        dispatched = False
        parsed_usage: DecisionUsage | None = None
        used_transport = "cli"
        t0 = time.monotonic()
        try:
            api_key = None if self.transport == "cli" else _resolve_gemini_api_key(self._explicit_api_key)
            if self.transport == "https" and api_key is None:
                raise ProviderUnavailableError(
                    "No Gemini API key available in env or ~/.config/gemini-api/config.yaml for transport='https'"
                )
            if self.transport in ("auto", "https") and api_key is not None:
                used_transport = "https"
                dispatched = True
                parsed = self._post_https_keepalive(body_bytes, api_key)
            else:
                used_transport = "cli"
                cli_bin = _find_gemini_api_bin()
                dispatched = True
                parsed = self._post_via_cli(body_bytes, cli_bin=cli_bin)

            latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
            parsed_usage = _extract_usage_metrics(
                parsed,
                input_usd_per_1m_tokens=self.input_usd_per_1m_tokens,
                require_input_tokens=True,
            )
            if image_paths and parsed_usage.total_input_tokens <= 0:
                parsed_usage = None
                raise AssetValidationError("Decisions API reported total_input_tokens == 0 for image request")
            parsed_answers = self.parse_decision_answers(
                parsed,
                mapped,
                input_usd_per_1m_tokens=self.input_usd_per_1m_tokens,
                require_input_tokens=True,
            )
            self.budget.reconcile(res, actual_usd=parsed_usage.estimated_cost_usd, failed=False)
        except BaseException:
            # Reconcile exact token usage when billed usage arrived cleanly even if answer parsing failed!
            if parsed_usage is not None:
                self.budget.reconcile(res, actual_usd=parsed_usage.estimated_cost_usd, failed=True, uncertain=False)
            else:
                self.budget.reconcile(res, failed=True, uncertain=dispatched)
            raise
        usage = parsed_usage

        noul_list: list[DecisionScore] = parsed_answers["noul"]
        choice_list: list[ChoiceAnswer] = parsed_answers["choice"]
        score_list: list[ScoreAnswer] = parsed_answers["score"]
        flat_answers: dict[str, Any] = {}
        for s in noul_list:
            flat_answers[s.question_id] = {"type": "noul", **s.to_dict()}
        for c in choice_list:
            flat_answers[c.question_id] = {"type": "choice", **c.to_dict()}
        for sc in score_list:
            flat_answers[sc.question_id] = {"type": "score", **sc.to_dict()}

        result = {
            "dry_run": False,
            "cache_hit": False,
            "cache_key": cache_key,
            "model": self.model,
            "api_version": "v1beta",
            "transport": used_transport,
            "latency_ms": latency_ms,
            "output_tokens": usage.total_output_tokens,
            "usage": usage.to_dict(),
            "reserved_usd": res.reserved_usd,
            "cost_usd": usage.estimated_cost_usd,
            "image_resolution": image_resolution,
            "scores": [s.to_dict() for s in noul_list],
            "choices": [c.to_dict() for c in choice_list],
            "score_answers": [sc.to_dict() for sc in score_list],
            "answers": flat_answers,
            "max_risk": max((s.risk for s in noul_list), default=0.0),
        }
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            cf = self.cache_dir / f"decision_{cache_key}.json"
            cfd, ctmp = tempfile.mkstemp(prefix=".tmp_dec_", suffix=".json", dir=str(self.cache_dir))
            try:
                with os.fdopen(cfd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(ctmp, cf)
                fsync_dir(self.cache_dir)
            except BaseException:
                pathlib.Path(ctmp).unlink(missing_ok=True)
                raise
        return result

    @staticmethod
    def _is_valid_cached_result(
        cached: Any,
        cache_key: str,
        mapped_questions: list[tuple[str, str, dict[str, Any]]],
        *,
        require_nonzero_input_tokens: bool = False,
    ) -> bool:
        """Strictly validate cached DecisionResult entries across `noul`, `choice`, and `score`."""
        if not isinstance(cached, dict) or cached.get("cache_key") != cache_key:
            return False
        raw_out_toks = cached.get("output_tokens")
        if isinstance(raw_out_toks, bool) or not isinstance(raw_out_toks, int) or raw_out_toks != 0:
            return False
        if require_nonzero_input_tokens:
            usage = cached.get("usage")
            in_toks = usage.get("total_input_tokens") if isinstance(usage, dict) else None
            if isinstance(in_toks, bool) or not isinstance(in_toks, int) or in_toks <= 0:
                return False
        c_scores = cached.get("scores")
        c_mr = cached.get("max_risk")
        if not isinstance(c_scores, list) or not _is_finite_num(c_mr) or not (0.0 <= float(c_mr) <= 1.0):
            return False

        noul_qs = [(orig, wid, q) for orig, wid, q in mapped_questions if str(q.get("type", "noul")).lower() == "noul"]
        choice_qs = [(orig, wid, q) for orig, wid, q in mapped_questions if str(q.get("type", "noul")).lower() == "choice"]
        score_qs = [(orig, wid, q) for orig, wid, q in mapped_questions if str(q.get("type", "noul")).lower() == "score"]
        if len(c_scores) != len(noul_qs):
            return False

        computed_max = 0.0
        for item, (orig_id, _wire_id, q) in zip(c_scores, noul_qs):
            if not isinstance(item, dict):
                return False
            expected_pol = str(q.get("polarity", "defect"))
            if expected_pol not in ("defect", "success"):
                return False
            if item.get("question_id") != orig_id or item.get("polarity") != expected_pol:
                return False
            p_yes, risk = item.get("p_yes"), item.get("risk")
            if not (_is_finite_num(p_yes) and _is_finite_num(risk)):
                return False
            pf, rf = float(p_yes), float(risk)
            if not (0.0 <= pf <= 1.0 and 0.0 <= rf <= 1.0):
                return False
            expected_risk = pf if expected_pol == "defect" else (1.0 - pf)
            if abs(rf - expected_risk) > 1e-4:
                return False
            if rf > computed_max:
                computed_max = rf
        if abs(float(c_mr) - computed_max) > 1e-4:
            return False

        if choice_qs:
            c_choices = cached.get("choices")
            if not isinstance(c_choices, list) or len(c_choices) != len(choice_qs):
                return False
            for item, (orig_id, _wid, q) in zip(c_choices, choice_qs):
                if not isinstance(item, dict) or item.get("question_id") != orig_id:
                    return False
                opts = q.get("criteria", {})
                if item.get("choice") not in opts:
                    return False
                conf = item.get("confidence")
                if not _is_finite_num(conf) or not (0.0 <= float(conf) <= 1.0):
                    return False
                try:
                    _validate_prob_map(item.get("probabilities"), set(opts.keys()), label=orig_id, require_non_empty=True)
                except AssetValidationError:
                    return False

        if score_qs:
            c_sa = cached.get("score_answers")
            if not isinstance(c_sa, list) or len(c_sa) != len(score_qs):
                return False
            for item, (orig_id, _wid, q) in zip(c_sa, score_qs):
                if not isinstance(item, dict) or item.get("question_id") != orig_id:
                    return False
                levels = list(q.get("criteria", []))
                if len(levels) < 2:
                    return False
                max_lvl = len(levels) - 1
                valid_keys = {str(i) for i in range(len(levels))}
                sv, conf = item.get("score"), item.get("confidence")
                if not _is_finite_num(sv) or not (0.0 <= float(sv) <= float(max_lvl)):
                    return False
                if not _is_finite_num(conf) or not (0.0 <= float(conf) <= 1.0):
                    return False
                try:
                    _validate_prob_map(item.get("probabilities"), valid_keys, label=orig_id, require_non_empty=False)
                except AssetValidationError:
                    return False
        return True

    @staticmethod
    def parse_decision_answers(
        raw_response: dict[str, Any],
        mapped_questions: list[tuple[str, str, dict[str, Any]]],
        *,
        input_usd_per_1m_tokens: float = DECISION_INPUT_USD_PER_1M_TOKENS,
        require_input_tokens: bool = False,
    ) -> dict[str, list[Any]]:
        """Strictly parse `noul`, `choice`, and `score` answers & verify integer 0 output tokens."""
        if not isinstance(raw_response, dict):
            raise AssetValidationError("Decisions API response must be a JSON object")
        _extract_usage_metrics(
            raw_response,
            input_usd_per_1m_tokens=input_usd_per_1m_tokens,
            require_input_tokens=require_input_tokens,
        )

        out_map = raw_response.get("answers")
        if not isinstance(out_map, dict):
            out_map = raw_response.get("decisions")
        if not isinstance(out_map, dict):
            raise AssetValidationError("Decisions API response missing documented 'answers' object")

        noul_scores: list[DecisionScore] = []
        choice_answers: list[ChoiceAnswer] = []
        score_answers: list[ScoreAnswer] = []

        for orig_id, wire_id, q in mapped_questions:
            if wire_id not in out_map:
                raise AssetValidationError(f"Decisions API response missing answer for question {wire_id!r}")
            entry = out_map[wire_id]
            if not isinstance(entry, dict):
                raise AssetValidationError(f"Malformed decision answer for {wire_id!r}: expected object")
            q_type = str(q.get("type", "noul")).strip().lower()
            actual_type = entry.get("type")
            if actual_type != q_type:
                raise AssetValidationError(
                    f"Expected type={q_type!r} answer for {wire_id!r}, got {actual_type!r}"
                )

            if q_type == "noul":
                if "noul" not in entry:
                    raise AssetValidationError(f"Decision answer for {wire_id!r} missing required 'noul' probability")
                raw_p = entry["noul"]
                if not _is_finite_num(raw_p):
                    raise AssetValidationError(f"Non-finite noul probability for {wire_id!r}: {raw_p!r}")
                p_yes = float(raw_p)
                if p_yes < 0.0 or p_yes > 1.0:
                    raise AssetValidationError(f"Out-of-range noul probability for {wire_id!r}: {p_yes}")
                polarity = str(q.get("polarity", "defect"))
                if polarity not in ("defect", "success"):
                    raise AssetValidationError(f"Unknown rubric polarity for {orig_id!r}: {polarity!r}")
                risk = p_yes if polarity == "defect" else (1.0 - p_yes)
                noul_scores.append(
                    DecisionScore(question_id=orig_id, polarity=polarity, p_yes=round(p_yes, 6), risk=round(risk, 6))
                )
            elif q_type == "choice":
                opts = q.get("criteria", {})
                chosen = entry.get("choice")
                if not isinstance(chosen, str) or chosen not in opts:
                    raise AssetValidationError(f"Invalid choice answer {chosen!r} for {wire_id!r} (expected one of {sorted(opts)})")
                raw_conf = entry.get("confidence", 0.0)
                if not _is_finite_num(raw_conf) or not (0.0 <= float(raw_conf) <= 1.0):
                    raise AssetValidationError(f"Invalid choice confidence for {wire_id!r}: {raw_conf!r}")
                probs = _validate_prob_map(entry.get("probabilities"), set(opts.keys()), label=wire_id, require_non_empty=True)
                choice_answers.append(
                    ChoiceAnswer(
                        question_id=orig_id,
                        choice=chosen,
                        confidence=round(float(raw_conf), 6),
                        probabilities=probs,
                    )
                )
            elif q_type == "score":
                levels = list(q.get("criteria", []))
                if len(levels) < 2:
                    raise AssetValidationError(f"score question {wire_id!r} requires at least 2 rubric levels")
                max_lvl = len(levels) - 1
                valid_keys = {str(i) for i in range(len(levels))}
                raw_sc = entry.get("score")
                if not _is_finite_num(raw_sc):
                    raise AssetValidationError(f"Non-finite score for {wire_id!r}: {raw_sc!r}")
                sc_val = float(raw_sc)
                if sc_val < 0.0 or sc_val > float(max_lvl) + 1e-6:
                    raise AssetValidationError(f"Out-of-range score {sc_val} for {wire_id!r} (expected 0..{max_lvl})")
                sc_val = max(0.0, min(float(max_lvl), sc_val))
                raw_conf = entry.get("confidence", 0.0)
                if not _is_finite_num(raw_conf) or not (0.0 <= float(raw_conf) <= 1.0):
                    raise AssetValidationError(f"Invalid score confidence for {wire_id!r}: {raw_conf!r}")
                probs = _validate_prob_map(entry.get("probabilities", {}), valid_keys, label=wire_id, require_non_empty=False)
                raw_legend = entry.get("legend")
                legend = (
                    {str(k): str(v) for k, v in raw_legend.items()}
                    if isinstance(raw_legend, dict)
                    else {str(i): str(lvl) for i, lvl in enumerate(levels)}
                )
                score_answers.append(
                    ScoreAnswer(
                        question_id=orig_id,
                        score=round(sc_val, 6),
                        max_level=max_lvl,
                        confidence=round(float(raw_conf), 6),
                        probabilities=probs,
                        legend=legend,
                    )
                )
            else:
                raise AssetValidationError(f"Unsupported question type {q_type!r} for {orig_id!r}")

        return {"noul": noul_scores, "choice": choice_answers, "score": score_answers}

    @staticmethod
    def parse_noul_scores(
        raw_response: dict[str, Any],
        mapped_questions: list[tuple[str, str, dict[str, Any]]],
    ) -> list[DecisionScore]:
        """Strictly parse documented `answers[wire_id].noul` & verify strict int `total_output_tokens == 0`."""
        parsed = GeminiDecision2Adapter.parse_decision_answers(raw_response, mapped_questions)
        return parsed["noul"]


# ---------------------------------------------------------------------------
# (a) Accurate Hunk-Tracked Semantic Diff Linter (>15 changed lines trigger)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DiffLintFinding:
    rule_id: str
    severity: str  # "error" | "warning"
    file_path: str
    line_excerpt: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParsedDiff:
    files: dict[str, dict[str, Any]]  # path -> {"added": [...], "removed": [...], "deleted": bool, "binary": bool}
    total_changed_lines: int
    substantive_changed_lines: int
    diff_sha256: str


_HUNK_HDR_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# Match arbitrary Git diff paths (incl. standard `a/`/`b/`, mnemonic `c/`/`i/`/`w/`, and multi-segment `--no-index` dirs!).
_DIFF_GIT_RE = re.compile(
    r'^diff --git (?:"((?:[^"\\]|\\.)+)"|(\S+)) (?:"((?:[^"\\]|\\.)+)"|(\S+))$'
)
_BINARY_FILES_RE = re.compile(
    r'^Binary files (?:"((?:[^"\\]|\\.)+)"|(.+?)|/dev/null) and (?:"((?:[^"\\]|\\.)+)"|(.+)|/dev/null) differ$'
)


def _split_common_diff_pair(lhs: str, rhs: str) -> tuple[str, str, str, str]:
    """Extract `(src_prefix, old_rel, dst_prefix, new_rel)` from any Git diff path pair.

    Handles `a/`/`b/`, `c/`/`i/`/`w/`, `before/`/`after/`, `1/`/`2/`, AND multi-segment
    `git diff --no-index` directory prefixes (e.g. `dir/a/version.py` vs `dir/b/version.py`)!
    """
    if lhs == "/dev/null":
        lhs_parts: list[str] = []
    else:
        lhs_parts = lhs.split("/")
    if rhs == "/dev/null":
        rhs_parts: list[str] = []
    else:
        rhs_parts = rhs.split("/")

    if lhs_parts and rhs_parts:
        # Compute longest common trailing path suffix (at least 1 segment, leaving at least 1 differing prefix segment if possible).
        k = 0
        max_k = min(len(lhs_parts), len(rhs_parts))
        while k < max_k and lhs_parts[-(k + 1)] == rhs_parts[-(k + 1)]:
            k += 1
        if k > 0 and k < len(lhs_parts) and k < len(rhs_parts):
            src_pref = "/".join(lhs_parts[:-k]) + "/"
            dst_pref = "/".join(rhs_parts[:-k]) + "/"
            rel = "/".join(lhs_parts[-k:])
            return src_pref, rel, dst_pref, rel

    # Fallback: strip single leading segment prefix (e.g. `a/old.py` vs `b/new.py`).
    def _strip1(p: str) -> tuple[str, str]:
        if p == "/dev/null":
            return "", ""
        if "/" in p:
            head, tail = p.split("/", 1)
            return head + "/", tail
        return "", p

    sp, op = _strip1(lhs)
    dp, np = _strip1(rhs)
    return sp, op, dp, np


def _unquote_git_path(raw: str) -> str:
    """Decode Git C-style quoted non-ASCII pathnames (e.g. `\"a/foo\\303\\251.py\"`)."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        out = bytearray()
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt in "01234567" and i + 3 < len(inner):
                    oct_s = inner[i + 1 : i + 4]
                    if all(c in "01234567" for c in oct_s):
                        oval = int(oct_s, 8)
                        if oval <= 255:
                            out.append(oval)
                            i += 4
                            continue
                esc = {"n": 10, "r": 13, "t": 9, "\\": 92, '"': 34}.get(nxt)
                if esc is not None:
                    out.append(esc)
                    i += 2
                    continue
            out.extend(ch.encode("utf-8", errors="surrogateescape"))
            i += 1
        s = out.decode("utf-8", errors="replace")
    return s


def _strip_diff_prefix(raw: str, expected_prefixes: tuple[str, ...]) -> str:
    s = _unquote_git_path(raw)
    for pref in expected_prefixes:
        if pref and s.startswith(pref):
            return s[len(pref):]
    return s


def parse_unified_diff(diff_text: str) -> ParsedDiff:
    """Hunk-count-tracked unified diff parser (handles `++i;`/`--i;`, mnemonicPrefix, deleted files, binaries)."""
    files: dict[str, dict[str, Any]] = {}
    old_path: str | None = None
    new_path: str | None = None
    src_prefix: str = "a/"
    dst_prefix: str = "b/"
    active_file: str = "<unknown>"
    in_hunk = False
    old_rem = 0
    new_rem = 0
    total = 0
    substantive = 0

    def _entry(path: str) -> dict[str, Any]:
        return files.setdefault(
            path,
            {"added": [], "added_hunks": [], "removed": [], "hunk_lines": [], "hunks": [], "deleted": False, "binary": False},
        )

    def _push_added(path: str, text: str) -> None:
        ent = _entry(path)
        ent["added"].append(text)
        if not ent["added_hunks"]:
            ent["added_hunks"].append([])
        ent["added_hunks"][-1].append(text)

    def _push_hunk_line(path: str, text: str) -> None:
        ent = _entry(path)
        ent["hunk_lines"].append(text)
        if not ent["hunks"]:
            ent["hunks"].append([])
        ent["hunks"][-1].append(text)

    # Split strictly on LF (`\n`), NOT Unicode `\f`/`\u2028`/`\r` (prevents hunk-count desync spoofing!).
    for raw_line in diff_text.split("\n"):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if in_hunk and (old_rem > 0 or new_rem > 0):
            if line.startswith("\\ No newline"):
                continue
            if line.startswith("+"):
                content = line[1:]
                _push_added(active_file, content)
                _push_hunk_line(active_file, content)
                total += 1
                if content.strip():
                    substantive += 1
                new_rem = max(0, new_rem - 1)
                if old_rem == 0 and new_rem == 0:
                    in_hunk = False
                continue
            if line.startswith("-"):
                content = line[1:]
                _entry(active_file)["removed"].append(content)
                total += 1
                if content.strip():
                    substantive += 1
                old_rem = max(0, old_rem - 1)
                if old_rem == 0 and new_rem == 0:
                    in_hunk = False
                continue
            if line.startswith(" ") or line == "":
                _push_hunk_line(active_file, line[1:] if line.startswith(" ") else "")
                old_rem = max(0, old_rem - 1)
                new_rem = max(0, new_rem - 1)
                if old_rem == 0 and new_rem == 0:
                    in_hunk = False
                continue
            # Unexpected header outside remaining counts terminates hunk cleanly.
            in_hunk = False

        # Outside hunks: parse git/unified headers safely (including C-quoted, mnemonicPrefix, & multi-segment `--no-index`!).
        m_git = _DIFF_GIT_RE.match(line)
        if m_git:
            raw_lhs = _unquote_git_path(f'"{m_git.group(1)}"') if m_git.group(1) is not None else m_git.group(2)
            raw_rhs = _unquote_git_path(f'"{m_git.group(3)}"') if m_git.group(3) is not None else m_git.group(4)
            src_prefix, old_path, dst_prefix, new_path = _split_common_diff_pair(raw_lhs, raw_rhs)
            active_file = new_path or old_path
            _entry(active_file)
            continue

        m_bin = _BINARY_FILES_RE.match(line)
        if m_bin:
            raw_b_old = (
                "/dev/null"
                if (m_bin.group(1) is None and m_bin.group(2) is None)
                else (_unquote_git_path(f'"{m_bin.group(1)}"') if m_bin.group(1) is not None else m_bin.group(2))
            )
            raw_b_new = (
                "/dev/null"
                if (m_bin.group(3) is None and m_bin.group(4) is None)
                else (_unquote_git_path(f'"{m_bin.group(3)}"') if m_bin.group(3) is not None else m_bin.group(4))
            )
            if raw_b_old != "/dev/null" and raw_b_new != "/dev/null":
                _sp, _op, _dp, target = _split_common_diff_pair(raw_b_old, raw_b_new)
            elif raw_b_new != "/dev/null":
                target = _strip_diff_prefix(raw_b_new, (dst_prefix, "b/", "i/", "w/", "c/", "o/"))
            else:
                target = _strip_diff_prefix(raw_b_old, (src_prefix, "a/", "c/", "i/", "w/", "o/"))
            target = (target or active_file).strip()
            e = _entry(target)
            e["binary"] = True
            e["deleted"] = raw_b_new == "/dev/null"
            continue

        if line.startswith("GIT binary patch"):
            _entry(active_file)["binary"] = True
            continue

        if line.startswith("--- "):
            raw_old = line[4:].strip()
            if raw_old == "/dev/null":
                old_path = None
            else:
                old_path = _strip_diff_prefix(raw_old, (src_prefix, "a/", "c/", "i/", "w/", "o/"))
            continue

        if line.startswith("+++ "):
            raw_new = line[4:].strip()
            if raw_new == "/dev/null":
                active_file = old_path or active_file
                e = _entry(active_file)
                e["deleted"] = True
            else:
                active_file = _strip_diff_prefix(raw_new, (dst_prefix, "b/", "i/", "w/", "c/", "o/"))
                e = _entry(active_file)
                e["deleted"] = False
            continue

        m_hunk = _HUNK_HDR_RE.match(line)
        if m_hunk:
            old_rem = int(m_hunk.group(2)) if m_hunk.group(2) is not None else 1
            new_rem = int(m_hunk.group(4)) if m_hunk.group(4) is not None else 1
            in_hunk = True
            ent_h = _entry(active_file)
            ent_h["hunks"].append([])
            ent_h["added_hunks"].append([])
            continue

        # Fallback for simplified headerless diffs in tests/pipes.
        if line.startswith("+") and not line.startswith("+++"):
            content = line[1:]
            _push_added(active_file, content)
            _push_hunk_line(active_file, content)
            total += 1
            if content.strip():
                substantive += 1
        elif line.startswith("-") and not line.startswith("---"):
            content = line[1:]
            _entry(active_file)["removed"].append(content)
            total += 1
            if content.strip():
                substantive += 1
        elif line.startswith(" ") and active_file != "<unknown>":
            _push_hunk_line(active_file, line[1:])

    return ParsedDiff(
        files=files,
        total_changed_lines=total,
        substantive_changed_lines=substantive,
        diff_sha256=hashlib.sha256(diff_text.encode("utf-8", errors="surrogateescape")).hexdigest(),
    )


def _load_copyleft_regex() -> re.Pattern[str]:
    """Load canonical COPYLEFT_RE from `tools/flintwake/check_hygiene.py` (exact parents[1] path!)."""
    ch_path = pathlib.Path(__file__).resolve().parents[1] / "check_hygiene.py"
    if ch_path.is_file():
        spec = importlib.util.spec_from_file_location("_fw_hygiene_re", ch_path)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(mod)
                pat = getattr(mod, "COPYLEFT_RE", None)
                if isinstance(pat, re.Pattern):
                    return pat
            except Exception:
                pass
    # Fallback constructed cleanly without triggering literal header regexes.
    gnu = "GNU"
    spdx = "SPDX-License-Identifier"
    return re.compile(
        rf"{gnu}\s+(?:General\s+Public|Affero|Lesser\s+General\s+Public)\s+License|"
        rf"{spdx}:\s*(?:A|L)?GPL",
        re.IGNORECASE,
    )


_COPYLEFT_HEADER_RE = _load_copyleft_regex()
_EXTRA_COPYLEFT_RE = re.compile(
    r"(?:GNU\s+(?:Affero\s+General\s+Public|Library\s+General\s+Public)\s+License|"
    r"Creative\s+Commons\s+Attribution[- ]ShareAlike|"
    r"SPDX-License-Identifier:\s*(?:EUPL|CC-BY-SA|MPL-1|EPL-1|CDDL|SSPL))",
    re.IGNORECASE,
)

_HARDCODED_VRAM_RE = re.compile(
    r"(?:vram|gpu_memory|video_memory|heap_budget|memory_limit).{0,40}"
    r"(?:6\s*\*\s*1024|6144\s*\*\s*1024|6_?000_?000_?000|6442450944|\b6\s*GiB\b|\b6\s*GB\b)|"
    r"\b(?:MAX_VRAM|VRAM_CEILING|VRAM_LOCKOUT|HARD_VRAM_CAP)\b\s*=\s*\d",
    re.IGNORECASE,
)
_PKILL_F_CALL_RE = re.compile(r"(?:^|[\s;(])pkill\s+(?:-[0-9A-Z]+\s+)*-f\b")
_LITERAL_SECRET_BLOCK_RE = re.compile(
    # Not a snake_case name of short parts such as the bone sk_spine_upper_01_l.
    r"(?<![A-Za-z0-9_-])(?:sk(?!_[a-z]+(?:_[a-z0-9]{1,8})+(?![A-Za-z0-9_\-]))[-_][A-Za-z0-9_\-]{16,}|AIza[0-9A-Za-z_\-]{20,}|ya29\.[0-9A-Za-z._\-]{20,}|gh[pousr]_[A-Za-z0-9]{20,})(?![A-Za-z0-9_-])|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    r"[\"'][A-Za-z0-9_.-]*(?:xi[_-]?api[_-]?key|x[_-]?goog[_-]?api[_-]?key|api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|bearer[_-]?token|"
    r"client[_-]?secret|authorization|password|private[_-]?key|secret|credentials)[\"']"
    r"(?:[^\S\r\n]|\r(?!\n)|\r?\n)*[:=](?:[^\S\r\n]|\r(?!\n)|\r?\n)*"
    r"(?:(?:[rRbBuUfF]{1,2})?\"(?!\[REDACTED\]\"|\[RUNTIME\]\")(?:\\.|[^\"\\\r\n])+\""
    r"|(?:[rRbBuUfF]{1,2})?'(?!\[REDACTED\]'|\[RUNTIME\]')(?:\\.|[^'\\\r\n])+'"
    r"|\{(?:[^\S\r\n]|\r(?!\n)|\r?\n)*[^\s}]"
    r"|\[(?:[^\S\r\n]|\r(?!\n)|\r?\n)*[^\s\]])",
    re.IGNORECASE,
)
# What looks like a real key wherever it stands, also in documents and in the linter's own files: a random value after a key's name or "Bearer", a known token prefix, a key block.
_REAL_SECRET_RE = re.compile(
    rf"(?:(?:{_SENSITIVE_KEY_ALT})[\"']?[^\S\r\n]*[:=][^\S\r\n]*(?:[rRbBuUfF]?[\"'])?|Bearer\s+)([A-Za-z0-9._\-~+/]{{16,}}+=*+)(?![(\[])|"
    r"(?<![A-Za-z0-9_-])((?:sk[-_]|AIza|ya29\.|gh[pousr]_)[A-Za-z0-9._\-]{16,})|"
    r"(-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----\s+[A-Za-z0-9+/]{40})",
    re.IGNORECASE,
)
# Values with digits that are still no keys: names in code such as oauth2_token or loadKeyV2, and stand-ins in tests.
_NAME_IN_CODE_RE = re.compile(  # Words, acronyms (the A in getAConfig, HTTP2 before a word), numbers, and a lone letter between separators (read_k_v2, b64_).
    r"(?:[_.\-/]?(?:[A-Z]?[a-z]{2,}+|[A-Z]+(?![A-Za-z0-9])|[A-Z]+(?=[A-Z][a-z]{2})|[A-Z]{2,}\d{1,4}(?=[A-Z][a-z]{2})|[vV]?\d{1,4}(?!\d)"
    r"|(?<![A-Za-z0-9])[A-Za-z]\d{0,4}(?![A-Za-z0-9])))+")
_STAND_IN_RE = re.compile(r"fake|test|example|placeholder|dummy|sample|not.a.real|never.leak|your|redacted|1234567890|abcdefgh|(.)\1{4}", re.IGNORECASE)


def _has_real_secret(text: str) -> bool:
    return any(
        m[3] or (re.search(r"\d", m[1] or m[2]) and not _NAME_IN_CODE_RE.fullmatch((m[1] or m[2]).rstrip(".")) and not _STAND_IN_RE.search(m[1] or m[2]))
        for m in _REAL_SECRET_RE.finditer(text)
    )


_SECRET_CLI_LEAK_RE = re.compile(
    r"(?:^|[\s;])(?:print|logging\.\w+|logger\.\w+|echo)\s*\(?[^\n]*(?:elevenlabs_key|api_key|xi-api-key)|"
    r"subprocess\.\w+\([^\n]*[\"']--?xi-api-key[\"']|"
    r"(?:write_text|write_bytes|open\([^)]*[\"'][wax])[^\n]*elevenlabs-api-key",
    re.IGNORECASE,
)
_IMPORT_WRITE_RE = re.compile(
    r"open\([^)]*\.import[^)]*[\"'][wax]|"
    r"\.import\b[^\n]*(?:\.write_text|\.write_bytes|\.open\s*\(\s*[\"'][wax])|"
    r"(?:write_text|write_bytes|os\.replace|shutil\.copy\w*)\([^\n]*\.import\b",
    re.IGNORECASE,
)
_REINVENT_MCP_RE = re.compile(
    r"^\s*(?:class\s+\w*McpServer\b|def\s+run_mcp_socket_server\b|def\s+compute_ldr_flip_from_scratch\b)",
    re.IGNORECASE,
)


def _is_comment_or_regex_def(line: str) -> bool:
    stripped = line.strip()
    if stripped.startswith(("#", "//", "/*", "*", '"""', "'''")):
        return True
    if stripped.startswith(('r"', "r'", 'rf"', "rf'")):
        return True
    return False


def _check_version_py_ast(added: list[str], removed: list[str]) -> list[DiffLintFinding]:
    """Check `version.py` edits using Python AST so single/double quotes and removals are all caught."""
    findings: list[DiffLintFinding] = []
    added_assigns: dict[str, Any] = {}
    removed_keys: set[str] = set()

    for line in removed:
        try:
            tree = ast.parse(line.strip())
            for node in tree.body:
                if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                    removed_keys.add(node.targets[0].id)
        except SyntaxError:
            pass

    for line in added:
        try:
            tree = ast.parse(line.strip())
            for node in tree.body:
                if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                    key = node.targets[0].id
                    val = node.value.value if isinstance(node.value, ast.Constant) else None
                    added_assigns[key] = (val, line.strip())
        except SyntaxError:
            pass

    if "short_name" in added_assigns:
        val, raw = added_assigns["short_name"]
        if val != "godot":
            findings.append(
                DiffLintFinding("version_py_stability", "error", "version.py", raw, 'version.py short_name must remain "godot" (use BUILD_NAME=flintwake).')
            )
    elif "short_name" in removed_keys:
        findings.append(
            DiffLintFinding("version_py_stability", "error", "version.py", "short_name removed", 'version.py short_name must remain "godot".')
        )

    if "status" in added_assigns:
        val, raw = added_assigns["status"]
        if val != "stable":
            findings.append(
                DiffLintFinding("version_py_stability", "error", "version.py", raw, 'version.py status must remain "stable" to preserve Godot.NET.Sdk & export dirs.')
            )
    elif "status" in removed_keys:
        findings.append(
            DiffLintFinding("version_py_stability", "error", "version.py", "status removed", 'version.py status must remain "stable".')
        )
    return findings


class SemanticDiffLinter:
    """Flintwake semantic diff linter (>15 changed lines trigger + deterministic engine-contract rules)."""

    def __init__(
        self,
        *,
        min_changed_lines: int = DEFAULT_DIFF_TRIGGER_LINES,
        decision_adapter: GeminiDecision2Adapter | None = None,
        offline: bool = True,
    ) -> None:
        self.min_changed_lines = min_changed_lines
        self.decision_adapter = decision_adapter
        self.offline = offline or is_offline_env()

    def _run_deterministic_rules(self, parsed: ParsedDiff) -> list[DiffLintFinding]:
        findings: list[DiffLintFinding] = []
        tier3_markers = get_tier3_markers()

        for fpath, changes in parsed.files.items():
            added: list[str] = changes["added"]
            removed: list[str] = changes["removed"]
            is_deleted: bool = bool(changes.get("deleted", False))
            norm_path = fpath.removeprefix("./")
            # Restrict doc exemption strictly to Markdown files under docs/flintwake/ + AGENTS.md + check_hygiene.py.
            is_doc_or_hygiene = (
                (norm_path.startswith("docs/flintwake/") and norm_path.endswith(".md"))
                or norm_path in ("AGENTS.md", "tools/flintwake/check_hygiene.py")
            )
            is_linter_self_or_test = norm_path in (
                "tools/flintwake/forge/qa_gate.py",
                "tools/flintwake/tests/phase3_verify.py",
            )

            # 1. Banned binary/weight/package extension (including Linux versioned `.so.N[.M]` libraries!).
            if not is_deleted and is_banned_asset_path(norm_path):
                ext = pathlib.PurePosixPath(norm_path).suffix.lower()
                findings.append(
                    DiffLintFinding(
                        "tier3_banned_extension",
                        "error",
                        norm_path,
                        ext or pathlib.PurePosixPath(norm_path).name,
                        f"Banned binary/weight/package file {norm_path!r} cannot be committed to Tier-0 core.",
                    )
                )

            # 2. version.py AST-based branding/packaging stability guard (handles arbitrary & multi-segment `--no-index` prefixes!).
            if norm_path == "version.py" or pathlib.PurePosixPath(norm_path).name == "version.py":
                findings.extend(_check_version_py_ast(added, removed))

            # 3. Stock API amnesia guard (handles BOTH modified AND deleted .cpp/.h files!).
            if norm_path.endswith((".cpp", ".h")) and not norm_path.startswith("modules/agent_bridge/"):
                removed_binds = {
                    m.group(1)
                    for ln in removed
                    for m in [re.search(r'ClassDB::bind_method\(\s*D_METHOD\(\s*"([^"]+)"', ln)]
                    if m
                }
                added_binds = {
                    m.group(1)
                    for ln in added
                    for m in [re.search(r'ClassDB::bind_method\(\s*D_METHOD\(\s*"([^"]+)"', ln)]
                    if m
                }
                for sym in sorted(removed_binds - added_binds):
                    findings.append(
                        DiffLintFinding(
                            "stock_api_amnesia",
                            "error",
                            norm_path,
                            f'ClassDB::bind_method("{sym}") removed',
                            f"Zero AI Amnesia violation: stock ClassDB method {sym!r} was removed.",
                        )
                    )

            # Multi-line wrapped copyleft & multi-line JSON secret check across joined added lines!
            if not is_doc_or_hygiene and not is_linter_self_or_test and added:
                stripped_lines = [
                    re.sub(r"\s*(?:\*+/|\*+)\s*$", "", re.sub(r"^\s*(?:/\*+|\*+/|\*+|//+|#+|--+|;+)\s*", "", ln))
                    for ln in added
                ]
                joined = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", " ".join(stripped_lines)))
                if (_COPYLEFT_HEADER_RE.search(joined) or _EXTRA_COPYLEFT_RE.search(joined)) and not any(
                    f.rule_id == "copyleft_header_in_core" and f.file_path == norm_path for f in findings
                ):
                    findings.append(
                        DiffLintFinding(
                            "copyleft_header_in_core",
                            "error",
                            norm_path,
                            joined[:120],
                            "Multi-line copyleft license header is disallowed in MIT clean-room core.",
                        )
                    )
                # Check BOTH added-only per-hunk AND each post-image hunk (including multiline, JSON-in-string, & `\uXXXX` keys!)
                from .providers import _build_escaped_shadows, _find_multiline_quoted_sensitive_spans
                def _has_literal_secret(blk: str) -> bool:
                    if _LITERAL_SECRET_BLOCK_RE.search(blk) or _find_multiline_quoted_sensitive_spans(blk):
                        return True
                    if "\\" in blk:
                        for sh_blk, _s, _e in _build_escaped_shadows(blk):
                            if _LITERAL_SECRET_BLOCK_RE.search(sh_blk) or _find_multiline_quoted_sensitive_spans(sh_blk):
                                return True
                    return False

                added_hunks = changes.get("added_hunks") or [added]
                file_hunks = changes.get("hunks") or ([changes["hunk_lines"]] if changes.get("hunk_lines") else [added])
                if any(_has_literal_secret("\n".join(ah)) for ah in added_hunks) or any(
                    _has_literal_secret("\n".join(hk)) for hk in file_hunks
                ):
                    findings.append(
                        DiffLintFinding(
                            "secret_hygiene_violation",
                            "error",
                            norm_path,
                            "[REDACTED multi-line secret pattern]",
                            "Unredacted literal credential or sensitive token pattern found across diff hunk.",
                        )
                    )

            if _has_real_secret("\n".join(added)) and not any(f.rule_id == "secret_hygiene_violation" and f.file_path == norm_path for f in findings):
                findings.append(DiffLintFinding("secret_hygiene_violation", "error", norm_path, "[REDACTED secret value]", "A value that looks like a real key or token."))

            for line in added:
                low = line.lower()
                # 4. Tier-3 quarantine (NFKC+alnum normalized!) & copyleft header check on ALL non-doc files.
                if not is_doc_or_hygiene:
                    line_norm = _norm_token(line)
                    for marker in tier3_markers:
                        m_norm = _norm_token(marker)
                        if marker.lower() in low or (len(m_norm) >= 4 and m_norm in line_norm):
                            findings.append(
                                DiffLintFinding(
                                    "tier3_cleanroom_quarantine",
                                    "error",
                                    norm_path,
                                    line.strip()[:120],
                                    f"Tier-3 quarantined marker {marker!r} introduced in {norm_path}.",
                                )
                            )
                    if _COPYLEFT_HEADER_RE.search(line) or _EXTRA_COPYLEFT_RE.search(line):
                        findings.append(
                            DiffLintFinding(
                                "copyleft_header_in_core",
                                "error",
                                norm_path,
                                line.strip()[:120],
                                "Copyleft license header is disallowed in MIT clean-room core.",
                            )
                        )

                if is_doc_or_hygiene or _is_comment_or_regex_def(line):
                    continue
                if is_linter_self_or_test:
                    # Linter rule definitions and negative test fixtures intentionally reference rule patterns.
                    continue

                # 5. Hardcoded fixed VRAM ceiling check.
                if _HARDCODED_VRAM_RE.search(line):
                    findings.append(
                        DiffLintFinding(
                            "no_hardcoded_vram_ceiling",
                            "error",
                            norm_path,
                            line.strip()[:120],
                            "Hardcoded fixed VRAM ceiling violates dynamic VK_EXT_memory_budget adaptive residency.",
                        )
                    )

                # 6. Process & secret hygiene.
                if _PKILL_F_CALL_RE.search(line):
                    findings.append(
                        DiffLintFinding(
                            "unsafe_process_kill",
                            "error",
                            norm_path,
                            line.strip()[:120],
                            "Never use `pkill -f`; wait on tracked PIDs and inspect cmdlines.",
                        )
                    )
                if _SECRET_CLI_LEAK_RE.search(line):
                    findings.append(
                        DiffLintFinding(
                            "secret_hygiene_violation",
                            "error",
                            norm_path,
                            redact_secrets(line.strip()[:120]),
                            "Never print/log/CLI-pass API keys or write to key files like elevenlabs-api-key.",
                        )
                    )

                # 7. Forge must never clobber Godot .import files.
                if (norm_path.startswith("tools/flintwake/forge/") or "/tools/flintwake/forge/" in norm_path) and _IMPORT_WRITE_RE.search(line):
                    findings.append(
                        DiffLintFinding(
                            "no_import_clobber",
                            "error",
                            norm_path,
                            line.strip()[:120],
                            "Forge tools must never write or clobber Godot .import sidecars.",
                        )
                    )

                # 8. Anti-reinvention guard.
                if (
                    not norm_path.startswith("modules/agent_bridge/")
                    and norm_path != "tools/flintwake/agent_cli.py"
                    and _REINVENT_MCP_RE.search(line)
                ):
                    findings.append(
                        DiffLintFinding(
                            "anti_reinvention_guard",
                            "error",
                            norm_path,
                            line.strip()[:120],
                            "Reuse canonical modules/agent_bridge & agent_cli.FlintwakeMcpClient instead of reinventing.",
                        )
                    )

        return findings

    def lint_diff(self, diff_text: str, *, always_run_hard_rules: bool = True) -> dict[str, Any]:
        """Lint a unified diff; triggers semantic review when changed substantive lines > min_changed_lines."""
        parsed = parse_unified_diff(diff_text)
        triggered = parsed.substantive_changed_lines > self.min_changed_lines
        findings: list[DiffLintFinding] = []
        if triggered or always_run_hard_rules:
            findings = self._run_deterministic_rules(parsed)

        has_secret_finding = (
            any(f.rule_id == "secret_hygiene_violation" for f in findings)
            or contains_secret_pattern(diff_text)
            or any(
                contains_secret_pattern("\n".join(ah))
                for ch in parsed.files.values()
                for ah in (ch.get("added_hunks") or [ch["added"]])
            )
            or any(
                contains_secret_pattern("\n".join(hk))
                for ch in parsed.files.values()
                for hk in (ch.get("hunks") or ([ch["hunk_lines"]] if ch.get("hunk_lines") else []))
            )
        )
        advisory_result: dict[str, Any] | None = None
        advisory_error: str | None = None
        truncated_online_input = False

        # Never dispatch a diff containing a local secret-hygiene violation or unredacted secret to an external API!
        if triggered and not self.offline and self.decision_adapter is not None and not has_secret_finding:
            send_text = diff_text
            if len(send_text) > 60_000:
                send_text = send_text[:60_000]
                truncated_online_input = True
            try:
                advisory_result = self.decision_adapter.evaluate(
                    text_input=send_text,
                    questions=DEFAULT_DIFF_RUBRIC,
                )
                for s in advisory_result.get("scores", []):
                    if s["risk"] >= 0.85:
                        findings.append(
                            DiffLintFinding(
                                f"decision2.{s['question_id']}",
                                "warning",
                                "<diff>",
                                f"noul_risk={s['risk']:.3f}",
                                f"gemini-decision-2 flagged elevated semantic contract risk on {s['question_id']}.",
                            )
                        )
            except Exception as exc:
                # Preserve deterministic lint findings even if the advisory API times out or fails!
                advisory_error = f"{type(exc).__name__}: {redact_secrets(str(exc))}"

        error_count = sum(1 for f in findings if f.severity == "error")
        warning_count = sum(1 for f in findings if f.severity == "warning")
        return {
            "ok": error_count == 0,
            "triggered_semantic_pass": triggered,
            "min_changed_lines": self.min_changed_lines,
            "total_changed_lines": parsed.total_changed_lines,
            "substantive_changed_lines": parsed.substantive_changed_lines,
            "files_touched": sorted(parsed.files.keys()),
            "diff_sha256": parsed.diff_sha256,
            "mode": "offline_deterministic" if (self.offline or self.decision_adapter is None) else "hybrid_decision2",
            "online_dispatch_blocked_for_secret": has_secret_finding and not self.offline,
            "online_input_truncated": truncated_online_input,
            "advisory_error": advisory_error,
            "error_count": error_count,
            "warning_count": warning_count,
            "findings": [f.to_dict() for f in findings],
            "decision2": advisory_result,
        }


# ---------------------------------------------------------------------------
# (b) Fail-Closed Async Advisory Visual/Gameplay QA Router
# ---------------------------------------------------------------------------

@dataclass
class LocalEvidenceBundle:
    """Objective in-engine evidence that ALWAYS holds hard veto over any advisory model."""

    capture_path: pathlib.Path | None = None
    flip_diff: dict[str, Any] | None = None
    protected_flip_diff: dict[str, Any] | None = None
    is_rollback_check: bool = False
    intentional_edit: bool = False
    aa_baseline_max_flip: float = 0.0
    scene_lint: dict[str, Any] | None = None
    error_fd_summary: dict[str, Any] | None = None
    errors_tail: dict[str, Any] | None = None
    provenance_report: dict[str, Any] | None = None
    pixel_probe: dict[str, Any] | None = None
    process_exit_code: int | None = None
    require_flip: bool = True
    require_error_fd: bool = True
    require_provenance: bool = True
    require_capture: bool = True


def _is_finite_num(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


class VisualQARouter:
    """Fail-closed calibrated QA router: local FLIP + 3D UV/clipping lint + --error-fd ALWAYS veto."""

    def __init__(
        self,
        *,
        mode: str = "offline",  # "offline" | "shadow" | "advisory"
        decision_adapter: DecisionAdapter | None = None,
        review_queue_dir: pathlib.Path | None = None,
        accept_max_risk: float = DEFAULT_ACCEPT_MAX_RISK,
        high_priority_risk: float = DEFAULT_HIGH_PRIORITY_RISK,
        advisory_can_reject: bool = False,
    ) -> None:
        if mode not in ("offline", "shadow", "advisory"):
            raise ValueError(f"Unsupported VisualQARouter mode: {mode!r}")
        # Disabling network access must never waive a requested review.
        self.mode = mode
        self._offline_at_creation = is_offline_env()
        self.decision_adapter = decision_adapter
        self.review_queue_dir = review_queue_dir
        self.accept_max_risk = accept_max_risk
        self.high_priority_risk = high_priority_risk
        self.advisory_can_reject = advisory_can_reject

    def _check_flip_dict(self, flip: dict[str, Any], *, is_rollback: bool, aa_max: float, label: str) -> str | None:
        if not isinstance(flip, dict):
            return f"{label}_malformed"
        if not _is_finite_num(aa_max) or not (0.0 <= float(aa_max) <= 1.0):
            return f"{label}_invalid_aa_baseline_max_flip:{aa_max!r}"
        aa_f = float(aa_max)
        raw_mean = flip.get("mean_flip")
        raw_max = flip.get("max_flip")
        identical = flip.get("identical")
        if "p99_flip" not in flip:
            return f"{label}_missing_p99_flip"
        raw_p99 = flip.get("p99_flip")
        if not (_is_finite_num(raw_mean) and _is_finite_num(raw_max) and _is_finite_num(raw_p99)):
            return f"{label}_non_finite_flip:mean={raw_mean!r},max={raw_max!r},p99={raw_p99!r}"
        mean_flip = float(raw_mean)
        max_flip = float(raw_max)
        p99_flip = float(raw_p99)
        if mean_flip < 0.0 or max_flip < 0.0 or p99_flip < 0.0:
            return f"{label}_negative_flip:mean={mean_flip},max={max_flip},p99={p99_flip}"
        if mean_flip > 1.0 or max_flip > 1.0 or p99_flip > 1.0:
            return f"{label}_out_of_range_flip:mean={mean_flip},max={max_flip},p99={p99_flip}"
        if mean_flip > max_flip + 1e-9 or p99_flip > max_flip + 1e-9:
            return f"{label}_inconsistent_flip_order:mean={mean_flip},p99={p99_flip},max={max_flip}"
        if identical is True and not (mean_flip == 0.0 and max_flip == 0.0 and p99_flip == 0.0):
            return f"{label}_identical_contradiction:mean={mean_flip},max={max_flip},p99={p99_flip}"
        if is_rollback:
            if identical is not True or not (mean_flip == 0.0 and max_flip == 0.0 and p99_flip == 0.0):
                return f"{label}_rollback_not_exact:identical={identical},mean={mean_flip},max={max_flip},p99={p99_flip}"
            return None
        mean_cap = max(0.005, aa_f + 0.002)
        p99_cap = max(0.05, aa_f + 0.01)
        if not (mean_flip <= mean_cap) or not (p99_flip <= p99_cap):
            return f"{label}_regression:mean={mean_flip:.5f}(cap {mean_cap:.5f}),p99={p99_flip:.5f}(cap {p99_cap:.5f})"
        return None

    def _evaluate_local_hard_vetoes(self, ev: LocalEvidenceBundle) -> tuple[list[str], list[str]]:
        """Return `(hard_veto_reasons, missing_or_incomplete_evidence)` — fail-closed on missing/NaN!"""
        vetoes: list[str] = []
        incomplete: list[str] = []

        # 0. Disallow silently disabling ALL mandatory local evidence gates!
        if not (ev.require_flip or ev.require_error_fd or ev.require_provenance or ev.require_capture or ev.is_rollback_check):
            incomplete.append("all_mandatory_evidence_checks_disabled")

        # 1. FLIP visual diff evidence (always validate protected_flip_diff when supplied OR intentional_edit!).
        if not _is_finite_num(ev.aa_baseline_max_flip) or not (0.0 <= float(ev.aa_baseline_max_flip) <= 1.0):
            vetoes.append(f"invalid_aa_baseline_max_flip:{ev.aa_baseline_max_flip!r}")

        checked_protected = False
        if ev.intentional_edit:
            checked_protected = True
            if ev.protected_flip_diff is None:
                incomplete.append("missing_protected_flip_diff")
            else:
                err = self._check_flip_dict(
                    ev.protected_flip_diff,
                    is_rollback=ev.is_rollback_check,
                    aa_max=ev.aa_baseline_max_flip,
                    label="protected_flip",
                )
                if err:
                    vetoes.append(err)
            if ev.is_rollback_check:
                if ev.flip_diff is None:
                    incomplete.append("missing_flip_diff")
                else:
                    err = self._check_flip_dict(ev.flip_diff, is_rollback=True, aa_max=ev.aa_baseline_max_flip, label="flip")
                    if err:
                        vetoes.append(err)
        elif ev.flip_diff is None:
            if ev.require_flip or ev.is_rollback_check:
                incomplete.append("missing_flip_diff")
        else:
            err = self._check_flip_dict(ev.flip_diff, is_rollback=ev.is_rollback_check, aa_max=ev.aa_baseline_max_flip, label="flip")
            if err:
                vetoes.append(err)

        # Unconditionally validate protected_flip_diff whenever supplied (even if flip_diff=None and require_flip=False!).
        if not checked_protected and ev.protected_flip_diff is not None:
            perr = self._check_flip_dict(
                ev.protected_flip_diff,
                is_rollback=ev.is_rollback_check,
                aa_max=ev.aa_baseline_max_flip,
                label="protected_flip",
            )
            if perr:
                vetoes.append(perr)

        # 2. 3D UV / clipping / structural scene_lint (strict completeness, geometry_lint_enabled, invalid_triangles, malformed findings).
        if ev.scene_lint is None or not isinstance(ev.scene_lint, dict):
            incomplete.append("missing_scene_lint")
        else:
            if ev.scene_lint.get("error") or ev.scene_lint.get("provider_error"):
                vetoes.append("scene_lint_top_level_error")
            gle = ev.scene_lint.get("geometry_lint_enabled")
            if gle is False:
                incomplete.append("scene_lint_geometry_disabled")
            elif gle is not True:
                incomplete.append("scene_lint_geometry_status_missing")
            bt = ev.scene_lint.get("budget_truncated")
            if not isinstance(bt, bool):
                incomplete.append("scene_lint_completeness_missing")
            elif bt is True or ev.scene_lint.get("truncated") is True:
                incomplete.append("scene_lint_truncated")
            if "invalid_triangles" in ev.scene_lint:
                inv_tri = ev.scene_lint["invalid_triangles"]
                if isinstance(inv_tri, bool) or not isinstance(inv_tri, int):
                    incomplete.append("scene_lint_invalid_triangles_malformed")
                elif inv_tri > 0:
                    vetoes.append(f"scene_lint_invalid_triangles:{inv_tri}")
            findings = ev.scene_lint.get("findings")
            if not isinstance(findings, list):
                incomplete.append("scene_lint_missing_findings_list")
            else:
                for f in findings:
                    if not isinstance(f, dict) or not f:
                        incomplete.append("scene_lint_malformed_finding")
                        continue
                    raw_code = f.get("code")
                    raw_sev = f.get("severity")
                    if not isinstance(raw_code, str) or not raw_code.strip() or not isinstance(raw_sev, str) or not raw_sev.strip():
                        incomplete.append("scene_lint_malformed_finding")
                        continue
                    code = raw_code.strip().lower()
                    sev = raw_sev.strip().lower()
                    if code in HARD_VETO_LINT_CODES or sev in ("error", "provider_error"):
                        vetoes.append(
                            f"scene_lint_veto:{code}({sev})@{f.get('node_path') or f.get('path') or '?'}"
                        )

        # 3. Terminal --error-fd run_summary + process exit code + errors_tail.
        if ev.process_exit_code is None:
            if ev.require_error_fd:
                incomplete.append("missing_process_exit_code")
        elif isinstance(ev.process_exit_code, bool) or not isinstance(ev.process_exit_code, int):
            incomplete.append("malformed_process_exit_code")
        elif ev.process_exit_code != 0:
            vetoes.append(f"engine_nonzero_exit:{ev.process_exit_code}")

        if ev.error_fd_summary is None or not isinstance(ev.error_fd_summary, dict):
            if ev.require_error_fd:
                incomplete.append("missing_error_fd_summary")
        else:
            es = ev.error_fd_summary
            if es.get("type") != "run_summary":
                vetoes.append(f"error_fd_missing_terminal_run_summary:type={es.get('type')!r}")
            if es.get("clean_shutdown") is not True:
                vetoes.append(f"error_fd_unclean_shutdown:{es.get('clean_shutdown')!r}")
            dup_s = es.get("summary_count", 1)
            if isinstance(dup_s, bool) or not isinstance(dup_s, int) or dup_s != 1:
                vetoes.append(f"error_fd_duplicate_or_bad_summary_count:{dup_s!r}")

            es_exit = es.get("exit_code")
            if es_exit is not None and (isinstance(es_exit, bool) or not isinstance(es_exit, int)):
                incomplete.append("error_fd_malformed_exit_code")
            elif ev.process_exit_code is not None and es_exit is not None and ev.process_exit_code != es_exit:
                vetoes.append(f"error_fd_contradictory_exit_code:proc={ev.process_exit_code},summary={es_exit}")

            eff_exit = ev.process_exit_code if ev.process_exit_code is not None else es_exit
            if eff_exit is None:
                if ev.require_error_fd:
                    incomplete.append("missing_process_exit_code")
            elif isinstance(eff_exit, int) and not isinstance(eff_exit, bool) and eff_exit != 0:
                vetoes.append(f"error_fd_nonzero_exit:{eff_exit}")

            if es.get("reader_alive") is True:
                incomplete.append("error_fd_reader_still_alive")
            mandatory_counters = ("errors", "shader_errors", "dropped_errors", "dropped_telemetry")
            for k in ("errors", "shader_errors", "dropped_errors", "dropped_telemetry", "vk_sync_hazards", "trailing_errors"):
                val = es.get(k)
                if val is None:
                    if k in mandatory_counters:
                        incomplete.append(f"error_fd_missing_{k}")
                elif isinstance(val, bool) or not isinstance(val, int) or val < 0:
                    incomplete.append(f"error_fd_malformed_{k}")
                elif val > 0:
                    vetoes.append(f"error_fd_{k}:{val}")
            if es.get("render_valid") is False:
                vetoes.append("error_fd_render_invalid")

        if ev.errors_tail is not None and isinstance(ev.errors_tail, dict):
            for rec in ev.errors_tail.get("records", []):
                if not isinstance(rec, dict):
                    continue
                lvl = str(rec.get("level", rec.get("severity", ""))).lower()
                typ = str(rec.get("type", "")).lower()
                if lvl == "error" or typ in ("error", "script", "shader", "script_error", "shader_error"):
                    vetoes.append(f"errors_tail_error:{str(rec.get('message', ''))[:80]}")

        # 4. Provenance / quarantine verification.
        if ev.provenance_report is None:
            if ev.require_provenance:
                incomplete.append("missing_provenance_report")
        elif ev.provenance_report.get("ok") is not True:
            vetoes.append(
                f"provenance_quarantine_failed:{len(ev.provenance_report.get('errors', []))} errors"
            )

        # 5. Capture & pixel probe validity + freshness + truncation check (standalone VisualQARouter fails closed!).
        if ev.pixel_probe is not None:
            if ev.pixel_probe.get("render_valid") is not True:
                vetoes.append("pixel_probe_render_invalid")
            if ev.pixel_probe.get("stale_revision") is True:
                vetoes.append("pixel_probe_stale_revision")
            if ev.pixel_probe.get("truncated") is True or ev.pixel_probe.get("budget_truncated") is True:
                incomplete.append("pixel_probe_truncated")
        if ev.capture_path is None:
            if ev.require_capture:
                incomplete.append("missing_capture_path")
        elif not ev.capture_path.is_file():
            incomplete.append(f"capture_missing:{ev.capture_path}")
        else:
            try:
                dec = decode_png(ev.capture_path)
                if dec["width"] < 16 or dec["height"] < 16:
                    incomplete.append(f"capture_too_small:{dec['width']}x{dec['height']}")
            except Exception as exc:
                incomplete.append(f"capture_corrupt:{exc}")

        return vetoes, incomplete

    def _enqueue_human_review(self, verdict: dict[str, Any]) -> str | None:
        if self.review_queue_dir is None:
            return None
        self.review_queue_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(
            json.dumps(verdict, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:12]
        ticket = self.review_queue_dir / f"review_{digest}.json"
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_rev_", suffix=".json", dir=str(self.review_queue_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(verdict, indent=2, sort_keys=True) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, ticket)
            fsync_dir(self.review_queue_dir)
        except BaseException:
            pathlib.Path(tmp_name).unlink(missing_ok=True)
            raise
        return str(ticket)

    def evaluate(
        self,
        evidence: LocalEvidenceBundle,
        *,
        brief: str = "",
        questions: tuple[dict[str, Any], ...] = DEFAULT_VISUAL_RUBRIC,
        mock_advisory_scores: list[DecisionScore] | None = None,
    ) -> dict[str, Any]:
        """Evaluate local hard gates + optional calibrated `gemini-decision-2` rubric and route verdict."""
        vetoes, incomplete = self._evaluate_local_hard_vetoes(evidence)
        advisory_payload: dict[str, Any] | None = None
        advisory_error: str | None = None
        max_risk: float | None = None

        if mock_advisory_scores is not None:
            if not mock_advisory_scores:
                max_risk = None
                advisory_error = "empty_mock_advisory_scores"
                scores: list[dict[str, Any]] = []
            elif any(not _is_finite_num(s.risk) or not (0.0 <= float(s.risk) <= 1.0) for s in mock_advisory_scores):
                max_risk = None
                advisory_error = "invalid_mock_advisory_risk"
                scores = []
            else:
                scores = [s.to_dict() for s in mock_advisory_scores]
                max_risk = max(float(s.risk) for s in mock_advisory_scores)
            advisory_payload = {
                "model": self.decision_adapter.model if self.decision_adapter else DEFAULT_DECISION_MODEL,
                "mode": self.mode,
                "scores": scores,
                "max_risk": max_risk,
            }
        elif self.mode in ("shadow", "advisory") and (self._offline_at_creation or is_offline_env()):
            advisory_error = "offline"
        elif self.mode in ("shadow", "advisory") and self.decision_adapter is not None and not vetoes and not incomplete:
            images = [evidence.capture_path] if evidence.capture_path and evidence.capture_path.is_file() else []
            try:
                fut = self.decision_adapter.evaluate_async(
                    text_input=brief or "Evaluate Flintwake offscreen render quality against rubric.",
                    image_paths=images,
                    questions=questions,
                    image_resolution="ultra_high",
                )
                advisory_payload = fut.result(timeout=95.0)
                raw_sc = advisory_payload.get("scores") if isinstance(advisory_payload, dict) else None
                expected_noul_ids = {str(q["id"]) for q in questions if str(q.get("type", "noul")).lower() == "noul"}
                if not isinstance(raw_sc, list) or not raw_sc or not expected_noul_ids:
                    max_risk = None
                    advisory_error = "missing_or_empty_noul_scores"
                else:
                    recomputed: dict[str, float] = {}
                    valid = True
                    for item in raw_sc:
                        if not isinstance(item, dict):
                            valid = False
                            break
                        qid = item.get("question_id")
                        rv = item.get("risk")
                        if (
                            not isinstance(qid, str)
                            or qid in recomputed
                            or qid not in expected_noul_ids
                            or not _is_finite_num(rv)
                            or not (0.0 <= float(rv) <= 1.0)
                        ):
                            valid = False
                            break
                        recomputed[qid] = float(rv)
                    if valid and recomputed.keys() == expected_noul_ids:
                        # Always recompute max_risk from validated per-question scores (never trust caller field!).
                        max_risk = max(recomputed.values())
                    else:
                        max_risk = None
                        advisory_error = "incomplete_or_invalid_noul_scores"
            except Exception as exc:
                advisory_error = f"{type(exc).__name__}: {redact_secrets(str(exc))}"

        priority = "normal"
        promotion_blocked = False
        advisory_mode = self.mode

        if vetoes:
            route = "AUTO_REJECT"
            promotion_blocked = True
            priority = "critical"
            reason = "local_hard_veto"
        elif incomplete:
            route = "HUMAN_REVIEW_QUEUE"
            promotion_blocked = True
            priority = "high"
            reason = "incomplete_mandatory_evidence"
        elif self.mode == "offline" and mock_advisory_scores is None:
            route = "AUTO_ACCEPT"
            advisory_mode = "local_only"
            reason = "offline_local_pass"
        elif self.mode == "shadow":
            route = "AUTO_ACCEPT"
            reason = "shadow_local_pass" if advisory_error is None else "shadow_local_pass_advisory_error"
        else:
            # Advisory mode fails closed to HUMAN_REVIEW_QUEUE if scores are unavailable!
            if max_risk is None or advisory_error is not None:
                route = "HUMAN_REVIEW_QUEUE"
                promotion_blocked = True
                priority = "high"
                reason = "advisory_unavailable_or_error"
            elif max_risk <= self.accept_max_risk:
                route = "AUTO_ACCEPT"
                reason = "advisory_low_risk_pass"
            elif max_risk >= self.high_priority_risk:
                if self.advisory_can_reject:
                    route = "AUTO_REJECT"
                    promotion_blocked = True
                    priority = "high"
                    reason = "advisory_high_risk_reject"
                else:
                    route = "HUMAN_REVIEW_QUEUE"
                    promotion_blocked = True
                    priority = "high"
                    reason = "advisory_high_risk_escalated"
            else:
                route = "HUMAN_REVIEW_QUEUE"
                promotion_blocked = True
                priority = "normal"
                reason = "advisory_uncertain_band"

        verdict: dict[str, Any] = {
            "schema": DECISION_RUBRIC_VERSION,
            "timestamp_utc": utc_now_iso(),
            "route": route,
            "reason": reason,
            "priority": priority,
            "promotion_blocked": promotion_blocked,
            "advisory_mode": advisory_mode,
            "capture_path": str(evidence.capture_path) if evidence.capture_path else None,
            "local_hard_vetoes": vetoes,
            "incomplete_evidence": incomplete,
            "max_advisory_risk": max_risk,
            "advisory_error": advisory_error,
            "advisory": advisory_payload,
            "review_ticket_path": None,
        }
        if route == "HUMAN_REVIEW_QUEUE":
            verdict["review_ticket_path"] = self._enqueue_human_review(verdict)
        return verdict
