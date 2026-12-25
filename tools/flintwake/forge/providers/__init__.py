"""Shared provider abstractions, durable budget ledger, secret redaction, and staged publication.

Security & durability invariants:
  - `BudgetLedger` accounts in exact integer microdollars, rejects NaN/Inf/bool inputs,
    uses cross-process `flock` + atomic temp-file/fsync/dir-fsync persistence, persists
    open reservations across crashes, and fails closed on corrupt ledger files.
  - `redact_secrets` & `sanitize_structured` redact ElevenLabs `sk_...`, OpenAI `sk-...`,
    Google `AIza...`, GitHub tokens, Bearer headers, and sensitive structured field names.
  - `minimal_external_env()` strips all API/provider credentials before spawning third-party
    CLIs (such as GPL `forma`, `kimodo.cpp`, `UniRig`, `GameFactory-3A`).
  - `validate_destination_path()` and `asset_lock()` enforce unresolved path confinement,
    symlink rejection, and `.import`/`.uid`/`.provenance.json` protection BEFORE any write.
"""
from __future__ import annotations

import array
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import datetime
import errno
import fcntl
import hashlib
import json
import math
import os
import pathlib
import re
import tempfile
import threading
from typing import Any, Iterator
import uuid


class ForgeError(Exception):
    """Base error for Flintwake Forge operations."""


class OfflineOnlyError(ForgeError):
    """Raised when an online/external adapter is invoked while offline-only mode is active."""


class ProviderUnavailableError(ForgeError):
    """Raised when an optional external binary, SDK, or credential is not available."""


class BudgetExceededError(ForgeError):
    """Raised when an API call would exceed configured BudgetConfig spend or request limits."""


class AssetValidationError(ForgeError):
    """Raised when a generated or imported asset fails deterministic contract validation."""


PROTECTED_DEST_SUFFIXES = (".import", ".uid", ".provenance.json")

ALLOWED_EXTENSIONS_BY_KIND: dict[str, frozenset[str]] = {
    "texture": frozenset({".png", ".jpg", ".jpeg", ".webp"}),
    "albedo": frozenset({".png", ".jpg", ".jpeg", ".webp"}),
    "normal_map": frozenset({".png"}),
    "depth_map": frozenset({".png"}),
    "height_map": frozenset({".png"}),
    "roughness_map": frozenset({".png"}),
    "ao_map": frozenset({".png"}),
    "orm_map": frozenset({".png"}),
    "mask": frozenset({".png"}),
    "svg": frozenset({".svg"}),
    "mesh": frozenset({".glb", ".gltf"}),
    "rig": frozenset({".glb", ".gltf"}),
    "motion_clip": frozenset({".json"}),
    "shader": frozenset({".gdshader"}),
    "ui_spec": frozenset({".json"}),
    "scene_spec": frozenset({".json"}),
    "review": frozenset({".json", ".md"}),
    "audio_voice": frozenset({".wav", ".mp3", ".ogg", ".flac"}),
    "audio_sfx": frozenset({".wav", ".mp3", ".ogg", ".flac"}),
    "audio_music": frozenset({".wav", ".mp3", ".ogg", ".flac"}),
}

_SENSITIVE_KEY_ALT = (
    r"xi[_-]?api[_-]?key|x[_-]?goog[_-]?api[_-]?key|"
    r"api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|bearer[_-]?token|"
    r"client[_-]?secret|authorization|password|private[_-]?key|secret|credentials"
)

_SECRET_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_-])sk[-_][A-Za-z0-9_\-]{16,}(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_\-]{20,}(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9_-])ya29\.[0-9A-Za-z._\-]{20,}(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9_-])gh[pousr]_[A-Za-z0-9]{20,}(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9_-])Bearer\s+[A-Za-z0-9._\-~+/]{16,}=*", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"),
    re.compile(
        r"(?<![A-Za-z0-9_-])(?:xi-api-key|x-goog-api-key)[^\S\r\n]*(?:[\"'][^\S\r\n]*)?[:=][^\S\r\n]*[\"']?(?!\[REDACTED\]|\[RUNTIME\])[^\s,;\"'{}]+",
        re.IGNORECASE,
    ),
    # Strictly linear-time O(n) (disjoint `[^\S\r\n]` vs `\r(?!\n)` vs `\r?\n`, zero space/CRLF ambiguity, ReDoS-free!).
    # Supports lone `\r`, CRLF, LF, short/apostrophe/escaped quoted strings, non-empty nested objects/arrays,
    # and unquoted tokens while skipping empty `""`, `{}`, `[]`, `null`, `false`, `true`, `[REDACTED]`, `[RUNTIME]`.
    re.compile(
        rf"[\"']?(?:{_SENSITIVE_KEY_ALT})[\"']?"
        r"(?:[^\S\r\n]|(?:\r(?!\n)|\r?\n)[+-]?)*[:=](?:[^\S\r\n]|(?:\r(?!\n)|\r?\n)[+-]?)*"
        r"(?:(?:[rRbBuUfF]{1,2})?\"(?!\[REDACTED\]\"|\[RUNTIME\]\")(?:\\.|[^\"\\\r\n])+\""
        r"|(?:[rRbBuUfF]{1,2})?'(?!\[REDACTED\]'|\[RUNTIME\]')(?:\\.|[^'\\\r\n])+'"
        r"|\{(?:[^\S\r\n]|(?:\r(?!\n)|\r?\n)[+-]?)*[^\s}]"
        r"|\[(?:[^\S\r\n]|(?:\r(?!\n)|\r?\n)[+-]?)*[^\s\]]"
        r"|(?!\[REDACTED\]|\[RUNTIME\]|(?:null|none|false|true)(?![A-Za-z0-9_]))[^\s,;\"'{}\[\]]{4,})",
        re.IGNORECASE,
    ),
)

