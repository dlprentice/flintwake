"""A picture that waits for shader versions must have them built side by side. With "avoid_draw_stalls" it must not wait at all, and nothing may look broken meanwhile.

A small Vulkan layer makes each build take 1.5 seconds longer, so a wait can't be missed. Needs what test_broken_card.py needs.
"""
from __future__ import annotations

import json

import pytest
from test_broken_card import needs_compiler, run

SLOW = 1500  # Milliseconds.
# A red box in front of a blue wall. The clear colour is green: it shows where nothing is drawn, or only depth.
GAME_GD = """
extends SceneTree
const PENDING := 11 # RENDERING_INFO_PIPELINE_COMPILATIONS_PENDING, as a number so that older builds can run this too.
var what := OS.get_cmdline_user_args()[0]
var look := OS.get_cmdline_user_args()[1]
var view: Viewport = root
var keep := []
func color(picture: Image, across := 0.5) -> String:
\tif picture == null or picture.is_empty(): return "nothing"
\tvar c := picture.get_pixel(int(picture.get_width() * across), picture.get_height() / 2)
\tif c.r > 0.8 and c.b < 0.2: return "red"
\tif c.b > 0.8 and c.r < 0.2: return "blue"
\tif c.r > 0.1 and c.b > 0.1 and c.g < 0.1: return "mixed"
\treturn "hole"
func paint(c: Color) -> StandardMaterial3D:
\tvar material := StandardMaterial3D.new()
\tmaterial.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
\tmaterial.albedo_color = c
\treturn material
func make(mesh: Mesh, material: Material, place := Vector3.ZERO) -> MeshInstance3D:
\tvar node := MeshInstance3D.new()
\tnode.mesh = mesh
\tnode.material_override = material
\tnode.position = place
\treturn node
func own_shader(mode: String, albedo: String) -> ShaderMaterial:
\tvar material := ShaderMaterial.new()
\tmaterial.shader = Shader.new()
\tmaterial.shader.code = "shader_type spatial; render_mode %s; void fragment() { ALBEDO = %s; }" % [mode, albedo]
\treturn material
func give_lightmap(node: MeshInstance3D) -> void:
\tvar image := Image.create_empty(4, 4, false, Image.FORMAT_RGBAH)
\tvar texture := Texture2DArray.new()
\ttexture.create_from_images([image])
\tvar lightmap := RenderingServer.lightmap_create()
\tRenderingServer.lightmap_set_textures(lightmap, texture.get_rid(), false)
\tvar instance := RenderingServer.instance_create2(lightmap, root.world_3d.scenario)
\tRenderingServer.instance_geometry_set_lightmap(node.get_instance(), instance, Rect2(0, 0, 1, 1), 0)
\tkeep.append_array([texture, instance, lightmap])
func _initialize() -> void:
\tProjectSettings.set_setting("rendering/flintwake/shaders/avoid_draw_stalls", OS.get_cmdline_user_args()[2] == "on")
\tRenderingServer.set_default_clear_color(Color.GREEN)
\tOS.low_processor_usage_mode = look == "low processor"
\tvar camera := Camera3D.new()
\tcamera.position.z = 3
\tcamera.environment = Environment.new()
\tcamera.environment.ssao_enabled = look == "ssao"
\troot.add_child(camera)
\troot.use_taa = look == "taa"
\troot.msaa_3d = Viewport.MSAA_4X if look.ends_with("msaa") else Viewport.MSAA_DISABLED
\tif look.begins_with("fsr2"):
\t\troot.scaling_3d_mode = Viewport.SCALING_3D_MODE_FSR2
\t\troot.scaling_3d_scale = 0.7
\tvar quad := QuadMesh.new()
\tquad.size = Vector2(20, 20)
\troot.add_child(make(quad, paint(Color.BLUE), Vector3(0, 0, -3)))
\tvar arrays := BoxMesh.new().get_mesh_arrays()
\tvar mesh := ArrayMesh.new()
\tif look == "skinned": # Every instance of a mesh with blend shapes gets buffers of its own, with another layout.
\t\tmesh.add_blend_shape("wider")
\t\tmesh.add_surface_from_arrays(Mesh.PRIMITIVE_TRIANGLES, arrays, [arrays.slice(0, 3)])
\telse:
\t\tmesh.add_surface_from_arrays(Mesh.PRIMITIVE_TRIANGLES, arrays)
\tvar box := make(mesh, paint(Color.RED))
\tif look == "glass":
\t\tbox.material_override.albedo_color.a = 0.5
\t\tbox.material_override.transparency = BaseMaterial3D.TRANSPARENCY_ALPHA
\tif look == "always on top":
\t\tbox.material_override = own_shader("unshaded, depth_test_always", "vec3(1.0, 0.0, 0.0); ALPHA *= 1.0")
\tif what == "edit": box.material_override = own_shader("unshaded", "vec3(1.0, 0.0, 0.0)")
\tif what in ["appear", "load", "quality"]: box.material_override.cull_mode = BaseMaterial3D.CULL_DISABLED # Another shader than the wall has.
\tif what in ["appear", "load", "edit"]:
\t\tbox.mesh = null # Shaders are prepared as soon as the renderer knows mesh and material, also outside of the tree.
\telse:
\t\troot.add_child(box)
\tif what == "move": root.add_child(make(mesh, box.material_override, Vector3(1.2, 0, 0))) # A twin that stays where it is.
\tvar many := []
\tif what == "fade many": # Four materials that need four different shaders. Small ones: llvmpipe takes seconds for the first pixel of a large one.
\t\tfor feature in ["vertex_color_use_as_albedo", "uv1_triplanar", "grow", "fixed_size"]:
\t\t\tvar material := paint(Color.RED)
\t\t\tmaterial.set(feature, true)
\t\t\tmany.append(make(mesh, material))
\t\t\troot.add_child(many[-1])
\tvar calm := 0
\twhile calm < 20: # With the setting on, the first pictures don't wait for their shaders either.
\t\tawait process_frame
\t\tcalm = 0 if RenderingServer.get_rendering_info(PENDING) > 0 else calm + 1
\tvar before := RenderingServer.get_rendering_info(RenderingServer.RENDERING_INFO_PIPELINE_COMPILATIONS_DRAW)
\tOS.set_environment("SLOW_SHADERS", OS.get_cmdline_user_args()[3])
\tif what in ["load", "edit"]: # Another thread loads a mesh with the same material and waits for its shaders.
\t\tvar surface: Dictionary = RenderingServer.mesh_get_surface(mesh.get_rid(), 0)
\t\tsurface["material"] = box.material_override.get_rid()
\t\tWorkerThreadPool.add_task(func(): keep.append(RenderingServer.mesh_create_from_surfaces([surface])))
\t\tOS.delay_msec(300)
\tif what == "edit": box.material_override.shader.code = box.material_override.shader.code.replace("vec3(1.0, 0.0, 0.0)", "vec3(1.0, 0.0, 1.0)")
\tif what in ["appear", "load", "edit"]:
\t\tbox.mesh = mesh
\t\troot.add_child(box)
\tif look == "glass": give_lightmap(box)
\tif what == "fade": box.transparency = 0.3
\tif what == "fade far": box.transparency = 0.8
\tfor other in many: other.transparency = 0.3
\tif what == "level": root.msaa_3d = Viewport.MSAA_4X # llvmpipe knows no other level.
\tif what == "depth": camera.environment.ssao_enabled = true
\tif what == "quality": RenderingServer.directional_soft_shadow_filter_set_quality(RenderingServer.SHADOW_QUALITY_SOFT_ULTRA) # Throws all shader versions away.
\tif what.begins_with("view"):
\t\tview = SubViewport.new()
\t\tview.size = Vector2i(64, 64)
\t\tview.msaa_3d = Viewport.MSAA_4X
\t\tview.world_3d = root.world_3d
\t\tview.render_target_update_mode = SubViewport.UPDATE_ONCE if what == "view once" else SubViewport.UPDATE_ALWAYS
\t\tvar eye := Camera3D.new()
\t\teye.position.z = 3
\t\tview.add_child(eye)
\t\troot.add_child(view)
\tvar pending := 0
\tvar longest := 0
\tvar seen := []
\tvar start := Time.get_ticks_msec()
\tvar last := start
\twhile last - start < maxi(int(OS.get_cmdline_user_args()[3]), 500) * 4:
\t\tif what in ["move", "quality"]: box.position.x = 0.1 * sin(last * 0.01)
\t\tawait process_frame
\t\tvar now := Time.get_ticks_msec()
\t\tlongest = maxi(longest, now - last)
\t\tpending = maxi(pending, RenderingServer.get_rendering_info(PENDING))
\t\tvar picture := view.get_texture().get_image()
\t\tvar c := color(picture)
\t\tif what == "move" and color(picture, 0.676) != "red": c += ", its twin is missing"
\t\tif seen.is_empty() or seen[-1] != c: seen.append(c)
\t\tlast = Time.get_ticks_msec()
\tprint("RESULT ", JSON.stringify({"longest": longest, "seen": seen, "pending": [pending, RenderingServer.get_rendering_info(PENDING)], "waits": RenderingServer.get_rendering_info(RenderingServer.RENDERING_INFO_PIPELINE_COMPILATIONS_DRAW) - before}))
\tfor thing in keep:
\t\tif thing is RID: RenderingServer.free_rid(thing)
\tquit()
"""


