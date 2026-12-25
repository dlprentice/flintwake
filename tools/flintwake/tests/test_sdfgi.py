"""SDFGI: real-time bounced light. The pictures are lit by nothing else, so its faults show directly.

Needs Vulkan, a software driver is enough. See test_camera_cut.py for how to pick the card or test another build.
"""
from __future__ import annotations

import json
import subprocess

import pytest
from csharp_project import BINARY, isolated_env

PROJECT = 'config_version=5\n[application]\nconfig/name="SdfgiTest"\n[rendering]\nrendering_device/fallback_to_opengl3=false\n'
START = """
extends SceneTree
# Argument: what to test. Prints one line of JSON that starts with RESULT.
var what := OS.get_cmdline_user_args()[0]
var camera := Camera3D.new()
var environment := Environment.new()
func material(albedo: Color, emission := Color.BLACK) -> StandardMaterial3D:
    var m := StandardMaterial3D.new()
    m.albedo_color = albedo
    m.roughness = 1
    m.metallic_specular = 0
    m.emission_enabled = emission != Color.BLACK
    m.emission = emission
    return m
func box(size: Vector3, place: Vector3, m: Material) -> MeshInstance3D:
    var node := MeshInstance3D.new()
    node.mesh = BoxMesh.new()
    node.mesh.size = size
    node.position = place
    node.material_override = m
    root.add_child(node)
    return node
func pictures(count: int) -> void:
    for i in count:
        await RenderingServer.frame_post_draw
func middle() -> float: # Brightness of the middle of the picture, linear.
    var image := root.get_texture().get_image()
    var sum := 0.0
    for x in 8:
        for y in 8:
            sum += image.get_pixel(image.get_width() / 2 + x - 4, image.get_height() / 2 + y - 4).srgb_to_linear().get_luminance()
    return sum / 64
func start(cascades: int) -> void:
    environment.background_mode = Environment.BG_COLOR
    environment.background_color = Color.BLACK
    environment.ambient_light_source = Environment.AMBIENT_SOURCE_DISABLED
    environment.sdfgi_enabled = true
    environment.sdfgi_cascades = cascades
    environment.sdfgi_min_cell_size = 0.2
    environment.sdfgi_y_scale = Environment.SDFGI_Y_SCALE_100_PERCENT
    environment.sdfgi_read_sky_light = false
    RenderingServer.environment_set_sdfgi_frames_to_converge(RenderingServer.ENV_SDFGI_CONVERGE_IN_5_FRAMES)
    camera.environment = environment
    camera.fov = 8
    root.add_child(camera)
func result(values) -> void:
    print("RESULT ", JSON.stringify(values))
    quit()
"""

# The box of cells around the camera is 25.6 m wide, 128 cells. Black sheets fill it up to z = 4. Behind them is a room with a glowing floor,
# and the camera looks through a gap at its white wall. The cells of the room come last in the list, because it runs along z.
DENSE = START + """
func _initialize() -> void:
    start(1)
    camera.rotation.y = PI
    var sheets := MultiMesh.new()
    sheets.transform_format = MultiMesh.TRANSFORM_3D
    sheets.mesh = PlaneMesh.new()
    sheets.mesh.size = Vector2(40, 18)
    sheets.mesh.material = material(Color.BLACK)
    sheets.mesh.material.cull_mode = BaseMaterial3D.CULL_DISABLED
    var heights := []
    for i in 64:
        var y := (i - 31.5) * 0.4
        if absf(y) > 1 and (what != "few" or i % 8 == 0):
            heights.append(y)
    sheets.instance_count = heights.size()
    for i in heights.size():
        sheets.set_instance_transform(i, Transform3D(Basis(), Vector3(0, heights[i], -5)))
    var node := MultiMeshInstance3D.new()
    node.multimesh = sheets
    root.add_child(node)
    box(Vector3(40, 0.5, 4), Vector3(0, -2, 6.5), material(Color.BLACK, Color.WHITE))
    box(Vector3(40, 12, 0.5), Vector3(0, 0, 8.8), material(Color.WHITE))
    await pictures(40)
    if what == "moving": # The cells move along with the camera, a few at a time.
        for i in 40:
            camera.position.x = 0.2 * i
            await pictures(1)
        await pictures(20)
    result(middle())
"""


