#!/usr/bin/env python3
"""Flintwake Engine Phase 0 hygiene, MIT clean-room allowlist, and upstream rebase dry-run."""
from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import re
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

BASE_TAG = "upstream-4.8-stable"
MAX_MCP_TOOLS = 23
MAX_MCP_SCHEMA_TOKENS = 3000

DOC_LINE_CAPS = {
    "AGENTS.md": 75,
    "docs/flintwake/STATUS.md": 100,
    "docs/flintwake/PLAN.md": 220,
    "docs/flintwake/TECH_RADAR.md": 120,
}

BANNED_EXTENSIONS = {
    ".dll", ".so", ".lib", ".a", ".dylib", ".exe",
    ".onnx", ".safetensors", ".gguf", ".ckpt", ".pt", ".pth",
    ".nupkg", ".snupkg",
}

TIER3_MARKERS = (
    "OpenDLSS-NR",
    "SmartImposter",
    "HY-Motion-1.0",
    "CUBVH",
    "sl.interposer",
    "nvngx",
    "libipp",
    "ffx_fsr4",
    "libxess",
    "rtxdi",
    "rtxgi",
    "rtxntc",
)

COPYLEFT_RE = re.compile(
    r"GNU\s+(?:(?:Affero|Lesser|Library)\s+)?(?:General\s+Public|Affero)\s+License|"
    r"SPDX-License-Identifier\s*:\s*[^\n]*?\b(?:A|L)?GPL(?:-\d|\+|v\d|\b)|"
    r"^[ \t]*(?://|/\*+|\*|#|<!--|;)[ \t]*(?:Licensed\s+under\s+(?:the\s+)?|License\s*:\s*)?"
    r"(?:AGPL|LGPL|GPL)(?:[ \t]*v[23]|-[23](?:\.\d)?(?:-only|-or-later|\+)?)\b|"
    r"\bLicensed\s+(?:under|pursuant\s+to)\s+(?:the\s+)?(?:AGPL|LGPL|GPL)(?:[ \t]*v[23]|-[23](?:\.\d)?(?:-only|-or-later|\+)?)\b",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)


def run_git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(ROOT), *args],
        text=True,
        capture_output=True,
        check=check,
    )


def check_version_py(errors: list[str]) -> None:
    text = (ROOT / "version.py").read_text()
    if 'short_name = "godot"' not in text:
        errors.append('version.py: short_name must stay "godot" during Phases 0-1')
    if 'status = "stable"' not in text:
        errors.append('version.py: status must stay "stable" during Phases 0-1')


def check_doc_caps(errors: list[str]) -> None:
    for rel, cap in DOC_LINE_CAPS.items():
        path = ROOT / rel
        if not path.is_file():
            errors.append(f"missing living doc: {rel}")
            continue
        lines = len(path.read_text().splitlines())
        if lines > cap:
            errors.append(f"living doc over cap: {rel} has {lines} lines (cap {cap})")


REQUIRED_STEAM_AUDIO_NOTICES = (
    "LICENSE.steam-audio",
    "LICENSE.godot-steam-audio",
    "LICENSE.godot-cpp",
    "LICENSE.libmysofa",
    "LICENSE.libmysofa-kdtree",
    "LICENSE.libmysofa-speex-resampler",
    "LICENSE.pffft",
    "LICENSE.flatbuffers",
    "THIRDPARTY.steam-audio.md",
    "NOTICE",
)

REQUIRED_NOTICE_TERMS = (
    ("Valve Steam Audio", ("valvesoftware/steam-audio", "steam audio")),
    ("godot-steam-audio", ("godot-steam-audio",)),
    ("godot-cpp", ("godot-cpp",)),
    ("libmysofa", ("libmysofa",)),
    ("libmysofa kdtree (kdtree.c)", ("kdtree.c",)),
    ("libmysofa kdtree author (John Tsiombikas)", ("john tsiombikas",)),
    ("libmysofa speex_resampler (speex_resampler.c)", ("speex_resampler.c",)),
    ("libmysofa speex_resampler author (Jean-Marc Valin)", ("jean-marc valin",)),
    ("PFFFT", ("pffft",)),
    ("FFTPACK", ("fftpack",)),
    ("FlatBuffers", ("flatbuffers",)),
    ("CIPIC HRTF", ("cipic",)),
    ("Google Spherical Harmonics", ("spherical harmonics",)),
    ("array_math.cpp modification notice", ("array_math.cpp",)),
    ("no-Embree modification notice", ("ipl_scenetype_default",)),
)

