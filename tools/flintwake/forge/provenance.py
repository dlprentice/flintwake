"""Canonical *.provenance.json sidecar writer, validator, and 4-tier quarantine gate.

Implements Flintwake's 4-tier clean-room license quarantine from
`docs/flintwake/PLAN.md` and `docs/flintwake/TECH_RADAR.md`:
  - Tier 0 (Static Core): strictly MIT / Apache-2.0 / BSD-3 (`BSD-3-Clause`) only.
  - Tier 1 (Optional Dynamic Plugins / User-Downloaded Weights): separate repo only; never bundled in core.
  - Tier 2 (Offline Forge): separate process; emits assets + `*.provenance.json` sidecars;
    never clobbers `.import`/`.uid`; strict process-isolated validated `.glb`-only boundary
    for GPL-3.0 `forma`.
  - Tier 3 (Quarantined / Banned): always rejected pre-dispatch and on verification.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import base64
import hashlib
import importlib.util
import json
import math
import os
import pathlib
import re
import struct
import tempfile
from typing import Any
import unicodedata

from .providers import (
    ForgeError,
    PROTECTED_DEST_SUFFIXES,
    asset_lock,
    atomic_write_bytes,
    contains_secret_in_obj,
    contains_secret_pattern,
    fsync_dir,
    redact_secrets,
    utc_now_iso,
    validate_canonical_rel_path,
    validate_destination_path,
)

PROVENANCE_SCHEMA_VERSION = "flintwake.provenance.v1"

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
TECH_RADAR_PATH = REPO_ROOT / "docs" / "flintwake" / "TECH_RADAR.md"
CHECK_HYGIENE_PATH = REPO_ROOT / "tools" / "flintwake" / "check_hygiene.py"

# Strict Tier-0 static core allowlist matching AGENTS.md Prime Directive #2 & PLAN.md:11-12.
TIER0_ALLOWED_LICENSES = frozenset({
    "MIT",
    "Apache-2.0",
    "BSD-3-Clause",
    "BSD-3",
})

BANNED_LICENSE_TOKENS = (
    "unlicensed",
    "all-rights-reserved",
    "all rights reserved",
    "non-commercial",
    "noncommercial",
    "cc-by-nc",
    "nc-nd",
    "nc-sa",
    "territory-restricted",
    "mau-restricted",
    "extracted-weights",
    "eula-violation",
)

COPYLEFT_LICENSES = frozenset({
    "GPL-2.0",
    "GPL-2.0-only",
    "GPL-2.0-or-later",
    "GPL-3.0",
    "GPL-3.0-only",
    "GPL-3.0-or-later",
    "AGPL-3.0",
    "LGPL-2.1",
    "LGPL-3.0",
    "MPL-2.0",
    "EPL-2.0",
    "SSPL-1.0",
    "CC-BY-SA-4.0",
})

_COPYLEFT_NORM_TOKENS = (
    "gnugeneralpublic",
    "gnuaffero",
    "gnulesser",
    "gnulibrary",
    "creativecommonsattributionsharealike",
    "gpl2",
    "gpl3",
    "agpl",
    "lgpl",
    "mpl1",
    "mpl11",
    "mpl2",
    "epl1",
    "epl10",
    "epl2",
    "eupl",
    "cddl",
    "sspl",
    "ccbysa",
)


def _norm_token(text: str) -> str:
    """NFKC + casefold + strip non-alnum to block separator/zero-width quarantine evasion."""
    nfkc = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"[^a-z0-9]+", "", nfkc)

FORMA_PROVIDER_IDS = frozenset({"forma", "forma_external_cli", "wrong-nebula/forma"})
FORMA_MODEL_IDS = frozenset({"forma", "forma-cli"})

BANNED_ASSET_EXTENSIONS = frozenset({
    ".dll", ".so", ".lib", ".a", ".dylib", ".exe",
    ".onnx", ".safetensors", ".gguf", ".ckpt", ".pt", ".pth",
    ".nupkg", ".snupkg",
})

_VERSIONED_SO_RE = re.compile(r"\.so(?:\.\d+)+$", re.IGNORECASE)


def is_banned_asset_path(path_or_name: str | pathlib.Path) -> bool:
    """Return True if path has a banned binary/weight/package suffix or Linux versioned `.so.N[.M]` name."""
    name = pathlib.PurePosixPath(str(path_or_name).replace("\\", "/")).name
    if not name:
        return False
    ext = pathlib.PurePosixPath(name).suffix.lower()
    return ext in BANNED_ASSET_EXTENSIONS or bool(_VERSIONED_SO_RE.search(name))

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}$")
_SAFE_REV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$")
_TIER3_CACHE: tuple[str, ...] | None = None


class ProvenanceError(ForgeError):
    """Raised when a provenance sidecar is missing, corrupt, or fails verification."""


class QuarantineViolationError(ProvenanceError):
    """Raised when an asset, tool, or provider violates the 4-tier TECH_RADAR quarantine."""


# Hardcoded Tier-3 baseline (base64-encoded so check_hygiene.py and NFKC self-lint never false-positive on policy code).
_TIER3_BASELINE_B64: tuple[str, ...] = (
    "T3BlbkRMU1M=",
    "T3BlbkRMU1MtTlI=",
    "U21hcnRJbXBvc3Rlcg==",
    "SFktTW90aW9u",
    "SFktTW90aW9uLTEuMA==",
    "QW5pR2Vu",
    "Q1VCVkg=",
    "c2wuaW50ZXJwb3Nlcg==",
    "bnZuZ3g=",
    "bGliaXBw",
    "ZmZ4X2ZzcjQ=",
    "bGlieGVzcw==",
    "cnR4ZGk=",
    "cnR4Z2k=",
    "cnR4bnRj",
)


def _load_tier3_markers_uncached() -> tuple[str, ...]:
    """Fail-closed loader merging hardcoded Tier-3 baseline with check_hygiene.py and TECH_RADAR.md."""
    markers: list[str] = []
    seen_lower: set[str] = set()
    sources_loaded = 0

    def _add(token: str) -> None:
        cleaned = token.strip().strip("`*\"'")
        if not cleaned or len(cleaned) < 4:
            return
        low = cleaned.lower()
        if low not in seen_lower:
            seen_lower.add(low)
            markers.append(cleaned)

    for b64 in _TIER3_BASELINE_B64:
        _add(base64.b64decode(b64).decode("ascii"))

    if CHECK_HYGIENE_PATH.is_file():
        spec = importlib.util.spec_from_file_location("_fw_check_hygiene", CHECK_HYGIENE_PATH)
        if spec is None or spec.loader is None:
            raise QuarantineViolationError(f"Failed to load hygiene policy spec from {CHECK_HYGIENE_PATH}")
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except Exception as exc:
            raise QuarantineViolationError(f"Failed executing hygiene policy {CHECK_HYGIENE_PATH}: {exc}") from exc
        raw_markers = getattr(mod, "TIER3_MARKERS", ())
        for m in raw_markers:
            _add(str(m))
        sources_loaded += 1

    if TECH_RADAR_PATH.is_file():
        text = TECH_RADAR_PATH.read_text(encoding="utf-8", errors="strict")
        in_tier3 = False
        for line in text.splitlines():
            if line.startswith("## Tier 3"):
                in_tier3 = True
                continue
            if in_tier3 and line.startswith("## "):
                break
            if in_tier3:
                for match in re.findall(r"`([^`]+)`", line):
                    _add(match)
                    if "/" in match:
                        _add(match.split("/")[-1])
        sources_loaded += 1

    if sources_loaded == 0 or not markers:
        raise QuarantineViolationError(
            "Fail-closed quarantine policy error: could not load Tier-3 markers from "
            f"{CHECK_HYGIENE_PATH} or {TECH_RADAR_PATH}"
        )
    return tuple(markers)


def get_tier3_markers() -> tuple[str, ...]:
    """Return cached canonical Tier-3 quarantined tool/weight markers (fails closed if policy unavailable)."""
    global _TIER3_CACHE
    if _TIER3_CACHE is None:
        _TIER3_CACHE = _load_tier3_markers_uncached()
    return _TIER3_CACHE


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def make_asset_id(rel_path: str, asset_kind: str) -> str:
    """Derive a collision-resistant `asset_id` with a short SHA-256 of canonical `rel_path`."""
    norm = rel_path.replace("\\", "/")
    path_hash = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:8]
    stem = re.sub(r"[^A-Za-z0-9._\-]+", "_", norm).strip("._-")
    if not stem:
        stem = re.sub(r"[^A-Za-z0-9._\-]+", "_", asset_kind).strip("._-") or "asset"
    return f"{stem[:80]}-{path_hash}"


def make_content_revision(sha256_hex: str) -> str:
    """Derive an immutable content-linked revision tag from asset SHA-256."""
    return f"r-{sha256_hex[:12]}"


def make_flintwake_source(asset_id: str, revision: str) -> str:
    """Build the canonical `flintwake_source` metadata URI traced by `render_pixel_probe`."""
    return f"forge://{asset_id}/{revision}"


def parse_flintwake_source(uri: str) -> tuple[str, str] | None:
    """Parse exact `forge://<asset_id>/<revision>` into `(asset_id, revision)` or None."""
    if not uri or not uri.startswith("forge://"):
        return None
    rest = uri[len("forge://"):]
    if "/" not in rest:
        return None
    asset_id, revision = rest.split("/", 1)
    if not asset_id or not revision or "/" in revision:
        return None
    return asset_id, revision


def sidecar_path_for(asset_path: pathlib.Path) -> pathlib.Path:
    """Return canonical `<asset.ext>.provenance.json` sidecar path.

    Refuses Godot `.import`/`.uid` files AND refuses double-wrapping an existing `.provenance.json`.
    """
    name = asset_path.name
    if any(name.endswith(sfx) for sfx in PROTECTED_DEST_SUFFIXES):
        raise ProvenanceError(f"Refusing to attach provenance sidecar to protected/sidecar file: {asset_path}")
    return asset_path.with_name(f"{name}.provenance.json")


def _check_finite_json(obj: Any, path: str = "root") -> None:
    if isinstance(obj, float) and not math.isfinite(obj):
        raise ProvenanceError(f"Non-finite float in provenance field {path}")
    if isinstance(obj, dict):
        for k, v in obj.items():
            _check_finite_json(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _check_finite_json(item, f"{path}[{idx}]")


def _strict_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProvenanceError(f"Provenance field {name!r} must be an integer, got {type(value).__name__}")
    return value


def _strict_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ProvenanceError(f"Provenance field {name!r} must be a string, got {type(value).__name__}")
    return value


@dataclass
class ProvenanceRecord:
    """Canonical portable provenance record written beside every Forge asset."""

    asset_path: str
    asset_kind: str
    sha256: str
    size_bytes: int
    tier: int
    license: str
    provider: str
    model: str
    asset_id: str = ""
    revision: str = ""
    schema_version: str = PROVENANCE_SCHEMA_VERSION
    created_utc: str = field(default_factory=utc_now_iso)
    prompt: str | None = None
    prompt_redacted: bool = False
    prompt_sha256: str = ""
    seed: int | None = None
    dims: dict[str, Any] = field(default_factory=dict)
    validation_metrics: dict[str, Any] = field(default_factory=dict)
    coordinate_contract: dict[str, Any] = field(default_factory=dict)
    source_inputs: list[dict[str, Any]] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    output_rights: str = "project-owned"
    attribution: str = ""
    weights_license: str = ""
    process_boundary: dict[str, Any] | None = None
    parameters: dict[str, Any] = field(default_factory=dict)
    flintwake_source: str = ""
    generation_fingerprint: str = ""

    def __post_init__(self) -> None:
        if not self.asset_id:
            self.asset_id = make_asset_id(self.asset_path, self.asset_kind)
        if not self.revision:
            self.revision = make_content_revision(self.sha256) if _HEX64_RE.match(self.sha256) else "r1"
        if not self.flintwake_source:
            self.flintwake_source = make_flintwake_source(self.asset_id, self.revision)
        # Note: Do NOT silently redact `prompt` here; raw-secret detection MUST be able to catch
        # secrets stored on disk! Explicit redaction only occurs when `prompt_redacted=True`.
        if self.prompt is not None:
            if not self.prompt_sha256:
                self.prompt_sha256 = sha256_bytes(self.prompt.encode("utf-8"))
            if self.prompt_redacted:
                self.prompt = None
        elif not self.prompt_sha256:
            self.prompt_sha256 = sha256_bytes(b"")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "asset_id": self.asset_id,
            "revision": self.revision,
            "flintwake_source": self.flintwake_source,
            "asset_path": self.asset_path,
            "asset_kind": self.asset_kind,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "created_utc": self.created_utc,
            "tier": self.tier,
            "license": self.license,
            "output_rights": self.output_rights,
            "attribution": self.attribution,
            "weights_license": self.weights_license,
            "provider": self.provider,
            "model": self.model,
            "prompt": self.prompt,
            "prompt_redacted": self.prompt_redacted,
            "prompt_sha256": self.prompt_sha256,
            "seed": self.seed,
            "dims": dict(self.dims),
            "coordinate_contract": dict(self.coordinate_contract),
            "validation_metrics": dict(self.validation_metrics),
            "source_inputs": list(self.source_inputs),
            "tags": list(self.tags),
            "parameters": dict(self.parameters),
            "process_boundary": dict(self.process_boundary) if self.process_boundary is not None else None,
            "generation_fingerprint": self.generation_fingerprint,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProvenanceRecord":
        if not isinstance(data, dict):
            raise ProvenanceError("Provenance JSON root must be an object")
        _check_finite_json(data)
        required = (
            "schema_version",
            "asset_id",
            "revision",
            "flintwake_source",
            "asset_path",
            "asset_kind",
            "sha256",
            "size_bytes",
            "tier",
            "license",
            "provider",
            "model",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise ProvenanceError(f"Provenance record missing required fields: {', '.join(missing)}")
        for non_empty_id in ("asset_id", "revision", "flintwake_source"):
            val = data.get(non_empty_id)
            if not isinstance(val, str) or not val.strip():
                raise ProvenanceError(f"Provenance field {non_empty_id!r} must be a non-empty string")

        raw_seed = data.get("seed")
        seed = None if raw_seed is None else _strict_int(raw_seed, "seed")
        raw_prompt = data.get("prompt")
        if raw_prompt is not None and not isinstance(raw_prompt, str):
            raise ProvenanceError("Provenance field 'prompt' must be a string or null")
        raw_redacted = data.get("prompt_redacted", False)
        if not isinstance(raw_redacted, bool):
            raise ProvenanceError("Provenance field 'prompt_redacted' must be a boolean")
        raw_dims = data.get("dims", {})
        raw_coord = data.get("coordinate_contract", {})
        raw_metrics = data.get("validation_metrics", {})
        raw_params = data.get("parameters", {})
        raw_inputs = data.get("source_inputs", [])
        raw_tags = data.get("tags", [])
        raw_pb = data.get("process_boundary")
        if not all(isinstance(x, dict) for x in (raw_dims, raw_coord, raw_metrics, raw_params)):
            raise ProvenanceError("Provenance dims/coordinate_contract/validation_metrics/parameters must be objects")
        if not isinstance(raw_inputs, list) or not all(isinstance(x, dict) for x in raw_inputs):
            raise ProvenanceError("Provenance 'source_inputs' must be a list of objects")
        if not isinstance(raw_tags, list) or not all(isinstance(x, str) for x in raw_tags):
            raise ProvenanceError("Provenance 'tags' must be a list of strings")
        if raw_pb is not None and not isinstance(raw_pb, dict):
            raise ProvenanceError("Provenance 'process_boundary' must be an object or null")

        return cls(
            schema_version=_strict_str(data["schema_version"], "schema_version"),
            asset_id=_strict_str(data.get("asset_id", ""), "asset_id"),
            revision=_strict_str(data.get("revision", ""), "revision"),
            flintwake_source=_strict_str(data.get("flintwake_source", ""), "flintwake_source"),
            asset_path=_strict_str(data["asset_path"], "asset_path"),
            asset_kind=_strict_str(data["asset_kind"], "asset_kind"),
            sha256=_strict_str(data["sha256"], "sha256"),
            size_bytes=_strict_int(data["size_bytes"], "size_bytes"),
            created_utc=_strict_str(data.get("created_utc", ""), "created_utc"),
            tier=_strict_int(data["tier"], "tier"),
            license=_strict_str(data["license"], "license"),
            output_rights=_strict_str(data.get("output_rights", "project-owned"), "output_rights"),
            attribution=_strict_str(data.get("attribution", ""), "attribution"),
            weights_license=_strict_str(data.get("weights_license", ""), "weights_license"),
            provider=_strict_str(data["provider"], "provider"),
            model=_strict_str(data["model"], "model"),
            prompt=raw_prompt,
            prompt_redacted=raw_redacted,
            prompt_sha256=_strict_str(data.get("prompt_sha256", ""), "prompt_sha256"),
            seed=seed,
            dims=dict(raw_dims),
            coordinate_contract=dict(raw_coord),
            validation_metrics=dict(raw_metrics),
            source_inputs=list(raw_inputs),
            tags=list(raw_tags),
            parameters=dict(raw_params),
            process_boundary=dict(raw_pb) if raw_pb is not None else None,
            generation_fingerprint=_strict_str(data.get("generation_fingerprint", ""), "generation_fingerprint"),
        )


def _flatten_strings(obj: Any) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        out: list[str] = []
        for k, v in obj.items():
            out.extend(_flatten_strings(k))
            out.extend(_flatten_strings(v))
        return out
    if isinstance(obj, (list, tuple)):
        out = []
        for item in obj:
            out.extend(_flatten_strings(item))
        return out
    return [str(obj)] if obj is not None else []


def _walk_nested_dicts(obj: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(obj, dict):
        out.append(obj)
        for v in obj.values():
            out.extend(_walk_nested_dicts(v))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            out.extend(_walk_nested_dicts(item))
    return out


def _is_copyleft_text(text: str) -> bool:
    clean = text.strip()
    if not clean:
        return False
    low = clean.lower()
    norm = _norm_token(clean)
    return (
        clean in COPYLEFT_LICENSES
        or bool(re.search(r"\b(?:a|l)?gpl(?:[-_ ]?\d)?", low))
        or any(ct in norm for ct in _COPYLEFT_NORM_TOKENS)
    )


def _has_banned_license_token(text: str) -> str | None:
    low = text.lower()
    norm = _norm_token(text)
    for tok in BANNED_LICENSE_TOKENS:
        t_norm = _norm_token(tok)
        if tok in low or (t_norm and t_norm in norm):
            return tok
    return None


def check_quarantine(
    *,
    tier: int,
    license_name: str,
    provider: str,
    model: str,
    asset_path: str = "",
    asset_kind: str = "",
    weights_license: str = "",
    output_rights: str = "",
    process_boundary: dict[str, Any] | None = None,
    source_inputs: list[dict[str, Any]] | None = None,
    parameters: dict[str, Any] | None = None,
) -> list[str]:
    """Enforce Flintwake's 4-tier TECH_RADAR.md license, output-rights, and recursive lineage quarantine."""
    violations: list[str] = []
    if isinstance(tier, bool) or not isinstance(tier, int) or tier == 3:
        violations.append(f"Tier-3 quarantined source rejected: provider={redact_secrets(str(provider))!r}")
    elif tier not in (0, 1, 2):
        violations.append(f"Invalid quarantine tier {tier!r} (allowed: 0, 1, 2; 3 is banned)")

    # Scan entire structured metadata with NFKC + alnum normalization (blocks separator & zero-width evasion).
    scan_parts = [
        provider,
        model,
        license_name,
        weights_license,
        output_rights,
        asset_path,
        *_flatten_strings(source_inputs or []),
        *_flatten_strings(parameters or {}),
    ]
    scan_blob_raw = " ".join(scan_parts).lower()
    scan_blob_norm = _norm_token(scan_blob_raw)
    markers = list(get_tier3_markers())
    for marker in markers:
        m_norm = _norm_token(marker)
        if marker.lower() in scan_blob_raw or (len(m_norm) >= 4 and m_norm in scan_blob_norm):
            violations.append(
                f"Tier-3 quarantined marker {marker!r} matched in provenance "
                f"(provider={redact_secrets(provider)!r}, model={redact_secrets(model)!r})"
            )

    lic_clean = license_name.strip()
    if not lic_clean:
        violations.append("Missing license declaration in provenance record")
    for field_lbl, field_val in (("license", lic_clean), ("weights_license", weights_license), ("output_rights", output_rights)):
        btok = _has_banned_license_token(field_val)
        if btok is not None:
            violations.append(f"Quarantined {field_lbl} restriction {btok!r} in {redact_secrets(field_val)!r}")

    if asset_path and is_banned_asset_path(asset_path):
        violations.append(f"Banned binary/weight/package file rejected: {redact_secrets(asset_path)!r}")

    # Tier 0 static core rule: strictly MIT / Apache-2.0 / BSD-3 only.
    if tier == 0 and lic_clean not in TIER0_ALLOWED_LICENSES:
        violations.append(
            f"Tier-0 static core requires license in {sorted(TIER0_ALLOWED_LICENSES)}, got {redact_secrets(lic_clean)!r}"
        )

    suffix = pathlib.PurePosixPath(asset_path).suffix.lower() if asset_path else ""
    # Strict copyleft / external `forma` process-isolation boundary rule (scans license, weights_license, output_rights).
    is_copyleft = _is_copyleft_text(lic_clean) or _is_copyleft_text(weights_license) or _is_copyleft_text(output_rights)
    is_forma = (
        provider.strip().lower() in FORMA_PROVIDER_IDS
        or model.strip().lower() in FORMA_MODEL_IDS
    )
    if is_copyleft or is_forma:
        if tier != 2:
            violations.append(
                f"Copyleft/forma tool ({redact_secrets(provider)!r}, {redact_secrets(lic_clean)!r}) is strictly restricted to Tier-2 external CLI"
            )
        pb = process_boundary or {}
        if pb.get("isolated_subprocess") is not True:
            violations.append("Copyleft/forma asset requires process_boundary.isolated_subprocess=True")
        if str(pb.get("output_format", "")).lower() != "glb" or suffix != ".glb":
            violations.append(
                f"Strict process boundary: copyleft/forma worker may emit validated .glb only (got {redact_secrets(asset_path)!r})"
            )
        if asset_kind and asset_kind != "mesh":
            violations.append(f"Strict process boundary: copyleft/forma asset_kind must be 'mesh', got {asset_kind!r}")
        if pb.get("core_coupling") is not False:
            violations.append("Strict process boundary: process_boundary.core_coupling must be False")
        if pb.get("skill_md_copied") is not False:
            violations.append("Strict process boundary: process_boundary.skill_md_copied must be False")

    # Recursive structured lineage quarantine across ALL nested source_inputs dicts (handles scalar AND list/dict values!).
    for nested in _walk_nested_dicts(source_inputs or []):
        nested_tier = nested.get("tier")
        if "tier" in nested:
            # Nested tier MUST be a single strict integer in (0, 1, 2) — reject lists like [0]/[], bools, or tier 3!
            if isinstance(nested_tier, bool) or not isinstance(nested_tier, int) or nested_tier not in (0, 1, 2):
                violations.append(f"Quarantined nested source_inputs tier={nested_tier!r} rejected")
        is_nested_tier0 = (
            (nested_tier == 0 and not isinstance(nested_tier, bool))
            or (isinstance(nested_tier, (list, tuple)) and any(x == 0 and not isinstance(x, bool) for x in nested_tier))
        )
        for nkey in ("license", "weights_license", "output_rights"):
            if nkey not in nested:
                continue
            nvals = _flatten_strings(nested[nkey])
            for nval in nvals:
                nclean = nval.strip()
                if not nclean:
                    continue
                btok = _has_banned_license_token(nclean)
                if btok is not None:
                    violations.append(f"Quarantined nested source_inputs.{nkey} restriction {btok!r}")
                if nkey == "license" and is_nested_tier0:
                    if nclean not in TIER0_ALLOWED_LICENSES:
                        violations.append(
                            f"Quarantined nested Tier-0 source_inputs.license {redact_secrets(nclean)!r} not in {sorted(TIER0_ALLOWED_LICENSES)}"
                        )
                if _is_copyleft_text(nclean):
                    npb = nested.get("process_boundary") if isinstance(nested.get("process_boundary"), dict) else {}
                    npath = str(nested.get("rel_path") or nested.get("asset_path") or "")
                    nsfx = pathlib.PurePosixPath(npath).suffix.lower() if npath else ""
                    valid_iso = (
                        npb.get("isolated_subprocess") is True
                        and str(npb.get("output_format", "")).lower() == "glb"
                        and npb.get("core_coupling") is False
                        and npb.get("skill_md_copied") is False
                        and (not nsfx or nsfx == ".glb")
                    )
                    if not valid_iso:
                        violations.append(f"Quarantined nested copyleft source_inputs.{nkey} without isolated GLB boundary")

    return violations


