"""The standalone verification drivers must run the same build as pytest."""
import importlib
from pathlib import Path

import pytest


def executable(path):
    path.write_text("#!/bin/sh\nexit 99\n")
    path.chmod(0o755)
    return path


@pytest.mark.parametrize("name", ["phase1a_verify", "phase1b_verify", "phase1c_verify"])
def test_an_explicit_editor_wins_over_a_local_build(tmp_path, monkeypatch, name):
    suite = importlib.import_module(name)
    (tmp_path / "bin").mkdir()
    executable(tmp_path / "bin/godot.linuxbsd.editor.x86_64.llvm.mono")
    editor = executable(tmp_path / "candidate")
    monkeypatch.setattr(suite, "ROOT", tmp_path)
    monkeypatch.setenv("FLINTWAKE_TEST_BINARY", str(editor))
    monkeypatch.delenv("FLINTWAKE_BIN", raising=False)
    find = suite.find_editor_bin
    assert find() == editor
    editor.unlink()
    with pytest.raises(RuntimeError, match="FLINTWAKE_TEST_BINARY"):
        find()


def test_the_release_and_profile_are_taken_from_the_selected_build(tmp_path, monkeypatch):
    import phase2d_agentic_verify as suite

    (tmp_path / "bin").mkdir()
    executable(tmp_path / "bin/godot.linuxbsd.template_release.x86_64.llvm.mono")
    editor = executable(tmp_path / "editor")
    monkeypatch.setattr(suite, "ROOT", tmp_path)
    monkeypatch.setenv("FLINTWAKE_TEST_BINARY", str(editor))
    monkeypatch.delenv("FLINTWAKE_TEST_TEMPLATE", raising=False)
    monkeypatch.delenv("FLINTWAKE_TEST_PROFILE", raising=False)
    assert suite.find_release_bins() == (None, None)
    profile = executable(tmp_path / "godot.linuxbsd.template_release.x86_64.llvm.profile.mono")
    release = executable(tmp_path / "godot.linuxbsd.template_release.x86_64.llvm.mono")
    assert suite.find_release_bins() == (release, profile)
    alternate = executable(tmp_path / "alternate")
    monkeypatch.setenv("FLINTWAKE_TEST_TEMPLATE", str(alternate))
    assert suite.find_release_bins() == (alternate, profile)
    alternate.unlink()
    with pytest.raises(RuntimeError, match="FLINTWAKE_TEST_TEMPLATE"):
        suite.find_release_bins()


def test_editor_discovery_refuses_to_guess_between_two_builds(tmp_path, monkeypatch):
    import verification_build

    for name in ("FLINTWAKE_TEST_BINARY", "FLINTWAKE_BIN", "FLINTWAKE_EDITOR_BIN"):
        monkeypatch.delenv(name, raising=False)
    folder = tmp_path / "bin"
    folder.mkdir()
    first = executable(folder / "godot.linuxbsd.editor.x86_64.llvm.mono")
    assert verification_build.editor(tmp_path) == first
    executable(folder / "godot.linuxbsd.editor.x86_64.mono")
    with pytest.raises(RuntimeError, match="FLINTWAKE_TEST_BINARY"):
        verification_build.editor(tmp_path)


def test_live_hygiene_checks_use_the_selected_editor(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]))
    from tools.flintwake import check_hygiene

    # A failing selected editor must make both checks fail even in a checkout without bin/.
    monkeypatch.setattr(check_hygiene, "ROOT", tmp_path)
    monkeypatch.setenv("FLINTWAKE_TEST_BINARY", str(executable(tmp_path / "editor")))
    skills = tmp_path / "docs/flintwake/skills"
    skills.mkdir(parents=True)
    for name in ("SKILL.md", "tools_reference.md", "classdb_summary.json"):
        (skills / name).touch()
    errors = []
    check_hygiene.check_mcp_schema_budget(errors, False)
    check_hygiene.check_skills_freshness(errors, False)
    assert sum("rc=99" in error for error in errors) == 2, errors
