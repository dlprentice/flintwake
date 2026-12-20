"""SQLite multimodal asset memory index beside canonical *.provenance.json sidecars.

Durability & isolation invariants:
  - `*.provenance.json` is the authoritative portable record; SQLite is a disposable,
    rebuildable index (`sync_from_provenance()` prunes deleted/invalid entries).
  - Embeddings are computed and validated (finite floats, non-zero norm, exact dims)
    BEFORE opening the SQLite write transaction (`busy_timeout=10000ms`), and stale
    embeddings across all vector spaces are invalidated whenever an asset revision changes.
  - Cosine searches are strictly partitioned by `(model_id, dims, preprocessing_version, modality)`.
  - Deduplication matches on canonical `generation_fingerprint` (kind, provider, model,
    prompt, seed, dims, duration, options, coordinate contract) and verifies live provenance
    on disk. Cosine semantic reuse is strictly opt-in (`allow_semantic_reuse=False`).
  - `lookup_by_source()` requires an exact `forge://<asset_id>/<revision>` match.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import base64
from dataclasses import dataclass
import hashlib
import json
import math
import mimetypes
import os
import pathlib
import re
import sqlite3
import struct
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .provenance import (
    ProvenanceRecord,
    read_provenance,
    validate_provenance_record,
    verify_asset_provenance,
)
from .providers import (
    AssetValidationError,
    BudgetConfig,
    BudgetLedger,
    ForgeError,
    OfflineOnlyError,
    ProviderUnavailableError,
    is_offline_env,
    utc_now_iso,
    validate_api_key_format,
)

MEMORY_SCHEMA_VERSION = 3
MEMORY_APP_ID = "flintwake.forge.memory"
MAX_EMBED_MEDIA_BYTES = 8 * 1024 * 1024
SUPPORTED_EMBED_MIMES = frozenset({
    "image/png",
    "image/jpeg",
    "image/webp",
    "audio/wav",
    "audio/x-wav",
    "audio/mpeg",
    "audio/mp3",
    "audio/ogg",
    "audio/flac",
})

_WORD_RE = re.compile(r"[a-z0-9_]+")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise ProviderUnavailableError(f"Blocked HTTP {code} redirect on authenticated embedding request")


def compute_generation_fingerprint(
    *,
    asset_kind: str,
    provider: str,
    model: str,
    prompt: str,
    seed: int | None = None,
    width: int | None = None,
    height: int | None = None,
    duration_sec: float | None = None,
    output_ext: str = "",
    input_hashes: list[str] | None = None,
    options: dict[str, Any] | None = None,
    coordinate_contract: dict[str, Any] | None = None,
) -> str:
    """Compute a canonical SHA-256 fingerprint of the full generation contract for safe dedup."""
    payload = {
        "asset_kind": asset_kind,
        "provider": provider,
        "model": model,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "seed": seed,
        "width": width,
        "height": height,
        "duration_sec": None if duration_sec is None else round(float(duration_sec), 4),
        "output_ext": output_ext.lower(),
        # Preserve exact caller order so swapping two reference images invalidates the fingerprint!
        "input_hashes": [str(h) for h in (input_hashes or [])],
        "options": options or {},
        "coordinate_contract": coordinate_contract or {},
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _derive_project_root_str(
    asset_path: pathlib.Path,
    rel_path: str,
    project_root: pathlib.Path | None = None,
) -> str:
    """Derive canonical project-root scope string so sibling projects never overwrite each other's rows."""
    if project_root is not None:
        return str(project_root.resolve())
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    cur = asset_path.resolve()
    for _ in parts:
        cur = cur.parent
    return str(cur)


def _make_entry_key(project_root_str: str, asset_id: str) -> str:
    return hashlib.sha256(f"{project_root_str}\x00{asset_id}".encode("utf-8")).hexdigest()


def _validate_vector(vec: list[float] | tuple[float, ...], expected_dims: int) -> None:
    if len(vec) != expected_dims or expected_dims <= 0:
        raise ValueError(f"Vector dimension mismatch: got {len(vec)}, expected {expected_dims}")
    norm_sq = 0.0
    for v in vec:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError("Vector contains non-finite value")
        norm_sq += float(v) * float(v)
    if norm_sq <= 1e-18:
        raise ValueError("Vector has zero norm")


def pack_vector(vec: list[float]) -> bytes:
    _validate_vector(vec, len(vec))
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_vector(blob: bytes, expected_dims: int) -> tuple[float, ...]:
    if len(blob) != expected_dims * 4:
        raise ValueError(f"Corrupt vector blob length {len(blob)} != {expected_dims * 4}")
    vec = struct.unpack(f"<{expected_dims}f", blob)
    _validate_vector(vec, expected_dims)
    return vec


def l2_normalize(vec: list[float]) -> list[float]:
    if not vec:
        raise ValueError("Cannot normalize empty vector")
    for v in vec:
        if not math.isfinite(float(v)):
            raise ValueError("Cannot normalize non-finite vector")
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if norm <= 1e-12:
        raise ValueError("Cannot normalize zero vector")
    return [float(x) / norm for x in vec]


def cosine_similarity(a: tuple[float, ...] | list[float], b: tuple[float, ...] | list[float]) -> float:
    if len(a) != len(b) or not a:
        raise ValueError(f"Vector dimension mismatch: {len(a)} vs {len(b)}")
    _validate_vector(a, len(a))
    _validate_vector(b, len(b))
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    na = math.sqrt(sum(float(x) * float(x) for x in a))
    nb = math.sqrt(sum(float(y) * float(y) for y in b))
    val = dot / (na * nb)
    if not math.isfinite(val):
        raise ValueError("Non-finite cosine similarity")
    return max(-1.0, min(1.0, val))


class EmbeddingProvider(ABC):
    """Abstract multimodal embedding provider with explicit vector-space identity."""

    model_id: str = "unknown"
    dims: int = 256
    preprocessing_version: str = "v1"
    supports_offline: bool = False

    @abstractmethod
    def embed(
        self,
        text: str,
        *,
        asset_kind: str = "",
        tags: list[str] | None = None,
        media_path: pathlib.Path | None = None,
        modality: str = "multimodal",
    ) -> list[float]:
        """Return an L2-normalized finite float vector of exact length `self.dims`."""