def _is_copyleft_or_forma(record: ProvenanceRecord) -> bool:
    return (
        _is_copyleft_text(record.license)
        or _is_copyleft_text(record.weights_license)
        or _is_copyleft_text(record.output_rights)
        or record.provider.strip().lower() in FORMA_PROVIDER_IDS
        or record.model.strip().lower() in FORMA_MODEL_IDS
    )


def validate_provenance_record(record: ProvenanceRecord) -> list[str]:
    """Validate schema invariants, strict types/finiteness, path confinement, secret hygiene, and 4-tier quarantine."""
    errors: list[str] = []
    if record.schema_version != PROVENANCE_SCHEMA_VERSION:
        errors.append(
            f"Unsupported provenance schema_version {redact_secrets(str(record.schema_version))!r} "
            f"(expected {PROVENANCE_SCHEMA_VERSION!r})"
        )
    try:
        validate_canonical_rel_path(record.asset_path)
    except ForgeError as exc:
        errors.append(redact_secrets(str(exc)))

    if record.seed is not None and (isinstance(record.seed, bool) or not isinstance(record.seed, int)):
        errors.append(f"seed must be an integer or null, got {type(record.seed).__name__}")
    if isinstance(record.size_bytes, bool) or not isinstance(record.size_bytes, int) or record.size_bytes < 0:
        errors.append(f"size_bytes must be a non-negative int, got {type(record.size_bytes).__name__}")
    if isinstance(record.tier, bool) or not isinstance(record.tier, int):
        errors.append(f"tier must be an integer, got {type(record.tier).__name__}")
    if not isinstance(record.prompt_redacted, bool):
        errors.append("prompt_redacted must be a boolean")

    if not isinstance(record.asset_id, str) or not _SAFE_ID_RE.match(record.asset_id):
        errors.append(f"Invalid asset_id {redact_secrets(str(record.asset_id))!r}")
    else:
        expected_id = make_asset_id(record.asset_path, record.asset_kind)
        if record.asset_id != expected_id:
            errors.append(f"Non-canonical asset_id (expected {expected_id!r})")

    if not isinstance(record.revision, str) or not _SAFE_REV_RE.match(record.revision):
        errors.append(f"Invalid revision {redact_secrets(str(record.revision))!r}")
    elif isinstance(record.sha256, str) and _HEX64_RE.match(record.sha256):
        expected_rev = make_content_revision(record.sha256)
        if record.revision != expected_rev:
            errors.append(f"Non-canonical revision (expected {expected_rev!r})")

    expected_uri = make_flintwake_source(str(record.asset_id), str(record.revision))
    if record.flintwake_source != expected_uri:
        errors.append(f"flintwake_source mismatch (expected {redact_secrets(expected_uri)!r})")
    if not isinstance(record.sha256, str) or not _HEX64_RE.match(record.sha256):
        errors.append(f"Invalid SHA-256 hex digest: {redact_secrets(str(record.sha256))!r}")
    if not isinstance(record.asset_kind, str) or not record.asset_kind.strip():
        errors.append("asset_kind must be non-empty")
    if not isinstance(record.provider, str) or not record.provider.strip():
        errors.append("provider must be non-empty")
    if not isinstance(record.model, str) or not record.model.strip():
        errors.append("model must be non-empty")

    if record.prompt is not None and not record.prompt_redacted:
        expected_psha = sha256_bytes(record.prompt.encode("utf-8"))
        if record.prompt_sha256 != expected_psha:
            errors.append("prompt_sha256 mismatch against prompt")
    elif not isinstance(record.prompt_sha256, str) or not _HEX64_RE.match(record.prompt_sha256):
        errors.append(f"Invalid prompt_sha256 hex digest: {redact_secrets(str(record.prompt_sha256))!r}")

    # Verify strict JSON finiteness + reader round-trip + unredacted secret check.
    as_dict = record.to_dict()
    try:
        _check_finite_json(as_dict)
        serialized = json.dumps(as_dict, sort_keys=True, allow_nan=False)
    except Exception as exc:
        errors.append(f"Provenance record contains non-finite or unserializable JSON values: {redact_secrets(str(exc))}")
        serialized = ""
    if (serialized and contains_secret_pattern(serialized)) or contains_secret_in_obj(as_dict):
        errors.append("Provenance record contains an unredacted secret or credential pattern")

    errors.extend(
        check_quarantine(
            tier=record.tier,
            license_name=record.license,
            provider=record.provider,
            model=record.model,
            asset_path=record.asset_path,
            asset_kind=record.asset_kind,
            weights_license=record.weights_license,
            output_rights=record.output_rights,
            process_boundary=record.process_boundary,
            source_inputs=record.source_inputs,
            parameters=record.parameters,
        )
    )
    return [redact_secrets(e) for e in errors]


