"""Modular Tier-2 AudioProvider interfaces and adapters for Flintwake Offline Forge.

Default online provider: **ElevenLabs** (voice, SFX, music) reading the API key ONLY
at runtime from the file path in `FLINTWAKE_ELEVENLABS_KEY_FILE` (falling back to
`${XDG_CONFIG_HOME:-~/.config}/flintwake/elevenlabs-api-key`) into an unredirected
`xi-api-key` HTTP header.
Key format is validated against CR/LF/control chars before touching `http.client`,
redirects are disabled, and keys are NEVER printed, logged, persisted, or CLI-passed.

Optional swappable adapters:
  - `Lyria4AudioProvider` (`gemini-api music -m lyria-4 --auto-continue=false`)
  - `GeminiFlashTTSProvider` (`gemini-api tts -m gemini-3.8-flash-tts`)
  - `OfflineMockAudioProvider` (deterministic zero-API-key 48 kHz PCM WAV synth for CI)
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import hashlib
import json
import math
import os
import pathlib
import shutil
import struct
import tempfile
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import wave

from ..provenance import (
    ProvenanceRecord,
    make_asset_id,
    make_content_revision,
    publish_asset_and_sidecar,
    sha256_file,
    validate_pre_publish,
    write_provenance,
)
from . import (
    AssetValidationError,
    BudgetConfig,
    BudgetLedger,
    OfflineOnlyError,
    ProviderResult,
    ProviderUnavailableError,
    ValidationFinding,
    ValidationReport,
    asset_lock,
    atomic_write_bytes,
    is_offline_env,
    minimal_external_env,
    redact_secrets,
    refuse_secret_input,
    run_subprocess_bounded,
    validate_api_key_format,
    validate_asset_extension,
    validate_destination_path,
)

ELEVENLABS_KEY_ENV = "FLINTWAKE_ELEVENLABS_KEY_FILE"
ELEVENLABS_DEFAULT_KEY_PATH = os.path.join("~", ".config", "flintwake", "elevenlabs-api-key")
ELEVENLABS_API_BASE = "https://api.elevenlabs.io/v1"
DEFAULT_ELEVENLABS_VOICE_ID = "21m00Tcm4TlvDq8ikWAM"

MAX_AUDIO_FILE_BYTES = 256 * 1024 * 1024
MIN_AUDIO_DURATION_SEC = 0.05
MAX_AUDIO_DURATION_SEC = 600.0


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects on credential-bearing API requests."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise ProviderUnavailableError(f"Blocked HTTP {code} redirect on authenticated audio API request")


def resolve_elevenlabs_key_path() -> pathlib.Path:
    """Resolve the ElevenLabs key file path from env var first, then XDG config default."""
    override = os.environ.get(ELEVENLABS_KEY_ENV, "").strip()
    if override:
        p = pathlib.Path(os.path.expanduser(override))
        if not p.is_file():
            raise ProviderUnavailableError(
                f"{ELEVENLABS_KEY_ENV} points to a missing key file: {p}"
            )
        return p
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    default_path = (
        pathlib.Path(os.path.expanduser(xdg_cfg)) / "flintwake" / "elevenlabs-api-key"
        if xdg_cfg
        else pathlib.Path(os.path.expanduser(ELEVENLABS_DEFAULT_KEY_PATH))
    )
    if default_path.is_file():
        return default_path
    raise ProviderUnavailableError(
        f"ElevenLabs key file not found at {default_path} (set {ELEVENLABS_KEY_ENV} to override)"
    )


def _read_elevenlabs_key() -> str:
    """Read and validate ElevenLabs API key strictly at runtime (never leaks raw bytes)."""
    kp = resolve_elevenlabs_key_path()
    try:
        key = kp.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ProviderUnavailableError(f"Could not read ElevenLabs key file at {kp}: {exc.strerror}") from None
    if not key:
        raise ProviderUnavailableError(f"ElevenLabs key file is empty: {kp}")
    return validate_api_key_format(key, "ElevenLabs")


def _wrap_pcm16_as_wav(pcm_bytes: bytes, sample_rate: int = 44100, channels: int = 1) -> bytes:
    """Wrap raw signed 16-bit little-endian PCM bytes into a valid RIFF/WAVE container."""
    if len(pcm_bytes) == 0 or (len(pcm_bytes) % (2 * channels)) != 0:
        raise AssetValidationError(
            f"Raw PCM16 payload length ({len(pcm_bytes)} B) is empty or misaligned for {channels}ch 16-bit audio"
        )
    buf = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    try:
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(channels)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_bytes)
        buf.seek(0)
        return buf.read()
    finally:
        buf.close()


def _parse_wav_chunks(raw: bytes) -> tuple[dict[str, int], bytes]:
    """Strictly parse RIFF/WAVE chunks, verifying declared RIFF and data chunk bounds."""
    if len(raw) < 44 or raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise AssetValidationError("Invalid RIFF/WAVE header")
    riff_size = struct.unpack_from("<I", raw, 4)[0]
    if riff_size + 8 > len(raw):
        raise AssetValidationError(f"Truncated RIFF container: declared {riff_size + 8} B > actual {len(raw)} B")
    pos = 12
    end = min(len(raw), riff_size + 8)
    fmt_info: dict[str, int] | None = None
    data_payload: bytes | None = None
    while pos + 8 <= end:
        cid = raw[pos : pos + 4]
        clen = struct.unpack_from("<I", raw, pos + 4)[0]
        pos += 8
        if pos + clen > end:
            raise AssetValidationError(f"Truncated WAV chunk {cid!r}: {clen} B exceeds container")
        payload = raw[pos : pos + clen]
        pos += clen + (clen & 1)  # word alignment pad
        if cid == b"fmt ":
            if clen < 16:
                raise AssetValidationError(f"Malformed WAV fmt chunk length {clen}")
            audio_fmt, channels, sample_rate, byte_rate, block_align, bits_per_sample = struct.unpack_from(
                "<HHIIHH", payload, 0
            )
            fmt_info = {
                "audio_format": audio_fmt,
                "channels": channels,
                "sample_rate": sample_rate,
                "byte_rate": byte_rate,
                "block_align": block_align,
                "bits_per_sample": bits_per_sample,
            }
        elif cid == b"data":
            data_payload = payload
    if fmt_info is None or data_payload is None:
        raise AssetValidationError("WAV file missing required fmt or data chunk")
    return fmt_info, data_payload


_MPEG_BITRATES_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_MPEG_BITRATES_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
_MPEG_BITRATES_V1_L2 = (0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 0)
_MPEG_BITRATES_V1_L1 = (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448, 0)
_MPEG_SR_MAP = {
    3: (44100, 48000, 32000),  # MPEG1
    2: (22050, 24000, 16000),  # MPEG2
    0: (11025, 12000, 8000),   # MPEG2.5
}


def _mpeg_frame_info(raw: bytes, pos: int) -> tuple[int, int, int, int] | None:
    """Return `(frame_len, version, layer, sample_rate)` at `pos`, or None if not a valid MPEG header."""
    if pos + 4 > len(raw):
        return None
    b0, b1, b2 = raw[pos], raw[pos + 1], raw[pos + 2]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return None
    ver = (b1 >> 3) & 0x03
    layer = (b1 >> 1) & 0x03
    br_idx = (b2 >> 4) & 0x0F
    sr_idx = (b2 >> 2) & 0x03
    pad = (b2 >> 1) & 0x01
    if ver == 1 or layer == 0 or br_idx in (0, 15) or sr_idx == 3:
        return None
    sr = _MPEG_SR_MAP[ver][sr_idx]
    if layer == 1:  # Layer III
        br_kbps = _MPEG_BITRATES_V1_L3[br_idx] if ver == 3 else _MPEG_BITRATES_V2_L3[br_idx]
        coef = 144 if ver == 3 else 72
        frame_len = (coef * br_kbps * 1000) // sr + pad
    elif layer == 2:  # Layer II
        br_kbps = _MPEG_BITRATES_V1_L2[br_idx] if ver == 3 else _MPEG_BITRATES_V2_L3[br_idx]
        frame_len = (144 * br_kbps * 1000) // sr + pad
    else:  # Layer I
        br_kbps = _MPEG_BITRATES_V1_L1[br_idx]
        frame_len = ((12 * br_kbps * 1000) // sr + pad) * 4
    return (frame_len, ver, layer, sr) if frame_len >= 24 else None


def _mpeg_frame_length(raw: bytes, pos: int) -> int | None:
    info = _mpeg_frame_info(raw, pos)
    return info[0] if info is not None else None


def _has_valid_mpeg_audio_frame(raw: bytes, *, min_frames: int = 2, offset_zero_only: bool = False) -> bool:
    """Verify MP3 contains consecutive valid MPEG frames with matching `(version, layer, sample_rate)`.

    With `offset_zero_only=True, min_frames=3` (used for PCM misclassification guards), checks ONLY offset 0
    (or immediately after an ID3v2 header) so quiet-noise s16le PCM containing `-1` (`FF FF`) is never false-rejected.
    """
    offset = 0
    if raw[:3] == b"ID3" and len(raw) >= 10:
        tag_size = (
            ((raw[6] & 0x7F) << 21)
            | ((raw[7] & 0x7F) << 14)
            | ((raw[8] & 0x7F) << 7)
            | (raw[9] & 0x7F)
        )
        offset = 10 + tag_size
    if offset + 4 > len(raw):
        return False
    limit = offset if offset_zero_only else min(len(raw) - 4, offset + 4096)
    for i in range(offset, limit + 1):
        first = _mpeg_frame_info(raw, i)
        if first is None:
            continue
        flen, ver, layer, sr = first
        cur = i + flen
        if cur > len(raw):
            continue
        matched = 1
        while matched < min_frames:
            nxt = _mpeg_frame_info(raw, cur)
            if nxt is None or nxt[1] != ver or nxt[2] != layer or nxt[3] != sr:
                break
            cur += nxt[0]
            if cur > len(raw):
                break
            matched += 1
        if matched >= min_frames:
            return True
    return False


def _validate_ogg_container(raw: bytes) -> str | None:
    """Strictly validate OggS pages, Vorbis/Opus codec ID header, and non-zero audio granule data page."""
    if len(raw) < 64 or raw[:4] != b"OggS":
        return "Ogg file too small or missing OggS magic"
    pos = 0
    page_idx = 0
    has_codec_hdr = False
    has_audio_data = False
    while pos + 27 <= len(raw) and raw[pos : pos + 4] == b"OggS":
        if raw[pos + 4] != 0:
            return f"Unsupported Ogg stream structure version {raw[pos + 4]}"
        granule = struct.unpack_from("<q", raw, pos + 6)[0]
        n_segs = raw[pos + 26]
        hdr_end = pos + 27 + n_segs
        if hdr_end > len(raw):
            return f"Truncated Ogg page {page_idx} segment table"
        body_len = sum(raw[pos + 27 : hdr_end])
        if hdr_end + body_len > len(raw):
            return f"Truncated Ogg page {page_idx} payload"
        body = raw[hdr_end : hdr_end + body_len]
        if page_idx == 0:
            if body_len < 19 or not (body.startswith(b"\x01vorbis") or body.startswith(b"OpusHead")):
                return "Ogg first page missing Vorbis/Opus codec identification header"
            has_codec_hdr = True
        else:
            # Header-only pages (Vorbis comment/setup, OpusTags) have granule <= 0; real audio pages have granule > 0!
            if granule > 0 and body_len > 0:
                has_audio_data = True
        pos = hdr_end + body_len
        page_idx += 1
    if pos != len(raw):
        return f"Ogg file is cut off or has stray bytes after page {page_idx - 1}"
    if not has_codec_hdr:
        return "Ogg missing codec identification page"
    if not has_audio_data:
        return "Ogg stream is header-only (missing audio data page with positive granule position)"
    return None


def _flac_crc8(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if (crc & 0x80) else (crc << 1) & 0xFF
    return crc


def _build_flac_crc16_table() -> tuple[int, ...]:
    tbl: list[int] = []
    for i in range(256):
        c = i << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x8005) & 0xFFFF if (c & 0x8000) else (c << 1) & 0xFFFF
        tbl.append(c)
    return tuple(tbl)


_FLAC_CRC16_TABLE = _build_flac_crc16_table()


def _parse_flac_frame_header(raw: bytes, frame_start: int) -> int | None:
    """Validate FLAC audio frame header + CRC-8 at `frame_start`; return payload offset or None."""
    if frame_start + 7 > len(raw):
        return None
    if raw[frame_start] != 0xFF or (raw[frame_start + 1] & 0xFE) != 0xF8:
        return None
    bs_code = (raw[frame_start + 2] >> 4) & 0x0F
    sr_code = raw[frame_start + 2] & 0x0F
    ch_code = (raw[frame_start + 3] >> 4) & 0x0F
    ss_code = (raw[frame_start + 3] >> 1) & 0x07
    res_bit = raw[frame_start + 3] & 0x01
    if bs_code == 0 or sr_code == 0x0F or ch_code > 10 or ss_code in (3, 7) or res_bit != 0:
        return None
    fpos = frame_start + 4
    first_u = raw[fpos]
    if first_u < 0x80:
        ulen = 1
    elif (first_u & 0xE0) == 0xC0:
        ulen = 2
    elif (first_u & 0xF0) == 0xE0:
        ulen = 3
    elif (first_u & 0xF8) == 0xF0:
        ulen = 4
    elif (first_u & 0xFC) == 0xF8:
        ulen = 5
    elif (first_u & 0xFE) == 0xFC:
        ulen = 6
    elif first_u == 0xFE:
        ulen = 7
    else:
        return None
    fpos += ulen
    if bs_code == 6:
        fpos += 1
    elif bs_code == 7:
        fpos += 2
    if sr_code == 12:
        fpos += 1
    elif sr_code in (13, 14):
        fpos += 2
    if fpos + 1 >= len(raw):
        return None
    if raw[fpos] != _flac_crc8(raw[frame_start:fpos]):
        return None
    return fpos + 1


def _validate_flac_container(raw: bytes) -> str | None:
    """Strictly validate fLaC STREAMINFO AND full CRC-16-verified audio frame completeness (rejects truncated frames!)."""
    if len(raw) < 64 or raw[:4] != b"fLaC":
        return "FLAC file too small or missing fLaC magic"
    pos = 4
    first = True
    while True:
        if pos + 4 > len(raw):
            return "Truncated FLAC metadata block header"
        hdr_b0 = raw[pos]
        is_last = bool(hdr_b0 & 0x80)
        btype = hdr_b0 & 0x7F
        blen = (raw[pos + 1] << 16) | (raw[pos + 2] << 8) | raw[pos + 3]
        pos += 4
        if pos + blen > len(raw):
            return f"Truncated FLAC metadata block type={btype} len={blen}"
        if first:
            if btype != 0 or blen != 34:
                return f"First FLAC metadata block must be 34B STREAMINFO, got type={btype} len={blen}"
            si = raw[pos : pos + 34]
            packed = int.from_bytes(si[10:18], "big")
            sr = (packed >> 44) & 0xFFFFF
            ch = ((packed >> 41) & 0x7) + 1
            bps = ((packed >> 36) & 0x1F) + 1
            total_samples = packed & 0xFFFFFFFFF
            if sr < 8000 or ch not in (1, 2) or bps < 4 or bps > 32 or total_samples == 0:
                return f"Invalid FLAC STREAMINFO (sr={sr}, ch={ch}, bps={bps}, samples={total_samples})"
            first = False
        pos += blen
        if is_last:
            break

    frame_start = pos
    payload_start = _parse_flac_frame_header(raw, frame_start)
    if payload_start is None:
        return "FLAC missing valid CRC-8-verified audio frame header after STREAMINFO"
    if len(raw) - payload_start < 4:
        return "FLAC audio frame truncated before CRC-16 footer"

    # O(N) incremental RFC 9639 CRC-16 check proving frame 0 is complete (either followed by frame 1 or ending cleanly at EOF)!
    tbl = _FLAC_CRC16_TABLE
    crc = 0
    for b in raw[frame_start:payload_start]:
        crc = ((crc << 8) ^ tbl[((crc >> 8) ^ b) & 0xFF]) & 0xFFFF

    # Scan forward maintaining running CRC-16 at `k - 2` for candidate frame boundaries.
    n = len(raw)
    end_limit = min(n, frame_start + 512 * 1024)
    # Track crc(raw[frame_start : idx]) while delaying 2 bytes so at `k`, `crc` equals CRC-16(raw[frame_start : k - 2]).
    for k in range(payload_start + 2, end_limit):
        if k + 6 < n and raw[k] == 0xFF and (raw[k + 1] & 0xFE) == 0xF8:
            stored = (raw[k - 2] << 8) | raw[k - 1]
            if crc == stored and _parse_flac_frame_header(raw, k) is not None:
                return None  # Complete CRC-16-verified frame 0 followed by valid frame 1!
        b = raw[k - 2]
        crc = ((crc << 8) ^ tbl[((crc >> 8) ^ b) & 0xFF]) & 0xFFFF

    # Single-frame FLAC: verify final 2 bytes of file match exact CRC-16 of `raw[frame_start : n - 2]`!
    if end_limit == n:
        stored_eof = (raw[n - 2] << 8) | raw[n - 1]
        if crc == stored_eof:
            return None
    return "FLAC first audio frame is truncated or failed RFC 9639 CRC-16 verification"


def validate_audio_file(path: pathlib.Path, asset_kind: str = "audio_sfx") -> ValidationReport:
    """Deterministically validate WAV / MP3 / OGG / FLAC audio outputs + extension/codec match."""
    findings: list[ValidationFinding] = []
    metrics: dict[str, Any] = {}
    contract = {
        "min_duration_sec": MIN_AUDIO_DURATION_SEC,
        "max_duration_sec": MAX_AUDIO_DURATION_SEC,
        "non_silent": True,
        "extension_matches_codec": True,
    }

    if not path.is_file():
        findings.append(ValidationFinding("audio_missing", "error", "missing", "existing audio file", str(path)))
        return ValidationReport(str(path), asset_kind, False, metrics, findings, contract)

    file_size = path.stat().st_size
    metrics["size_bytes"] = file_size
    if file_size > MAX_AUDIO_FILE_BYTES:
        findings.append(
            ValidationFinding("audio_too_large", "error", file_size, f"<= {MAX_AUDIO_FILE_BYTES}", str(path))
        )
        return ValidationReport(str(path), asset_kind, False, metrics, findings, contract)
    if file_size < 16:
        findings.append(ValidationFinding("audio_too_small", "error", file_size, ">=16 bytes", str(path)))
        return ValidationReport(str(path), asset_kind, False, metrics, findings, contract)

    raw = path.read_bytes()
    suffix = path.suffix.lower()

    sniffed: str | None = None
    if raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        sniffed = "wav"
    elif raw[:4] == b"OggS":
        sniffed = "ogg"
    elif raw[:4] == b"fLaC":
        sniffed = "flac"
    elif _has_valid_mpeg_audio_frame(raw):
        sniffed = "mp3"

    if sniffed is None:
        findings.append(
            ValidationFinding(
                "audio_unknown_or_stub_header",
                "error",
                raw[:8].hex(),
                "valid decodable WAV/MP3/OGG/FLAC container",
                str(path),
            )
        )
        return ValidationReport(str(path), asset_kind, False, metrics, findings, contract)

    metrics["format"] = sniffed
    ext_to_fmt = {".wav": "wav", ".mp3": "mp3", ".ogg": "ogg", ".flac": "flac"}
    if suffix in ext_to_fmt and ext_to_fmt[suffix] != sniffed:
        findings.append(
            ValidationFinding(
                "audio_extension_codec_mismatch",
                "error",
                {"extension": suffix, "sniffed": sniffed},
                f"container matching {suffix}",
                str(path),
                "Negotiate matching output_format or rename extension before publishing.",
            )
        )

    if sniffed == "ogg":
        ogg_err = _validate_ogg_container(raw)
        if ogg_err is not None:
            findings.append(ValidationFinding("ogg_corrupt_or_stub", "error", ogg_err, "valid multi-page Ogg Vorbis/Opus", str(path)))
    elif sniffed == "flac":
        flac_err = _validate_flac_container(raw)
        if flac_err is not None:
            findings.append(ValidationFinding("flac_corrupt_or_stub", "error", flac_err, "valid FLAC STREAMINFO + audio frames", str(path)))
    elif sniffed == "wav":
        try:
            fmt, pcm = _parse_wav_chunks(raw)
        except AssetValidationError as exc:
            findings.append(ValidationFinding("wav_corrupt", "error", str(exc), "valid RIFF/WAVE PCM", str(path)))
            return ValidationReport(str(path), asset_kind, False, metrics, findings, contract)

        channels = fmt["channels"]
        sample_rate = fmt["sample_rate"]
        bits = fmt["bits_per_sample"]
        sampwidth = bits // 8
        block_align = fmt["block_align"]
        expected_align = channels * sampwidth
        if fmt["audio_format"] != 1 or channels not in (1, 2) or sample_rate < 8000 or bits not in (8, 16, 24, 32):
            findings.append(
                ValidationFinding(
                    "wav_unsupported_pcm",
                    "error",
                    fmt,
                    "PCM format=1, channels in {1,2} (Godot AudioStreamWAV), sr>=8000, bits in {8,16,24,32}",
                    str(path),
                )
            )
            return ValidationReport(str(path), asset_kind, False, metrics, findings, contract)

        if block_align != expected_align or len(pcm) == 0 or (len(pcm) % block_align) != 0:
            findings.append(
                ValidationFinding(
                    "wav_payload_alignment_error",
                    "error",
                    {"pcm_bytes": len(pcm), "block_align": block_align, "expected_align": expected_align},
                    "non-empty PCM payload aligned to channels*sampwidth",
                    str(path),
                )
            )
            return ValidationReport(str(path), asset_kind, False, metrics, findings, contract)

        nframes = len(pcm) // block_align
        duration = nframes / float(sample_rate)
        metrics.update(
            {
                "channels": channels,
                "sample_width_bytes": sampwidth,
                "sample_rate": sample_rate,
                "frames": nframes,
                "duration_sec": round(duration, 4),
            }
        )
        if duration < MIN_AUDIO_DURATION_SEC:
            findings.append(
                ValidationFinding("audio_too_short", "error", round(duration, 4), f">={MIN_AUDIO_DURATION_SEC}s", str(path))
            )
        if duration > MAX_AUDIO_DURATION_SEC:
            findings.append(
                ValidationFinding("audio_too_long", "error", round(duration, 4), f"<={MAX_AUDIO_DURATION_SEC}s", str(path))
            )

        # Streaming peak & RMS analysis supporting 8/16/24/32-bit PCM without huge intermediate lists.
        peak = 0.0
        sum_sq = 0.0
        total_samples = nframes * channels
        chunk_samples = 16384
        if sampwidth == 1:
            for b in pcm:
                v = (b - 128) / 128.0
                av = abs(v)
                if av > peak:
                    peak = av
                sum_sq += v * v
        elif sampwidth == 2:
            mv = memoryview(pcm)
            for off in range(0, len(pcm), chunk_samples * 2):
                sl = mv[off : off + chunk_samples * 2]
                cnt = len(sl) // 2
                for s in struct.unpack(f"<{cnt}h", sl):
                    v = s / 32768.0
                    av = abs(v)
                    if av > peak:
                        peak = av
                    sum_sq += v * v
        elif sampwidth == 3:
            for off in range(0, len(pcm), 3):
                raw24 = pcm[off] | (pcm[off + 1] << 8) | (pcm[off + 2] << 16)
                if raw24 & 0x800000:
                    raw24 -= 0x1000000
                v = raw24 / 8388608.0
                av = abs(v)
                if av > peak:
                    peak = av
                sum_sq += v * v
        elif sampwidth == 4:
            mv = memoryview(pcm)
            for off in range(0, len(pcm), chunk_samples * 4):
                sl = mv[off : off + chunk_samples * 4]
                cnt = len(sl) // 4
                for s in struct.unpack(f"<{cnt}i", sl):
                    v = s / 2147483648.0
                    av = abs(v)
                    if av > peak:
                        peak = av
                    sum_sq += v * v

        rms = math.sqrt(sum_sq / max(1, total_samples))
        metrics["peak_abs"] = round(peak, 4)
        metrics["rms_db"] = round(20.0 * math.log10(max(rms, 1e-9)), 2)
        if peak < 1e-4:
            findings.append(
                ValidationFinding(
                    "audio_silent",
                    "error",
                    peak,
                    "peak_abs >= 1e-4",
                    str(path),
                    "Check synthesis gain or provider response.",
                )
            )
        elif peak >= 0.9995:
            findings.append(
                ValidationFinding("audio_clipping_risk", "warning", peak, "< 0.9995", str(path))
            )

    ok = not any(f.severity == "error" for f in findings)
    return ValidationReport(str(path), asset_kind, ok, metrics, findings, contract)


def _rel_asset_path(output_path: pathlib.Path, project_root: pathlib.Path | None) -> str:
    resolved = validate_destination_path(output_path, project_root=project_root)
    if project_root is not None:
        return resolved.relative_to(project_root.resolve()).as_posix()
    return resolved.name


class AudioProvider(ABC):
    """Swappable Tier-2 Forge audio generation interface."""

    provider_id: str = "audio_base"
    default_model: str = "unknown"
    tier: int = 2
    license: str = "MIT"
    supports_offline: bool = False

    def __init__(self, budget: BudgetLedger | None = None) -> None:
        self.budget = budget or BudgetLedger(BudgetConfig())

    @abstractmethod
    def generate_voice(
        self,
        text: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        voice: str | None = None,
        style: str | None = None,
        seed: int | None = None,
        tags: list[str] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        """Generate spoken dialogue or narration audio + verified provenance sidecar."""

    @abstractmethod
    def generate_sfx(
        self,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        duration_sec: float = 1.0,
        seed: int | None = None,
        tags: list[str] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        """Generate sound effect audio + verified provenance sidecar."""

    @abstractmethod
    def generate_music(
        self,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        duration_sec: float = 4.0,
        stems: dict[str, Any] | None = None,
        seed: int | None = None,
        tags: list[str] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        """Generate musical cue or stem audio + verified provenance sidecar."""

    def _stage_validate_and_publish(
        self,
        *,
        staged_bytes: bytes,
        output_path: pathlib.Path,
        project_root: pathlib.Path | None,
        asset_kind: str,
        model: str,
        prompt: str,
        seed: int | None,
        tags: list[str] | None,
        parameters: dict[str, Any],
        generation_fingerprint: str = "",
        prompt_redacted: bool = False,
    ) -> ProviderResult:
        """Validate bytes in a private staging file BEFORE atomically publishing `(asset, sidecar)`."""
        dest = validate_destination_path(output_path, project_root=project_root)
        validate_asset_extension(asset_kind, dest)
        rel = dest.relative_to(project_root.resolve()).as_posix() if project_root is not None else dest.name

        with tempfile.TemporaryDirectory(prefix="fw_stage_aud_") as tmp:
            staged_path = pathlib.Path(tmp) / dest.name
            staged_path.write_bytes(staged_bytes)
            report = validate_audio_file(staged_path, asset_kind=asset_kind)
            if not report.ok:
                raise AssetValidationError(
                    redact_secrets(
                        f"Audio validation failed for {dest.name}: "
                        + "; ".join(f"{f.code}: {f.observed}" for f in report.findings if f.severity == "error")
                    )
                )
            digest = sha256_file(staged_path)
            size = staged_path.stat().st_size

            asset_id = make_asset_id(rel, asset_kind)
            revision = make_content_revision(digest)
            dims = {
                k: report.metrics[k]
                for k in ("format", "sample_rate", "channels", "frames", "duration_sec", "sample_width_bytes")
                if k in report.metrics
            }
            rec = ProvenanceRecord(
                asset_path=rel,
                asset_kind=asset_kind,
                asset_id=asset_id,
                revision=revision,
                sha256=digest,
                size_bytes=size,
                tier=self.tier,
                license=self.license,
                provider=self.provider_id,
                model=model,
                prompt=prompt,
                prompt_redacted=prompt_redacted,
                seed=seed,
                dims=dims,
                validation_metrics=report.metrics,
                tags=list(tags or []),
                parameters=parameters,
                generation_fingerprint=generation_fingerprint,
            )
            # Atomically publish `(asset, sidecar)` with rollback if sidecar write fails!
            sidecar = publish_asset_and_sidecar(staged_path, staged_bytes, dest, rec, project_root=project_root)

        report.asset_path = str(dest)
        return ProviderResult(
            asset_path=dest,
            provenance_path=sidecar,
            asset_id=rec.asset_id,
            revision=rec.revision,
            sha256=digest,
            asset_kind=asset_kind,
            provider=self.provider_id,
            model=model,
            tier=self.tier,
            license=self.license,
            dims=dims,
            validation=report,
        )


class OfflineMockAudioProvider(AudioProvider):
    """Deterministic zero-API-key 48 kHz PCM WAV synthesizer for offline CI and vertical-slice proofs."""

    provider_id = "offline_mock_audio"
    default_model = "deterministic-pcm-synth-v1"
    tier = 2
    license = "MIT"
    supports_offline = True

    def __init__(self, sample_rate: int = 48000, budget: BudgetLedger | None = None) -> None:
        super().__init__(budget=budget)
        self.sample_rate = sample_rate

    def _synth_wav(self, kind: str, prompt: str, duration_sec: float, seed: int | None) -> bytes:
        dur = max(0.1, min(float(duration_sec), 30.0))
        sr = self.sample_rate
        nframes = int(round(dur * sr))
        seed_material = f"{kind}|{prompt}|{seed if seed is not None else 0}|{sr}|{nframes}".encode("utf-8")
        digest = hashlib.sha256(seed_material).digest()
        base_idx = int.from_bytes(digest[:2], "little") % 12
        pentatonic_ratios = (1.0, 9 / 8, 5 / 4, 3 / 2, 5 / 3, 2.0, 9 / 4, 5 / 2, 3.0, 10 / 3, 4.0, 9 / 2)
        f0 = 140.0 * pentatonic_ratios[base_idx]

        pcm = bytearray(nframes * 2)
        for i in range(nframes):
            t = i / float(sr)
            u = i / float(max(1, nframes - 1))
            if kind == "audio_sfx":
                env = math.exp(-7.5 * u) * min(1.0, t / 0.005)
                val = (
                    0.55 * math.sin(2.0 * math.pi * (f0 * (1.4 - 0.5 * u)) * t)
                    + 0.30 * math.sin(2.0 * math.pi * (f0 * 2.71) * t)
                    + 0.15 * math.sin(2.0 * math.pi * (f0 * 4.13) * t)
                ) * env
            elif kind == "audio_voice":
                syllable = 0.5 + 0.5 * math.sin(2.0 * math.pi * 4.2 * t)
                env = min(1.0, t / 0.03) * min(1.0, (dur - t) / 0.04) * (0.35 + 0.65 * syllable)
                pitch = f0 * (1.0 + 0.06 * math.sin(2.0 * math.pi * 2.5 * t))
                val = (
                    0.50 * math.sin(2.0 * math.pi * pitch * t)
                    + 0.30 * math.sin(2.0 * math.pi * (pitch * 2.0) * t)
                    + 0.15 * math.sin(2.0 * math.pi * (pitch * 3.0) * t)
                ) * env
            else:
                env = min(1.0, t / 0.08) * min(1.0, (dur - t) / 0.12)
                val = (
                    0.42 * math.sin(2.0 * math.pi * f0 * t)
                    + 0.28 * math.sin(2.0 * math.pi * (f0 * 1.25) * t)
                    + 0.22 * math.sin(2.0 * math.pi * (f0 * 1.5) * t)
                ) * env
            sample = max(-30000, min(30000, int(round(val * 22000.0))))
            struct.pack_into("<h", pcm, i * 2, sample)

        return _wrap_pcm16_as_wav(bytes(pcm), sample_rate=sr, channels=1)

    def _generate(
        self,
        kind: str,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None,
        duration_sec: float,
        seed: int | None,
        tags: list[str] | None,
        extra_params: dict[str, Any],
        generation_fingerprint: str = "",
        dry_run: bool,
    ) -> ProviderResult:
        dest = validate_destination_path(output_path, project_root=project_root)
        if dest.suffix.lower() != ".wav":
            raise AssetValidationError(f"OfflineMockAudioProvider emits .wav only, got {dest.name!r}")
        if dry_run:
            rel = _rel_asset_path(dest, project_root)
            return ProviderResult(
                asset_path=dest,
                provenance_path=dest.with_name(dest.name + ".provenance.json"),
                asset_id=make_asset_id(rel, kind),
                revision="r-dryrun",
                sha256="0" * 64,
                asset_kind=kind,
                provider=self.provider_id,
                model=self.default_model,
                tier=self.tier,
                license=self.license,
                dims={"sample_rate": self.sample_rate, "channels": 1, "duration_sec": duration_sec},
                validation=ValidationReport(str(dest), kind, True, {"dry_run": True}),
                dry_run=True,
            )
        wav_bytes = self._synth_wav(kind, prompt, duration_sec, seed)
        params = {"applied": {"sample_rate": self.sample_rate, "duration_sec": duration_sec, **extra_params}}
        return self._stage_validate_and_publish(
            staged_bytes=wav_bytes,
            output_path=dest,
            project_root=project_root,
            asset_kind=kind,
            model=self.default_model,
            prompt=prompt,
            seed=seed,
            tags=tags,
            parameters=params,
            generation_fingerprint=generation_fingerprint,
        )

    def generate_voice(
        self,
        text: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        voice: str | None = None,
        style: str | None = None,
        seed: int | None = None,
        tags: list[str] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        dur = max(0.5, min(6.0, len(text.split()) * 0.25))
        return self._generate(
            "audio_voice",
            text,
            output_path,
            project_root=project_root,
            duration_sec=dur,
            seed=seed,
            tags=tags,
            extra_params={"voice": voice or "offline_narrator", "style": style or "neutral"},
            generation_fingerprint=generation_fingerprint,
            dry_run=dry_run,
        )

    def generate_sfx(
        self,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        duration_sec: float = 0.6,
        seed: int | None = None,
        tags: list[str] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        return self._generate(
            "audio_sfx",
            prompt,
            output_path,
            project_root=project_root,
            duration_sec=duration_sec,
            seed=seed,
            tags=tags,
            extra_params={},
            generation_fingerprint=generation_fingerprint,
            dry_run=dry_run,
        )

    def generate_music(
        self,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        duration_sec: float = 2.0,
        stems: dict[str, Any] | None = None,
        seed: int | None = None,
        tags: list[str] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        return self._generate(
            "audio_music",
            prompt,
            output_path,
            project_root=project_root,
            duration_sec=duration_sec,
            seed=seed,
            tags=tags,
            extra_params={"stems": dict(stems) if stems else None},
            generation_fingerprint=generation_fingerprint,
            dry_run=dry_run,
        )


class ElevenLabsAudioProvider(AudioProvider):
    """Default online audio provider using the ElevenLabs API.

    - Negotiates `pcm_44100` -> canonical RIFF/WAVE for `.wav` targets and `mp3_44100_128`
      for `.mp3` targets so output codecs ALWAYS match file extensions & Godot loaders.
    - Explicitly transmits `model_id` in every request.
    - Disables HTTP redirects and sends `xi-api-key` via `add_unredirected_header`.
    - Validates key format before touching `http.client` and never embeds raw exceptions.
    """

    provider_id = "elevenlabs"
    default_model = "eleven_multilingual_v2"
    sfx_model = "eleven_text_to_sound_v2"
    music_model = "music_v1"
    tier = 2
    license = "ElevenLabs-Subscription-Commercial"
    supports_offline = False

    def __init__(
        self,
        budget: BudgetLedger | None = None,
        *,
        api_base: str = ELEVENLABS_API_BASE,
        default_voice_id: str = DEFAULT_ELEVENLABS_VOICE_ID,
        timeout_sec: float = 120.0,
        allow_http_localhost: bool = False,
    ) -> None:
        super().__init__(budget=budget)
        parsed = urllib.parse.urlparse(api_base)
        is_local = parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")
        if parsed.scheme == "https" and parsed.hostname in ("api.elevenlabs.io", "api.us.elevenlabs.io", "api.eu.residency.elevenlabs.io"):
            pass
        elif allow_http_localhost and is_local:
            pass
        else:
            raise ProviderUnavailableError(
                f"Unapproved ElevenLabs API origin rejected: {api_base!r} (expected https://api.elevenlabs.io/v1)"
            )
        self.api_base = api_base.rstrip("/")
        self.default_voice_id = default_voice_id
        self.timeout_sec = timeout_sec

    @staticmethod
    def _negotiate_format(output_path: pathlib.Path) -> tuple[str, str, bool]:
        """Return `(query_output_format, accept_header, wrap_pcm_to_wav)` matching target extension."""
        ext = output_path.suffix.lower()
        if ext == ".wav":
            return "pcm_44100", "application/octet-stream", True
        if ext == ".mp3":
            return "mp3_44100_128", "audio/mpeg", False
        raise AssetValidationError(
            f"ElevenLabsAudioProvider supports .wav (via pcm_44100) and .mp3 outputs; got {output_path.name!r}"
        )

    def _post_json(
        self,
        endpoint: str,
        payload: dict[str, Any],
        *,
        output_format: str,
        accept: str,
        operation: str,
        estimated_usd: float = 0.05,
        timeout_sec: float | None = None,
    ) -> bytes:
        if is_offline_env():
            raise OfflineOnlyError(f"ElevenLabs.{operation} blocked: FLINTWAKE_FORGE_OFFLINE is enabled")
        # Resolve & validate API key format BEFORE reserving budget so missing/malformed key doesn't burn cap.
        api_key = _read_elevenlabs_key()
        sep = "&" if "?" in endpoint else "?"
        url = f"{self.api_base}{endpoint}{sep}output_format={urllib.parse.quote(output_format, safe='')}"
        reservation = self.budget.reserve(self.provider_id, operation, estimated_usd, is_paid_api=True)
        dispatched = False
        try:
            body = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                method="POST",
                headers={"Content-Type": "application/json", "Accept": accept},
            )
            req.add_unredirected_header("xi-api-key", api_key)
            opener = urllib.request.build_opener(_NoRedirectHandler())
            dispatched = True
            with opener.open(req, timeout=timeout_sec or self.timeout_sec) as resp:
                ctype = str(resp.headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
                if output_format.startswith("pcm_"):
                    allowed_pcm_mimes = {
                        "application/octet-stream",
                        "audio/pcm",
                        "audio/l16",
                        "audio/x-pcm",
                        "audio/basic",
                    }
                    if ctype not in allowed_pcm_mimes:
                        raise AssetValidationError(
                            f"ElevenLabs PCM endpoint returned unexpected Content-Type {ctype!r} (expected one of {sorted(allowed_pcm_mimes)})"
                        )
                else:
                    allowed_mp3_mimes = {"audio/mpeg", "audio/mp3", "application/octet-stream"}
                    if ctype and ctype not in allowed_mp3_mimes:
                        raise AssetValidationError(
                            f"ElevenLabs MP3 endpoint returned unexpected Content-Type {ctype!r}"
                        )
                audio_bytes = resp.read(MAX_AUDIO_FILE_BYTES + 1)
            if len(audio_bytes) > MAX_AUDIO_FILE_BYTES:
                raise AssetValidationError("ElevenLabs response exceeded MAX_AUDIO_FILE_BYTES")
            if resp.length:  # Python says nothing when the connection ends too early.
                raise AssetValidationError(f"ElevenLabs answer was cut off: {resp.length} of {len(audio_bytes) + resp.length} bytes are missing")
            if output_format.startswith("pcm_"):
                # Even under `application/octet-stream`, reject mislabeled encoded containers, strict offset-0 3-frame MP3,
                # or ANY valid UTF-8 (with optional BOM) JSON value (dict, list, string, etc.)!
                if audio_bytes[:3] == b"ID3" or audio_bytes[:4] in (b"RIFF", b"OggS", b"fLaC", b"\x89PNG", b"%PDF"):
                    raise AssetValidationError("ElevenLabs PCM endpoint returned a container/non-PCM payload")
                if _has_valid_mpeg_audio_frame(audio_bytes, min_frames=3, offset_zero_only=True):
                    raise AssetValidationError("ElevenLabs PCM endpoint returned encoded MP3 frames instead of raw PCM")
                stripped = audio_bytes[3:] if audio_bytes.startswith(b"\xef\xbb\xbf") else audio_bytes
                stripped = stripped.strip()
                if stripped:
                    try:
                        # Avoid Python 4300-digit int() limit / big-int DoS while rejecting ANY valid RFC 8259 JSON value!
                        json.loads(stripped.decode("utf-8"), parse_int=lambda _s: 0, parse_float=lambda _s: 0.0)
                        raise AssetValidationError("ElevenLabs PCM endpoint returned a JSON payload instead of raw PCM")
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        pass
            self.budget.reconcile(reservation, actual_usd=estimated_usd, failed=False)
            return audio_bytes
        except urllib.error.HTTPError as exc:
            # 4xx client errors before generation are refunded; 5xx/uncertain keeps hold if server may have billed.
            uncertain = exc.code >= 500
            self.budget.reconcile(reservation, actual_usd=None if uncertain else 0.0, failed=True, uncertain=uncertain)
            raise ProviderUnavailableError(
                f"ElevenLabs HTTP {exc.code} on {endpoint} ({type(exc).__name__})"
            ) from None
        except (ProviderUnavailableError, AssetValidationError):
            self.budget.reconcile(reservation, failed=True, uncertain=dispatched)
            raise
        except Exception as exc:
            self.budget.reconcile(reservation, failed=True, uncertain=dispatched)
            raise ProviderUnavailableError(
                f"ElevenLabs {operation} failed on {endpoint} ({type(exc).__name__})"
            ) from None

    def _dry_result(
        self,
        dest: pathlib.Path,
        project_root: pathlib.Path | None,
        kind: str,
        model: str,
        endpoint: str,
        output_format: str,
    ) -> ProviderResult:
        rel = _rel_asset_path(dest, project_root)
        return ProviderResult(
            asset_path=dest,
            provenance_path=dest.with_name(dest.name + ".provenance.json"),
            asset_id=make_asset_id(rel, kind),
            revision="r-dryrun",
            sha256="0" * 64,
            asset_kind=kind,
            provider=self.provider_id,
            model=model,
            tier=self.tier,
            license=self.license,
            dims={"endpoint": endpoint, "output_format": output_format, "auth_header": "xi-api-key (unredirected)"},
            validation=ValidationReport(str(dest), kind, True, {"dry_run": True}),
            dry_run=True,
            command_preview=["POST", f"{self.api_base}{endpoint}?output_format={output_format}", "header:xi-api-key=[RUNTIME]"],
        )

    def generate_voice(
        self,
        text: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        voice: str | None = None,
        style: str | None = None,
        seed: int | None = None,
        tags: list[str] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        dest = validate_destination_path(output_path, project_root=project_root)
        out_fmt, accept, wrap_wav = self._negotiate_format(dest)
        voice_id = (voice or self.default_voice_id).strip()
        if not voice_id or not all(c.isalnum() or c in "_-" for c in voice_id) or len(voice_id) > 64:
            raise AssetValidationError(f"Invalid ElevenLabs voice_id: {voice_id!r}")
        refuse_secret_input(text, style)
        endpoint = f"/text-to-speech/{voice_id}"
        payload: dict[str, Any] = {
            "text": text,
            "model_id": self.default_model,
            "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
        }
        if seed is not None:
            payload["seed"] = int(seed)
        if dry_run:
            return self._dry_result(dest, project_root, "audio_voice", self.default_model, endpoint, out_fmt)
        raw = self._post_json(endpoint, payload, output_format=out_fmt, accept=accept, operation="generate_voice")
        final_bytes = _wrap_pcm16_as_wav(raw, sample_rate=44100, channels=1) if wrap_wav else raw
        return self._stage_validate_and_publish(
            staged_bytes=final_bytes,
            output_path=dest,
            project_root=project_root,
            asset_kind="audio_voice",
            model=self.default_model,
            prompt=text,
            seed=seed,
            tags=tags,
            parameters={
                "applied": {"voice_id": voice_id, "model_id": self.default_model, "output_format": out_fmt},
                "unapplied_requested": {"style": style} if style else {},
            },
            generation_fingerprint=generation_fingerprint,
        )

    def generate_sfx(
        self,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        duration_sec: float = 1.5,
        seed: int | None = None,
        tags: list[str] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        dest = validate_destination_path(output_path, project_root=project_root)
        out_fmt, accept, wrap_wav = self._negotiate_format(dest)
        refuse_secret_input(prompt)
        endpoint = "/sound-generation"
        clamped_dur = max(0.5, min(float(duration_sec), 22.0))
        payload: dict[str, Any] = {
            "text": prompt,
            "model_id": self.sfx_model,
            "duration_seconds": clamped_dur,
            "prompt_influence": 0.4,
        }
        if dry_run:
            return self._dry_result(dest, project_root, "audio_sfx", self.sfx_model, endpoint, out_fmt)
        raw = self._post_json(endpoint, payload, output_format=out_fmt, accept=accept, operation="generate_sfx")
        # Live ElevenLabs `/sound-generation?output_format=pcm_44100` streams 44.1 kHz 2-channel stereo S16LE PCM.
        final_bytes = _wrap_pcm16_as_wav(raw, sample_rate=44100, channels=2) if wrap_wav else raw
        return self._stage_validate_and_publish(
            staged_bytes=final_bytes,
            output_path=dest,
            project_root=project_root,
            asset_kind="audio_sfx",
            model=self.sfx_model,
            prompt=prompt,
            seed=None,  # ElevenLabs SFX API does not accept a seed; record honestly under unapplied.
            tags=tags,
            parameters={
                "applied": {"model_id": self.sfx_model, "duration_seconds": clamped_dur, "output_format": out_fmt},
                "unapplied_requested": {"seed": seed} if seed is not None else {},
            },
            generation_fingerprint=generation_fingerprint,
        )

    def generate_music(
        self,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        duration_sec: float = 10.0,
        stems: dict[str, Any] | None = None,
        seed: int | None = None,
        tags: list[str] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        dest = validate_destination_path(output_path, project_root=project_root)
        out_fmt, accept, wrap_wav = self._negotiate_format(dest)
        refuse_secret_input(prompt, stems)
        endpoint = "/music"
        music_ms = int(max(3000, min(float(duration_sec) * 1000.0, 300000.0)))
        # ElevenLabs /music accepts EITHER `composition_plan` OR `prompt` (mutually exclusive).
        if stems:
            payload: dict[str, Any] = {
                "model_id": self.music_model,
                "composition_plan": dict(stems),
            }
        else:
            payload = {
                "model_id": self.music_model,
                "prompt": prompt,
                "music_length_ms": music_ms,
            }
        if dry_run:
            return self._dry_result(dest, project_root, "audio_music", self.music_model, endpoint, out_fmt)
        timeout = max(self.timeout_sec, float(duration_sec) * 1.5 + 30.0)
        raw = self._post_json(
            endpoint,
            payload,
            output_format=out_fmt,
            accept=accept,
            operation="generate_music",
            estimated_usd=0.12,
            timeout_sec=timeout,
        )
        # ElevenLabs `/music?output_format=pcm_44100` streams 44.1 kHz 2-channel stereo S16LE PCM.
        final_bytes = _wrap_pcm16_as_wav(raw, sample_rate=44100, channels=2) if wrap_wav else raw
        return self._stage_validate_and_publish(
            staged_bytes=final_bytes,
            output_path=dest,
            project_root=project_root,
            asset_kind="audio_music",
            model=self.music_model,
            prompt=prompt,
            seed=None,
            tags=tags,
            parameters={
                "applied": {
                    "model_id": self.music_model,
                    "output_format": out_fmt,
                    "mode": "composition_plan" if stems else "prompt",
                    "music_length_ms": None if stems else music_ms,
                },
                "unapplied_requested": {"seed": seed} if seed is not None else {},
            },
            generation_fingerprint=generation_fingerprint,
        )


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


def _discover_staged_artifact(stage_dir: pathlib.Path, stdout_text: str, preferred_name: str) -> pathlib.Path:
    """Resolve the freshly generated artifact inside `stage_dir` (handles CLI JSON or ext rewrite)."""
    try:
        parsed = json.loads(stdout_text)
        if isinstance(parsed, dict):
            for key in ("path", "file", "output", "artifact_path"):
                val = parsed.get(key)
                if isinstance(val, str):
                    cand = pathlib.Path(val)
                    if cand.is_file() and cand.resolve().is_relative_to(stage_dir.resolve()):
                        return cand
            files = parsed.get("files")
            if isinstance(files, list) and files:
                first = files[0]
                p = pathlib.Path(first["path"] if isinstance(first, dict) else str(first))
                if p.is_file() and p.resolve().is_relative_to(stage_dir.resolve()):
                    return p
    except Exception:
        pass
    preferred = stage_dir / preferred_name
    if preferred.is_file():
        return preferred
    candidates = [p for p in sorted(stage_dir.iterdir()) if p.is_file()]
    if len(candidates) == 1:
        return candidates[0]
    raise AssetValidationError(f"Could not locate single fresh staged audio artifact in {stage_dir}")


class Lyria4AudioProvider(AudioProvider):
    """Optional swappable Lyria 4 (GA) music adapter via `gemini-api music --auto-continue=false`."""

    provider_id = "gemini_lyria4"
    default_model = "lyria-4"
    tier = 2
    license = "Google-Gemini-API-Output"
    supports_offline = False

    def __init__(self, budget: BudgetLedger | None = None, model: str = "lyria-4") -> None:
        super().__init__(budget=budget)
        self.default_model = model

    def generate_voice(self, *args: Any, **kwargs: Any) -> ProviderResult:
        raise ProviderUnavailableError("Lyria4AudioProvider supports music generation only.")

    def generate_sfx(self, *args: Any, **kwargs: Any) -> ProviderResult:
        raise ProviderUnavailableError("Lyria4AudioProvider supports music generation only.")

    def generate_music(
        self,
        prompt: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        duration_sec: float = 15.0,
        stems: dict[str, Any] | None = None,
        seed: int | None = None,
        tags: list[str] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
    ) -> ProviderResult:
        dest = validate_destination_path(output_path, project_root=project_root)
        # Stem-edit cues are cleanly folded into the musical prompt (gemini-api music rejects top-level `stems`).
        effective_prompt = prompt
        if stems:
            stem_desc = ", ".join(f"{k}={v}" for k, v in sorted(stems.items()))
            effective_prompt = f"{prompt}. Stem arrangement: {stem_desc}."
        validate_asset_extension("audio_music", dest)
        refuse_secret_input(effective_prompt)

        if dry_run:
            cmd = [
                "gemini-api",
                "music",
                "-m",
                self.default_model,
                "--auto-continue=false",
                "--out",
                str(dest),
                "--output-format",
                "json",
                "--dry-run",
                "--",
                effective_prompt,
            ]
            rel = _rel_asset_path(dest, project_root)
            return ProviderResult(
                asset_path=dest,
                provenance_path=dest.with_name(dest.name + ".provenance.json"),
                asset_id=make_asset_id(rel, "audio_music"),
                revision="r-dryrun",
                sha256="0" * 64,
                asset_kind="audio_music",
                provider=self.provider_id,
                model=self.default_model,
                tier=self.tier,
                license=self.license,
                dims={"has_stems": bool(stems)},
                validation=ValidationReport(str(dest), "audio_music", True, {"dry_run": True}),
                dry_run=True,
                command_preview=cmd,
            )

        if is_offline_env():
            raise OfflineOnlyError("Lyria4AudioProvider blocked: FLINTWAKE_FORGE_OFFLINE is enabled")
        reservation = self.budget.reserve(self.provider_id, "generate_music", 0.15, is_paid_api=True)
        dispatched = False
        try:
            cli = _find_gemini_api_bin()
            with tempfile.TemporaryDirectory(prefix="fw_lyria_") as tmp:
                stage_dir = pathlib.Path(tmp)
                staged_target = stage_dir / dest.name
                cmd = [
                    cli,
                    "music",
                    "-m",
                    self.default_model,
                    "--auto-continue=false",
                    "--out",
                    str(staged_target),
                    "--output-format",
                    "json",
                    "--",
                    effective_prompt,
                ]
                dispatched = True
                rc, out, err = run_subprocess_bounded(cmd, env=_clean_cli_env(), cwd=stage_dir, timeout=240.0)
                if rc != 0:
                    raise ProviderUnavailableError(
                        f"gemini-api music exited {rc}: {redact_secrets(err.strip())}"
                    )
                actual_file = _discover_staged_artifact(stage_dir, out, dest.name)
                if actual_file.suffix.lower() != dest.suffix.lower():
                    raise AssetValidationError(
                        f"Lyria output codec ({actual_file.suffix}) does not match target extension ({dest.suffix})"
                    )
                raw_bytes = actual_file.read_bytes()
            self.budget.reconcile(reservation, actual_usd=0.15, failed=False)
        except BaseException:
            self.budget.reconcile(reservation, failed=True, uncertain=dispatched)
            raise

        return self._stage_validate_and_publish(
            staged_bytes=raw_bytes,
            output_path=dest,
            project_root=project_root,
            asset_kind="audio_music",
            model=self.default_model,
            prompt=effective_prompt,
            seed=None,
            tags=tags,
            parameters={
                "applied": {"model": self.default_model, "auto_continue": False, "stems_prompted": bool(stems)},
                "unapplied_requested": {"duration_sec": duration_sec, "seed": seed},
            },
            generation_fingerprint=generation_fingerprint,
        )


class GeminiFlashTTSProvider(AudioProvider):
    """Optional swappable Gemini 3.8 Flash TTS adapter via `gemini-api tts` (24 kHz mono WAV)."""

    provider_id = "gemini_flash_tts"
    default_model = "gemini-3.8-flash-tts"
    tier = 2
    license = "Google-Gemini-API-Output"
    supports_offline = False

    def __init__(self, budget: BudgetLedger | None = None, model: str = "gemini-3.8-flash-tts") -> None:
        super().__init__(budget=budget)
        self.default_model = model

    def generate_voice(
        self,
        text: str,
        output_path: pathlib.Path,
        *,
        project_root: pathlib.Path | None = None,
        voice: str | None = None,
        style: str | None = None,
        seed: int | None = None,
        tags: list[str] | None = None,
        generation_fingerprint: str = "",
        dry_run: bool = False,
        language: str | None = None,
        multi_speaker: str | None = None,
    ) -> ProviderResult:
        dest = validate_destination_path(output_path, project_root=project_root)
        if dest.suffix.lower() != ".wav":
            raise AssetValidationError(
                f"GeminiFlashTTSProvider always emits 24 kHz WAV; destination must end in .wav, got {dest.name!r}"
            )
        refuse_secret_input(text, style, language, multi_speaker)
        base_flags = [
            "tts",
            "-m",
            self.default_model,
            "--output-format",
            "json",
        ]
        if multi_speaker:
            base_flags.extend(["--multi-speaker", multi_speaker])
        elif voice:
            base_flags.extend(["--voice", voice])
        if style:
            base_flags.extend(["--style", style])
        if language:
            base_flags.extend(["--language", language])

        if dry_run:
            cmd = ["gemini-api", *base_flags, "--out", str(dest), "--dry-run", "--", text]
            rel = _rel_asset_path(dest, project_root)
            return ProviderResult(
                asset_path=dest,
                provenance_path=dest.with_name(dest.name + ".provenance.json"),
                asset_id=make_asset_id(rel, "audio_voice"),
                revision="r-dryrun",
                sha256="0" * 64,
                asset_kind="audio_voice",
                provider=self.provider_id,
                model=self.default_model,
                tier=self.tier,
                license=self.license,
                dims={"voice": voice or "Kore", "style": style},
                validation=ValidationReport(str(dest), "audio_voice", True, {"dry_run": True}),
                dry_run=True,
                command_preview=cmd,
            )

        if is_offline_env():
            raise OfflineOnlyError("GeminiFlashTTSProvider blocked: FLINTWAKE_FORGE_OFFLINE is enabled")
        reservation = self.budget.reserve(self.provider_id, "generate_voice", 0.05, is_paid_api=True)
        dispatched = False
        try:
            cli = _find_gemini_api_bin()
            with tempfile.TemporaryDirectory(prefix="fw_gtts_") as tmp:
                stage_dir = pathlib.Path(tmp)
                staged_target = stage_dir / dest.name
                cmd = [cli, *base_flags, "--out", str(staged_target), "--", text]
                dispatched = True
                rc, out, err = run_subprocess_bounded(cmd, env=_clean_cli_env(), cwd=stage_dir, timeout=120.0)
                if rc != 0:
                    raise ProviderUnavailableError(
                        f"gemini-api tts exited {rc}: {redact_secrets(err.strip())}"
                    )
                actual_file = _discover_staged_artifact(stage_dir, out, dest.name)
                raw_bytes = actual_file.read_bytes()
            self.budget.reconcile(reservation, actual_usd=0.05, failed=False)
        except BaseException:
            self.budget.reconcile(reservation, failed=True, uncertain=dispatched)
            raise

        return self._stage_validate_and_publish(
            staged_bytes=raw_bytes,
            output_path=dest,
            project_root=project_root,
            asset_kind="audio_voice",
            model=self.default_model,
            prompt=text,
            seed=None,
            tags=tags,
            parameters={
                "applied": {"voice": voice or "Kore", "style": style, "language": language, "multi_speaker": multi_speaker},
                "unapplied_requested": {"seed": seed} if seed is not None else {},
            },
            generation_fingerprint=generation_fingerprint,
        )

    def generate_sfx(self, *args: Any, **kwargs: Any) -> ProviderResult:
        raise ProviderUnavailableError("GeminiFlashTTSProvider supports voice TTS only.")

    def generate_music(self, *args: Any, **kwargs: Any) -> ProviderResult:
        raise ProviderUnavailableError("GeminiFlashTTSProvider supports voice TTS only.")


def create_audio_provider(
    name: str = "auto",
    *,
    offline: bool = False,
    budget: BudgetLedger | None = None,
    preserve_explicit: bool = False,
) -> AudioProvider:
    """Factory returning the requested swappable AudioProvider.

    When `preserve_explicit=True` (e.g. CLI `--dry-run`), explicit provider names such as
    `elevenlabs`, `lyria4`, or `gemini_tts` are instantiated instead of being coerced to mock.
    """
    key = name.strip().lower()
    if key in ("offline", "offline_mock", "offline_mock_audio", "mock"):
        return OfflineMockAudioProvider(budget=budget)
    if (offline or is_offline_env()) and (key in ("auto", "default") or not preserve_explicit):
        return OfflineMockAudioProvider(budget=budget)
    if key in ("auto", "elevenlabs", "default"):
        return ElevenLabsAudioProvider(budget=budget)
    if key in ("lyria", "lyria4", "lyria-4", "gemini_lyria4"):
        return Lyria4AudioProvider(budget=budget)
    if key in ("gemini_tts", "gemini_flash_tts", "gemini-3.8-flash-tts", "tts"):
        return GeminiFlashTTSProvider(budget=budget)
    raise ValueError(f"Unknown audio provider: {name!r}")