class LocalHashEmbeddingProvider(EmbeddingProvider):
    """Deterministic zero-API-key n-gram + feature-hash embedding fallback for offline CI."""

    model_id = "local-ngram-hash-v1"
    preprocessing_version = "v1"
    supports_offline = True

    def __init__(self, dims: int = 256) -> None:
        if isinstance(dims, bool) or not isinstance(dims, int) or dims < 32 or dims > 4096:
            raise ValueError("dims must be an int in [32, 4096]")
        self.dims = dims

    def _add_feature(self, vec: list[float], feature: str, weight: float) -> None:
        h = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "little") % self.dims
        sign = 1.0 if (h[4] & 1) == 0 else -1.0
        vec[idx] += sign * weight

    def embed(
        self,
        text: str,
        *,
        asset_kind: str = "",
        tags: list[str] | None = None,
        media_path: pathlib.Path | None = None,
        modality: str = "multimodal",
    ) -> list[float]:
        vec = [0.0] * self.dims
        cleaned = " ".join(_WORD_RE.findall(text.lower()))
        words = cleaned.split()

        for w in words:
            self._add_feature(vec, f"w:{w}", 2.0)
        for a, b in zip(words, words[1:]):
            self._add_feature(vec, f"bg:{a}_{b}", 1.5)

        padded = f" {cleaned} "
        for n in (3, 4):
            for i in range(max(0, len(padded) - n + 1)):
                gram = padded[i : i + n]
                if gram.strip():
                    self._add_feature(vec, f"c{n}:{gram}", 0.5)

        if asset_kind:
            self._add_feature(vec, f"kind:{asset_kind.lower()}", 2.5)
        for tag in sorted(set(t.strip().lower() for t in (tags or []) if t.strip())):
            self._add_feature(vec, f"tag:{tag}", 1.75)

        if media_path is not None and media_path.is_file() and modality in ("image", "audio", "multimodal"):
            file_sz = media_path.stat().st_size
            size_bucket = int(math.log2(max(1, file_sz)))
            self._add_feature(vec, f"media:ext:{media_path.suffix.lower()}", 0.75)
            self._add_feature(vec, f"media:sz:{size_bucket}", 0.35)
            if file_sz > 0:
                sample_len = min(file_sz, 262_144)
                with media_path.open("rb") as fh:
                    data = fh.read(sample_len)
                bins = [0] * 16
                step = max(1, len(data) // 4096)
                for b in data[::step]:
                    bins[b >> 4] += 1
                total = max(1, sum(bins))
                for bi, cnt in enumerate(bins):
                    self._add_feature(vec, f"media:hist:{bi}", 0.35 * (cnt / total))

        # Guarantee non-zero unit vector even for empty text.
        if sum(abs(x) for x in vec) <= 1e-12:
            self._add_feature(vec, "empty_fallback", 1.0)
        return l2_normalize(vec)


class GeminiEmbedding2Provider(EmbeddingProvider):
    """Online multimodal embedding adapter for `gemini-embedding-2` (v1beta).

    Reads `GEMINI_API_KEY` from environment ONLY (validating key format before HTTP setup),
    disables redirects, uses unredirected `x-goog-api-key`, and explicitly rejects unsupported
    or oversized media instead of silently downgrading multimodal inputs to text-only.
    """

    model_id = "gemini-embedding-2"
    preprocessing_version = "v1"
    supports_offline = False

    def __init__(
        self,
        *,
        dims: int = 768,
        budget: BudgetLedger | None = None,
        api_base: str = "https://generativelanguage.googleapis.com/v1beta",
        timeout_sec: float = 30.0,
        allow_http_localhost: bool = False,
    ) -> None:
        if dims not in (256, 512, 768, 1536, 3072):
            raise ValueError("gemini-embedding-2 dims should be one of 256, 512, 768, 1536, 3072")
        parsed = urllib.parse.urlparse(api_base)
        is_local = parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")
        if not ((parsed.scheme == "https" and parsed.hostname == "generativelanguage.googleapis.com") or (allow_http_localhost and is_local)):
            raise ProviderUnavailableError(f"Unapproved Gemini embedding origin rejected: {api_base!r}")
        self.dims = dims
        self.budget = budget or BudgetLedger(BudgetConfig())
        self.api_base = api_base.rstrip("/")
        self.timeout_sec = timeout_sec

    @staticmethod
    def _resolve_api_key() -> str:
        env_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not env_key:
            raise ProviderUnavailableError(
                "GEMINI_API_KEY is not set for gemini-embedding-2 (use LocalHashEmbeddingProvider offline)"
            )
        return validate_api_key_format(env_key, "GeminiEmbedding2")

    def build_request_body(
        self,
        text: str,
        *,
        asset_kind: str = "",
        tags: list[str] | None = None,
        media_path: pathlib.Path | None = None,
        modality: str = "multimodal",
    ) -> dict[str, Any]:
        parts: list[dict[str, Any]] = []
        prefix = f"[{asset_kind}] " if asset_kind else ""
        tag_suffix = f" tags: {', '.join(tags)}" if tags else ""
        combined_text = f"{prefix}{text}{tag_suffix}".strip()
        if combined_text:
            parts.append({"text": combined_text})
        if media_path is not None and modality in ("image", "audio", "multimodal"):
            if not media_path.is_file():
                raise AssetValidationError(f"Embedding media file not found: {media_path}")
            mime, _ = mimetypes.guess_type(str(media_path))
            if mime not in SUPPORTED_EMBED_MIMES:
                raise AssetValidationError(
                    f"Unsupported media MIME {mime!r} for gemini-embedding-2 multimodal input ({media_path.name}); "
                    "use modality='text' for SVG/GLB/text assets."
                )
            file_sz = media_path.stat().st_size
            if file_sz > MAX_EMBED_MEDIA_BYTES:
                raise AssetValidationError(
                    f"Media file {media_path.name} ({file_sz} B) exceeds MAX_EMBED_MEDIA_BYTES ({MAX_EMBED_MEDIA_BYTES} B)"
                )
            raw = media_path.read_bytes()
            parts.append(
                {
                    "inline_data": {
                        "mime_type": mime,
                        "data": base64.b64encode(raw).decode("ascii"),
                    }
                }
            )
        return {
            "model": f"models/{self.model_id}",
            "content": {"parts": parts or [{"text": ""}]},
            "outputDimensionality": self.dims,
        }

    def embed(
        self,
        text: str,
        *,
        asset_kind: str = "",
        tags: list[str] | None = None,
        media_path: pathlib.Path | None = None,
        modality: str = "multimodal",
    ) -> list[float]:
        if is_offline_env():
            raise OfflineOnlyError("GeminiEmbedding2Provider blocked: FLINTWAKE_FORGE_OFFLINE is enabled")
        # Build/validate payload & key BEFORE reserving spend.
        payload_dict = self.build_request_body(
            text, asset_kind=asset_kind, tags=tags, media_path=media_path, modality=modality
        )
        api_key = self._resolve_api_key()
        res = self.budget.reserve(self.model_id, f"embed:{modality}", 0.002, is_paid_api=True)
        dispatched = False
        try:
            body = json.dumps(payload_dict).encode("utf-8")
            url = f"{self.api_base}/models/{self.model_id}:embedContent"
            req = urllib.request.Request(
                url, data=body, method="POST", headers={"Content-Type": "application/json"}
            )
            req.add_unredirected_header("x-goog-api-key", api_key)
            opener = urllib.request.build_opener(_NoRedirectHandler())
            dispatched = True
            with opener.open(req, timeout=self.timeout_sec) as resp:
                parsed = json.loads(resp.read().decode("utf-8"))
            values = parsed.get("embedding", {}).get("values")
            if not isinstance(values, list) or len(values) != self.dims:
                raise ProviderUnavailableError(
                    f"Unexpected gemini-embedding-2 response length: {len(values) if isinstance(values, list) else None}"
                )
            vec = l2_normalize([float(v) for v in values])
            _validate_vector(vec, self.dims)
            self.budget.reconcile(res, actual_usd=0.002, failed=False)
            return vec
        except urllib.error.HTTPError as exc:
            uncertain = exc.code >= 500
            self.budget.reconcile(res, actual_usd=None if uncertain else 0.0, failed=True, uncertain=uncertain)
            raise ProviderUnavailableError(f"gemini-embedding-2 HTTP {exc.code} ({type(exc).__name__})") from None
        except Exception as exc:
            self.budget.reconcile(res, failed=True, uncertain=dispatched)
            raise ProviderUnavailableError(f"gemini-embedding-2 failed ({type(exc).__name__})") from None


@dataclass(frozen=True)
class MemoryMatch:
    """Single asset match returned by SQLite semantic similarity or dedup search."""

    asset_id: str
    revision: str
    flintwake_source: str
    rel_path: str
    sha256: str
    asset_kind: str
    provider: str
    model: str
    similarity: float
    match_type: str  # "exact_fingerprint" | "cosine"
    embedding_model_id: str
    embedding_dims: int
    provenance_path: str
    tags: list[str]
    generation_fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "revision": self.revision,
            "flintwake_source": self.flintwake_source,
            "rel_path": self.rel_path,
            "sha256": self.sha256,
            "asset_kind": self.asset_kind,
            "provider": self.provider,
            "model": self.model,
            "similarity": round(self.similarity, 6),
            "match_type": self.match_type,
            "embedding_model_id": self.embedding_model_id,
            "embedding_dims": self.embedding_dims,
            "provenance_path": self.provenance_path,
            "tags": list(self.tags),
            "generation_fingerprint": self.generation_fingerprint,
        }