LICENSE_FILENAMES_LOWER = frozenset({"license", "license.txt", "license.md", "copying", "notice"})


def _read_head_blob_text(rel: str) -> tuple[str | None, str | None]:
    """Read committed file bytes from HEAD (never untracked working tree) with errors='replace'."""
    r = subprocess.run(
        ["git", "-C", str(ROOT), "-c", "core.quotepath=false", "show", f"HEAD:{rel}"],
        capture_output=True,
        check=False,
    )
    if r.returncode != 0:
        return None, f"git show HEAD:{rel} failed (rc={r.returncode}): {r.stderr.decode('utf-8', errors='replace').strip()}"
    return r.stdout.decode("utf-8", errors="replace"), None


def _check_added_lines_for_copyleft(
    old_rel: str | None,
    new_rel: str,
    base_ref: str = BASE_TAG,
) -> tuple[str | None, str | None]:
    """Scan added lines (including multi-line wrapped hunk context) in a modified/renamed file.

    Returns ``(matched_phrase, error_message)``. Fails closed if ``git diff`` exits non-zero.
    """
    paths = [old_rel, new_rel] if (old_rel is not None and old_rel != new_rel) else [new_rel]
    r = subprocess.run(
        [
            "git", "-C", str(ROOT),
            "-c", "core.quotepath=false",
            "--literal-pathspecs",
            "diff", "-U0", "-M", "-a",
            "--no-color", "--no-ext-diff", "--no-textconv",
            f"{base_ref}..HEAD", "--", *paths,
        ],
        capture_output=True,
        check=False,
    )
    if r.returncode != 0:
        return None, f"git diff failed for {new_rel!r} (rc={r.returncode}): {r.stderr.decode('utf-8', errors='replace').strip()}"
    text = r.stdout.decode("utf-8", errors="replace")
    hunk_added: list[str] = []

    def _scan_hunk() -> str | None:
        if not hunk_added:
            return None
        block = re.sub(r"\r\n?", "\n", "\n".join(hunk_added))
        m = COPYLEFT_RE.search(block)
        if m:
            return m.group(0).replace("\n", " ")
        # Also catch comment-prefix-wrapped headers (e.g. `// GNU General\n// Public License`).
        uncommented = re.sub(r"(?m)^[ \t]*(?://|/\*+|\*|#)+[ \t]*", " ", block)
        m2 = COPYLEFT_RE.search(uncommented)
        return m2.group(0).replace("\n", " ") if m2 else None

    in_hunk = False
    for line in text.split("\n"):
        if line.startswith("diff --git "):
            hit = _scan_hunk()
            if hit:
                return hit, None
            hunk_added = []
            in_hunk = False
        elif line.startswith("@@"):
            hit = _scan_hunk()
            if hit:
                return hit, None
            hunk_added = []
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            hunk_added.append(line[1:])
        elif not in_hunk and line.startswith("+++"):
            continue
        else:
            hit = _scan_hunk()
            if hit:
                return hit, None
            hunk_added = []
    return _scan_hunk(), None


