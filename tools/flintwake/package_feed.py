"""Read a single Flintwake package set. Never guess between two C# builds."""
from __future__ import annotations

import filecmp
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET
import zipfile

PACKAGES = ("Godot.NET.Sdk", "Godot.SourceGenerators", "GodotSharp", "GodotSharpEditor")
VERSION = re.compile(r"\d+\.\d+\.\d+\.\d+-flintwake\.\d+(?:[.-][a-zA-Z0-9]+)*")


def feed_version(feed: Path) -> str:
    if not feed.is_dir():
        raise FileNotFoundError(f"Missing Flintwake package directory {feed}")
    versions = set()
    for name in PACKAGES:
        matches = list(feed.glob(f"{name}.*.nupkg"))
        if len(matches) != 1:
            raise ValueError(f"Expected one {name} package in {feed}, found {len(matches)}")
        path = matches[0]
        version = path.name.removeprefix(name + ".").removesuffix(".nupkg")
        if not VERSION.fullmatch(version):
            raise ValueError(f"Expected a Flintwake package version in {path}")
        try:
            with zipfile.ZipFile(path) as package:
                spec = ET.fromstring(package.read(f"{name}.nuspec"))
        except (KeyError, zipfile.BadZipFile, ET.ParseError) as exc:
            raise ValueError(f"Cannot read the package metadata in {path}") from exc
        if spec.findtext("./{*}metadata/{*}id") != name or spec.findtext("./{*}metadata/{*}version") != version:
            raise ValueError(f"Package metadata and filename disagree in {path}")
        versions.add(version)
    if len(versions) != 1:
        raise ValueError(f"Mixed Flintwake package versions in {feed} ({', '.join(sorted(versions))})")
    return versions.pop()


def check_editor_feed(editor: Path, feed: Path, version: str) -> None:
    if not editor.is_file():
        raise FileNotFoundError(f"Missing Flintwake editor {editor}")
    embedded = editor.resolve().parent / "GodotSharp/Tools/nupkgs"
    if embedded.resolve() == feed.resolve():
        return
    if not embedded.is_dir():
        raise FileNotFoundError(f"Cannot verify the packages beside {editor}. Missing {embedded}")
    files = [f"{name}.{version}.nupkg" for name in PACKAGES]
    if feed_version(embedded) != version or any(not filecmp.cmp(embedded / file, feed / file, shallow=False) for file in files):
        raise ValueError(f"The editor {editor} and the selected package directory {feed} come from different builds")


if __name__ == "__main__":
    print(feed_version(Path(sys.argv[1])))
