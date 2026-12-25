#!/usr/bin/env python3
"""Check that a game really uses one Flintwake release, and nothing older.

    check_game.py [--release FOLDER] PATH...

PATH is an exported Linux game or a project folder (one with a project.godot). Prints PASS or FAIL for each and exits 1 if
any failed. FOLDER is the release to compare with. The default is the folder this script is in.

An export is made of two parts from different places: the program comes from the export template, and GodotSharp.dll comes
from the C# package that the project pins. Playing from the editor uses neither, so it can't show an old pin.

In a project, an old version number and a path to another engine folder both fail. Old numbers in .md files are only listed,
because a page may describe the past.
"""
from __future__ import annotations

import argparse
import hashlib
import mmap
import os
import pathlib
import re
import struct
import sys
import xml.etree.ElementTree as ET
import zipfile

PIN = re.compile(r"4\.8\.0(?:\.\d+)?-(?:flintwake|fleet)[\w.+-]*|Godot\.NET\.Sdk/[\w.+-]+")
# A version given to a Godot package by its name, which may be a stock number that PIN doesn't know. Project XML is parsed instead.
PACKAGE = re.compile(r"GodotSharp(?:Editor)?|Godot\.SourceGenerators|Godot\.NET\.Sdk")
NAMED = re.compile(rf"""\b({PACKAGE.pattern})["']\s*(?::|(?:Version(?:Override)?\s*=))\s*["']\[?(\d[\w.+-]*)""")
# A path to a folder called flintwake, also when Python code joins it from parts. The engine has folders of that name inside
# itself, tools/flintwake and docs/flintwake, which don't count.
ENGINE = re.compile(r"""(?:[^\s"'`=:;,()<>]*(?<!tools)(?<!docs)/|(?<!tools["'] )/\s*["'])flintwake(?![\w.-])[^\s"'`;,()<>}]*""")
SKIPPED = {".git", ".godot", ".worktrees", "bin", "obj", "local-data", "node_modules"}
CODE = {".csproj", ".props", ".targets", ".sh", ".py", ".json", ".config", ".cfg", ".yml", ".toml"}