_SENSITIVE_CONTAINER_START_RE = re.compile(
    rf"[\"']?(?:{_SENSITIVE_KEY_ALT})[\"']?"
    r"(?:[^\S\r\n]|(?:\r(?!\n)|\r?\n)[+-]?)*[:=](?:[^\S\r\n]|(?:\r(?!\n)|\r?\n)[+-]?)*([{\[])",
    re.IGNORECASE,
)

_SENSITIVE_FIELD_NAMES = frozenset({
    "api_key",
    "apikey",
    "xi_api_key",
    "xi-api-key",
    "x-goog-api-key",
    "authorization",
    "access_token",
    "refresh_token",
    "auth_token",
    "bearer_token",
    "client_secret",
    "secret",
    "password",
    "private_key",
    "credentials",
})

_EXTERNAL_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TERM",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
    "VK_ICD_FILENAMES",
    "VK_DRIVER_FILES",
    "VK_LOADER_DRIVERS_DISABLE",  # These three keep programs away from a card that this machine doesn't want used.
    "LIBGL_ALWAYS_SOFTWARE",
    "GBM_ALWAYS_SOFTWARE",
    "CUDA_VISIBLE_DEVICES",
    "LD_LIBRARY_PATH",
)


_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _decode_u4_char(hex4: str) -> str:
    code = int(hex4, 16)
    if 0xD800 <= code <= 0xDFFF:
        return "\ufffd"
    ch = chr(code)
    # Keep decoded control newlines non-breaking so multiline escaped secret values never break quoted matching!
    if ch in ("\r", "\n"):
        return " "
    return ch


def _build_unicode_shadow(text: str) -> tuple[str, array.array, array.array]:
    """Pass A: O(n), compact `array('q')` decoder for direct JSON `\\uXXXX` escapes (preserves `\\"` & `\\n`!)."""
    chars: list[str] = []
    starts = array.array("q")
    ends = array.array("q")
    n = len(text)
    i = 0
    while i < n:
        if text[i] == "\\":
            j = i
            while j < n and text[j] == "\\":
                j += 1
            bs_cnt = j - i
            # Odd backslash run directly before `uXXXX` => active `\uXXXX` escape!
            if (bs_cnt % 2 == 1) and j + 5 <= n and text[j] == "u" and all(c in _HEX_CHARS for c in text[j + 1 : j + 5]):
                for k in range(i, j - 1):
                    chars.append("\\")
                    starts.append(k)
                    ends.append(k + 1)
                dec = _decode_u4_char(text[j + 1 : j + 5])
                if dec in ('"', "\\"):
                    # `\u0022` / `\u005c` inside a JSON string is an escaped quote/backslash, never an unescaped delimiter!
                    chars.append("\\")
                    starts.append(j - 1)
                    ends.append(j + 5)
                    chars.append(dec)
                    starts.append(j - 1)
                    ends.append(j + 5)
                else:
                    chars.append(dec)
                    starts.append(j - 1)
                    ends.append(j + 5)
                i = j + 5
                continue
            for k in range(i, j):
                chars.append("\\")
                starts.append(k)
                ends.append(k + 1)
            i = j
            continue
        chars.append(text[i])
        starts.append(i)
        ends.append(i + 1)
        i += 1
    return "".join(chars), starts, ends