# A white wall that only gets light from the floor in front of it: the floor glows, or a lamp lights it that the picture itself doesn't show.
ROOM = START + """
func glow(shader_text: String) -> ShaderMaterial:
    var m := ShaderMaterial.new()
    m.shader = Shader.new()
    m.shader.code = "shader_type spatial; void fragment() { ALBEDO = vec3(0.0); EMISSION = vec3(%s); }" % shader_text
    return m
func lamp(place: Vector3, reach: float, mode: Light3D.BakeMode) -> void:
    var light := OmniLight3D.new()
    light.position = place
    light.omni_range = reach
    light.light_energy = 4
    light.light_bake_mode = mode
    light.light_cull_mask = 0
    root.add_child(light)
func clear_card(size: Vector2, place: Vector3, mode: BaseMaterial3D.Transparency) -> void:
    var m := material(Color(0, 0, 0, 0))
    m.transparency = mode
    m.cull_mode = BaseMaterial3D.CULL_DISABLED
    var card := box(Vector3.ONE, place, m)
    card.mesh = PlaneMesh.new()
    card.mesh.size = size
func sky(brightness: float) -> Sky:
    var one := Sky.new()
    one.sky_material = ShaderMaterial.new()
    one.sky_material.shader = Shader.new()
    one.sky_material.shader.code = "shader_type sky; void sky() { COLOR = vec3(%f); }" % brightness
    return one
func _initialize() -> void:
    var place := Vector3(512, 0, 0) if what.begins_with("far leaves") else Vector3.ZERO
    var lit := what.contains("lamp")
    if what.ends_with("on a mountain"):
        place.y = 384
    start(4)
    if what.begins_with("stretched"):
        environment.sdfgi_y_scale = Environment.SDFGI_Y_SCALE_75_PERCENT
    camera.rotation.y = PI
    camera.position = place
    var floor_material: Material = material(Color.WHITE) if lit else material(Color.BLACK, Color.WHITE)
    if what == "time":
        floor_material = glow("TIME > 0.5 && TIME < 3600.0 ? 1.0 : 0.0")
    var ahead := 18.0 if what.contains("distant") else 4.0
    var ground := box(Vector3(8, 0.5, 3), place + Vector3(0, -2, ahead), floor_material)
    box(Vector3(14, 8, 0.5), place + Vector3(0, 0, ahead + 2), material(Color.WHITE))
    if what.ends_with("leaves"):
        floor_material.transparency = BaseMaterial3D.TRANSPARENCY_ALPHA_SCISSOR
        ground.visibility_range_end = 100
        ground.visibility_range_end_margin = 10
        ground.visibility_range_fade_mode = GeometryInstance3D.VISIBILITY_RANGE_FADE_SELF
    if what == "clear cards":
        clear_card(Vector2(20, 20), place + Vector3(0, -1, 0), BaseMaterial3D.TRANSPARENCY_ALPHA_DEPTH_PRE_PASS)
    if what.contains("sky"): # The wall gets its light from the sky alone.
        ground.queue_free()
        environment.background_mode = Environment.BG_SKY
        environment.sdfgi_read_sky_light = true
        environment.sky = sky(0.0 if what == "other sky" else 0.5)
    var voxels: VoxelGI
    if what.contains("VoxelGI"): # A small one in front of the wall. The middle of the picture lies outside it.
        environment.sdfgi_enabled = what == "VoxelGI too"
        voxels = VoxelGI.new()
        voxels.size = Vector3(0.6, 0.2, 1)
        voxels.position = place + Vector3(0, 0.35, ahead)
        root.add_child(voxels)
        box(Vector3(0.1, 0.1, 0.1), voxels.position, material(Color.BLACK))
        await pictures(1)
        voxels.bake()
    var lid: Node3D
    if what.begins_with("lid gone"):
        lid = box(Vector3(12, 0.4, 7), place + Vector3(0, -1.2, ahead - 1.5), material(Color.BLACK))
    if what == "far plane":
        camera.near = 0.05
        camera.far = 2000000
    if what.begins_with("high lamp"):
        environment.sdfgi_y_scale = Environment.SDFGI_Y_SCALE_75_PERCENT if what.ends_with("stretched") else Environment.SDFGI_Y_SCALE_100_PERCENT
        lamp(place + Vector3(0, 2.8, ahead), 6, Light3D.BAKE_DYNAMIC)
    elif lit:
        lamp(place + Vector3(0, 0, ahead), 16, Light3D.BAKE_DYNAMIC if what.contains("dynamic") else Light3D.BAKE_STATIC) # It reaches the edge of the small cells, where new ones appear.
    if what.ends_with("after a walk"):
        for i in 300:
            camera.position.x = (i - 299) * 0.2
            await pictures(1)
    await pictures(40)
    if what.ends_with("after pacing"):
        for i in 200:
            camera.position.x = 2 - absf(i % 40 - 20) * 0.1
            await pictures(1)
        camera.position.x = 0
        await pictures(30)
    var first := environment.sky # Kept, as a game does that goes back to it later.
    if what == "other sky":
        environment.sky = sky(0.5)
        await pictures(40)
    if what.begins_with("lid gone"): # The camera stays where it is.
        lid.free()
        if RenderingServer.has_method("sdfgi_refresh"):
            var where := place + Vector3(500 if what.ends_with("elsewhere") else -6, -2, 0)
            RenderingServer.call("sdfgi_refresh", AABB(where, Vector3(12, 1, 6)))
        await pictures(40)
    if what == "VoxelGI first":
        environment.sdfgi_enabled = true
        await pictures(40)
    if what == "time":
        environment.sdfgi_enabled = false # Then every cell is made again, at a time that the shader accepts.
        await pictures(2)
        environment.sdfgi_enabled = true
        await pictures(40)
    result(middle())
    first = null
"""