def sha256(path: pathlib.Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def matches_embedded(program: pathlib.Path, template: pathlib.Path) -> bool:
    """Linux x86-64 export changes two ELF fields and appends the game. Compare all engine bytes."""
    size = template.stat().st_size
    length = program.stat().st_size
    if size < 64 or length < size + 16:
        return False
    with template.open("rb") as src, program.open("rb") as dst, \
            mmap.mmap(src.fileno(), 0, access=mmap.ACCESS_READ) as elf, \
            mmap.mmap(dst.fileno(), 0, access=mmap.ACCESS_READ) as game:
        # Read only the verified template's section table. See LinuxBSD::fixup_embedded_pck.
        if elf[:6] != b"\x7fELF\x02\x01":
            return False
        table, = struct.unpack_from("<Q", elf, 40)
        stride, count, strings = struct.unpack_from("<HHH", elf, 58)
        if stride != 64 or strings >= count or table + stride * count > size:
            return False
        names, nbytes = struct.unpack_from("<QQ", elf, table + stride * strings + 24)
        if names + nbytes > size:
            return False
        for section in range(table, table + stride * count, stride):
            name, = struct.unpack_from("<I", elf, section)
            if name + 4 <= nbytes and elf[names + name:names + name + 4] == b"pck\0":
                patch = section + 24
                break
        else:
            return False
        if struct.unpack_from("<QQ", game, patch) != (size, length - size):
            return False
        start = (size + 7) & ~7
        if game[size:start] != bytes(start - size) or game[start:start + 4] != b"GDPC":
            return False
        if struct.unpack_from("<Q4s", game, length - 12) != (length - start - 12, b"GDPC"):
            return False
        # A profile template alone can exceed 700 MB. Never read the whole game into memory.
        for begin, end in ((0, patch), (patch + 16, size)):
            for offset in range(begin, end, 1024 * 1024):
                stop = min(offset + 1024 * 1024, end)
                if elf[offset:stop] != game[offset:stop]:
                    return False
    return True


def pins_build(project: ET.Element, version: str) -> bool:
    """Only a real SDK or package reference counts. Do not run MSBuild to read a project."""
    sdk = f"Godot.NET.Sdk/{version}"
    if sdk in (part.strip() for part in project.get("Sdk", "").split(";")):
        return True
    for node in project.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "Sdk" and node.get("Name") == "Godot.NET.Sdk" and node.get("Version") == version:
            return True
        if tag == "PackageReference" and node.get("Include") == "GodotSharp" and node.get("Version") == version:
            return True
    return False


def versions_given(project: ET.Element):
    """(package, version) for each version that project XML gives a Godot package, as an attribute or an element of its own."""
    for node in project.iter():
        name = node.get("Include") or node.get("Update") or node.get("Name") or node.get("Sdk") or ""
        if PACKAGE.fullmatch(name):
            children = [child.text for child in node if child.tag.rsplit("}", 1)[-1] in ("Version", "VersionOverride")]
            for text in (node.get("Version"), node.get("VersionOverride"), *children):
                if number := re.match(r"\[?(\d[\w.+-]*)", (text or "").strip()):
                    yield name, number[1]


class Release:
    def __init__(self, folder: pathlib.Path) -> None:
        self.folder = folder
        packages = list((folder / "local-data/nupkgs").glob("GodotSharp.[0-9]*.nupkg"))
        if len(packages) != 1:
            raise SystemExit(f"{folder} should hold exactly one GodotSharp package, found {len(packages)}")
        self.version = packages[0].name.removeprefix("GodotSharp.").removesuffix(".nupkg")
        verified = {}
        for line in (folder / "SHA256SUMS").read_text().splitlines():
            expected, name = line.split(maxsplit=1)
            path = folder / name
            if not path.is_file() or sha256(path) != expected:
                raise SystemExit(f"{folder / name} differs from SHA256SUMS. Don't use this copy.")
            verified[path] = expected
        programs = [p for p in (folder / "bin").glob("*template_release*") if p.is_file()]
        for path in [*programs, packages[0], folder / "COMMIT"]:
            if path not in verified:
                raise SystemExit(f"{path} isn't listed in SHA256SUMS. Don't use this copy.")
        with zipfile.ZipFile(packages[0]) as package:
            self.bindings = {hashlib.sha256(package.read(n)).hexdigest() for n in package.namelist() if n.endswith("/GodotSharp.dll")}
        self.templates = {p: verified[p] for p in programs}

    def check_export(self, folder: pathlib.Path) -> list[str]:
        faults = []
        bindings = list(folder.rglob("GodotSharp.dll"))
        if not bindings:
            faults.append("there is no GodotSharp.dll, so this isn't a complete C# export")
        for path in bindings:
            if sha256(path) not in self.bindings:
                faults.append(f"{path.relative_to(folder)} is not from the {self.version} package: check the project's pins")
        # The data folder is named after the program: data_Name_linuxbsd_x86_64 beside Name.x86_64.
        programs = [p for p in folder.rglob("*.x86_64") if p.is_file()] + [p for p in folder.rglob("*.exe") if p.name != "createdump.exe"]
        if not programs:
            faults.append("there is no program (*.x86_64)")
        for path in programs:
            size = path.stat().st_size
            if any(size == p.stat().st_size and sha256(path) == digest for p, digest in self.templates.items()):
                continue
            name = path.relative_to(folder)
            if any(matches_embedded(path, p) for p in self.templates):
                print(f"  note: {name} has a verified engine with an embedded .pck")
            else:
                faults.append(f"{name} was not exported with this release's template")
        return faults

    def check_project(self, folder: pathlib.Path) -> list[str]:
        faults = []
        pinned = False
        for root, dirs, files in os.walk(folder):
            dirs[:] = sorted(set(dirs) - SKIPPED)
            for path in (pathlib.Path(root, name) for name in sorted(files)):
                page = path.suffix.lower() == ".md"
                if not page and path.suffix.lower() not in CODE:
                    continue
                source = path.read_text(encoding="utf-8", errors="replace")
                xml = path.suffix.lower() in (".csproj", ".props", ".targets")
                if xml:
                    try:
                        tree = ET.fromstring(path.read_bytes())
                    except ET.ParseError as error:
                        faults.append(f"{path.relative_to(folder)}: cannot read project XML ({error})")
                    else:
                        pinned |= path.suffix.lower() == ".csproj" and pins_build(tree, self.version)
                        faults += [f"{path.relative_to(folder)} still says {name} {number}" for name, number in versions_given(tree)
                                   if number != self.version and not PIN.search(number)]
                    source = re.sub(r"<!--.*?-->", lambda m: "\n" * m[0].count("\n"), source, flags=re.DOTALL)
                for number, line in enumerate(source.splitlines(), 1):
                    where = f"{path.relative_to(folder)}:{number}"
                    named = [] if xml else NAMED.findall(line)
                    for pin in PIN.findall(line) + [f"{name} {number}" for name, number in named if number != self.version and not PIN.search(number)]:
                        if pin.removeprefix("Godot.NET.Sdk/") == self.version:
                            continue
                        elif page:
                            print(f"  note: {where} mentions {pin}")
                        else:
                            faults.append(f"{where} still says {pin}")
                    for engine in [] if page else ENGINE.findall(line):
                        if f"flintwake/release/{self.version}" not in engine and "github.com/" not in engine:
                            faults.append(f"{where} names another engine folder: {engine}")
        if not pinned:
            faults.append(f"no .csproj pins {self.version}")
        return faults

    def check_caches(self, project: pathlib.Path) -> list[str]:
        """A cached package with this version but other contents would be used without a word."""
        faults = []
        homes = [project / "local-data/nuget-packages", pathlib.Path(os.environ.get("NUGET_PACKAGES", "~/.nuget/packages")).expanduser()]
        for path in (p for home in homes for p in (home / "godotsharp" / self.version).glob("lib/*/GodotSharp.dll")):
            if sha256(path) not in self.bindings:
                faults.append(f"{path} is another build with the same number: remove that folder")
        return faults


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--release", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parent)
    parser.add_argument("path", type=pathlib.Path, nargs="+")
    args = parser.parse_args()
    release = Release(args.release.resolve())
    failed = False
    for path in args.path:
        if not path.is_dir():
            faults = ["there is no such folder"]
        elif (path / "project.godot").is_file():
            faults = release.check_project(path) + release.check_caches(path)
        else:
            faults = release.check_export(path)
        print(f"{'FAIL' if faults else 'PASS'} {path} ({release.version})")
        for fault in faults:
            print(f"  {fault}")
        failed = failed or bool(faults)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
