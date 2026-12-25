"""A lost graphics card must be explained to the player, and one without free memory must not crash the game.

A small Vulkan layer pretends that the card has the fault, so nothing hangs. Needs Vulkan, a software driver is enough, and a C compiler.
See test_camera_cut.py for how to pick the card or test another build.
"""
from __future__ import annotations

import json
import pathlib
import resource
import shutil
import subprocess

import pytest
from csharp_project import BINARY, isolated_env
from test_camera_cut import PROJECT

HERE = pathlib.Path(__file__).resolve().parent
HEADERS = HERE.parents[2] / "thirdparty/vulkan/include"
COMPILER = shutil.which("clang") or shutil.which("gcc")
LOST_GD = """
extends SceneTree
func _initialize():
\tfor picture in 300: await process_frame
\tprint("STILL HERE")
\tquit()
"""
# Adds a thing while the card is full and draws again when it has room. The crowd must come back by itself, the others are added a second time.
FULL_GD = """
extends SceneTree
var box := BoxMesh.new()
var red := StandardMaterial3D.new()
func show_mesh(mesh: Mesh, material: Material, place: Vector3) -> void:
\tvar node := MeshInstance3D.new()
\tnode.mesh = mesh
\tnode.material_override = material
\tnode.position = place
\troot.add_child(node)
func add(what: String) -> void:
\tif what == "mesh":
\t\tvar ball := SphereMesh.new()
\t\tball.radial_segments = 600
\t\tball.rings = 600
\t\tvar mesh := ArrayMesh.new()
\t\tmesh.add_surface_from_arrays(Mesh.PRIMITIVE_TRIANGLES, ball.get_mesh_arrays())
\t\tshow_mesh(mesh, red, Vector3.ZERO)
\telif what == "crowd":
\t\tfor i in 5000:
\t\t\tshow_mesh(box, red, Vector3((i % 100 - 50) * 0.3, (floori(i / 100.0) - 25) * 0.3, -20)) # All in view: more than the first list holds.
\telse:
\t\tvar label := Label.new()
\t\tlabel.text = "ABCDEFGH"
\t\tlabel.add_theme_font_size_override("font_size", 60)
\t\tlabel.add_theme_color_override("font_color", Color.RED)
\t\troot.add_child(label)
func _initialize() -> void:
\tvar camera := Camera3D.new()
\tcamera.position.z = 3
\troot.add_child(camera)
\tred.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
\tred.albedo_color = Color.RED
\tshow_mesh(box, red, Vector3(0, 0, 50)) # Behind the camera. Uploads the box and its material, which don't come back by themselves.
\tfor picture in 8: await process_frame
\tfor full in [OS.get_cmdline_user_args()[1], "no"]:
\t\tOS.set_environment("CARD_IS_FULL", full)
\t\tif full != "no" or OS.get_cmdline_user_args()[0] != "crowd":
\t\t\tadd(OS.get_cmdline_user_args()[0])
\t\tfor picture in 6: await process_frame
\t\tif OS.get_cmdline_user_args().has("close"):
\t\t\tprint("CLOSING")
\t\t\treturn quit()
\tvar picture := root.get_texture().get_image()
\tvar count := 0
\tfor x in range(0, picture.get_width(), 2):
\t\tfor y in range(0, picture.get_height(), 2):
\t\t\tcount += int(picture.get_pixel(x, y).r > 0.8)
\tprint("RED ", count)
\tquit()
"""
# SDFGI finds no room for its lists of cells, 8 MB per cascade, while the camera moves and both kinds of light are on.
SDFGI_GD = """
extends SceneTree
func _initialize() -> void:
\tvar camera := Camera3D.new()
\tcamera.environment = Environment.new()
\tcamera.environment.sdfgi_enabled = true
\tcamera.environment.sdfgi_cascades = 2
\troot.add_child(camera)
\tvar floor_box := MeshInstance3D.new()
\tfloor_box.mesh = BoxMesh.new()
\tfloor_box.mesh.size = Vector3(20, 1, 20)
\tfloor_box.position.y = -2
\troot.add_child(floor_box)
\tfor mode in [Light3D.BAKE_STATIC, Light3D.BAKE_DYNAMIC]:
\t\tvar lamp := OmniLight3D.new()
\t\tlamp.omni_range = 20
\t\tlamp.light_bake_mode = mode
\t\troot.add_child(lamp)
\tfor picture in 40:
\t\tcamera.position.x += 0.2
\t\tawait process_frame
\tprint("STILL HERE")
\tquit()
"""
needs_compiler = pytest.mark.skipif(not COMPILER, reason="needs a C compiler for the layer")