def _build_json_string_shadow(text: str) -> tuple[str, array.array, array.array]:
    """Pass B: O(n), compact `array('q')` one-layer JSON-in-string unescaper preserving inner `\\"` & multiline escapes."""
    chars: list[str] = []
    starts = array.array("q")
    ends = array.array("q")
    n = len(text)
    i = 0
    while i < n:
        if text[i] == "\\":
            j = i
            while j < n and text[j] == "\\":
                j += 1
            bs_cnt = j - i
            if j < n and text[j] in ('"', "'"):
                q = text[j]
                if bs_cnt % 2 == 1:
                    inner_bs = bs_cnt // 2
                    if inner_bs == 0:
                        # Single `\"` -> unescaped inner delimiter `"`!
                        chars.append(q)
                        starts.append(i)
                        ends.append(j + 1)
                    elif inner_bs % 2 == 1:
                        # `\\\"` -> inner escaped quote `\"` (never closes value early!).
                        chars.append("\\")
                        starts.append(i)
                        ends.append(j + 1)
                        chars.append(q)
                        starts.append(i)
                        ends.append(j + 1)
                    else:
                        # `\\\\\"` -> inner literal `\\` + closing delimiter `"`.
                        chars.append("\\")
                        starts.append(i)
                        ends.append(j + 1)
                        chars.append("\\")
                        starts.append(i)
                        ends.append(j + 1)
                        chars.append(q)
                        starts.append(i)
                        ends.append(j + 1)
                else:
                    # Even backslashes before outer quote -> `\\"` (closes cleanly).
                    chars.append("\\")
                    starts.append(i)
                    ends.append(j + 1)
                    chars.append("\\")
                    starts.append(i)
                    ends.append(j + 1)
                    chars.append(q)
                    starts.append(i)
                    ends.append(j + 1)
                i = j + 1
                continue
            if j + 5 <= n and text[j] == "u" and all(c in _HEX_CHARS for c in text[j + 1 : j + 5]):
                dec = _decode_u4_char(text[j + 1 : j + 5])
                if dec in ('"', "\\"):
                    chars.append("\\")
                    starts.append(i)
                    ends.append(j + 5)
                    chars.append(dec)
                    starts.append(i)
                    ends.append(j + 5)
                else:
                    chars.append(dec)
                    starts.append(i)
                    ends.append(j + 5)
                i = j + 5
                continue
            if j < n and text[j] in ("r", "n", "t"):
                if bs_cnt == 1:
                    # Single `\n`/`\r`/`\t` inside JSON-in-string -> horizontal space (safe between key/val AND inside values!).
                    chars.append(" ")
                    starts.append(i)
                    ends.append(j + 1)
                else:
                    # `\\n`/`\\r`/`\\t` -> inner escape sequence `\n` (keeps quoted value matching intact!).
                    chars.append("\\")
                    starts.append(i)
                    ends.append(j + 1)
                    chars.append(text[j])
                    starts.append(i)
                    ends.append(j + 1)
                i = j + 1
                continue
            # Halve raw backslash runs (keeping at least 1 if odd).
            out_bs = max(1, bs_cnt // 2)
            for _ in range(out_bs):
                chars.append("\\")
                starts.append(i)
                ends.append(j)
            i = j
            continue
        chars.append(text[i])
        starts.append(i)
        ends.append(i + 1)
        i += 1
    return "".join(chars), starts, ends


def _build_escaped_shadows(text: str) -> list[tuple[str, array.array, array.array]]:
    """Return applicable shadow views (Pass A Unicode-only, Pass B JSON-in-string/escaped-ws, Pass C composed)."""
    if "\\" not in text:
        return []
    views: list[tuple[str, array.array, array.array]] = []
    sh_a: str | None = None
    sa: array.array | None = None
    ea: array.array | None = None
    if "\\u" in text:
        sh_a, sa, ea = _build_unicode_shadow(text)
        if sh_a != text:
            views.append((sh_a, sa, ea))
    if any(tok in text for tok in ('\\"', "\\'", "\\\\u", "\\n", "\\r", "\\t")):
        sh_b, sb, eb = _build_json_string_shadow(text)
        if sh_b != text:
            views.append((sh_b, sb, eb))
    # Composed Pass C: handle nested JSON-in-string using `\u0022`/`\u0027`/`\u005c` or Unicode-escaped keys/newlines!
    if sh_a is not None and sa is not None and ea is not None and any(tok in sh_a for tok in ('\\"', "\\'", "\\\\u", "\\n", "\\r", "\\t")):
        sh_c, sc, ec = _build_json_string_shadow(sh_a)
        if sh_c != sh_a:
            n_a = len(sa)
            comp_s = array.array("q", (sa[s] for s in sc if 0 <= s < n_a))
            comp_e = array.array("q", (ea[e - 1] for e in ec if 0 < e <= n_a))
            if len(comp_s) == len(sh_c) and len(comp_e) == len(sh_c):
                views.append((sh_c, comp_s, comp_e))
    return views


_SENSITIVE_QUOTED_START_RE = re.compile(
    rf"(?:(?P<kq>[\"'])[A-Za-z0-9_.-]*(?:{_SENSITIVE_KEY_ALT})(?P=kq)"
    rf"|(?<![A-Za-z0-9_\-\"'])[A-Za-z0-9_-]*(?:{_SENSITIVE_KEY_ALT}))"
    r"(?:[^\S\r\n]|(?:\r(?!\n)|\r?\n)[+-]?)*"
    r"(?::[^\S\r\n]*[A-Za-z0-9_.\[\]|]+(?:[^\S\r\n]+[A-Za-z0-9_.\[\]|]+)*[^\S\r\n]*=|[:=])"
    r"(?:[^\S\r\n]|(?:\r(?!\n)|\r?\n)[+-]?)*"
    r"(?P<spref>[rRbBuUfF]{1,2})?(?P<delim>\"\"\"|'''|\"|')",
    re.IGNORECASE,
)


def _find_multiline_quoted_sensitive_spans(text: str) -> list[tuple[int, int]]:
    """Strictly linear-time O(n) scanner for triple-quoted, annotated, Python-prefixed, or multiline quoted sensitive values."""
    if ('"' not in text and "'" not in text) or ("\n" not in text and "\r" not in text and '"""' not in text and "'''" not in text):
        return []
    found: list[tuple[int, int]] = []
    no_closing_delim: set[str] = set()
    pos = 0
    n = len(text)
    # Single monotonic O(n) forward tracker for open single/double-quoted literals on the current line:
    # - ignores `"` inside `'...'` and `'` inside `"..."`
    # - only opens a quote after a non-alnum prefix (so prose `Here's` and closing `now";` from a prior multiline string never open a quote!)
    # - resets to `closed_at` after each emitted span so a second multiline assignment on the closing line is never skipped.
    q_scan = 0
    in_q: str | None = None
    q_esc = False
    line_q_unknown = False
    while pos < n:
        m = _SENSITIVE_QUOTED_START_RE.search(text, pos)
        if m is None:
            break
        m_start = m.start()
        while q_scan < m_start:
            c = text[q_scan]
            if c in ("\n", "\r"):
                in_q = None
                q_esc = False
                line_q_unknown = False
            elif line_q_unknown:
                pass
            elif q_esc:
                q_esc = False
            elif c == "\\" and in_q is not None:
                q_esc = True
            elif in_q is not None:
                if c == in_q:
                    in_q = None
            elif c in ('"', "'"):
                prev_c = text[q_scan - 1] if q_scan > 0 else "\n"
                if prev_c.isalnum() or prev_c == "_":
                    # Prefixed literal (`f"..."`, `r'...'`, `L"..."`, `$DIR"/"`) or closing quote of prior multiline string:
                    # fail closed for the remainder of this physical line so a subsequent multiline secret is never skipped!
                    line_q_unknown = True
                else:
                    in_q = c
            q_scan += 1
        spref = m.group("spref")
        delim = m.group("delim")
        if len(delim) == 1 and m.group("kq") is None and not spref and not line_q_unknown and in_q == delim:
            # Inside an open literal such as `"Enter password: "` or `'Enter password: '` — `delim` closes that literal!
            pos = m.end()
            continue
        if delim in no_closing_delim:
            pos = m.end()
            continue
        val_start = m.end()
        i = val_start
        escaped = False
        closed_at = -1
        has_nl = False
        if len(delim) == 3:
            while i < n:
                if escaped:
                    escaped = False
                    i += 1
                    continue
                if text[i] == "\\":
                    escaped = True
                    i += 1
                    continue
                if text.startswith(delim, i):
                    closed_at = i + 3
                    break
                i += 1
        else:
            while i < n:
                ch = text[i]
                if escaped:
                    # Physical line continuation (`\` + literal `\n`/`\r`) STILL marks a multiline quoted string!
                    if ch in ("\n", "\r"):
                        has_nl = True
                    escaped = False
                    i += 1
                    continue
                if ch == "\\":
                    escaped = True
                    i += 1
                    continue
                if ch in ("\n", "\r"):
                    has_nl = True
                elif ch == delim:
                    if has_nl:
                        closed_at = i + 1
                    break
                i += 1
        if closed_at > val_start:
            inner = text[val_start : closed_at - len(delim)].strip()
            if inner and inner not in ("[REDACTED]", "[RUNTIME]"):
                found.append((m_start, closed_at))
            pos = closed_at
            q_scan = closed_at
            in_q = None
            q_esc = False
            line_q_unknown = False
        elif i >= n and (len(delim) == 3 or has_nl):
            # Fail-closed on unterminated multiline/triple-quoted sensitive value reaching EOF (e.g. truncated diff hunk)!
            inner = text[val_start:n].strip()
            if inner and inner not in ("[REDACTED]", "[RUNTIME]"):
                found.append((m_start, n))
            break
        else:
            if i >= n:
                no_closing_delim.add(delim)
            pos = m.end()
    return found


def _find_nested_sensitive_container_spans(text: str) -> list[tuple[int, int]]:
    """Linear-time O(n) scanner returning `(start, end)` spans of non-empty nested objects/arrays under sensitive keys."""
    if "{" not in text and "[" not in text:
        return []
    found: list[tuple[int, int]] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _SENSITIVE_CONTAINER_START_RE.search(text, pos)
        if m is None:
            break
        open_ch = m.group(1)
        open_idx = m.end() - 1
        stack = ["}" if open_ch == "{" else "]"]
        in_quote: str | None = None
        escaped = False
        has_non_empty = False
        i = open_idx + 1
        while i < n and stack:
            ch = text[i]
            if in_quote is not None:
                has_non_empty = True
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == in_quote:
                    in_quote = None
            else:
                if ch in ('"', "'"):
                    in_quote = ch
                    has_non_empty = True
                elif ch == "{":
                    stack.append("}")
                    has_non_empty = True
                elif ch == "[":
                    stack.append("]")
                    has_non_empty = True
                elif ch == stack[-1]:
                    stack.pop()
                elif not ch.isspace() and not (ch in "+-" and (i == 0 or text[i - 1] in "\r\n")):
                    has_non_empty = True
            i += 1
        end_idx = i
        if has_non_empty:
            found.append((m.start(), end_idx))
        pos = end_idx
    return found


def _replace_spans(text: str, spans: list[tuple[int, int]], replacement: str = "[REDACTED]") -> str:
    if not spans:
        return text
    ordered = sorted(spans)
    merged: list[tuple[int, int]] = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    parts: list[str] = []
    cur = 0
    for s, e in merged:
        parts.append(text[cur:s])
        parts.append(replacement)
        cur = e
    parts.append(text[cur:])
    return "".join(parts)


def _redact_nested_sensitive_containers(text: str) -> str:
    """Linear-time O(n) balanced redactor for non-empty nested JSON objects/arrays under sensitive keys."""
    return _replace_spans(text, _find_nested_sensitive_container_spans(text))


def redact_secrets(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Redact API keys, Bearer tokens, nested sensitive containers, multiline quotes, JSON-in-string, & `\\uXXXX` secrets."""
    out = text
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            out = out.replace(secret, "[REDACTED]")
    # Collect direct AND shadow spans against the exact same `out` so a partial direct match (e.g. `password:\r\n`)
    # can NEVER consume the key before shadow decoding captures the full value, and union-merge cleanly in one pass!
    all_spans: list[tuple[int, int]] = (
        _find_nested_sensitive_container_spans(out) + _find_multiline_quoted_sensitive_spans(out)
    )
    for pat in _SECRET_PATTERNS:
        for m in pat.finditer(out):
            if m.start() < m.end():
                all_spans.append((m.start(), m.end()))
    if "\\" in out:
        for shadow, starts, ends in _build_escaped_shadows(out):
            shadow_spans = _find_nested_sensitive_container_spans(shadow) + _find_multiline_quoted_sensitive_spans(shadow)
            for pat in _SECRET_PATTERNS:
                for m in pat.finditer(shadow):
                    if m.start() < m.end():
                        shadow_spans.append((m.start(), m.end()))
            if shadow_spans:
                n_map = len(starts)
                for s, e in shadow_spans:
                    if 0 <= s < e <= n_map:
                        all_spans.append((int(starts[s]), int(ends[e - 1])))
    if all_spans:
        out = _replace_spans(out, all_spans)
    return out


def sanitize_structured(obj: Any, extra_secrets: tuple[str, ...] = ()) -> Any:
    """Recursively redact sensitive field values and secret string patterns in structured objects."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks.lower() in _SENSITIVE_FIELD_NAMES:
                cleaned[ks] = "[REDACTED]"
            else:
                cleaned[ks] = sanitize_structured(v, extra_secrets=extra_secrets)
        return cleaned
    if isinstance(obj, list):
        return [sanitize_structured(item, extra_secrets=extra_secrets) for item in obj]
    if isinstance(obj, tuple):
        return [sanitize_structured(item, extra_secrets=extra_secrets) for item in obj]
    if isinstance(obj, str):
        return redact_secrets(obj, extra_secrets=extra_secrets)
    return obj


def contains_secret_pattern(text: str) -> bool:
    """Return True if raw text matches any known secret/credential pattern."""
    return redact_secrets(text) != text


def contains_secret_in_obj(obj: Any) -> bool:
    """Recursively check decoded JSON keys & values (catches \\nsk_ escapes AND sensitive fields like refresh_token/password)."""
    if isinstance(obj, str):
        return contains_secret_pattern(obj)
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k)
            if ks.lower() in _SENSITIVE_FIELD_NAMES:
                if isinstance(v, str) and v.strip() and v.strip() != "[REDACTED]":
                    return True
                if isinstance(v, (dict, list)) and len(v) > 0:
                    return True
            if contains_secret_in_obj(k) or contains_secret_in_obj(v):
                return True
        return False
    if isinstance(obj, (list, tuple)):
        return any(contains_secret_in_obj(item) for item in obj)
    return False


def refuse_secret_input(*inputs: Any) -> None:
    """A new asset whose record holds a secret is refused. Say so before anything is paid or reserved."""
    if contains_secret_pattern(json.dumps(inputs, sort_keys=True, default=str)) or contains_secret_in_obj(inputs):
        raise AssetValidationError("The prompt or an option looks like it holds a secret, which the asset's record must not keep")


def validate_asset_extension(asset_kind: str, path: pathlib.Path) -> None:
    """Reject unknown asset_kinds and unsafe/unexpected extensions (blocks override.cfg, *.gd, etc.)."""
    allowed = ALLOWED_EXTENSIONS_BY_KIND.get(asset_kind)
    if allowed is None:
        raise AssetValidationError(
            f"Unknown/disallowed asset_kind {asset_kind!r} (allowed: {sorted(ALLOWED_EXTENSIONS_BY_KIND)})"
        )
    ext = path.suffix.lower()
    if ext not in allowed:
        raise AssetValidationError(
            f"Disallowed file extension {ext!r} for asset_kind={asset_kind!r} (allowed: {sorted(allowed)})"
        )


def minimal_external_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a minimal allowlisted environment for third-party/GPL CLIs (never leaks API keys)."""
    env: dict[str, str] = {}
    for key in _EXTERNAL_ENV_ALLOWLIST:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    if extra:
        for k, v in extra.items():
            if k not in ("DISPLAY", "WAYLAND_DISPLAY"):
                env[k] = v
    return env


def is_offline_env() -> bool:
    """Return True when environment requests strict offline/zero-API-key execution."""
    val = os.environ.get("FLINTWAKE_FORGE_OFFLINE", "").strip().lower()
    return val in ("1", "true", "yes", "on")


def utc_now_iso() -> str:
    """Return ISO-8601 UTC timestamp with Z suffix."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fsync_dir(directory: pathlib.Path) -> None:
    """Fsync containing directory after atomic `os.replace()` for crash durability; propagates I/O errors."""
    dfd = os.open(str(directory), os.O_RDONLY)
    try:
        try:
            os.fsync(dfd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.EROFS):
                raise
    finally:
        os.close(dfd)


def validate_canonical_rel_path(rel_path: str) -> str:
    """Validate that a declared project-relative path is canonical, POSIX, non-empty, and safe."""
    if not isinstance(rel_path, str) or not rel_path:
        raise AssetValidationError(f"Asset path must be a non-empty relative string, got {rel_path!r}")
    if rel_path.startswith("/") or "\\" in rel_path or "\x00" in rel_path:
        raise AssetValidationError(f"Asset path must be relative POSIX without backslashes/NUL: {rel_path!r}")
    if re.match(r"^[A-Za-z]:", rel_path):
        raise AssetValidationError(f"Drive-qualified path rejected: {rel_path!r}")
    raw_parts = rel_path.split("/")
    if any(p in ("", ".", "..", ".godot", ".git", ".forge_artifacts", ".forge_locks") for p in raw_parts):
        raise AssetValidationError(f"Non-canonical, reserved, or traversal asset path rejected: {rel_path!r}")
    if any(rel_path.endswith(sfx) for sfx in PROTECTED_DEST_SUFFIXES):
        raise AssetValidationError(f"Protected Godot/Forge suffix rejected as asset target: {rel_path!r}")
    return rel_path


def validate_api_key_format(key: str, provider_name: str) -> str:
    """Validate loaded API key contains no CR/LF/control chars (prevents http.client repr leaks)."""
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.\-]{16,256}", key):
        raise ProviderUnavailableError(
            f"Malformed API key format for {provider_name} (must be 16-256 safe ASCII token chars without whitespace)"
        )
    return key