def _validate_glb_bytes(asset_path: pathlib.Path, *, require_skin: bool = False, label: str = "GLB") -> list[str]:
    """Verify GLB asset bytes satisfy full glTF 2.0 validation (incl. skinning rules whenever `skins` is present)."""
    from .providers.visual import validate_glb

    rep = validate_glb(asset_path, require_skin=require_skin)
    if rep.ok:
        return []
    return [f"{label} validation failed: {f.code} ({f.observed})" for f in rep.findings if f.severity == "error"]


def _validate_png_ihdr_dims(
    asset_path: pathlib.Path,
    record: ProvenanceRecord,
    *,
    expected_ext: str | None = None,
) -> list[str]:
    """Verify full PNG decode integrity (unique IHDR, chunk CRCs, consecutive non-empty IDAT, zlib, scanlines, IEND) & dims."""
    eff_ext = (expected_ext if expected_ext is not None else asset_path.suffix).lower()
    if eff_ext != ".png":
        return []
    from .providers.visual import decode_png
    try:
        dec = decode_png(asset_path, decode_pixels=False)
    except Exception as exc:
        return [f"PNG decode validation failed for {asset_path.name}: {exc}"]
    actual_w, actual_h = int(dec["width"]), int(dec["height"])
    if not isinstance(record.dims, dict):
        return []
    decl_w = record.dims.get("width")
    decl_h = record.dims.get("height")
    errs: list[str] = []
    if decl_w is not None and (isinstance(decl_w, bool) or not isinstance(decl_w, int) or decl_w != actual_w):
        errs.append(f"PNG width mismatch for {asset_path.name}: sidecar={decl_w!r} disk={actual_w}")
    if decl_h is not None and (isinstance(decl_h, bool) or not isinstance(decl_h, int) or decl_h != actual_h):
        errs.append(f"PNG height mismatch for {asset_path.name}: sidecar={decl_h!r} disk={actual_h}")
    return errs