# Fog between a glowing ceiling and a black shelf. Under the shelf it is dark. The camera looks up over the shelf's edge.
FOG = START + """
func _initialize() -> void:
    start(3)
    camera.fov = 90
    environment.sdfgi_min_cell_size = 0.1
    environment.sdfgi_y_scale = Environment.SDFGI_Y_SCALE_50_PERCENT if what == "stretched" else Environment.SDFGI_Y_SCALE_100_PERCENT
    environment.volumetric_fog_enabled = true
    environment.volumetric_fog_density = 0.1
    environment.volumetric_fog_gi_inject = 4
    environment.volumetric_fog_length = 8
    environment.volumetric_fog_temporal_reprojection_enabled = false
    box(Vector3(12, 0.5, 6), Vector3(0, 6, -6), material(Color.BLACK, Color.WHITE))
    box(Vector3(12, 0.5, 6), Vector3(0, 4.5, -6), material(Color.BLACK))
    await pictures(60)
    var picture := root.get_texture().get_image()
    result(picture.get_pixel(picture.get_width() / 2, int(picture.get_height() * 0.08)).srgb_to_linear().get_luminance())
"""

# A room in the sun, closed or with one side open. The picture is taken inside. Its mean brightness is the light that gets in.
HOUSE = START + """
func _initialize() -> void:
    start(4)
    camera.fov = 90
    camera.position = Vector3(0, 1.6, 2.6)
    environment.background_color = Color(0.5, 0.6, 0.8)
    environment.sdfgi_read_sky_light = true
    environment.sdfgi_use_occlusion = what.contains("occlusion")
    var white := material(Color(0.8, 0.8, 0.8))
    box(Vector3(60, 1, 60), Vector3(0, -0.5, 0), white)
    box(Vector3(6.4, 0.2, 6.4), Vector3(0, 3.1, 0), white)
    for side in [-1, 1]:
        box(Vector3(0.2, 3, 6.4), Vector3(side * 3.1, 1.5, 0), white)
        if side == 1 or what.begins_with("closed"):
            box(Vector3(6.4, 3, 0.2), Vector3(0, 1.5, side * 3.1), white)
    var sun := DirectionalLight3D.new()
    sun.rotation_degrees = Vector3(-50, 30, 0)
    sun.shadow_enabled = true
    root.add_child(sun)
    await pictures(60)
    var picture := root.get_texture().get_image()
    var walls := 0.0 # Left, right and above. The open side isn't in there.
    for x in 40:
        for y in 90:
            walls += picture.get_pixel(x, y).srgb_to_linear().get_luminance() + picture.get_pixel(159 - x, y).srgb_to_linear().get_luminance()
    result(walls / 7200)
"""

# How often is each cascade voxelized after the camera jumped?
JUMP = START + """
func _initialize() -> void:
    start(2)
    box(Vector3.ONE, Vector3(300, 100, 295), material(Color.WHITE))
    var rd := RenderingServer.get_rendering_device()
    await pictures(10)
    camera.position = Vector3(300, 100, 300)
    var count := 0
    var last := rd.get_captured_timestamps_frame()
    for i in 10:
        await pictures(1)
        if rd.get_captured_timestamps_frame() == last: continue
        last = rd.get_captured_timestamps_frame()
        for j in rd.get_captured_timestamps_count():
            if rd.get_captured_timestamp_name(j).ends_with("SDFGI Store"): count += 1
    result(count)
"""