def run_subprocess_bounded(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: str | pathlib.Path | None = None,
    input_text: str | None = None,
    timeout: float = 120.0,
) -> tuple[int, str, str]:
    """Run subprocess in its own session and kill the entire process group on timeout or when Forge is stopped."""
    import signal
    import subprocess

    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(input=input_text, timeout=timeout)
        return proc.returncode, out, err
    except BaseException as exc:  # Also Ctrl+C and SIGTERM: in its own session, the program would go on alone.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.communicate()
        if isinstance(exc, subprocess.TimeoutExpired):
            raise ProviderUnavailableError(f"Subprocess timed out after {timeout:.0f}s: {cmd[0]}") from None
        raise


def validate_destination_path(
    target: pathlib.Path,
    project_root: pathlib.Path | None = None,
) -> pathlib.Path:
    """Validate unresolved destination path + parent chain against symlinks, escapes, and protected suffixes."""
    name = target.name
    if not name or name in (".", ".."):
        raise AssetValidationError(f"Invalid asset destination filename: {target}")
    if any(name.endswith(sfx) for sfx in PROTECTED_DEST_SUFFIXES):
        raise AssetValidationError(f"Refusing to target protected file suffix: {target}")
    if target.is_symlink():
        raise AssetValidationError(f"Refusing to write over symlink destination: {target}")

    if project_root is not None:
        if project_root.is_symlink():
            raise AssetValidationError(f"Refusing symlink project_root: {project_root}")
        root_res = project_root.resolve()
        # Walk every component from project_root down to target (unresolved) to reject symlink hops.
        abs_unres = pathlib.Path(os.path.abspath(str(target)))
        try:
            rel_unres = abs_unres.relative_to(root_res)
        except ValueError:
            # Also try unresolved root if project_root itself contains an OS symlink like /var -> /private/var.
            try:
                rel_unres = abs_unres.relative_to(pathlib.Path(os.path.abspath(str(project_root))))
            except ValueError as exc:
                raise AssetValidationError(f"Destination {target} escapes project_root {project_root}") from exc
        cur = root_res
        for part in rel_unres.parts:
            if part in (".godot", ".git"):
                raise AssetValidationError(f"Refusing to write inside protected {part} directory: {target}")
            cur = cur / part
            if cur.is_symlink():
                raise AssetValidationError(f"Symlink component rejected in destination path: {cur}")
        resolved = target.resolve()
        try:
            resolved.relative_to(root_res)
        except ValueError as exc:
            raise AssetValidationError(f"Resolved destination {resolved} escapes project_root {root_res}") from exc
        return resolved

    # Even without project_root, reject .godot/.git segments and symlinks along the path!
    abs_unres = pathlib.Path(os.path.abspath(str(target)))
    cur = pathlib.Path(abs_unres.anchor or "/")
    for part in abs_unres.parts[1:]:
        if part in (".godot", ".git"):
            raise AssetValidationError(f"Refusing to write inside protected {part} directory: {target}")
        cur = cur / part
        if cur.is_symlink():
            raise AssetValidationError(f"Symlink component rejected in destination path: {cur}")
    return abs_unres