def validate_pre_publish(
    staged_asset_path: pathlib.Path,
    dest_asset_path: pathlib.Path,
    record: ProvenanceRecord,
    *,
    project_root: pathlib.Path | None = None,
) -> None:
    """Validate quarantine, schema, destination confinement, SHA-256, and copyleft GLB BEFORE writing destination."""
    dest_resolved = validate_destination_path(dest_asset_path, project_root=project_root)
    sidecar = sidecar_path_for(dest_resolved)
    if sidecar.is_symlink():
        raise ProvenanceError(f"Refusing to overwrite symlink sidecar: {sidecar}")
    if project_root is not None:
        actual_rel = dest_resolved.relative_to(project_root.resolve()).as_posix()
        if record.asset_path != actual_rel:
            raise ProvenanceError(
                f"record.asset_path {redact_secrets(record.asset_path)!r} does not match actual project-relative path {actual_rel!r}"
            )
    else:
        if pathlib.PurePosixPath(record.asset_path).name != dest_resolved.name:
            raise ProvenanceError(
                f"record.asset_path filename {redact_secrets(pathlib.PurePosixPath(record.asset_path).name)!r} "
                f"does not match target filename {dest_resolved.name!r}"
            )
    actual_sha = sha256_file(staged_asset_path)
    actual_size = staged_asset_path.stat().st_size
    if record.sha256 != actual_sha or record.size_bytes != actual_size:
        raise ProvenanceError("Staged asset SHA-256 or size does not match provenance record")

    quarantine_errors = check_quarantine(
        tier=record.tier,
        license_name=record.license,
        provider=record.provider,
        model=record.model,
        asset_path=record.asset_path,
        asset_kind=record.asset_kind,
        weights_license=record.weights_license,
        output_rights=record.output_rights,
        process_boundary=record.process_boundary,
        source_inputs=record.source_inputs,
        parameters=record.parameters,
    )
    if quarantine_errors:
        raise QuarantineViolationError("; ".join(quarantine_errors))
    if _is_copyleft_or_forma(record):
        glb_errs = _validate_glb_bytes(staged_asset_path, require_skin=False, label="Copyleft/forma GLB")
        if glb_errs:
            raise QuarantineViolationError("; ".join(glb_errs))
    dest_ext = dest_resolved.suffix.lower()
    if dest_ext == ".glb":
        glb_errs = _validate_glb_bytes(
            staged_asset_path, require_skin=(record.asset_kind == "rig"), label=f"{record.asset_kind.capitalize()} GLB"
        )
        if glb_errs:
            raise ProvenanceError("; ".join(glb_errs))
    png_dim_errs = _validate_png_ihdr_dims(staged_asset_path, record, expected_ext=dest_ext)
    if png_dim_errs:
        raise ProvenanceError("; ".join(png_dim_errs))
    # Enforce 100% parity with strict sidecar reader BEFORE touching destination (catches bool/float seeds, NaN, etc.)!
    try:
        roundtripped = ProvenanceRecord.from_dict(record.to_dict())
    except ProvenanceError:
        raise
    except Exception as exc:
        raise ProvenanceError(f"Pre-publish strict schema check failed: {redact_secrets(str(exc))}") from exc
    errors = validate_provenance_record(roundtripped)
    if errors:
        raise ProvenanceError("; ".join(errors))