def _read_png_ihdr_dims(asset_path: pathlib.Path) -> tuple[int, int] | None:
    """Read authoritative `(width, height)` directly from a PNG's 24-byte IHDR header."""
    try:
        with asset_path.open("rb") as fh:
            hdr = fh.read(24)
    except OSError:
        return None
    if len(hdr) < 24 or hdr[:8] != b"\x89PNG\r\n\x1a\n" or hdr[12:16] != b"IHDR":
        return None
    w, h = struct.unpack_from(">II", hdr, 16)
    return (w, h) if w > 0 and h > 0 else None


def record_matches_contract(
    rec: ProvenanceRecord,
    *,
    asset_kind: str = "",
    provider: str | None = None,
    model: str | None = None,
    exact_match: bool = False,
    expected_width: int | None = None,
    expected_height: int | None = None,
    expected_explicit_dims: tuple[int, int] | None = None,
    expected_min_max_dim: int | None = None,
    expected_max_dim: int | None = None,
    expected_duration_sec: float | None = None,
    expected_seed: int | None = None,
    expected_require_alpha: bool = False,
    expected_require_cutout: bool = False,
    expected_coordinate_contract: dict[str, Any] | None = None,
    expected_voice_id: str | None = None,
    expected_prompt_sha256: str = "",
    asset_path: pathlib.Path | None = None,
) -> bool:
    """Verify a provenance record (and live asset bytes when needed) satisfies requested contracts.

    On `exact_match=True` (exact canonical fingerprint already pins prompt/seed/dims/duration/options),
    checks output invariants (`expected_explicit_dims`, `expected_min_max_dim`, alpha/cutout/checkerboard,
    coordinate contract, prompt hash, voice identity, GLB/PNG integrity, and seed consistency only when
    recorded non-None) so paid providers recording `seed=None`, 1K dims, or speech-length voice durations
    hit dedup cleanly without double-billing!
    """
    if asset_kind and rec.asset_kind != asset_kind:
        return False
    if provider and rec.provider != provider:
        return False
    if model and rec.model != model:
        return False
    if exact_match and expected_prompt_sha256 and rec.prompt_sha256 != expected_prompt_sha256:
        return False

    # Never trust stale sidecar dimensions on PNG files: read authoritative on-disk IHDR bytes directly!
    png_disk_dims: tuple[int, int] | None = None
    if asset_path is not None and asset_path.is_file() and asset_path.suffix.lower() == ".png":
        png_disk_dims = _read_png_ihdr_dims(asset_path)
        if png_disk_dims is None:
            return False
        rw_s = rec.dims.get("width")
        rh_s = rec.dims.get("height")
        if (rw_s is not None and (isinstance(rw_s, bool) or int(rw_s) != png_disk_dims[0])) or (
            rh_s is not None and (isinstance(rh_s, bool) or int(rh_s) != png_disk_dims[1])
        ):
            return False

    def _eff_wh() -> tuple[int | None, int | None]:
        if png_disk_dims is not None:
            return png_disk_dims
        rw = rec.dims.get("width")
        rh = rec.dims.get("height")
        w_ok = int(rw) if (rw is not None and not isinstance(rw, bool)) else None
        h_ok = int(rh) if (rh is not None and not isinstance(rh, bool)) else None
        return w_ok, h_ok

    if expected_explicit_dims is not None:
        rw, rh = _eff_wh()
        if rw is None or rh is None or (rw, rh) != (int(expected_explicit_dims[0]), int(expected_explicit_dims[1])):
            return False
    if not exact_match:
        if expected_width is not None:
            rw, _ = _eff_wh()
            if rw is None or rw != int(expected_width):
                return False
        if expected_height is not None:
            _, rh = _eff_wh()
            if rh is None or rh != int(expected_height):
                return False
        if expected_duration_sec is not None:
            rdur = rec.dims.get("duration_sec")
            if rdur is None or isinstance(rdur, bool) or not isinstance(rdur, (int, float)):
                return False
            tol = max(0.05, 0.15 * float(expected_duration_sec))
            if abs(float(rdur) - float(expected_duration_sec)) > tol:
                return False
        if expected_seed is not None:
            if rec.seed is None or isinstance(rec.seed, bool) or int(rec.seed) != int(expected_seed):
                return False
    else:
        # Exact fingerprint match: allow paid providers that record `seed=None`, but reject an explicit conflicting seed!
        if expected_seed is not None and rec.seed is not None:
            if isinstance(rec.seed, bool) or int(rec.seed) != int(expected_seed):
                return False
    if expected_min_max_dim is not None:
        rw, rh = _eff_wh()
        if rw is None or rh is None or max(rw, rh) < int(expected_min_max_dim):
            return False
    if expected_max_dim is not None:
        rw, rh = _eff_wh()
        if rw is None or rh is None or max(rw, rh) > int(expected_max_dim):
            return False
    if expected_require_alpha or expected_require_cutout:
        if rec.dims.get("has_alpha") is not True:
            return False
        from .providers.visual import CHECKERBOARD_DETECTOR_VERSION
        vm = rec.validation_metrics
        cb_info = vm.get("checkerboard_check")
        if isinstance(cb_info, dict) and (cb_info.get("suspected_fake_checkerboard") is True or cb_info.get("suspected") is True):
            return False
        # Require current detector_version so legacy clean-checkerboard sidecars ALWAYS re-validate actual PNG bytes!
        cb_clean = (
            isinstance(cb_info, dict)
            and cb_info.get("checked") is True
            and cb_info.get("detector_version") == CHECKERBOARD_DETECTOR_VERSION
            and cb_info.get("suspected_fake_checkerboard") is not True
            and cb_info.get("suspected") is not True
        )
        trans_frac = vm.get("alpha_transparent_fraction")
        opaque_frac = vm.get("alpha_opaque_fraction")
        non_op = vm.get("alpha_non_opaque_fraction")
        if expected_require_cutout:
            # Mirror exact unrounded validate_png_texture cutout + non-checkerboard contract!
            if vm.get("cutout_valid") is False:
                return False
            tp_px = vm.get("alpha_transparent_pixels")
            op_px = vm.get("alpha_opaque_pixels")
            tot_px = vm.get("alpha_total_pixels")
            if (
                vm.get("cutout_valid") is True
                and cb_clean
                and isinstance(tp_px, int) and not isinstance(tp_px, bool)
                and isinstance(op_px, int) and not isinstance(op_px, bool)
                and isinstance(tot_px, int) and not isinstance(tot_px, bool)
                and tot_px > 0
            ):
                if tp_px * 200 < tot_px or op_px * 200 < tot_px:
                    return False
            else:
                if (
                    isinstance(trans_frac, bool) or not isinstance(trans_frac, (int, float))
                    or isinstance(opaque_frac, bool) or not isinstance(opaque_frac, (int, float))
                    or float(trans_frac) < 0.005
                    or float(opaque_frac) < 0.005
                ):
                    return False
                # Legacy/stale-detector sidecar: verify actual PNG bytes directly!
                if asset_path is not None and asset_path.is_file() and asset_path.suffix.lower() == ".png":
                    from .providers.visual import validate_png_texture
                    if not validate_png_texture(asset_path, require_alpha=True, require_cutout=True).ok:
                        return False
                else:
                    return False
        else:
            if isinstance(non_op, bool) or not isinstance(non_op, (int, float)) or float(non_op) <= 0.0:
                return False
            if not cb_clean:
                if asset_path is not None and asset_path.is_file() and asset_path.suffix.lower() == ".png":
                    from .providers.visual import validate_png_texture
                    if not validate_png_texture(asset_path, require_alpha=True, require_cutout=False).ok:
                        return False
                else:
                    return False
    if expected_coordinate_contract:
        for ck, cv in expected_coordinate_contract.items():
            rv = rec.coordinate_contract.get(ck)
            if isinstance(cv, bool):
                if rv is not cv:
                    return False
            elif isinstance(cv, (int, float)):
                if isinstance(rv, bool) or not isinstance(rv, (int, float)) or float(rv) != float(cv):
                    return False
            elif rv != cv:
                return False
    if expected_voice_id:
        applied = rec.parameters.get("applied") if isinstance(rec.parameters, dict) else None
        rec_vid = str((applied.get("voice_id") or applied.get("voice") or "")).strip() if isinstance(applied, dict) else ""
        # Fail closed when voice_id was requested/configured AND cached record is missing applied voice metadata or mismatches!
        if not rec_vid or rec_vid != expected_voice_id:
            return False
    # Re-validate cached GLB integrity on EVERY `.glb` file regardless of declared asset_kind!
    if asset_path is not None and asset_path.is_file() and asset_path.suffix.lower() == ".glb":
        from .providers.visual import validate_glb
        if not validate_glb(asset_path, require_skin=(asset_kind == "rig" or rec.asset_kind == "rig")).ok:
            return False
    return True


