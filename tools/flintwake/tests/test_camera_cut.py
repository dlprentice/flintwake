"""After a cut to another camera, the new picture must not depend on what the old camera saw.

Each case runs twice and differs only in the colour of the old shot. TAA and volumetric fog keep a history, so the first
picture after the cut shows whether they rejected the old one.

Needs Vulkan, a software driver is enough. Pick the card with VK_DRIVER_FILES and hold its lock while this runs.
Set FLINTWAKE_TEST_BINARY to test another build.
"""
from __future__ import annotations

import os
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]
BINARY = pathlib.Path(os.environ.get("FLINTWAKE_TEST_BINARY", ROOT / "bin/godot.linuxbsd.editor.x86_64.llvm.mono"))

PROJECT = """config_version=5
[application]
config/name="CameraCut"
[rendering]
renderer/rendering_method="forward_plus"
environment/volumetric_fog/volume_size=32
environment/volumetric_fog/volume_depth=32
"""
MAIN_GD = """
extends SceneTree
# Arguments: fog or taa, the old shot's colour, and the output folder. The two cameras are 100 m apart.
var args := OS.get_cmdline_user_args()

func save(name: String):
    var image := root.get_texture().get_image()
    image.convert(Image.FORMAT_RGB8)
    FileAccess.open(args[2] + "/" + name, FileAccess.WRITE).store_buffer(image.get_data())

func shot(x: float, color: Color) -> Camera3D:
    var camera := Camera3D.new()
    camera.position.x = x
    root.add_child(camera)
    if args[0] == "fog":
        var light := OmniLight3D.new()
        light.position = Vector3(x, 0, -5)
        light.omni_range = 12
        light.light_color = color
        light.light_energy = 4
        light.light_volumetric_fog_energy = 4
        root.add_child(light)
        return camera
    # Fine detail gives TAA the widest range of colours to accept from its history.
    var noise := RandomNumberGenerator.new()
    noise.seed = 1
    var image := Image.create_empty(160, 90, false, Image.FORMAT_RGB8)
    for i in 160 * 90:
        image.set_pixel(i % 160, i / 160, color * noise.randf())
    var material := StandardMaterial3D.new()
    material.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
    material.texture_filter = BaseMaterial3D.TEXTURE_FILTER_NEAREST
    material.albedo_texture = ImageTexture.create_from_image(image)
    var wall := MeshInstance3D.new()
    wall.mesh = QuadMesh.new()
    wall.mesh.size = Vector2(16, 9)
    wall.mesh.material = material
    wall.position = Vector3(x, 0, -5)
    root.add_child(wall)
    return camera

func _initialize():
    var environment := Environment.new()
    environment.background_mode = Environment.BG_COLOR
    environment.background_color = Color.BLACK
    environment.volumetric_fog_enabled = args[0] == "fog"
    environment.volumetric_fog_density = 0.1
    root.use_taa = args[0] == "taa"
    var world := WorldEnvironment.new()
    world.environment = environment
    root.add_child(world)
    var old := shot(0, Color(args[1]))
    var new := shot(100, Color.WHITE)
    old.make_current()
    for i in 40:
        await RenderingServer.frame_post_draw
    save("old")
    new.make_current()
    await RenderingServer.frame_post_draw
    save("first")
    for i in 60:
        await RenderingServer.frame_post_draw
    save("settled")
    print("DONE")
    quit()
""".replace("    ", "\t")


def changed(one: bytes, two: bytes) -> float:
    """The share of colour values that differ by more than 8 of 255."""
    assert len(one) == len(two) > 0
    return sum(abs(a - b) > 8 for a, b in zip(one, two)) / len(one)


@pytest.mark.parametrize("effect", ["fog", "taa"])
def test_the_old_shot_does_not_show_after_a_cut(tmp_path, effect):
    (tmp_path / "project.godot").write_text(PROJECT)
    (tmp_path / "main.gd").write_text(MAIN_GD)
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    env |= {f"XDG_{kind}_HOME": str(tmp_path / kind.lower()) for kind in ("CONFIG", "DATA", "CACHE")}
    pictures = []
    for color in ("red", "blue"):
        out = tmp_path / color
        out.mkdir()
        run = subprocess.run(
            [str(BINARY), "--path", str(tmp_path), "--display-driver", "offscreen", "--audio-driver", "Dummy",
             "--resolution", "320x180", "--fixed-fps", "60", "--script", "main.gd", "--", effect, color, str(out)],
            env=env, capture_output=True, text=True, timeout=300)
        assert run.returncode == 0 and "DONE" in run.stdout, run.stdout + run.stderr
        pictures.append({name: (out / name).read_bytes() for name in ("old", "first", "settled")})
    share = {name: changed(pictures[0][name], pictures[1][name]) for name in pictures[0]}
    print(f"{effect}: {share}")
    assert share["old"] > 0.3, f"the two old shots look alike, so this proves nothing: {share}"
    assert share["settled"] < 0.01, f"the two runs never agree: {share}"
    assert share["first"] < 0.02, f"the old shot shows in the new one: {share}"
