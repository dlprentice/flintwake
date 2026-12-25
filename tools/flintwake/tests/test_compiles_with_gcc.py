"""Flintwake is built with clang, but whoever builds from source may use GCC, also MinGW for Windows.

GCC refuses `static inline SafeNumeric<uint32_t> name;` inside a class, clang accepts it. Every such line of the engine
is compiled here alone, which takes a second instead of the hours of a whole build.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
MEMBER = re.compile(r"^\s*static inline (Safe(?:Numeric<\w+>|Flag|RefCount) \w+[^;]*;)", re.M)


@pytest.mark.skipif(shutil.which("g++") is None, reason="needs g++")
def test_static_safe_numbers_compile_with_gcc(tmp_path):
    found = []
    for folder in ("core", "servers", "scene", "drivers", "modules", "editor", "platform"):
        for path in (ROOT / folder).rglob("*.h"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if "static inline Safe" in text:
                found += [(path.relative_to(ROOT), line) for line in MEMBER.findall(text)]
    assert found, "the search no longer finds the counter of unfinished shaders"
    source = tmp_path / "members.cpp"
    source.write_text(
        '#include "core/templates/safe_refcount.h"\n'
        + "".join(f"struct Class{i} {{ static inline {line} }}; // {path}\n" for i, (path, line) in enumerate(found))
    )
    result = subprocess.run(
        ["g++", "-std=gnu++17", "-fsyntax-only", "-I", str(ROOT), "-I", str(ROOT / "platform/linuxbsd"), str(source)],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