@contextmanager
def asset_lock(target: pathlib.Path, project_root: pathlib.Path | None = None) -> Iterator[None]:
    """Acquire an exclusive interprocess flock keyed on canonical resolved target path.

    Rooted and rootless writers targeting the same canonical file ALWAYS acquire the exact same lock.
    """
    canon = os.path.realpath(os.path.abspath(str(target)))
    uid = os.getuid() if hasattr(os, "getuid") else 0
    lock_dir = pathlib.Path(tempfile.gettempdir()) / f"flintwake-forge-locks-{uid}"
    lock_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(lock_dir, 0o700)
    except OSError:
        pass
    key = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:32]
    lock_file = lock_dir / f"{key}.lock"
    fh = lock_file.open("a")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def atomic_write_bytes(
    target: pathlib.Path,
    data: bytes,
    *,
    project_root: pathlib.Path | None = None,
    mode: int = 0o644,
) -> pathlib.Path:
    """Validate destination path and atomically write bytes with fsync + dir fsync."""
    dest = validate_destination_path(target, project_root=project_root)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_fw_", suffix=dest.suffix, dir=str(dest.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
        fsync_dir(dest.parent)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return dest


@dataclass(frozen=True)
class ValidationFinding:
    """Structured deterministic asset validation finding."""

    code: str
    severity: str  # "error" | "warning" | "info"
    observed: Any
    expected: Any
    location: str = ""
    suggested_fix: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ValidationReport:
    """Result of validating an asset against its technical contract."""

    asset_path: str
    asset_kind: str
    ok: bool
    metrics: dict[str, Any] = field(default_factory=dict)
    findings: list[ValidationFinding] = field(default_factory=list)
    contract: dict[str, Any] = field(default_factory=dict)

    @property
    def error_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "warning")

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_path": self.asset_path,
            "asset_kind": self.asset_kind,
            "ok": self.ok,
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "metrics": dict(self.metrics),
            "contract": dict(self.contract),
            "findings": [f.to_dict() for f in self.findings],
        }