def check_cleanroom_diff(errors: list[str], base_ref: str = BASE_TAG) -> None:
    diff_res = subprocess.run(
        [
            "git", "-C", str(ROOT),
            "-c", "core.quotepath=false",
            "--literal-pathspecs",
            "diff", "--name-status", "-z", "-M", "-a",
            "--no-color", "--no-ext-diff", "--no-textconv",
            f"{base_ref}..HEAD",
        ],
        capture_output=True,
        check=False,
    )
    if diff_res.returncode != 0:
        errors.append(
            f"cleanroom git diff failed (rc={diff_res.returncode}): "
            f"{diff_res.stderr.decode('utf-8', errors='replace').strip()}"
        )
        return

    tokens = diff_res.stdout.decode("utf-8", errors="replace").split("\x00")
    entries: list[tuple[str, str | None, str]] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx]
        idx += 1
        if not status:
            continue
        if status.startswith(("R", "C")):
            if idx + 1 >= len(tokens):
                errors.append(f"malformed -z diff record for status {status!r}")
                break
            old_rel, new_rel = tokens[idx], tokens[idx + 1]
            idx += 2
            entries.append((status, old_rel, new_rel))
        else:
            if idx >= len(tokens):
                errors.append(f"malformed -z diff record for status {status!r}")
                break
            rel = tokens[idx]
            idx += 1
            entries.append((status, None, rel))

    tracked_added = []
    added_thirdparty_dirs: set[str] = set()
    for status, old_rel, rel in entries:
        if status.startswith("D"):
            continue
        if pathlib.PurePosixPath(rel).suffix.lower() in BANNED_EXTENSIONS:
            errors.append(f"banned binary/weight/package tracked in fork diff: {rel}")
            continue
        if rel == "tools/flintwake/check_hygiene.py":
            continue
        tier3_exempt = (
            (rel.startswith("docs/flintwake/") and rel.lower().endswith(".md"))
            or rel == "AGENTS.md"
        )
        if not tier3_exempt:
            tracked_added.append(rel)
        if status.startswith(("A", "C", "R")):
            parts = pathlib.PurePosixPath(rel).parts
            if len(parts) >= 2 and parts[0] == "thirdparty":
                added_thirdparty_dirs.add(parts[1])

        body, blob_err = _read_head_blob_text(rel)
        if blob_err is not None or body is None:
            errors.append(blob_err or f"failed reading HEAD blob {rel}")
            continue
        if not tier3_exempt:
            body_lower = body.lower()
            for marker in TIER3_MARKERS:
                if marker.lower() in body_lower:
                    errors.append(f"Tier-3 banned marker {marker!r} found in {rel}")
        if status.startswith(("A", "C", "T")):
            scan_body = re.sub(r"\r\n?", "\n", body)
            m_add = COPYLEFT_RE.search(scan_body)
            if not m_add:
                uncommented = re.sub(r"(?m)^[ \t]*(?://|/\*+|\*|#)+[ \t]*", " ", scan_body)
                m_add = COPYLEFT_RE.search(uncommented)
            if m_add:
                errors.append(f"copyleft license header in newly added file: {rel}")
        elif status.startswith(("M", "R")):
            hit, diff_err = _check_added_lines_for_copyleft(old_rel, rel, base_ref=base_ref)
            if diff_err is not None:
                errors.append(diff_err)
            elif hit:
                errors.append(f"copyleft license header ({hit!r}) added in modified file: {rel}")

    copyright_text = ""
    cp_loaded = False
    if added_thirdparty_dirs:
        cp_blob, cp_err = _read_head_blob_text("COPYRIGHT.txt")
        if cp_err is not None or cp_blob is None:
            errors.append(cp_err or "failed reading HEAD:COPYRIGHT.txt")
        else:
            copyright_text = cp_blob
            cp_loaded = True
    for tp_name in sorted(added_thirdparty_dirs):
        ls_res = subprocess.run(
            ["git", "-C", str(ROOT), "-c", "core.quotepath=false", "ls-tree", "-l", "HEAD", f"thirdparty/{tp_name}/"],
            capture_output=True,
            check=False,
        )
        has_lic = False
        if ls_res.returncode == 0:
            for ln in ls_res.stdout.decode("utf-8", errors="replace").splitlines():
                meta_part, _, path_part = ln.partition("\t")
                cols = meta_part.split()
                if len(cols) >= 4 and cols[0] in ("100644", "100755") and cols[1] == "blob" and cols[3].isdigit() and int(cols[3]) > 0:
                    if pathlib.PurePosixPath(path_part).name.lower() in LICENSE_FILENAMES_LOWER:
                        has_lic = True
                        break
        if not has_lic:
            errors.append(f"thirdparty/{tp_name} missing non-empty LICENSE/COPYING/NOTICE file")
        if cp_loaded and not re.search(rf"(?<![A-Za-z0-9._\-/])thirdparty/{re.escape(tp_name)}(?![A-Za-z0-9._\-])", copyright_text):
            errors.append(f"thirdparty/{tp_name} missing attribution entry in COPYRIGHT.txt")

    print(f"cleanroom: checked {len(tracked_added)} non-doc changed/added files since {base_ref}")