def publish_asset_and_sidecar(
    staged_asset_path: pathlib.Path,
    staged_bytes: bytes,
    dest_asset_path: pathlib.Path,
    record: ProvenanceRecord,
    *,
    project_root: pathlib.Path | None = None,
) -> pathlib.Path:
    """Zero-allocation-rollback atomic publication of `(asset, sidecar)` under `asset_lock`.

    Protocol:
      1. Validate quarantine, schema, and destination confinement BEFORE writing anything.
      2. Write & fsync BOTH temp files (`asset_tmp`, `sidecar_tmp`) BEFORE touching either live file
         (so ENOSPC during write leaves the live pair completely untouched!).
      3. Preserve existing live originals via zero-copy hardlinks (`asset_bak`, `sidecar_bak`) so
         rollback never allocates fresh data blocks even under persistent ENOSPC!
      4. Replace both targets + single `fsync_dir`; on ANY error (including `fsync_dir` EIO),
         restore BOTH targets from their zero-copy backups and propagate rollback errors loudly.
    """
    dest = validate_destination_path(dest_asset_path, project_root=project_root)
    sidecar = sidecar_path_for(dest)
    with asset_lock(dest, project_root=project_root):
        disk_staged = staged_asset_path.read_bytes()
        if disk_staged != staged_bytes:
            raise ProvenanceError("staged_bytes does not match validated staged_asset_path bytes on disk")
        validate_pre_publish(staged_asset_path, dest, record, project_root=project_root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        sidecar_body = (json.dumps(record.to_dict(), indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")

        asset_tmp: pathlib.Path | None = None
        sidecar_tmp: pathlib.Path | None = None
        asset_bak: pathlib.Path | None = None
        sidecar_bak: pathlib.Path | None = None
        dest_replaced = False
        sidecar_replaced = False
        publish_succeeded = False
        rollback_succeeded = True
        try:
            # Step 2: Stage and fsync BOTH temp files before touching live files.
            afd, aname = tempfile.mkstemp(prefix=".tmp_fw_a_", suffix=dest.suffix, dir=str(dest.parent))
            asset_tmp = pathlib.Path(aname)
            with os.fdopen(afd, "wb") as afh:
                afh.write(disk_staged)
                afh.flush()
                os.fsync(afh.fileno())
            os.chmod(asset_tmp, 0o644)

            sfd, sname = tempfile.mkstemp(prefix=".tmp_fw_s_", suffix=".json", dir=str(sidecar.parent))
            sidecar_tmp = pathlib.Path(sname)
            with os.fdopen(sfd, "wb") as sfh:
                sfh.write(sidecar_body)
                sfh.flush()
                os.fsync(sfh.fileno())
            os.chmod(sidecar_tmp, 0o644)

            # Step 3: Zero-copy backup links of existing live pair BEFORE first replace.
            uniq = f"{os.getpid()}_{os.urandom(6).hex()}"
            if dest.is_file() and not dest.is_symlink():
                cand_ab = dest.parent / f".bak_fw_a_{uniq}"
                os.link(dest, cand_ab)
                asset_bak = cand_ab
            if sidecar.is_file() and not sidecar.is_symlink():
                cand_sb = sidecar.parent / f".bak_fw_s_{uniq}"
                os.link(sidecar, cand_sb)
                sidecar_bak = cand_sb

            # Step 4: Replace both targets and perform single directory fsync.
            os.replace(asset_tmp, dest)
            asset_tmp = None
            dest_replaced = True
            os.replace(sidecar_tmp, sidecar)
            sidecar_tmp = None
            sidecar_replaced = True
            fsync_dir(dest.parent)
            publish_succeeded = True
            return sidecar
        except BaseException as pub_exc:
            rb_errs: list[BaseException] = []
            if sidecar_replaced:
                try:
                    if sidecar_bak is not None:
                        os.replace(sidecar_bak, sidecar)
                        sidecar_bak = None
                    else:
                        sidecar.unlink(missing_ok=True)
                except BaseException as exc:
                    rb_errs.append(exc)
            if dest_replaced:
                try:
                    if asset_bak is not None:
                        os.replace(asset_bak, dest)
                        asset_bak = None
                    else:
                        dest.unlink(missing_ok=True)
                except BaseException as exc:
                    rb_errs.append(exc)
            if dest_replaced or sidecar_replaced:
                try:
                    fsync_dir(dest.parent)
                except BaseException as exc:
                    # NEVER swallow rollback directory-sync errors!
                    rb_errs.append(exc)
            if rb_errs:
                rollback_succeeded = False
                preserved = [str(p) for p in (asset_bak, sidecar_bak) if p is not None and p.exists()]
                raise OSError(
                    f"Publish failed ({pub_exc}) AND rollback failed ({rb_errs[0]}); "
                    f"preserved recovery backups={preserved}"
                ) from pub_exc
            raise
        finally:
            for p in (asset_tmp, sidecar_tmp):
                if p is not None:
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
            # NEVER delete surviving recovery backups when rollback failed!
            if publish_succeeded or rollback_succeeded:
                for p in (asset_bak, sidecar_bak):
                    if p is not None:
                        try:
                            p.unlink(missing_ok=True)
                        except OSError:
                            pass


def write_provenance(
    asset_path: pathlib.Path,
    record: ProvenanceRecord,
    *,
    project_root: pathlib.Path | None = None,
) -> pathlib.Path:
    """Validate and atomically write `<asset.ext>.provenance.json` beside `asset_path`."""
    try:
        asset_resolved = validate_destination_path(asset_path, project_root=project_root)
    except ForgeError as exc:
        raise ProvenanceError(str(exc)) from exc

    if not asset_resolved.is_file():
        raise ProvenanceError(f"Cannot write provenance for missing asset file: {asset_path}")

    sidecar = sidecar_path_for(asset_resolved)
    if sidecar.is_symlink():
        raise ProvenanceError(f"Refusing to overwrite symlink sidecar: {sidecar}")

    if project_root is not None:
        actual_rel = asset_resolved.relative_to(project_root.resolve()).as_posix()
        if record.asset_path != actual_rel:
            raise ProvenanceError(
                f"record.asset_path {redact_secrets(record.asset_path)!r} does not match actual project-relative path {actual_rel!r}"
            )
    else:
        if pathlib.PurePosixPath(record.asset_path).name != asset_resolved.name:
            raise ProvenanceError(
                f"record.asset_path filename {redact_secrets(pathlib.PurePosixPath(record.asset_path).name)!r} "
                f"does not match target filename {asset_resolved.name!r}"
            )

    actual_sha = sha256_file(asset_resolved)
    actual_size = asset_resolved.stat().st_size
    if record.sha256 != actual_sha:
        raise ProvenanceError(
            f"SHA-256 mismatch before provenance write for {asset_path}: "
            f"record={record.sha256} actual={actual_sha}"
        )
    if record.size_bytes != actual_size:
        raise ProvenanceError(
            f"Size mismatch before provenance write for {asset_path}: "
            f"record={record.size_bytes} actual={actual_size}"
        )

    quarantine_errors = check_quarantine(
        tier=record.tier,
        license_name=record.license,
        provider=record.provider,
        model=record.model,
        asset_path=record.asset_path,
        asset_kind=record.asset_kind,
        weights_license=record.weights_license,
        output_rights=record.output_rights,
        process_boundary=record.process_boundary,
        source_inputs=record.source_inputs,
        parameters=record.parameters,
    )
    if quarantine_errors:
        raise QuarantineViolationError("; ".join(quarantine_errors))

    if _is_copyleft_or_forma(record):
        glb_errs = _validate_glb_bytes(asset_resolved, require_skin=False, label="Copyleft/forma GLB")
        if glb_errs:
            raise QuarantineViolationError("; ".join(glb_errs))
    if asset_resolved.suffix.lower() == ".glb":
        glb_errs = _validate_glb_bytes(
            asset_resolved, require_skin=(record.asset_kind == "rig"), label=f"{record.asset_kind.capitalize()} GLB"
        )
        if glb_errs:
            raise ProvenanceError("; ".join(glb_errs))
    png_dim_errs = _validate_png_ihdr_dims(asset_resolved, record)
    if png_dim_errs:
        raise ProvenanceError("; ".join(png_dim_errs))

    roundtripped = ProvenanceRecord.from_dict(record.to_dict())
    errors = validate_provenance_record(roundtripped)
    if errors:
        raise ProvenanceError("; ".join(errors))

    sidecar.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(record.to_dict(), indent=2, sort_keys=True, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_prov_", suffix=".json", dir=str(sidecar.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, sidecar)
        fsync_dir(sidecar.parent)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return sidecar


def read_provenance(sidecar_or_asset: pathlib.Path, *, reject_raw_secrets: bool = False) -> ProvenanceRecord:
    """Load and parse a `*.provenance.json` sidecar (accepting either the asset or sidecar path)."""
    path = sidecar_or_asset if sidecar_or_asset.name.endswith(".provenance.json") else sidecar_path_for(sidecar_or_asset)
    if path.is_symlink():
        raise ProvenanceError(f"Refusing to read symlink provenance sidecar: {path}")
    if not path.is_file():
        raise ProvenanceError(f"Provenance sidecar not found: {path}")
    raw_text = path.read_text(encoding="utf-8")
    if reject_raw_secrets and contains_secret_pattern(raw_text):
        raise ProvenanceError(f"Raw unredacted secret pattern found on disk in {path.name}")
    try:
        raw = json.loads(raw_text)
    except Exception as exc:
        raise ProvenanceError(f"Invalid JSON in provenance sidecar {path}: {exc}") from exc
    if reject_raw_secrets and contains_secret_in_obj(raw):
        raise ProvenanceError(f"Unredacted secret pattern found inside decoded JSON in {path.name}")
    return ProvenanceRecord.from_dict(raw)


def verify_asset_provenance(
    asset_path: pathlib.Path,
    *,
    project_root: pathlib.Path | None = None,
) -> tuple[bool, list[str], ProvenanceRecord | None]:
    """Verify an asset file against its `*.provenance.json` sidecar, raw secrets, disk SHA-256, and quarantine."""
    errors: list[str] = []
    try:
        asset_resolved = validate_destination_path(asset_path, project_root=project_root)
    except ForgeError as exc:
        return False, [str(exc)], None

    if not asset_resolved.is_file():
        return False, [f"Asset file missing: {asset_path}"], None

    try:
        sidecar = sidecar_path_for(asset_resolved)
    except ProvenanceError as exc:
        return False, [str(exc)], None

    if sidecar.is_symlink():
        return False, [f"Symlink provenance sidecar rejected: {sidecar}"], None
    if not sidecar.is_file():
        return False, [f"Provenance sidecar not found: {sidecar}"], None

    # Scan raw JSON on disk BEFORE parsing so stored secrets can never be masked.
    try:
        raw_text = sidecar.read_text(encoding="utf-8")
    except OSError as exc:
        return False, [f"Failed reading provenance sidecar {sidecar}: {exc}"], None

    if contains_secret_pattern(raw_text):
        errors.append(f"Raw unredacted secret pattern found on disk in {sidecar.name}")

    try:
        parsed_raw = json.loads(raw_text)
        if contains_secret_in_obj(parsed_raw):
            errors.append(f"Unredacted secret pattern found in decoded fields of {sidecar.name}")
        rec = ProvenanceRecord.from_dict(parsed_raw)
    except Exception as exc:
        return False, [redact_secrets(e) for e in errors] + [redact_secrets(f"Invalid provenance sidecar {sidecar.name}: {exc}")], None

    errors.extend(validate_provenance_record(rec))

    actual_sha = sha256_file(asset_resolved)
    actual_size = asset_resolved.stat().st_size
    if rec.sha256 != actual_sha:
        errors.append(f"SHA-256 mismatch for {asset_resolved.name}: sidecar={redact_secrets(rec.sha256)} disk={actual_sha}")
    if rec.size_bytes != actual_size:
        errors.append(f"Size mismatch for {asset_resolved.name}: sidecar={rec.size_bytes} disk={actual_size}")

    if _is_copyleft_or_forma(rec):
        errors.extend(_validate_glb_bytes(asset_resolved, require_skin=False, label="Copyleft/forma GLB"))
    if asset_resolved.suffix.lower() == ".glb":
        errors.extend(
            _validate_glb_bytes(asset_resolved, require_skin=(rec.asset_kind == "rig"), label=f"{rec.asset_kind.capitalize()} GLB")
        )
    errors.extend(_validate_png_ihdr_dims(asset_resolved, rec))

    if project_root is not None:
        rel = asset_resolved.relative_to(project_root.resolve()).as_posix()
        if rec.asset_path != rel:
            errors.append(f"asset_path mismatch: sidecar={redact_secrets(rec.asset_path)!r} actual={rel!r}")
    else:
        if pathlib.PurePosixPath(rec.asset_path).name != asset_resolved.name:
            errors.append(
                f"asset filename mismatch: sidecar={redact_secrets(pathlib.PurePosixPath(rec.asset_path).name)!r} "
                f"actual={asset_resolved.name!r}"
            )

    return len(errors) == 0, [redact_secrets(e) for e in errors], rec


def verify_directory_provenance(
    directory: pathlib.Path,
    *,
    project_root: pathlib.Path | None = None,
    strict_missing: bool = False,
    asset_extensions: frozenset[str] = frozenset({
        ".png", ".jpg", ".jpeg", ".webp", ".svg", ".glb", ".gltf",
        ".wav", ".ogg", ".mp3", ".flac", ".gdshader", ".bvh", ".motion.json",
    }),
) -> dict[str, Any]:
    """Verify all `*.provenance.json` sidecars under `directory` (fail-closed if dir missing)."""
    if directory.is_symlink() or not directory.is_dir():
        return {
            "ok": False,
            "directory": str(directory),
            "checked_count": 0,
            "missing_sidecar_count": 0,
            "missing_sidecars": [],
            "errors": [f"Target directory does not exist or is a symlink: {directory}"],
            "assets": [],
        }

    target = directory.resolve()
    root = (project_root.resolve() if project_root is not None else target)
    if not target.is_relative_to(root):
        return {
            "ok": False,
            "directory": str(target),
            "checked_count": 0,
            "missing_sidecar_count": 0,
            "missing_sidecars": [],
            "errors": [f"Target directory {target} escapes project_root {root}"],
            "assets": [],
        }

    checked: list[dict[str, Any]] = []
    errors: list[str] = []
    seen_assets: set[pathlib.Path] = set()

    for sidecar in sorted(target.rglob("*.provenance.json")):
        rel_parts = sidecar.relative_to(target).parts
        if ".forge_locks" in rel_parts or ".forge_artifacts" in rel_parts:
            continue
        if sidecar.is_symlink():
            errors.append(f"{sidecar.name}: symlink provenance sidecar rejected")
            continue
        asset_name = sidecar.name[: -len(".provenance.json")]
        if asset_name in ("", ".", ".."):
            errors.append(f"{sidecar.relative_to(target)}: the provenance sidecar names no asset")
            continue
        asset_path = sidecar.with_name(asset_name)
        if asset_path.is_symlink():
            errors.append(f"{sidecar.name}: symlink asset target rejected")
            continue
        asset_res = asset_path.resolve()
        if not asset_res.is_relative_to(root):
            errors.append(f"{sidecar.name}: asset target escapes project root")
            continue
        seen_assets.add(asset_res)
        ok, errs, rec = verify_asset_provenance(asset_path, project_root=root)
        checked.append(
            {
                "asset_path": asset_res.relative_to(root).as_posix(),
                "sidecar": str(sidecar),
                "ok": ok,
                "sha256": rec.sha256 if (ok and rec) else None,
                "tier": rec.tier if (ok and rec) else None,
                "provider": rec.provider if (ok and rec) else None,
                "errors": [redact_secrets(e) for e in errs],
            }
        )
        for e in errs:
            errors.append(redact_secrets(f"{sidecar.name}: {e}"))

    missing_sidecars: list[str] = []
    for fpath in sorted(target.rglob("*")):
        rel_parts = fpath.relative_to(target).parts
        if ".forge_locks" in rel_parts or ".forge_artifacts" in rel_parts or ".godot" in rel_parts:
            continue
        if fpath.is_symlink():
            if fpath.suffix.lower() in asset_extensions or fpath.name.endswith(".motion.json") or is_banned_asset_path(fpath):
                errors.append(f"Symlink asset rejected: {fpath.name}")
            continue
        if not fpath.is_file():
            continue
        if fpath.name.endswith(PROTECTED_DEST_SUFFIXES):
            continue
        if is_banned_asset_path(fpath):
            rel = fpath.resolve().relative_to(root).as_posix()
            errors.append(f"Untracked banned binary/weight file present: {rel}")
            continue
        if strict_missing and (fpath.suffix.lower() in asset_extensions or fpath.name.endswith(".motion.json")):
            if fpath.resolve() not in seen_assets:
                rel = fpath.resolve().relative_to(root).as_posix()
                missing_sidecars.append(rel)
                errors.append(f"Missing provenance sidecar for asset: {rel}")

    return {
        "ok": len(errors) == 0,
        "directory": str(target),
        "checked_count": len(checked),
        "missing_sidecar_count": len(missing_sidecars),
        "missing_sidecars": missing_sidecars,
        "errors": errors,
        "assets": checked,
    }
