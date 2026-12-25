"""A shader may get its code after a material uses it, in any order.

An empty shader wasn't known to the renderer, so a material that was already in use never heard of the code that came later. The
object kept the default grey without any message. Needs Vulkan, a software driver is enough.
"""
from __future__ import annotations

import json
import subprocess

from csharp_project import BINARY, isolated_env

MAIN_GD = """
extends SceneTree
const RED := "shader_type spatial; render_mode unshaded; void fragment() { ALBEDO = vec3(1.0, 0.0, 0.0); }"
const GREEN := "shader_type spatial; render_mode unshaded; void fragment() { ALBEDO = vec3(0.0, 1.0, 0.0); }"
const RED_2D := "shader_type canvas_item; void fragment() { COLOR = vec4(1.0, 0.0, 0.0, 1.0); }"
var places := {}

func square() -> MeshInstance3D:
    var s := MeshInstance3D.new()
    s.mesh = QuadMesh.new()
    s.mesh.size = Vector2(0.25, 0.25)
    s.position = Vector3(-1.4 + 0.35 * places.size(), 0, -2)
    root.add_child(s)
    return s

func place(name: String) -> void:
    places[name] = Vector2i(34 + int(31.5 * places.size()), 90)

func material(shader: Shader) -> ShaderMaterial:
    var m := ShaderMaterial.new()
    m.shader = shader
    return m

func _initialize():
    var camera := Camera3D.new()
    camera.projection = Camera3D.PROJECTION_ORTHOGONAL
    camera.size = 2
    root.add_child(camera)

    var finished := Shader.new()
    finished.code = RED
    square().material_override = material(finished)
    place("finished shader")

    var override := ShaderMaterial.new()
    square().material_override = override
    override.shader = Shader.new()
    override.shader.code = RED
    place("material in use before its shader")

    var surface := material(Shader.new())
    square().set_surface_override_material(0, surface)
    surface.shader.code = RED
    place("surface material")

    var drawn := material(Shader.new())
    square().material_override = drawn
    place("code after the first picture")

    var green := Shader.new()
    green.code = GREEN
    var emptied := material(green)
    square().material_override = emptied
    place("finished shader replaced by an empty one")

    var loader := Thread.new()
    loader.start(func():
        var m := material(Shader.new())
        m.get_rid()
        return m)
    var loaded: ShaderMaterial = loader.wait_to_finish()
    square().material_override = loaded
    loaded.shader.code = RED
    place("made on another thread")

    var flat := ColorRect.new()
    flat.size = Vector2(20, 20)
    flat.position = Vector2(10, 10)
    flat.material = material(Shader.new())
    flat.material.get_rid()
    flat.material.shader.code = RED_2D
    root.add_child(flat)
    places["2D"] = Vector2i(20, 20)

    for i in 5:
        await RenderingServer.frame_post_draw
    drawn.shader.code = RED
    emptied.shader = Shader.new()
    for i in 5:
        await RenderingServer.frame_post_draw  # The renderer must not use what belonged to the old shader.
    emptied.shader.code = RED
    for i in 30:
        await RenderingServer.frame_post_draw
    var image := root.get_texture().get_image()
    var grey := []
    for name in places:
        if not image.get_pixelv(places[name]).is_equal_approx(Color.RED):
            grey.append(name)
    print("GREY ", JSON.stringify(grey))
    quit()
""".replace("    ", "\t")


RACE_GD = """
extends SceneTree
const CODE := "shader_type canvas_item; void fragment() { COLOR = vec4(1.0); }"

func _initialize() -> void:
    var lost := 0
    for i in 1500:
        var shader := Shader.new()
        var task := WorkerThreadPool.add_task(func(): shader.get_rid())
        for j in i % 40: sqrt(j)
        shader.code = CODE
        WorkerThreadPool.wait_for_task_completion(task)
        lost += int(RenderingServer.shader_get_code(shader.get_rid()) != CODE)
    print("LOST ", lost)
    quit()
"""


def test_code_is_kept_when_another_thread_asks_for_the_shader(tmp_path):
    (tmp_path / "project.godot").write_text('config_version=5\n[application]\nconfig/name="LateCodeRace"\n')
    (tmp_path / "main.gd").write_text(RACE_GD)
    run = subprocess.run(
        [str(BINARY), "--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", "320x180", "--path", str(tmp_path), "--script", "res://main.gd"],
        env=isolated_env(tmp_path), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", timeout=300,
    )
    assert run.returncode == 0 and "LOST 0" in run.stdout and "ERROR" not in run.stdout, f"exit {run.returncode}\n{run.stdout}"


def test_a_material_gets_the_code_that_its_shader_receives_later(tmp_path):
    (tmp_path / "project.godot").write_text('config_version=5\n[application]\nconfig/name="LateCode"\n')
    (tmp_path / "main.gd").write_text(MAIN_GD)
    run = subprocess.run(
        [str(BINARY), "--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", "320x180", "--fixed-fps", "60",
         "--path", str(tmp_path), "--script", "res://main.gd"],
        env=isolated_env(tmp_path), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", timeout=300,
    )
    grey = [json.loads(line[5:]) for line in run.stdout.splitlines() if line.startswith("GREY ")]
    assert run.returncode == 0 and grey == [[]] and "ERROR" not in run.stdout, f"exit {run.returncode}\n{run.stdout}"