def no_core_dump():
    if resource.getrlimit(resource.RLIMIT_CORE)[1] != 0:
        resource.setrlimit(resource.RLIMIT_CORE, (1, 1))  # systemd stores a dump even at 0, but not at 1.


def run(tmp_path, script: str, *options: str, card: dict | None = None, **more):
    """Runs the script on a card with a fault."""
    subprocess.run([COMPILER, "-shared", "-fPIC", "-O1", f"-I{HEADERS}", str(HERE / "broken_card_layer.c"), "-o", str(tmp_path / "broken_card.so")], check=True)
    (tmp_path / "broken_card.json").write_text(json.dumps({"file_format_version": "1.1.0", "layer": {
        "name": "VK_LAYER_FLINTWAKE_broken_card", "type": "GLOBAL", "library_path": "./broken_card.so", "api_version": "1.4.0", "implementation_version": "1", "description": "Pretends that the card has a fault"}}))
    game = tmp_path / "game"
    game.mkdir()
    (game / "project.godot").write_text(PROJECT)
    (game / "main.gd").write_text(script)
    env = isolated_env(tmp_path) | {"VK_LAYER_PATH": str(tmp_path), "VK_INSTANCE_LAYERS": "VK_LAYER_FLINTWAKE_broken_card"} | (card or {})
    return subprocess.run(
        [str(BINARY), "--display-driver", "offscreen", "--audio-driver", "Dummy", "--path", str(game), "-s", "main.gd", *options],
        env=env, capture_output=True, text=True, errors="replace", timeout=180, preexec_fn=no_core_dump, **more,
    )


@needs_compiler
def test_the_player_learns_that_the_graphics_card_was_lost(tmp_path):
    events = tmp_path / "events.jsonl"
    with events.open("wb") as out:
        done = run(tmp_path, LOST_GD, f"--error-fd={out.fileno()}", pass_fds=(out.fileno(),))
    said = done.stdout + done.stderr
    assert "STILL HERE" not in said and "Vulkan device was lost" in said, said[-3000:]
    alerts = [event for event in map(json.loads, events.read_text(errors="replace").splitlines()) if event["type"] == "os_alert"]
    assert len(alerts) == 1 and "graphics card stopped responding" in alerts[0]["message"], said[-3000:]
    assert "godotengine/godot/issues" not in said, "a crash of this engine isn't a case for the Godot project"


@needs_compiler
@pytest.mark.parametrize("renderer", ["forward_plus", "mobile"])
@pytest.mark.parametrize("what, full", [("mesh", "yes"), ("mesh", "uploads"), ("crowd", "yes"), ("text", "yes")])
def test_the_game_goes_on_after_the_card_was_full(tmp_path, what, full, renderer):
    done = run(tmp_path, FULL_GD, "--rendering-method", renderer, "--", what, full, card={"CARD_IS_FULL": "no"})
    said = done.stdout + done.stderr
    assert done.returncode == 0, f"exit code {done.returncode}\n{said[-3000:]}"
    assert "VkResult error -2" in said, "the card was never full, so this proves nothing"
    assert int(said.split("RED ")[1].split()[0]) > 500, said[-3000:]


@needs_compiler
@pytest.mark.parametrize("what, full", [("mesh", "uploads"), ("text", "yes")])
def test_the_game_can_close_while_the_card_is_full(tmp_path, what, full):
    done = run(tmp_path, FULL_GD, "--", what, full, "close", card={"CARD_IS_FULL": "no"})
    said = done.stdout + done.stderr
    assert done.returncode == 0 and "CLOSING" in said and "VkResult error -2" in said, f"exit code {done.returncode}\n{said[-3000:]}"


@needs_compiler
def test_sdfgi_without_room_for_its_cells_says_so_once(tmp_path):
    """Release builds crashed here. Builds with checks refused the work instead, with new errors in every picture."""
    done = run(tmp_path, SDFGI_GD, card={"CARD_IS_FULL": "8000000"})
    said = done.stdout + done.stderr
    assert done.returncode == 0 and "STILL HERE" in said, f"exit code {done.returncode}\n{said[-3000:]}"
    assert said.count("No memory for the solid cells") == 2, said[-3000:]
    assert "Uniforms" not in said and "uniform_set" not in said, said[-3000:]