def _locate_steam_audio_addon() -> pathlib.Path | None:
    rel = pathlib.Path("local-data/tier1-addons/godot-steam-audio")
    cand = ROOT / rel
    if cand.is_dir():
        return cand
    common = run_git("rev-parse", "--git-common-dir", check=False)
    if common.returncode == 0 and common.stdout.strip():
        common_path = pathlib.Path(common.stdout.strip())
        if not common_path.is_absolute():
            common_path = (ROOT / common_path).resolve()
        else:
            common_path = common_path.resolve()
        if common_path.name == ".git":
            main_cand = common_path.parent / rel
            if main_cand.is_dir():
                return main_cand
    return None


def check_third_party_notices(errors: list[str], steam_audio_dir: pathlib.Path | None = None) -> None:
    addon_dir = steam_audio_dir if steam_audio_dir is not None else _locate_steam_audio_addon()
    if addon_dir is None:
        print("third-party-notices: godot-steam-audio not staged locally; skipping addon notice check")
        return
    if not addon_dir.is_dir():
        errors.append(f"third-party-notices: expected addon directory missing: {addon_dir}")
        return
    missing = [
        fn for fn in REQUIRED_STEAM_AUDIO_NOTICES
        if not (addon_dir / fn).is_file() or (addon_dir / fn).stat().st_size == 0
    ]
    if missing:
        errors.append(f"godot-steam-audio missing required license/NOTICE files in {addon_dir}: {missing}")
        return
    before = len(errors)
    notice_text = (addon_dir / "NOTICE").read_text(encoding="utf-8", errors="replace").lower()
    for label, alts in REQUIRED_NOTICE_TERMS:
        if not any(term in notice_text for term in alts):
            errors.append(f"godot-steam-audio NOTICE missing attribution entry for {label}")
    if len(errors) == before:
        print(f"third-party-notices: PASS ({len(REQUIRED_STEAM_AUDIO_NOTICES)} notices verified in {addon_dir})")


def check_rebase_dryrun(fetch: bool, target_ref: str, errors: list[str]) -> None:
    if fetch:
        branch = target_ref.removeprefix("upstream/")
        r = run_git("fetch", "upstream", f"refs/heads/{branch}:refs/remotes/upstream/{branch}", check=False)
        if r.returncode != 0:
            errors.append(f"git fetch upstream {branch} failed: {r.stderr.strip()}")
            return
    ref_check = run_git("rev-parse", "--verify", target_ref, check=False)
    if ref_check.returncode != 0:
        print(f"rebase-dryrun: ref {target_ref} not fetched locally; checking against {BASE_TAG}")
        target_ref = BASE_TAG
    merge_res = run_git("merge-tree", "--write-tree", target_ref, "HEAD", check=False)
    if merge_res.returncode != 0:
        errors.append(f"rebase/merge dry-run conflicts against {target_ref}:\n{merge_res.stdout.strip()}")
    else:
        tree_sha = merge_res.stdout.splitlines()[0].strip()
        print(f"rebase-dryrun: CLEAN against {target_ref} (tree {tree_sha[:12]})")