def play(tmp_path, what: str, *, look: str = "plain", setting: str = "on", options: tuple = (), slow: str = str(SLOW)) -> dict:
    done = run(tmp_path, GAME_GD, "--rendering-method", "forward_plus", *options, "--", what, look, setting, slow, card={"CARD_IS_FULL": "no"})
    said = done.stdout + done.stderr
    assert done.returncode == 0 and "RESULT " in said and (slow == "fail" or "ERROR: " not in said), f"exit code {done.returncode}\n{said[-3000:]}"
    return json.loads(said.split("RESULT ")[1].splitlines()[0])


@needs_compiler
@pytest.mark.parametrize("what, look, seen", [
    *[("appear", look, ["blue", "red"]) for look in ("plain", "msaa", "taa", "fsr2", "ssao", "skinned", "low processor")],
    *[("fade", look, ["red", "mixed"]) for look in ("plain", "msaa", "taa", "fsr2", "ssao", "skinned", "low processor")],
    ("fade", "always on top", ["mixed"]),  # Fades at once, with the version it already has.
    ("fade far", "plain", ["blue", "mixed"]),
    ("move", "fsr2 msaa", ["red"]),
])
def test_the_picture_does_not_wait_for_a_shader(tmp_path, what, look, seen):
    result = play(tmp_path, what, look=look)
    assert result["seen"] == seen and result["longest"] < SLOW * 0.7 and result["waits"] == 0, result