def _usd_to_micros(amount: float, label: str) -> int:
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        raise ValueError(f"{label} must be a finite number, got {amount!r}")
    val = float(amount)
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"{label} must be finite and >= 0, got {amount!r}")
    return int(round(val * 1_000_000))


def _micros_to_usd(micros: int) -> float:
    return round(micros / 1_000_000.0, 6)


@dataclass(frozen=True)
class BudgetConfig:
    """Spend and network guardrail paired with every paid/external Forge adapter."""

    max_usd: float = 0.0
    max_requests: int = 0
    allow_paid_api: bool = False
    allow_subscription_cli: bool = False
    allow_external_cli: bool = False
    offline_only: bool = True
    ledger_path: str | None = None
    external_cap_note: str = "Pair with hard AI Studio / provider billing cap."

    def __post_init__(self) -> None:
        _usd_to_micros(self.max_usd, "BudgetConfig.max_usd")
        if isinstance(self.max_requests, bool) or not isinstance(self.max_requests, int) or self.max_requests < 0:
            raise ValueError(f"BudgetConfig.max_requests must be a non-negative int, got {self.max_requests!r}")


@dataclass(frozen=True)
class BudgetReservation:
    """Immutable receipt for an upfront spend reservation tracked inside `BudgetLedger`."""

    reservation_id: str
    provider: str
    operation: str
    reserved_usd: float


