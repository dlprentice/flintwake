"""The first pictures of a new view must not depend on where in the world its camera is.

A new view has no previous camera. An engine that compares it with an empty one, which sits at the world's origin, gets the
volumetric fog of the first pictures wrong, and the motion that TAA and motion blur use. This checks the fog.

Needs Vulkan, a software driver is enough. See test_camera_cut.py for how to pick the card or test another build.
"""
from __future__ import annotations

import subprocess

from csharp_project import BINARY, isolated_env
from test_camera_cut import PROJECT, changed

MAIN_GD = """
extends SceneTree
# Arguments: the camera's x position and the output file.
func _initialize():
\tvar args := OS.get_cmdline_user_args()
\tvar at := Vector3(float(args[0]), 0, 0)
\tvar environment := Environment.new()
\tenvironment.background_mode = Environment.BG_COLOR
\tenvironment.volumetric_fog_enabled = true
\tenvironment.volumetric_fog_emission = Color.WHITE
\tvar world := WorldEnvironment.new()
\tworld.environment = environment
\troot.add_child(world)
\tvar wall := MeshInstance3D.new()
\twall.mesh = QuadMesh.new()
\twall.mesh.size = Vector2(16, 9)
\twall.position = at + Vector3(0, 0, -20)
\troot.add_child(wall)
\tvar camera := Camera3D.new()
\tcamera.position = at
\troot.add_child(camera)
\tvar pictures := PackedByteArray()
\tfor i in 3:
\t\tawait RenderingServer.frame_post_draw
\t\tvar image := root.get_texture().get_image()
\t\timage.convert(Image.FORMAT_RGB8)
\t\tpictures.append_array(image.get_data())
\tFileAccess.open(args[1], FileAccess.WRITE).store_buffer(pictures)
\tprint("DONE")
\tquit()
"""


def test_a_new_view_looks_the_same_everywhere(tmp_path):
    (tmp_path / "project.godot").write_text(PROJECT)
    (tmp_path / "main.gd").write_text(MAIN_GD)
    env = isolated_env(tmp_path)
    pictures = []
    for x in ("0", "40"):
        out = tmp_path / f"at-{x}"
        run = subprocess.run(
            [str(BINARY), "--path", str(tmp_path), "--display-driver", "offscreen", "--audio-driver", "Dummy",
             "--resolution", "320x180", "--fixed-fps", "60", "--script", "main.gd", "--", x, str(out)],
            env=env, capture_output=True, text=True, timeout=300)
        assert run.returncode == 0 and "DONE" in run.stdout, run.stdout + run.stderr
        pictures.append(out.read_bytes())
    assert len(set(pictures[0])) > 3, "the pictures are empty, so this proves nothing"
    assert changed(*pictures) < 0.001