@needs_compiler
def test_glass_with_a_lightmap_gets_the_right_shader(tmp_path):
    result = play(tmp_path, "appear", look="glass")  # Its shader code is used for the first time, and translating that takes a moment.
    assert result["seen"] == ["blue", "mixed"] and result["waits"] == 0, result


@needs_compiler
def test_a_new_view_opens_without_a_wait(tmp_path):
    result = play(tmp_path, "view")  # Empty at first, and then the wall and the box appear in any order.
    assert result["seen"][0] == "hole" and result["seen"][-1] == "red" and result["longest"] < SLOW * 0.7, result


@needs_compiler
@pytest.mark.parametrize("what, seen", [("appear", "red"), ("fade", "mixed"), ("view", "red")])
def test_without_the_setting_it_waits_as_before(tmp_path, what, seen):
    result = play(tmp_path, what, setting="off")
    assert result["longest"] >= SLOW, f"the layer slows nothing down, so the tests above prove nothing: {result}"
    assert result["seen"] == [seen], result


@needs_compiler
def test_shaders_that_are_waited_for_are_built_side_by_side(tmp_path):
    result = play(tmp_path, "fade many", setting="off")
    assert result["waits"] == 4 and SLOW <= result["longest"] < SLOW * 4, f"four shaders, one after another, take {SLOW * 4} ms or more: {result}"


@needs_compiler
def test_an_object_waits_for_a_shader_that_a_loading_thread_waits_for_too(tmp_path):
    result = play(tmp_path, "load", setting="off")
    assert result["seen"] == ["red"], result


@needs_compiler
def test_a_shader_can_change_while_a_loading_thread_waits_for_it(tmp_path):
    result = play(tmp_path, "edit", setting="off")  # A version of the old code that comes too late leaks: an error at exit, which play() finds.
    assert result["seen"] == ["mixed"], result


@needs_compiler
@pytest.mark.parametrize("what, look", [("level", "plain"), ("depth", "plain"), ("quality", "plain"), ("quality", "fsr2")])
def test_a_change_for_the_whole_view_does_not_empty_it(tmp_path, what, look):
    result = play(tmp_path, what, look=look)
    assert result["seen"] == ["red"] and result["longest"] >= SLOW, result


@needs_compiler
@pytest.mark.parametrize("setting", ["on", "off"])
def test_the_game_goes_on_after_a_shader_could_not_be_built(tmp_path, setting):
    result = play(tmp_path, "fade", setting=setting, slow="fail")
    assert result["seen"] and set(result["seen"]) <= {"red", "blue"} and result["pending"][1] == 0, result


@needs_compiler
def test_a_loading_screen_can_tell_when_the_shaders_are_ready(tmp_path):
    most, at_the_end = play(tmp_path, "appear")["pending"]
    assert most > 0 and at_the_end == 0, (most, at_the_end)


@needs_compiler
def test_a_view_that_is_drawn_once_misses_nothing(tmp_path):
    assert play(tmp_path, "view once")["seen"] == ["red"]


@needs_compiler
def test_a_film_misses_nothing(tmp_path):
    assert play(tmp_path, "appear", options=("--fixed-fps", "60"))["seen"] == ["red"]
