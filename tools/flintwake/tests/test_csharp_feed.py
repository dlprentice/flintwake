"""The C# suites must test the selected editor with its own packages."""
import shutil

import pytest

import csharp_project as project


def test_a_second_sdk_cannot_silently_change_the_build(tmp_path, monkeypatch):
    for version in (4, 5):
        (tmp_path / f"Godot.NET.Sdk.4.8.0.1-flintwake.{version}.nupkg").touch()
    monkeypatch.setattr(project, "NUPKGS", tmp_path)
    with pytest.raises(ValueError, match="Godot.NET.Sdk"):
        project.engine_sdk()


def test_another_editors_packages_cannot_be_used_for_a_test(tmp_path, monkeypatch):
    editor = tmp_path / "bin" / project.BINARY.name
    sibling = editor.parent / "GodotSharp/Tools/nupkgs"
    sibling.mkdir(parents=True)
    editor.touch()
    for source in project.NUPKGS.glob("*.nupkg"):
        shutil.copyfile(source, sibling / source.name)
    with next(sibling.glob("GodotSharp.*.nupkg")).open("ab") as package:
        package.write(b"other build")
    monkeypatch.setattr(project, "BINARY", editor)
    with pytest.raises(ValueError, match="different builds"):
        project.engine_sdk()