def look(tmp_path, script: str, what: str, *options: str, settings: str = ""):
    folder = tmp_path / what.replace(" ", "-")
    folder.mkdir()
    (folder / "project.godot").write_text(PROJECT + settings)
    (folder / "main.gd").write_text(script.replace("    ", "\t"))
    run = subprocess.run(
        [str(BINARY), "--display-driver", "offscreen", "--rendering-method", "forward_plus", "--audio-driver", "Dummy", "--resolution", "160x90", "--fixed-fps", "60",
         *options, "--path", str(folder), "--script", "res://main.gd", "--", what],
        env=isolated_env(folder), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", timeout=400,
    )
    lines = [line for line in run.stdout.splitlines() if line.startswith("RESULT ")]
    assert run.returncode == 0 and lines, run.stdout[-3000:]
    assert "ERROR:" not in run.stdout or what == "far plane", run.stdout[-3000:]  # Other parts of the engine complain about such a camera.
    return json.loads(lines[0][7:])


@pytest.mark.parametrize("what", ["standing", "moving"])
def test_a_dense_scene_is_lit_everywhere(tmp_path, what):
    """A forest can have more solid cells than a quarter of the box, which is all that the list had room for. The rest stayed dark."""
    few, many = look(tmp_path, DENSE, "few"), look(tmp_path, DENSE, what)
    assert few > 0.02
    assert many > 0.7 * few, f"{many:.4f} with many sheets, {few:.4f} with few"


@pytest.mark.parametrize("what, like", [
    ("time", "glow"),  # A shader that reads TIME got a random number.
    ("far leaves", "leaves"),  # The fade was measured from the middle of the world.
    ("clear cards", "glow"),  # Empty parts of a leaf card were solid.
    ("high lamp stretched", "high lamp"),  # The lamp's reach was too short upwards.
    ("stretched lamp on a mountain", "stretched lamp"),  # The lamp was looked for at the wrong height.
    ("stretched dynamic lamp on a mountain", "stretched dynamic lamp"),
    ("distant lamp after a walk", "distant lamp"),  # The lamp was missing in a cascade that moved alone.
    ("other sky", "sky"),  # The first sky went on lighting the scene.
    ("VoxelGI first", "VoxelGI too"),  # SDFGI stayed without light when VoxelGI was there before it.
    ("lid gone", "glow"),  # New: sdfgi_refresh().
    ("lamp after pacing", "lamp"),  # The lamp was added again whenever the cells moved.
])
def test_bounced_light_is_right(tmp_path, what, like):
    seen, right = look(tmp_path, ROOM, what), look(tmp_path, ROOM, like)
    assert right > 0.01
    assert seen > 0.75 * right, f"{seen:.4f}, should be about {right:.4f}"
    if what != "high lamp stretched":  # There the probes lie elsewhere, so it can be brighter.
        assert seen < 1.25 * right, f"{seen:.4f}, should be about {right:.4f}"


def test_an_extreme_camera_doesnt_hang(tmp_path):
    """The positions in the picture aren't numbers then, and the shader for reflections never left its loop."""
    look(tmp_path, ROOM, "far plane")


def test_a_refresh_only_makes_the_named_region_again(tmp_path):
    seen, without_lid = look(tmp_path, ROOM, "lid gone, refreshed elsewhere"), look(tmp_path, ROOM, "glow")
    assert seen < 0.25 * without_lid, f"{seen:.4f}, without the lid {without_lid:.4f}"


def test_bounced_light_without_a_depth_pass_first(tmp_path):
    right = look(tmp_path, ROOM, "glow")
    (tmp_path / "off").mkdir()
    seen = look(tmp_path / "off", ROOM, "glow", settings="driver/depth_prepass/enable=false\n")
    assert abs(seen - right) < 0.25 * right, f"{seen:.4f}, should be about {right:.4f}"


def test_fog_gets_bounced_light_at_the_right_height(tmp_path):
    seen, right = look(tmp_path, FOG, "stretched"), look(tmp_path, FOG, "straight")
    assert right > 0.004
    assert abs(seen - right) < 0.25 * right, f"{seen:.4f}, should be about {right:.4f}"


def test_occlusion_keeps_light_out_of_a_closed_room(tmp_path):
    """Where the card couldn't read the picture with what each probe sees, occlusion only made everything darker."""
    leak, closed = look(tmp_path, HOUSE, "closed"), look(tmp_path, HOUSE, "closed, occlusion")
    light, opened = look(tmp_path, HOUSE, "open"), look(tmp_path, HOUSE, "open, occlusion")
    assert closed < 0.25 * leak, f"{closed:.4f} with occlusion, {leak:.4f} without"
    assert opened > 0.4 * light, f"open room: {opened:.4f} with occlusion, {light:.4f} without"


def test_a_jump_makes_the_cells_only_once(tmp_path):
    assert look(tmp_path, JUMP, "jump", "--gpu-profile") == 2
