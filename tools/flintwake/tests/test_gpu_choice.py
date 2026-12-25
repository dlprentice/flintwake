"""--gpu must start on the named graphics card or not at all. Picking another card with a warning hides a wrong run.

Needs Vulkan, a software driver is enough. See test_camera_cut.py for how to pick the card or test another build.
"""
from __future__ import annotations

import re
import subprocess

import pytest
from csharp_project import BINARY, isolated_env
from test_camera_cut import PROJECT

MAIN_GD = "extends SceneTree\nfunc _initialize():\n\tprint('RAN')\n\tquit()\n"


def run(tmp_path, *options: str, **env: str) -> subprocess.CompletedProcess[str]:
    game = tmp_path / "game"
    game.mkdir(parents=True)
    (game / "project.godot").write_text(PROJECT)
    (game / "main.gd").write_text(MAIN_GD)
    return subprocess.run([str(BINARY), "--path", str(game), "--audio-driver", "Dummy", "--resolution", "64x36", "--script", "main.gd", *options],
                          env=isolated_env(tmp_path) | env, capture_output=True, text=True, errors="replace", timeout=120)


def test_a_card_is_found_by_a_part_of_its_name(tmp_path):
    name = re.search(r"Using Device #\d+: (.*)", run(tmp_path / "first", "--display-driver", "offscreen").stdout)[1]
    part = name.split(" - ")[1].split()[0].upper()
    done = run(tmp_path, "--display-driver", "offscreen", "--gpu", part)
    assert done.returncode == 0 and "RAN" in done.stdout and name in done.stdout, done.stdout + done.stderr


def test_a_missing_card_stops_the_start(tmp_path):
    done = run(tmp_path, "--display-driver", "offscreen", "--gpu", "no such card")
    assert done.returncode == 1 and "RAN" not in done.stdout, f"exit {done.returncode}\n{done.stdout}{done.stderr}"
    assert 'No usable GPU matches --gpu "no such card". These were found:' in done.stderr


def test_an_empty_name_is_refused(tmp_path):
    done = run(tmp_path, "--display-driver", "offscreen", "--gpu", "")
    assert done.returncode == 1 and "RAN" not in done.stdout and "Missing name for --gpu" in done.stdout


@pytest.mark.parametrize("options", [["--headless"], ["--display-driver", "headless"]], ids=["headless", "headless-driver"])
def test_a_run_that_draws_nothing_ignores_the_name(tmp_path, options):
    done = run(tmp_path, *options, "--gpu", "no such card")
    assert done.returncode == 0 and "RAN" in done.stdout, done.stdout + done.stderr


@pytest.mark.parametrize("options", [[], ["--gpu", "llvmpipe"], ["--gpu-validation=sync"]], ids=["plain", "gpu", "sync"])
def test_another_display_driver_is_tried(tmp_path, options):
    """On a Wayland desktop without X11, the first driver fails and the second one works. Here both fail, so no window opens."""
    (tmp_path / "no-desktop").mkdir(mode=0o700)
    done = run(tmp_path, "--display-driver", "x11", *options, XDG_RUNTIME_DIR=str(tmp_path / "no-desktop"))
    assert done.returncode == 1, done.stdout + done.stderr
    assert "Display driver x11 failed, falling back to wayland" in done.stderr, done.stderr


def test_sync_validation_without_vulkan_tries_no_other_display_driver(tmp_path):
    done = run(tmp_path, "--display-driver", "x11", "--rendering-method", "gl_compatibility", "--gpu-validation=sync")
    assert done.returncode == 1 and "RAN" not in done.stdout, done.stdout + done.stderr
    assert "--gpu-validation=sync requires the Vulkan rendering driver" in done.stderr and "falling back" not in done.stderr, done.stderr