class BudgetLedger:
    """Durable, cross-process `flock`-synchronized microdollar spend & reservation ledger.

    - Persists open reservations on disk so crashes/restarts never lose held spend.
    - Fails closed (`BudgetExceededError`) if a persisted ledger file is corrupt.
    - Uses exact integer microdollars and rejects non-finite (`NaN`/`Inf`) amounts.
    """

    def __init__(self, config: BudgetConfig) -> None:
        self.config = config
        self._max_micros = _usd_to_micros(config.max_usd, "BudgetConfig.max_usd")
        self._lock = threading.Lock()
        self._spent_micros: int = 0
        self._requests_used: int = 0
        self._open_reservations: dict[str, dict[str, Any]] = {}
        self._entries: list[dict[str, Any]] = []
        if config.ledger_path:
            with self._file_lock():
                self._load_locked(pathlib.Path(config.ledger_path))

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        if not self.config.ledger_path:
            yield
            return
        lp = pathlib.Path(self.config.ledger_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        lock_path = lp.with_name(f".{lp.name}.lock")
        fh = lock_path.open("a")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()

    def _load_locked(self, path: pathlib.Path) -> None:
        if not path.exists():
            return
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("ledger root is not a JSON object")
            if data.get("schema") != "flintwake.budget.v2":
                raise ValueError(f"unsupported or missing ledger schema: {data.get('schema')!r}")
            raw_spent = data["spent_micros"]
            raw_reqs = data["requests_used"]
            if "open_reservations" not in data or "reserved_micros" not in data:
                raise ValueError("missing mandatory open_reservations or reserved_micros fields")
            if isinstance(raw_spent, bool) or not isinstance(raw_spent, int):
                raise ValueError(f"spent_micros must be strict int, got {raw_spent!r}")
            if isinstance(raw_reqs, bool) or not isinstance(raw_reqs, int):
                raise ValueError(f"requests_used must be strict int, got {raw_reqs!r}")
            spent = raw_spent
            reqs = raw_reqs
            open_res = data["open_reservations"]
            if spent < 0 or reqs < 0 or not isinstance(open_res, dict):
                raise ValueError("invalid ledger numeric fields")
            validated_open: dict[str, dict[str, Any]] = {}
            for rid, rinfo in open_res.items():
                if not isinstance(rinfo, dict):
                    raise ValueError(f"corrupt reservation entry {rid!r}")
                raw_rm = rinfo["reserved_micros"]
                if isinstance(raw_rm, bool) or not isinstance(raw_rm, int) or raw_rm < 0:
                    raise ValueError(f"invalid reservation micros in {rid!r}: {raw_rm!r}")
                validated_open[str(rid)] = {
                    "provider": str(rinfo["provider"]),
                    "operation": str(rinfo["operation"]),
                    "reserved_micros": raw_rm,
                    "created_utc": str(rinfo.get("created_utc", "")),
                }
            sum_open = sum(int(r["reserved_micros"]) for r in validated_open.values())
            raw_res_m = data["reserved_micros"]
            if isinstance(raw_res_m, bool) or not isinstance(raw_res_m, int) or raw_res_m != sum_open:
                raise ValueError(f"reserved_micros ({raw_res_m!r}) disagrees with open_reservations sum ({sum_open})")
            entries = data.get("entries", [])
            if not isinstance(entries, list):
                raise ValueError("entries is not a list")
        except Exception as exc:
            raise BudgetExceededError(
                f"Corrupt budget ledger at {path} (fail-closed — refuse new spend): {exc}"
            ) from exc

        self._spent_micros = spent
        self._requests_used = reqs
        self._open_reservations = validated_open
        self._entries = entries[-200:]

    def _persist_locked(self) -> None:
        if not self.config.ledger_path:
            return
        target = pathlib.Path(self.config.ledger_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "flintwake.budget.v2",
            "spent_micros": self._spent_micros,
            "reserved_micros": self._reserved_micros_locked(),
            "spent_usd": _micros_to_usd(self._spent_micros),
            "reserved_usd": _micros_to_usd(self._reserved_micros_locked()),
            "requests_used": self._requests_used,
            "max_micros": self._max_micros,
            "max_requests": self.config.max_requests,
            "open_reservations": self._open_reservations,
            "entries": self._entries[-200:],
        }
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.tmp.", dir=str(target.parent))
        tmp_path = pathlib.Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            fsync_dir(target.parent)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def _reserved_micros_locked(self) -> int:
        return sum(int(r["reserved_micros"]) for r in self._open_reservations.values())

    @property
    def spent_usd(self) -> float:
        with self._lock, self._file_lock():
            if self.config.ledger_path:
                self._load_locked(pathlib.Path(self.config.ledger_path))
            return _micros_to_usd(self._spent_micros)

    @property
    def reserved_usd(self) -> float:
        with self._lock, self._file_lock():
            if self.config.ledger_path:
                self._load_locked(pathlib.Path(self.config.ledger_path))
            return _micros_to_usd(self._reserved_micros_locked())

    @property
    def requests_used(self) -> int:
        with self._lock, self._file_lock():
            if self.config.ledger_path:
                self._load_locked(pathlib.Path(self.config.ledger_path))
            return self._requests_used

    @property
    def remaining_usd(self) -> float:
        with self._lock, self._file_lock():
            if self.config.ledger_path:
                self._load_locked(pathlib.Path(self.config.ledger_path))
            rem = max(0, self._max_micros - self._spent_micros - self._reserved_micros_locked())
            return _micros_to_usd(rem)

    def reserve(
        self,
        provider: str,
        operation: str,
        estimated_max_usd: float,
        *,
        is_paid_api: bool = True,
        is_subscription_cli: bool = False,
        is_external_cli: bool = False,
    ) -> BudgetReservation:
        """Atomically reserve spend before invoking an external/paid provider."""
        est_micros = _usd_to_micros(estimated_max_usd, "estimated_max_usd")
        if is_paid_api and est_micros <= 0:
            raise ValueError("Paid API reservation requires estimated_max_usd > 0")
        if self.config.offline_only or is_offline_env():
            raise OfflineOnlyError(
                f"Blocked external call {provider}.{operation}: offline_only mode is active"
            )
        if is_paid_api and not self.config.allow_paid_api:
            raise BudgetExceededError(
                f"Blocked paid API call {provider}.{operation}: BudgetConfig.allow_paid_api is False"
            )
        if is_subscription_cli and not self.config.allow_subscription_cli:
            raise BudgetExceededError(
                f"Blocked subscription CLI call {provider}.{operation}: "
                "BudgetConfig.allow_subscription_cli is False"
            )
        if is_external_cli and not self.config.allow_external_cli:
            raise BudgetExceededError(
                f"Blocked external CLI worker {provider}.{operation}: "
                "BudgetConfig.allow_external_cli is False"
            )

        with self._lock, self._file_lock():
            if self.config.ledger_path:
                self._load_locked(pathlib.Path(self.config.ledger_path))
            if self.config.max_requests > 0 and (self._requests_used + 1) > self.config.max_requests:
                raise BudgetExceededError(
                    f"Request cap exceeded for {provider}.{operation}: "
                    f"{self._requests_used}/{self.config.max_requests}"
                )
            held_micros = est_micros if is_paid_api else 0
            cur_reserved = self._reserved_micros_locked()
            if is_paid_api and (self._spent_micros + cur_reserved + held_micros) > self._max_micros:
                raise BudgetExceededError(
                    f"USD spend cap exceeded for {provider}.{operation}: "
                    f"spent={_micros_to_usd(self._spent_micros):.4f} + "
                    f"reserved={_micros_to_usd(cur_reserved):.4f} + "
                    f"est={_micros_to_usd(held_micros):.4f} > max={_micros_to_usd(self._max_micros):.4f}"
                )

            rid = f"res-{uuid.uuid4().hex[:16]}"
            prev_reqs = self._requests_used
            prev_entries_len = len(self._entries)
            self._open_reservations[rid] = {
                "provider": provider,
                "operation": operation,
                "reserved_micros": held_micros,
                "created_utc": utc_now_iso(),
            }
            self._requests_used += 1
            self._entries.append(
                {
                    "id": rid,
                    "ts": utc_now_iso(),
                    "event": "reserve",
                    "provider": provider,
                    "operation": operation,
                    "reserved_micros": held_micros,
                }
            )
            try:
                self._persist_locked()
            except BaseException:
                self._open_reservations.pop(rid, None)
                self._requests_used = prev_reqs
                del self._entries[prev_entries_len:]
                raise
            return BudgetReservation(
                reservation_id=rid,
                provider=provider,
                operation=operation,
                reserved_usd=_micros_to_usd(held_micros),
            )

    def reconcile(
        self,
        reservation: BudgetReservation,
        actual_usd: float | None = None,
        *,
        failed: bool = False,
        uncertain: bool = False,
    ) -> None:
        """Finalize an active reservation.

        When `uncertain=True` (e.g., timeout or parse error after network dispatch), retains
        the reserved upper bound as charged/held spend rather than refunding to $0.
        """
        actual_micros = None if actual_usd is None else _usd_to_micros(actual_usd, "actual_usd")
        with self._lock, self._file_lock():
            if self.config.ledger_path:
                self._load_locked(pathlib.Path(self.config.ledger_path))
            entry = self._open_reservations.get(reservation.reservation_id)
            if entry is None:
                return
            reserved_micros = int(entry["reserved_micros"])
            if uncertain:
                charged = reserved_micros if actual_micros is None else max(reserved_micros, actual_micros)
                event = "reconcile_uncertain"
            elif failed:
                charged = 0 if actual_micros is None else actual_micros
                event = "reconcile_failed"
            else:
                charged = reserved_micros if actual_micros is None else actual_micros
                event = "reconcile"

            prev_spent = self._spent_micros
            prev_entries_len = len(self._entries)
            self._open_reservations.pop(reservation.reservation_id)
            self._spent_micros += charged
            self._entries.append(
                {
                    "id": reservation.reservation_id,
                    "ts": utc_now_iso(),
                    "event": event,
                    "provider": entry["provider"],
                    "operation": entry["operation"],
                    "actual_micros": charged,
                }
            )
            try:
                self._persist_locked()
            except BaseException:
                self._open_reservations[reservation.reservation_id] = entry
                self._spent_micros = prev_spent
                del self._entries[prev_entries_len:]
                raise


@dataclass
class ProviderResult:
    """Standard return object from any VisualProvider or AudioProvider operation."""

    asset_path: pathlib.Path
    provenance_path: pathlib.Path
    asset_id: str
    revision: str
    sha256: str
    asset_kind: str
    provider: str
    model: str
    tier: int
    license: str
    dims: dict[str, Any]
    validation: ValidationReport
    reused_from_memory: bool = False
    dry_run: bool = False
    command_preview: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_path": str(self.asset_path),
            "provenance_path": str(self.provenance_path),
            "asset_id": self.asset_id,
            "revision": self.revision,
            "sha256": self.sha256,
            "asset_kind": self.asset_kind,
            "provider": self.provider,
            "model": self.model,
            "tier": self.tier,
            "license": self.license,
            "dims": dict(self.dims),
            "validation": self.validation.to_dict(),
            "reused_from_memory": self.reused_from_memory,
            "dry_run": self.dry_run,
            "command_preview": sanitize_structured(list(self.command_preview)) if self.command_preview else None,
        }
