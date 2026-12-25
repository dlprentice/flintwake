"""After a camera cut, TAA has to settle within the 16 frames that it averages.

Every frame got a weight of 1/16, also the second one, so the noise of soft shadows in the first frame after a cut was still half of
the picture 11 frames later. It showed as a checkerboard along shadow edges. Needs Vulkan, a software driver is enough.
"""
from __future__ import annotations

import subprocess

import numpy as np
import pytest
from PIL import Image

from csharp_project import BINARY, isolated_env

PROJECT = """config_version=5
[application]
config/name="taa"
[rendering]
anti_aliasing/quality/use_taa=true
lights_and_shadows/directional_shadow/soft_shadow_filter_quality=1
"""
MAIN_GD = """
extends SceneTree
var camera := Camera3D.new()
var frame := -20

func box(size: Vector3, at: Vector3) -> void:
    var m := MeshInstance3D.new()
    m.mesh = BoxMesh.new()
    m.mesh.size = size
    m.position = at
    root.add_child(m)

func _initialize():
    var sun := DirectionalLight3D.new()
    sun.rotation_degrees = Vector3(-38, 35, 0)
    sun.shadow_enabled = true
    sun.directional_shadow_max_distance = 240
    root.add_child(sun)
    box(Vector3(40, 0.2, 40), Vector3(0, -0.1, 0))
    for i in 5:
        box(Vector3(0.5, 2.5, 0.5), Vector3(-3 + i * 1.5, 1.25, -1))
    root.add_child(camera)
    camera.fov = 18
    camera.look_at_from_position(Vector3(30, 5, 30), Vector3(40, 0, 40))
    root.transparent_bg = "transparent" in OS.get_cmdline_user_args()
    RenderingServer.frame_post_draw.connect(drawn)

func _process(_delta):
    frame += 1
    if frame == 1:
        camera.look_at_from_position(Vector3(1.2, 2.6, 5), Vector3(-0.9, 0.2, -1.6))
    elif frame > 1 and "slide" in OS.get_cmdline_user_args():
        camera.position.x += 0.004
    return frame > 121

func drawn():
    if frame in [2, 18, 60, 120]:
        root.get_texture().get_image().save_png("res://%03d.png" % frame)
"""


def pictures(tmp_path, *mode):
    (tmp_path / "project.godot").write_text(PROJECT)
    (tmp_path / "main.gd").write_text(MAIN_GD)
    done = subprocess.run([BINARY, "--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", "480x270", "--fixed-fps", "60",
                           "--path", str(tmp_path), "-s", "main.gd", "--", *mode], capture_output=True, text=True, timeout=300, env=isolated_env(tmp_path))
    assert done.returncode == 0 and "ERROR" not in done.stderr, done.stderr[-3000:]
    return {n: np.asarray(Image.open(tmp_path / f"{n:03d}.png").convert("RGBA")).astype(float) for n in (2, 18, 60, 120)}


def off(a, b):
    """Share of pixels that differ visibly, in percent."""
    return (np.abs(a - b)[..., :3].mean(2) > 6).mean() * 100


def test_a_still_picture_settles(tmp_path):
    p = pictures(tmp_path)
    first, soon = off(p[2], p[120]), off(p[18], p[120])
    assert first > 0.5, f"the scene shows no noise that could settle: {first:.2f} %"
    assert soon < 0.1, f"17 frames after the cut, {soon:.2f} % of the pixels are still off (first frame: {first:.2f} %)"


@pytest.mark.parametrize("mode", ["still", "transparent"])
def test_alpha_stays_whole(tmp_path, mode):
    """The weight is kept in the alpha of the history and must not reach the picture."""
    for n, p in pictures(tmp_path, mode).items():
        assert p[..., 3].min() == 255, f"frame {n}: alpha {p[..., 3].min()}"