class AssetMemoryIndex:
    """Transactional SQLite multimodal asset memory synchronized with `*.provenance.json` sidecars."""

    def __init__(
        self,
        db_path: pathlib.Path,
        *,
        embedder: EmbeddingProvider | None = None,
        allow_rebuild: bool = False,
    ) -> None:
        self.db_path = db_path
        self.embedder = embedder or LocalHashEmbeddingProvider()
        self.allow_rebuild = allow_rebuild
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "AssetMemoryIndex":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _init_schema(self) -> None:
        cur = self._conn.cursor()
        cur.execute("PRAGMA busy_timeout = 10000")

        existing_tables = {
            r["name"]
            for r in cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        if existing_tables:
            # Verify positive Forge DB ownership BEFORE running PRAGMA journal_mode=WAL or ANY mutation!
            if "meta" not in existing_tables:
                self._conn.close()
                raise ForgeError(
                    f"Refusing to open foreign SQLite database without Forge meta table: {self.db_path}"
                )
            try:
                app_row = cur.execute("SELECT value FROM meta WHERE key='app_id'").fetchone()
                ver_row = cur.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            except sqlite3.DatabaseError as exc:
                self._conn.close()
                raise ForgeError(f"Refusing to open foreign SQLite database (incompatible meta table): {self.db_path}") from exc

            if app_row is not None:
                # Explicit conflicting app_id MUST ALWAYS be rejected (never overridden by legacy fallback!).
                is_forge_db = app_row["value"] == MEMORY_APP_ID
            else:
                # Legacy Forge DB fallback ONLY when app_id is absent AND tables/columns match Forge schema!
                asset_cols: set[str] = set()
                if "assets" in existing_tables:
                    asset_cols = {r["name"] for r in cur.execute("PRAGMA table_info(assets)").fetchall()}
                is_forge_db = (
                    existing_tables == {"meta", "assets", "embeddings"}
                    and ver_row is not None
                    and {"asset_id", "flintwake_source", "provenance_path"} <= asset_cols
                )

            if not is_forge_db:
                self._conn.close()
                raise ForgeError(
                    f"Refusing to modify foreign SQLite database (unrecognized schema/app_id): {self.db_path}"
                )
            try:
                existing_ver = int(ver_row["value"]) if ver_row is not None else 0
            except (TypeError, ValueError):
                self._conn.close()
                raise ForgeError(f"Refusing to open Forge memory DB with invalid schema_version: {self.db_path}")

            # Positive ownership confirmed — safe to enable WAL & foreign keys now!
            cur.execute("PRAGMA journal_mode = WAL")
            cur.execute("PRAGMA foreign_keys = ON")

            if existing_ver != MEMORY_SCHEMA_VERSION:
                if not self.allow_rebuild:
                    self._conn.close()
                    raise ForgeError(
                        f"Forge memory DB schema version {existing_ver} != expected {MEMORY_SCHEMA_VERSION} "
                        f"(pass allow_rebuild=True or run memory index rebuild): {self.db_path}"
                    )
                cur.execute("BEGIN IMMEDIATE")
                try:
                    cur.execute("DROP TABLE IF EXISTS embeddings")
                    cur.execute("DROP TABLE IF EXISTS assets")
                    cur.execute("DROP TABLE IF EXISTS meta")
                    cur.execute("COMMIT")
                except BaseException:
                    cur.execute("ROLLBACK")
                    raise
            else:
                if app_row is None:
                    cur.execute("BEGIN IMMEDIATE")
                    try:
                        cur.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('app_id', ?)", (MEMORY_APP_ID,))
                        cur.execute("COMMIT")
                    except BaseException:
                        cur.execute("ROLLBACK")
                        raise
                return
        else:
            cur.execute("PRAGMA journal_mode = WAL")
            cur.execute("PRAGMA foreign_keys = ON")

        cur.execute("BEGIN IMMEDIATE")
        try:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS assets (
                    entry_key TEXT PRIMARY KEY,
                    project_root TEXT NOT NULL,
                    asset_id TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    flintwake_source TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    asset_kind TEXT NOT NULL,
                    tier INTEGER NOT NULL,
                    license TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    prompt TEXT,
                    prompt_sha256 TEXT NOT NULL,
                    generation_fingerprint TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL,
                    dims_json TEXT NOT NULL,
                    provenance_path TEXT NOT NULL,
                    updated_utc TEXT NOT NULL,
                    UNIQUE(project_root, asset_id),
                    UNIQUE(project_root, rel_path)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS embeddings (
                    entry_key TEXT NOT NULL REFERENCES assets(entry_key) ON DELETE CASCADE,
                    model_id TEXT NOT NULL,
                    dims INTEGER NOT NULL,
                    preprocessing_version TEXT NOT NULL,
                    modality TEXT NOT NULL,
                    vector_blob BLOB NOT NULL,
                    created_utc TEXT NOT NULL,
                    PRIMARY KEY (entry_key, model_id, dims, preprocessing_version, modality)
                )
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_assets_sha256 ON assets(sha256)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_assets_source ON assets(flintwake_source, project_root)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_assets_project ON assets(project_root)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_assets_kind ON assets(asset_kind)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_assets_fingerprint ON assets(generation_fingerprint, asset_kind, project_root)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_emb_space ON embeddings(model_id, dims, preprocessing_version, modality)")
            cur.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('app_id', ?)", (MEMORY_APP_ID,))
            cur.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)", (str(MEMORY_SCHEMA_VERSION),))
            cur.execute("COMMIT")
        except BaseException:
            cur.execute("ROLLBACK")
            raise

    def index_asset(
        self,
        asset_path: pathlib.Path,
        record: ProvenanceRecord,
        *,
        provenance_path: pathlib.Path | None = None,
        project_root: pathlib.Path | None = None,
        embedder: EmbeddingProvider | None = None,
        modality: str = "multimodal",
    ) -> dict[str, Any]:
        """Compute embeddings FIRST, then atomically upsert project-scoped asset + invalidate stale spaces."""
        emb = embedder or self.embedder
        prov_p = provenance_path or asset_path.with_name(asset_path.name + ".provenance.json")
        proj_root_str = _derive_project_root_str(asset_path, record.asset_path, project_root)
        entry_key = _make_entry_key(proj_root_str, record.asset_id)
        query_text = record.prompt or f"{record.asset_kind} {record.asset_path}"

        # Determine safe modalities for this embedder & asset.
        if modality == "text":
            modalities = ["text"]
        elif isinstance(emb, GeminiEmbedding2Provider):
            mime, _ = mimetypes.guess_type(str(asset_path))
            modalities = ["text", modality] if mime in SUPPORTED_EMBED_MIMES else ["text"]
        else:
            modalities = ["text", modality]
        modalities = list(dict.fromkeys(modalities))

        # 1. Compute and validate ALL vectors OUTSIDE any SQLite write transaction!
        computed_vectors: list[tuple[str, bytes]] = []
        for mod in modalities:
            vec = emb.embed(
                query_text,
                asset_kind=record.asset_kind,
                tags=record.tags,
                media_path=asset_path if mod != "text" else None,
                modality=mod,
            )
            _validate_vector(vec, emb.dims)
            computed_vectors.append((mod, pack_vector(vec)))

        now = utc_now_iso()
        new_tags_json = json.dumps(record.tags, sort_keys=True)
        # 2. Explicit BEGIN IMMEDIATE transaction before reading prior row (prevents concurrent write races!).
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            prev = self._conn.execute(
                "SELECT sha256, prompt_sha256, revision, asset_kind, tags_json, prompt FROM assets WHERE entry_key = ?",
                (entry_key,),
            ).fetchone()
            content_changed = prev is not None and (
                prev["sha256"] != record.sha256
                or prev["prompt_sha256"] != record.prompt_sha256
                or prev["revision"] != record.revision
                or prev["asset_kind"] != record.asset_kind
                or prev["tags_json"] != new_tags_json
                or prev["prompt"] != record.prompt
            )
            self._conn.execute(
                """
                INSERT INTO assets (
                    entry_key, project_root, asset_id, revision, flintwake_source, rel_path, sha256, asset_kind,
                    tier, license, provider, model, prompt, prompt_sha256,
                    generation_fingerprint, tags_json, dims_json, provenance_path, updated_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(entry_key) DO UPDATE SET
                    project_root=excluded.project_root,
                    asset_id=excluded.asset_id,
                    revision=excluded.revision,
                    flintwake_source=excluded.flintwake_source,
                    rel_path=excluded.rel_path,
                    sha256=excluded.sha256,
                    asset_kind=excluded.asset_kind,
                    tier=excluded.tier,
                    license=excluded.license,
                    provider=excluded.provider,
                    model=excluded.model,
                    prompt=excluded.prompt,
                    prompt_sha256=excluded.prompt_sha256,
                    generation_fingerprint=excluded.generation_fingerprint,
                    tags_json=excluded.tags_json,
                    dims_json=excluded.dims_json,
                    provenance_path=excluded.provenance_path,
                    updated_utc=excluded.updated_utc
                """,
                (
                    entry_key,
                    proj_root_str,
                    record.asset_id,
                    record.revision,
                    record.flintwake_source,
                    record.asset_path,
                    record.sha256,
                    record.asset_kind,
                    record.tier,
                    record.license,
                    record.provider,
                    record.model,
                    record.prompt,
                    record.prompt_sha256,
                    record.generation_fingerprint,
                    new_tags_json,
                    json.dumps(record.dims, sort_keys=True),
                    str(prov_p),
                    now,
                ),
            )
            # Invalidate stale embeddings from earlier revisions/tags/kind across ALL embedding spaces!
            if content_changed:
                self._conn.execute("DELETE FROM embeddings WHERE entry_key = ?", (entry_key,))

            for mod, blob in computed_vectors:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO embeddings (
                        entry_key, model_id, dims, preprocessing_version, modality, vector_blob, created_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry_key,
                        emb.model_id,
                        emb.dims,
                        emb.preprocessing_version,
                        mod,
                        blob,
                        now,
                    ),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        return {
            "entry_key": entry_key,
            "project_root": proj_root_str,
            "asset_id": record.asset_id,
            "revision": record.revision,
            "sha256": record.sha256,
            "model_id": emb.model_id,
            "dims": emb.dims,
            "modalities": modalities,
        }

    def sync_from_provenance(
        self,
        project_root: pathlib.Path,
        *,
        embedder: EmbeddingProvider | None = None,
        verify_hashes: bool = True,
    ) -> dict[str, Any]:
        """Rebuild/refresh SQLite index strictly for `project_root` (never clobbers sibling/child projects!)."""
        if project_root.is_symlink() or not project_root.is_dir():
            raise ForgeError(f"Refusing to sync memory from missing or symlink directory: {project_root}")
        root = project_root.resolve()
        root_str = str(root)
        indexed = 0
        skipped: list[dict[str, Any]] = []
        valid_keys: set[str] = set()

        for sidecar in sorted(root.rglob("*.provenance.json")):
            rel_parts = sidecar.relative_to(root).parts
            if ".forge_locks" in rel_parts or ".forge_artifacts" in rel_parts:
                continue
            if sidecar.is_symlink():
                skipped.append({"sidecar": str(sidecar), "errors": ["symlink sidecar rejected"]})
                continue
            asset_path = sidecar.with_name(sidecar.name[: -len(".provenance.json")])
            if verify_hashes:
                ok, errs, rec = verify_asset_provenance(asset_path, project_root=root)
                if not ok or rec is None:
                    skipped.append({"sidecar": str(sidecar), "errors": errs})
                    continue
            else:
                # Even without byte hashing (`--no-verify`), asset file MUST exist (non-symlink) AND pass schema/secret/quarantine!
                if asset_path.is_symlink() or not asset_path.is_file():
                    skipped.append({"sidecar": str(sidecar), "errors": [f"missing or symlink asset file: {asset_path.name}"]})
                    continue
                try:
                    rec = read_provenance(sidecar, reject_raw_secrets=True)
                    errs = validate_provenance_record(rec)
                    actual_rel = asset_path.resolve().relative_to(root).as_posix()
                    if rec.asset_path != actual_rel:
                        errs.append(f"asset_path mismatch: sidecar={rec.asset_path!r} actual={actual_rel!r}")
                    if errs:
                        skipped.append({"sidecar": str(sidecar), "errors": errs})
                        continue
                except Exception as exc:
                    skipped.append({"sidecar": str(sidecar), "errors": [str(exc)]})
                    continue
            idx_res = self.index_asset(asset_path, rec, provenance_path=sidecar, project_root=root, embedder=embedder)
            valid_keys.add(idx_res["entry_key"])
            indexed += 1

        # Prune ONLY rows whose exact `project_root == root_str` (never prunes sibling or child projects!).
        scoped_existing_keys = {
            r["entry_key"]
            for r in self._conn.execute("SELECT entry_key FROM assets WHERE project_root = ?", (root_str,)).fetchall()
        }
        stale_keys = sorted(scoped_existing_keys - valid_keys)
        if stale_keys:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.executemany("DELETE FROM assets WHERE entry_key = ?", [(ek,) for ek in stale_keys])
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

        return {
            "indexed": indexed,
            "pruned_count": len(stale_keys),
            "skipped_count": len(skipped),
            "skipped": skipped,
        }

    def lookup_by_source(
        self,
        flintwake_source: str,
        *,
        project_root: pathlib.Path | None = None,
    ) -> dict[str, Any] | None:
        """Resolve EXACT `forge://<asset_id>/<revision>` URI (optionally scoped to `project_root`)."""
        if not flintwake_source or not flintwake_source.startswith("forge://"):
            return None
        if project_root is not None:
            row = self._conn.execute(
                "SELECT * FROM assets WHERE flintwake_source = ? AND project_root = ?",
                (flintwake_source, str(project_root.resolve())),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM assets WHERE flintwake_source = ?", (flintwake_source,)
            ).fetchone()
        return dict(row) if row is not None else None

    def lookup_by_sha256(self, sha256: str) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM assets WHERE sha256 = ?", (sha256,)).fetchall()
        return [dict(r) for r in rows]

    def search_similar(
        self,
        query_text: str,
        *,
        asset_kind: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        project_root: pathlib.Path | None = None,
        tags: list[str] | None = None,
        media_path: pathlib.Path | None = None,
        modality: str = "text",
        embedder: EmbeddingProvider | None = None,
        min_similarity: float = 0.0,
        top_k: int = 5,
    ) -> list[MemoryMatch]:
        """Search assets by cosine similarity STRICTLY within `(model_id, dims, preprocessing_version, modality)`."""
        if top_k <= 0:
            return []
        emb = embedder or self.embedder
        qvec = emb.embed(
            query_text,
            asset_kind=asset_kind or "",
            tags=tags,
            media_path=media_path,
            modality=modality,
        )
        _validate_vector(qvec, emb.dims)
        sql = (
            "SELECT a.*, e.model_id, e.dims, e.vector_blob "
            "FROM embeddings e JOIN assets a ON a.entry_key = e.entry_key "
            "WHERE e.model_id = ? AND e.dims = ? AND e.preprocessing_version = ? AND e.modality = ?"
        )
        params: list[Any] = [emb.model_id, emb.dims, emb.preprocessing_version, modality]
        if project_root is not None:
            sql += " AND a.project_root = ?"
            params.append(str(project_root.resolve()))
        if asset_kind:
            sql += " AND a.asset_kind = ?"
            params.append(asset_kind)
        if provider:
            sql += " AND a.provider = ?"
            params.append(provider)
        if model:
            sql += " AND a.model = ?"
            params.append(model)

        rows = self._conn.execute(sql, params).fetchall()
        matches: list[MemoryMatch] = []
        for row in rows:
            try:
                vec = unpack_vector(row["vector_blob"], int(row["dims"]))
                sim = cosine_similarity(qvec, vec)
            except ValueError:
                continue
            if sim >= min_similarity:
                matches.append(
                    MemoryMatch(
                        asset_id=row["asset_id"],
                        revision=row["revision"],
                        flintwake_source=row["flintwake_source"],
                        rel_path=row["rel_path"],
                        sha256=row["sha256"],
                        asset_kind=row["asset_kind"],
                        provider=row["provider"],
                        model=row["model"],
                        similarity=sim,
                        match_type="cosine",
                        embedding_model_id=row["model_id"],
                        embedding_dims=int(row["dims"]),
                        provenance_path=row["provenance_path"],
                        tags=json.loads(row["tags_json"]),
                        generation_fingerprint=row["generation_fingerprint"],
                    )
                )
        matches.sort(key=lambda m: m.similarity, reverse=True)
        return matches[:top_k]

    def find_dedup_hit(
        self,
        prompt: str,
        asset_kind: str,
        *,
        generation_fingerprint: str = "",
        provider: str | None = None,
        model: str | None = None,
        tags: list[str] | None = None,
        project_root: pathlib.Path | None = None,
        embedder: EmbeddingProvider | None = None,
        min_similarity: float = 0.97,
        allow_semantic_reuse: bool = False,
        verify_on_disk: bool = True,
        expected_ext: str = "",
        expected_width: int | None = None,
        expected_height: int | None = None,
        expected_explicit_dims: tuple[int, int] | None = None,
        expected_min_max_dim: int | None = None,
        expected_max_dim: int | None = None,
        expected_duration_sec: float | None = None,
        expected_seed: int | None = None,
        expected_require_alpha: bool = False,
        expected_require_cutout: bool = False,
        expected_coordinate_contract: dict[str, Any] | None = None,
        expected_voice_id: str | None = None,
        expected_prompt_sha256: str = "",
    ) -> MemoryMatch | None:
        """Check for an exact contract-compatible reusable asset (semantic reuse fails closed on missing/mismatched metadata)."""
        emb = embedder or self.embedder
        want_ext = expected_ext.lower()
        proj_str = str(project_root.resolve()) if project_root is not None else None
        eff_prompt_sha = expected_prompt_sha256
        if not eff_prompt_sha and prompt is not None:
            from .provenance import sha256_bytes
            eff_prompt_sha = sha256_bytes(prompt.encode("utf-8"))

        def _disk_valid(
            rel_path: str,
            expected_sha: str,
            expected_source: str,
            *,
            require_fingerprint: str = "",
            exact_match: bool = False,
            check_contract: bool = True,
        ) -> bool:
            if want_ext and pathlib.Path(rel_path).suffix.lower() != want_ext:
                return False
            if not verify_on_disk:
                return True
            cand = (project_root / rel_path) if project_root is not None else pathlib.Path(rel_path)
            ok, _errs, rec = verify_asset_provenance(cand, project_root=project_root)
            if not ok or rec is None:
                return False
            if rec.sha256 != expected_sha or rec.flintwake_source != expected_source:
                return False
            if rec.asset_kind != asset_kind:
                return False
            if provider and rec.provider != provider:
                return False
            if model and rec.model != model:
                return False
            if require_fingerprint and rec.generation_fingerprint != require_fingerprint:
                return False
            if check_contract and not record_matches_contract(
                rec,
                asset_kind=asset_kind,
                provider=provider,
                model=model,
                exact_match=exact_match,
                expected_width=expected_width,
                expected_height=expected_height,
                expected_explicit_dims=expected_explicit_dims,
                expected_min_max_dim=expected_min_max_dim,
                expected_max_dim=expected_max_dim,
                expected_duration_sec=expected_duration_sec,
                expected_seed=expected_seed,
                expected_require_alpha=expected_require_alpha,
                expected_require_cutout=expected_require_cutout,
                expected_coordinate_contract=expected_coordinate_contract,
                expected_voice_id=expected_voice_id,
                expected_prompt_sha256=eff_prompt_sha,
                asset_path=cand,
            ):
                return False
            return True

        # 1. Exact canonical generation_fingerprint hit (scoped to project_root & re-verifying live sidecar + output contract!).
        if generation_fingerprint:
            if proj_str is not None:
                rows = self._conn.execute(
                    "SELECT * FROM assets WHERE generation_fingerprint = ? AND asset_kind = ? AND project_root = ? ORDER BY updated_utc DESC",
                    (generation_fingerprint, asset_kind, proj_str),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM assets WHERE generation_fingerprint = ? AND asset_kind = ? ORDER BY updated_utc DESC",
                    (generation_fingerprint, asset_kind),
                ).fetchall()
            for row in rows:
                if provider and row["provider"] != provider:
                    continue
                if model and row["model"] != model:
                    continue
                if _disk_valid(
                    row["rel_path"],
                    row["sha256"],
                    row["flintwake_source"],
                    require_fingerprint=generation_fingerprint,
                    exact_match=True,
                    check_contract=True,
                ):
                    return MemoryMatch(
                        asset_id=row["asset_id"],
                        revision=row["revision"],
                        flintwake_source=row["flintwake_source"],
                        rel_path=row["rel_path"],
                        sha256=row["sha256"],
                        asset_kind=row["asset_kind"],
                        provider=row["provider"],
                        model=row["model"],
                        similarity=1.0,
                        match_type="exact_fingerprint",
                        embedding_model_id=emb.model_id,
                        embedding_dims=emb.dims,
                        provenance_path=row["provenance_path"],
                        tags=json.loads(row["tags_json"]),
                        generation_fingerprint=row["generation_fingerprint"],
                    )

        # 2. Opt-in semantic similarity reuse (strictly scoped to project_root + kind + provider + model + full contract!).
        if not allow_semantic_reuse:
            return None
        candidates = self.search_similar(
            prompt,
            asset_kind=asset_kind,
            provider=provider,
            model=model,
            project_root=project_root,
            tags=tags,
            modality="text",
            embedder=emb,
            min_similarity=min_similarity,
            top_k=5,
        )
        for match in candidates:
            if _disk_valid(
                match.rel_path,
                match.sha256,
                match.flintwake_source,
                check_contract=True,
            ):
                return match
        return None

    def stats(self) -> dict[str, Any]:
        total_assets = int(self._conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0])
        emb_spaces = [
            {
                "model_id": r["model_id"],
                "dims": int(r["dims"]),
                "preprocessing_version": r["preprocessing_version"],
                "modality": r["modality"],
                "count": int(r["cnt"]),
            }
            for r in self._conn.execute(
                "SELECT model_id, dims, preprocessing_version, modality, COUNT(*) AS cnt "
                "FROM embeddings GROUP BY model_id, dims, preprocessing_version, modality"
            ).fetchall()
        ]
        by_kind = {
            r["asset_kind"]: int(r["cnt"])
            for r in self._conn.execute(
                "SELECT asset_kind, COUNT(*) AS cnt FROM assets GROUP BY asset_kind"
            ).fetchall()
        }
        return {
            "schema_version": MEMORY_SCHEMA_VERSION,
            "db_path": str(self.db_path),
            "total_assets": total_assets,
            "by_kind": by_kind,
            "embedding_spaces": emb_spaces,
        }
