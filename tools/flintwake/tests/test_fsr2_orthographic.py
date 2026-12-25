"""An orthographic view can't use FSR2. The engine has to say so, once, and stay quiet about views that can.

Needs Vulkan, a software driver is enough. See test_camera_cut.py for how to pick the card or test another build.
"""
from __future__ import annotations

import subprocess

import pytest
from csharp_project import BINARY, isolated_env

MAIN_GD = """
extends SceneTree
func _initialize():
\tvar camera := Camera3D.new()
\tif OS.get_cmdline_user_args()[0] == "orthographic":
\t\tcamera.projection = Camera3D.PROJECTION_ORTHOGONAL
\troot.add_child(camera)
\troot.scaling_3d_mode = Viewport.SCALING_3D_MODE_FSR2
\troot.scaling_3d_scale = 0.5
\tfor i in 5:
\t\tawait RenderingServer.frame_post_draw
\tprint("DONE")
\tquit()
"""


@pytest.mark.parametrize("view, warnings", [("orthographic", 1), ("perspective", 0)])
def test_a_view_without_fsr2_is_reported_once(tmp_path, view, warnings):
    (tmp_path / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Fsr2"\n')
    (tmp_path / "main.gd").write_text(MAIN_GD)
    run = subprocess.run(
        [str(BINARY), "--path", str(tmp_path), "--display-driver", "offscreen", "--audio-driver", "Dummy",
         "--rendering-method", "forward_plus", "--resolution", "320x180", "--script", "main.gd", "--", view],
        env=isolated_env(tmp_path), capture_output=True, text=True, timeout=300)
    log = run.stdout + run.stderr
    assert run.returncode == 0 and "DONE" in log, log
    assert log.count("FSR2 needs a perspective camera") == warnings, log
