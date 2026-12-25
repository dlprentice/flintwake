"""With `flintwake_color_8bit`, colors in 3D are stored in 8 bits: each blend is rounded and stops at 1.0.

Games made for older graphics cards count on that. Without the option, Forward+ keeps brighter values until the end.
Needs Vulkan, a software driver is enough. See test_camera_cut.py for how to pick the card or test another build.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest
from csharp_project import BINARY, isolated_env

# From left to right: too bright, then halved; twenty very small steps; what a shader sees behind it, sharp and blurred.
FULL = {"halved": 164, "small steps": 208, "seen": 191, "seen blurred": 191}
EIGHT = {"halved": 128, "small steps": 200, "seen": 128, "seen blurred": 128}
CONVERTED = {"halved": 188, "small steps": 200, "seen": 188, "seen blurred": 188}  # The same with the usual linear to sRGB at the end.
VALIDATION = ["--gpu-validation"] if os.environ.get("FLINTWAKE_TEST_VALIDATION") else []  # Needs the Vulkan validation layer.
MAIN_GD = """
extends SceneTree
const NAMES := ["halved", "small steps", "seen", "seen blurred"]
var order := 0
var view: Viewport

func strip(column: int, mode: String, code: String):
    var shader := Shader.new()
    shader.code = "shader_type spatial; render_mode unshaded%s; uniform sampler2D screen : hint_screen_texture, filter_linear_mipmap; void fragment() { %s }" % [mode, code]
    var material := ShaderMaterial.new()
    material.shader = shader
    order += 1
    material.render_priority = order
    var square := MeshInstance3D.new()
    square.mesh = QuadMesh.new()
    square.mesh.size = Vector2(0.5, 2)
    square.position = Vector3(column * 0.5 - 0.75, 0, -2 + order * 0.01)
    square.material_override = material
    view.add_child(square)

func slanted_square(): # Above the measured line. Its edges show how the picture was enlarged.
    var square := MeshInstance3D.new()
    square.mesh = QuadMesh.new()
    square.mesh.size = Vector2(0.4, 0.4)
    square.position = Vector3(0.1, 0.6, -1.5)
    square.rotation.z = 0.4
    square.material_override = StandardMaterial3D.new()
    square.material_override.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
    square.material_override.albedo_color = Color.BLACK
    view.add_child(square)

func hard_blocks() -> bool:
    var image := view.get_texture().get_image()
    for y in range(0, image.get_height() / 2 - 8, 2):
        for x in range(0, image.get_width(), 2):
            var pixel := image.get_pixel(x, y)
            if pixel != image.get_pixel(x + 1, y) or pixel != image.get_pixel(x, y + 1):
                return false
    return true

func colors(frames := 12) -> Dictionary:
    for i in frames:
        await RenderingServer.frame_post_draw
    var image := view.get_texture().get_image()
    var result := {}
    for i in 4:
        result[NAMES[i]] = image.get_pixel(image.get_width() * (2 * i + 1) / 8, image.get_height() / 2).r8
    return result

func compiled() -> int:
    return RenderingServer.get_rendering_info(RenderingServer.RENDERING_INFO_PIPELINE_COMPILATIONS_DRAW)