def check_mcp_schema_budget(errors: list[str], require_binary: bool) -> None:
    from tools.flintwake.tests.verification_build import optional_editor

    editor_bin = optional_editor(ROOT)
    if editor_bin is None:
        if require_binary:
            errors.append("mcp-schema: editor binary missing (--require-binary)")
        else:
            print("mcp-schema: editor binary not built yet; skipping live schema budget check")
        return
    env = os.environ.copy()
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    r = subprocess.run([str(editor_bin), "--quiet", "--dump-mcp-schema"], env=env, text=True, capture_output=True, check=False, timeout=30)
    if r.returncode != 0:
        errors.append(f"--dump-mcp-schema failed (rc={r.returncode}): {r.stderr.strip()}")
        return
    raw = r.stdout.strip()
    try:
        data = json.loads(raw)
        tools = data["tools"]
    except Exception as exc:
        errors.append(f"--dump-mcp-schema emitted invalid JSON: {exc}")
        return
    byte_len = len(raw.encode("utf-8"))
    est_tokens = math.ceil(byte_len / 3.5)
    if len(tools) > MAX_MCP_TOOLS:
        errors.append(f"MCP tool count {len(tools)} exceeds hard cap {MAX_MCP_TOOLS}")
    if est_tokens > MAX_MCP_SCHEMA_TOKENS:
        errors.append(f"MCP schema token estimate {est_tokens} ({byte_len} bytes / 3.5) exceeds hard cap {MAX_MCP_SCHEMA_TOKENS}")
    print(f"mcp-schema: {len(tools)}/{MAX_MCP_TOOLS} tools, ~{est_tokens}/{MAX_MCP_SCHEMA_TOKENS} tokens ({byte_len} bytes)")


def check_skills_freshness(errors: list[str], require_binary: bool) -> None:
    from tools.flintwake.tests.verification_build import optional_editor

    before = len(errors)
    skills_dir = ROOT / "docs/flintwake/skills"
    expected_files = ("SKILL.md", "tools_reference.md", "classdb_summary.json")
    for fname in expected_files:
        if not (skills_dir / fname).is_file():
            errors.append(f"missing generated skill file: docs/flintwake/skills/{fname} (run --dump-skills docs/flintwake/skills)")
    editor_bin = optional_editor(ROOT)
    if editor_bin is None:
        if require_binary:
            errors.append("skills-freshness: editor binary missing (--require-binary)")
        else:
            print("skills-freshness: editor binary not built yet; skipping live --dump-skills comparison")
        return
    env = os.environ.copy()
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    with tempfile.TemporaryDirectory(prefix="fw_skills_") as tmp:
        r = subprocess.run([str(editor_bin), "--quiet", "--dump-skills", tmp], cwd=tmp, env=env, text=True, capture_output=True, check=False, timeout=30)
        if r.returncode != 0:
            errors.append(f"--dump-skills failed (rc={r.returncode}): {r.stderr.strip()}")
            return
        tmp_path = pathlib.Path(tmp)
        for fname in expected_files:
            live_file = tmp_path / fname
            tracked_file = skills_dir / fname
            if not live_file.is_file():
                errors.append(f"--dump-skills did not emit {fname}")
                continue
            if tracked_file.is_file() and live_file.read_bytes() != tracked_file.read_bytes():
                errors.append(f"stale skill file docs/flintwake/skills/{fname} (regenerate with --dump-skills docs/flintwake/skills)")
    if len(errors) == before:
        print(f"skills-freshness: MATCH ({len(expected_files)} files identical to live --dump-skills)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="Fetch upstream/4.8 before rebase dry-run")
    parser.add_argument("--ref", default="upstream/4.8", help="Target ref for rebase dry-run")
    parser.add_argument("--require-binary", action="store_true", help="Fail if editor binary is absent")
    args = parser.parse_args()

    errors: list[str] = []
    check_version_py(errors)
    check_doc_caps(errors)
    check_cleanroom_diff(errors)
    check_third_party_notices(errors)
    try:
        check_mcp_schema_budget(errors, args.require_binary)
        check_skills_freshness(errors, args.require_binary)
    except RuntimeError as error:
        errors.append(str(error))
    check_rebase_dryrun(args.fetch, args.ref, errors)

    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1
    print("HYGIENE_ALL_PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
