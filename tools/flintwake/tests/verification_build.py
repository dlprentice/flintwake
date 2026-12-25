"""Pick a single editor and its own templates in the standalone Linux suites."""
from __future__ import annotations

import os
from pathlib import Path


def _explicit(*names: str) -> Path | None:
    for name in names:
        if name in os.environ:
            path = Path(os.environ[name]).absolute()
            if not path.is_file() or not os.access(path, os.X_OK):
                raise RuntimeError(f"{name} does not name a runnable file: {path}")
            return path
    return None


def _unique(directory: Path, pattern: str, variable: str, *, profile: bool = False) -> Path | None:
    matches = sorted(
        path for path in directory.glob(pattern)
        if path.is_file() and os.access(path, os.X_OK) and (".profile." in path.name) == profile
    )
    if len(matches) > 1:
        raise RuntimeError(f"Multiple builds in {directory}. Select one with {variable}")
    return matches[0] if matches else None


def optional_editor(root: Path) -> Path | None:
    """Only an unconfigured checkout without an editor may skip live checks."""
    selected = _explicit("FLINTWAKE_TEST_BINARY", "FLINTWAKE_BIN", "FLINTWAKE_EDITOR_BIN")
    return selected or _unique(root / "bin", "godot.linuxbsd.editor.x86_64*.mono", "FLINTWAKE_TEST_BINARY")


def editor(root: Path) -> Path:
    selected = optional_editor(root)
    if selected is None:
        raise RuntimeError("Missing editor. Set FLINTWAKE_TEST_BINARY or run ./tools/flintwake/build.sh editor")
    return selected


def templates(root: Path) -> tuple[Path | None, Path | None]:
    directory = editor(root).parent
    pattern = "godot.linuxbsd.template_release.x86_64*.mono"
    return (
        _explicit("FLINTWAKE_TEST_TEMPLATE") or _unique(directory, pattern, "FLINTWAKE_TEST_TEMPLATE"),
        _explicit("FLINTWAKE_TEST_PROFILE") or _unique(directory, pattern, "FLINTWAKE_TEST_PROFILE", profile=True),
    )