func _initialize():
    var setup := OS.get_cmdline_user_args()[0]
    view = root
    if setup == "sub viewport": # The window beside it stays as it is.
        view = SubViewport.new()
        view.size = Vector2i(256, 256)
        view.own_world_3d = true
        view.render_target_update_mode = SubViewport.UPDATE_ALWAYS
        root.add_child(view)
        root.add_child(Camera3D.new())
    view.set_meta("flintwake_raw_display_bypass", setup not in ["effects", "hdr 2d"])
    view.set_meta("flintwake_color_8bit", true)
    view.transparent_bg = setup == "see-through"
    var camera := Camera3D.new()
    if setup in ["fsr2", "effects"]: # FSR 2 leaves out orthographic cameras by itself.
        camera.fov = rad_to_deg(2 * atan(0.5))
    else:
        camera.projection = Camera3D.PROJECTION_ORTHOGONAL
        camera.size = 2
    view.add_child(camera)
    var world := WorldEnvironment.new()
    world.environment = Environment.new()
    world.environment.background_mode = Environment.BG_COLOR
    world.environment.background_color = Color8(200, 200, 200)
    view.add_child(world)
    slanted_square()
    if setup == "half size":
        view.scaling_3d_scale = 0.5
    elif setup in ["fsr2", "nearest"]:
        view.scaling_3d_mode = Viewport.SCALING_3D_MODE_FSR2 if setup == "fsr2" else Viewport.SCALING_3D_MODE_NEAREST
        view.scaling_3d_scale = 0.5
    elif setup == "effects":
        view.use_taa = true
        world.environment.ssr_enabled = true
        world.environment.ssil_enabled = true
        world.environment.ssao_enabled = true
        world.environment.glow_enabled = true
        world.environment.glow_bloom = 0.5
        camera.attributes = CameraAttributesPractical.new()
        camera.attributes.dof_blur_near_enabled = true
        camera.attributes.dof_blur_near_distance = 50
    strip(2, "", "ALBEDO = vec3(1.5);")
    strip(3, "", "ALBEDO = vec3(1.5);")
    strip(0, ", blend_add", "ALBEDO = vec3(0.5);")
    strip(0, ", blend_mul", "ALBEDO = vec3(0.5);")
    for i in 20:
        strip(1, ", blend_add", "ALBEDO = vec3(0.4 / 255.0);")
    strip(2, ", blend_mix", "ALBEDO = textureLod(screen, SCREEN_UV, 0.0).rgb * 0.5; ALPHA = 1.0;")
    strip(3, ", blend_mix", "ALBEDO = textureLod(screen, SCREEN_UV, 2.0).rgb * 0.5; ALPHA = 1.0;")
    if setup == "hdr 2d": # Only the scene is rounded. What is brighter after the exposure stays so, also on its way through SMAA.
        view.use_hdr_2d = true
        world.environment.tonemap_exposure = 4.0
        await colors()
        var bright := [view.get_texture().get_image().get_pixel(view.size.x / 8, view.size.y / 2).r]
        view.screen_space_aa = Viewport.SCREEN_SPACE_AA_SMAA
        await colors()
        bright.append(view.get_texture().get_image().get_pixel(view.size.x / 8, view.size.y / 2).r)
        print("RESULT ", JSON.stringify({"bright": bright}))
        quit()
        return
    var result := {"on": await colors()}
    var before := compiled()
    strip(3, ", blend_add", "ALBEDO = vec3(0.1);")
    result["added later"] = (await colors())["seen blurred"]
    result["shaders finished while drawing"] = compiled() - before
    result["hard blocks"] = hard_blocks()
    result["alpha"] = view.get_texture().get_image().get_pixel(5 * view.size.x / 8, view.size.y / 2).a8
    view.set_meta("flintwake_color_8bit", false)
    result["off"] = await colors()
    view.set_meta("flintwake_color_8bit", true)
    view.size = Vector2i(320, 320)
    result["on again"] = await colors()
    if setup == "plain": # These views can't be drawn into such a buffer. They must say so, not write nonsense.
        for debug_view in [Viewport.DEBUG_DRAW_CLUSTER_OMNI_LIGHTS, Viewport.DEBUG_DRAW_SDFGI]:
            view.debug_draw = debug_view
            await colors(3)
    print("RESULT ", JSON.stringify(result))
    quit()
""".replace("    ", "\t")


@pytest.mark.parametrize("setup", ["plain", "msaa", "half size", "nearest", "fsr2", "effects", "sub viewport", "see-through", "hdr 2d"])
def test_each_blend_is_rounded_and_stops_at_one(tmp_path, setup):
    msaa = "[rendering]\nanti_aliasing/quality/msaa_3d=2\n" if setup == "msaa" else ""
    (tmp_path / "project.godot").write_text("config_version=5\n" + msaa)
    (tmp_path / "main.gd").write_text(MAIN_GD)
    run = subprocess.run(
        [str(BINARY), "--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", "256x256", "--path", str(tmp_path), "--script", "main.gd", *VALIDATION, "--", setup],
        env=isolated_env(tmp_path), capture_output=True, text=True, timeout=240,
    )
    lines = [line for line in run.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, run.stdout + run.stderr
    result = json.loads(lines[0].removeprefix("RESULT "))
    print(result)
    assert run.returncode == 0 and "ERROR" not in run.stderr, f"exit {run.returncode}\n{run.stderr}"
    if setup == "hdr 2d":
        assert result["bright"] == pytest.approx([4 * 128 / 255] * 2, abs=0.02)
        return
    assert result["alpha"] == 255
    if setup == "see-through":  # Its strips add to nothing in place of the grey background.
        return
    if setup == "nearest":
        assert result["hard blocks"]
    if setup == "plain":
        assert run.stderr.count("Switch off `flintwake_color_8bit`") == 2, run.stderr
    right, brighter = (CONVERTED, 203) if setup == "effects" else (EIGHT, 153)
    assert result["on"] == pytest.approx(right, abs=1)
    assert result["added later"] == pytest.approx(brighter, abs=2)
    assert result["on again"] == pytest.approx(right | {"seen blurred": brighter}, abs=2)
    assert result["shaders finished while drawing"] == 0  # They were prepared for this buffer too.
    if setup != "fsr2" and setup != "effects":  # Those two change the picture itself.
        assert result["off"] == pytest.approx(FULL | {"seen blurred": 217}, abs=2)
