"""A valid shader must compile with its latest code, and one that the graphics compiler rejects must not end the run.

Needs Vulkan, a software driver is enough. See test_camera_cut.py for how to pick the card or test another build.
"""
from __future__ import annotations

import json
import subprocess

import pytest
from csharp_project import BINARY, isolated_env
from test_agent_bridge import bridge, call  # noqa: F401
from test_camera_cut import PROJECT

# The function uses its own variable, before a uniform of the same name is declared.
LOCAL = """
float early(vec3 d) { vec3 side = normalize(d + vec3(1.0)); return dot(d, side); }
uniform int side = 1;
void fragment() { ALBEDO = vec3(early(VERTEX)) * float(side); }
"""
LOCAL_ARRAY = """
float early(vec3 d) { vec3 side[2]; side[0] = d; side[1] = d; return dot(side[0], side[1]); }
uniform int side = 1;
void fragment() { ALBEDO = vec3(early(VERTEX)) * float(side); }
"""
# Godot's own check doesn't look up the value of a constant index. The graphics compiler does.
REJECTED = """
const int INDEX = 7;
void fragment() { float a[3]; a[0] = 1.0; ALBEDO = vec3(a[INDEX]); }
"""

MAIN_GD = """
extends SceneTree
# Arguments: the shader file, and the picture before which screen-space reflections and TAA start. These need a second group
# of shader variants.
func _initialize():
\tvar args := OS.get_cmdline_user_args()
\tvar camera := Camera3D.new()
\tcamera.position.z = 3
\troot.add_child(camera)
\tvar box := MeshInstance3D.new()
\tbox.mesh = BoxMesh.new()
\tbox.material_override = ShaderMaterial.new()
\tbox.material_override.shader = load(args[0])
\troot.add_child(box)
\tfor picture in 12:
\t\tif picture == int(args[1]):
\t\t\tvar world := WorldEnvironment.new()
\t\t\tworld.environment = Environment.new()
\t\t\tworld.environment.ssr_enabled = true
\t\t\troot.add_child(world)
\t\t\troot.use_taa = true
\t\tawait process_frame
\tprint("DREW")
\tquit()
"""


CHANGED_GD = """
extends SceneTree
# Changes a shader before any material uses it, which only direct calls to the rendering server can do, then starts and stops TAA, which needs a second group of variants.
func paint(color: String) -> String:
\treturn "shader_type spatial; render_mode unshaded; void fragment() { ALBEDO = vec3(%s); }" % color
func _initialize():
\tvar camera := Camera3D.new()
\tcamera.position.z = 3
\troot.add_child(camera)
\tvar shader := RenderingServer.shader_create()
\tRenderingServer.shader_set_code(shader, paint("1.0, 0.0, 0.0"))
\tawait process_frame
\tRenderingServer.shader_set_code(shader, paint("0.0, 1.0, 0.0"))
\troot.use_taa = true
\tfor picture in 4: await process_frame
\troot.use_taa = false
\tvar box := MeshInstance3D.new()
\tbox.mesh = BoxMesh.new()
\troot.add_child(box)
\tvar material := RenderingServer.material_create()
\tRenderingServer.material_set_shader(material, shader)
\tRenderingServer.instance_geometry_set_material_override(box.get_instance(), material)
\tfor picture in 4: await process_frame
\tvar seen := root.get_texture().get_image().get_pixel(160, 90)
\tprint("SEEN red" if seen.r > seen.g else "SEEN green")
\tRenderingServer.free_rid(material)
\tRenderingServer.free_rid(shader)
\tquit()
"""


def run(tmp_path, shader: str, second_group_at: int, script: str = MAIN_GD) -> subprocess.CompletedProcess[str]:
    game = tmp_path / "game"
    game.mkdir()
    (game / "project.godot").write_text(PROJECT)
    (game / "main.gd").write_text(script)
    (game / "test.gdshader").write_text("shader_type spatial;\n" + shader)
    return subprocess.run(
        [str(BINARY), "--path", str(game), "--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", "320x180",
         "--script", "main.gd", "--", "res://test.gdshader", str(second_group_at)],
        env=isolated_env(tmp_path), capture_output=True, text=True, errors="replace", timeout=180,
    )


@pytest.mark.parametrize("shader", [LOCAL, LOCAL_ARRAY], ids=["variable", "array"])
def test_a_local_name_can_match_a_later_uniform(tmp_path, shader):
    done = run(tmp_path, shader, 0)
    assert done.returncode == 0 and "DREW" in done.stdout, done.stdout + done.stderr
    assert "ERROR" not in done.stderr, done.stderr


@pytest.mark.parametrize("second_group_at", [0, 6], ids=["both-groups-at-once", "second-group-later"])
def test_a_rejected_shader_is_named_and_the_run_goes_on(tmp_path, second_group_at):
    done = run(tmp_path, REJECTED, second_group_at)
    assert done.returncode == 0 and "DREW" in done.stdout, f"exit {done.returncode}\n{done.stdout}{done.stderr[-3000:]}"
    assert done.stderr.count("The shader 'res://test.gdshader' passed Godot's own check") == 1, done.stderr[-3000:]


def test_a_shader_keeps_its_latest_code_when_a_second_group_starts(tmp_path):
    done = run(tmp_path, LOCAL, 0, CHANGED_GD)
    assert done.returncode == 0 and "SEEN green" in done.stdout, f"exit {done.returncode}\n{done.stdout}{done.stderr[-3000:]}"


@pytest.mark.parametrize(("second", "uniforms"), [(False, False), (True, False), (False, True)])
def test_a_live_shader_rejection_is_visible_until_that_shader_is_repaired(bridge, tmp_path, second, uniforms):
    # One working shader, then a graphics compiler rejection while TAA and SSR are on.
    # Keep the game, socket, camera and material alive through the repair.
    scene = """[gd_scene format=3]
[ext_resource type="Script" path="res://main.gd" id="1"]
[node name="Main" type="Node3D"]
script = ExtResource("1")
"""
    script = """extends Node3D
func _ready():
\tvar eye := Camera3D.new()
\teye.position.z = 2
\tadd_child(eye)
\tvar world := WorldEnvironment.new()
\tworld.environment = Environment.new()
\tworld.environment.ssr_enabled = true
\tadd_child(world)
\tget_viewport().use_taa = true
\tvar box := MeshInstance3D.new()
\tbox.mesh = BoxMesh.new()
\tbox.material_override = ShaderMaterial.new()
\tbox.material_override.shader = load("res://paint.gdshader")
\tadd_child(box)
"""
    good = "shader_type spatial;\nrender_mode unshaded;\nvoid fragment() { ALBEDO = vec3(%s); }\n"
    rejected = "shader_type spatial;\n" + REJECTED
    if uniforms:
        # A terrain shader with material parameters still requests a descriptor
        # set when the graphics compiler has rejected its shader.
        params = "uniform float intensity = 1.0;\nuniform sampler2D base : hint_default_white;\n"
        good = good.replace("void fragment", params + "void fragment").replace("vec3(%s)", "vec3(%s) * intensity * texture(base, UV).rgb")
        rejected = rejected.replace("const int", params + "const int").replace("vec3(a[INDEX])", "vec3(a[INDEX]) * intensity * texture(base, UV).rgb")
    display = ("--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", "160x90", "--fixed-fps", "60")
    if second:
        script += """
\tvar side := MeshInstance3D.new()
\tside.mesh = BoxMesh.new()
\tside.position.x = 1.1
\tside.material_override = ShaderMaterial.new()
\tside.material_override.shader = load("res://coat.gdshader")
\tadd_child(side)
"""
    client = bridge(scene, display=display, main_gd=script, paint_gdshader=good % "1.0, 0.0, 0.0", coat_gdshader=good % "0.0, 1.0, 0.0")

    def probe():
        call(client, "step_frames", count=18)
        return call(client, "render_pixel_probe", x=80, y=45, step=0)

    def change(source, name="paint"):
        (tmp_path / f"game/{name}.gdshader").write_text(source)
        return call(client, "asset_reload", paths=[f"res://{name}.gdshader"], lint=False)

    first = probe()
    assert first["render_valid"] and first["pixel_rgba8"][:3] == [255, 0, 0], first
    bad = change(rejected)
    fallback = probe()
    unrelated = call(client, "asset_reload", paths=["res://good.gdshader"], lint=False)
    if second:
        other = change("shader_type spatial;\n" + REJECTED.replace("= 7;", "= 9;"), "coat")
        assert not other["render_valid"] and any(e["path"] == "res://coat.gdshader" for e in other["shader_errors"]), other
        assert probe()["shader_error_count"] == 2
    fixed = change(good % "0.0, 0.0, 1.0")
    if second:
        assert not fixed["render_valid"] and probe()["shader_error_count"] == 1, fixed
        fixed = change(good % "1.0, 1.0, 0.0", "coat")
    last = probe()
    assert not bad["render_valid"] and any(e["path"] == "res://paint.gdshader" for e in bad["shader_errors"]), bad
    assert not fallback["render_valid"] and fallback["shader_error_count"] == 1, fallback
    assert not unrelated["render_valid"], unrelated
    assert fixed["render_valid"] and not fixed["shader_errors"], fixed
    assert last["render_valid"] and last["shader_error_count"] == 0 and last["pixel_rgba8"][:3] == [0, 0, 255], last
    log = (tmp_path / "log").read_text()
    assert 'Parameter "shader" is null' not in log and 'Parameter "us" is null' not in log, log[-1500:]
    assert log.count("The shader 'res://paint.gdshader' passed Godot's own check") == 1


@pytest.mark.parametrize(("kind", "entry", "output", "value"), [
    ("sky", "sky", "COLOR", "vec3(VALUE)"),
    ("particles", "process", "COLOR", "vec4(VALUE)"),
    ("fog", "fog", "DENSITY", "VALUE"),
    ("texture_blit", "blit", "COLOR0", "vec4(VALUE)"),
])
def test_reloading_an_effect_shader_reports_device_rejection_and_recovery(bridge, tmp_path, kind, entry, output, value):
    scene = """[gd_scene format=3]
[ext_resource type="Script" path="res://main.gd" id="1"]
[node name="Main" type="Node3D"]
script = ExtResource("1")
"""
    script = """extends Node3D
var effect: Shader
func _ready():
\teffect = load("res://effect.gdshader")
\tassert(effect.get_rid().is_valid())
"""
    display = ("--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", "160x90", "--fixed-fps", "60")
    code = f"shader_type {kind};\nconst int FW_BAD_INDEX = 7;\nvoid {entry}() {{ float a[3]; a[0] = 1.0; {output} = {value}; }}\n"
    client = bridge(scene, display=display, main_gd=script, effect_gdshader=code.replace("VALUE", "0.5"))
    call(client, "step_frames", count=2)

    assert "SHADER ERROR" not in (tmp_path / "log").read_text()

    def load(expression):
        (tmp_path / "game/effect.gdshader").write_text(code.replace("VALUE", expression))
        return call(client, "asset_reload", paths=["res://effect.gdshader"], lint=False)

    rejected = load("a[FW_BAD_INDEX]")
    call(client, "step_frames", count=2)
    other = call(client, "asset_reload", paths=["res://good.gdshader"], lint=False)
    fixed = load("0.9")
    call(client, "step_frames", count=2)
    log = (tmp_path / "log").read_text()
    assert "Error compiling" in log, log[-1500:]
    assert not rejected["render_valid"] and any(e["path"] == "res://effect.gdshader" for e in rejected["shader_errors"]), rejected
    assert not other["render_valid"], other
    assert fixed["render_valid"] and not fixed["shader_errors"] and fixed["reloaded"], fixed
    assert log.count("The shader 'res://effect.gdshader' passed Godot's own check") == 1


DRAW_EFFECT = {
    "particles": """
    var p := GPUParticles3D.new()
    var surface := StandardMaterial3D.new()
    surface.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
    surface.vertex_color_use_as_albedo = true
    var quad := QuadMesh.new()
    quad.material = surface
    p.draw_pass_1 = quad
    p.process_material = effect
    p.amount = 1
    p.lifetime = 0.25
    p.fixed_fps = 60
    add_child(p)
""",
    "texture_blit": """
    var image := Image.create(4, 4, false, Image.FORMAT_RGBA8)
    image.fill(Color.GREEN)
    var from := ImageTexture.create_from_image(image)
    var to := DrawableTexture2D.new()
    to.setup(4, 4, DrawableTexture2D.DRAWABLE_FORMAT_RGBA8)
    var rect := TextureRect.new()
    rect.size = Vector2(160, 90)
    rect.texture = to
    add_child(rect)
    get_tree().process_frame.connect(func():
        to.blit_rect(Rect2i(0, 0, 4, 4), from, Color.WHITE, 0, effect)
    )
""",
    "canvas_item": """
    var rect := ColorRect.new()
    rect.size = Vector2(160, 90)
    rect.material = effect
    add_child(rect)
""",
    "sky": """
    var env := Environment.new()
    env.background_mode = Environment.BG_SKY
    env.sky = Sky.new()
    env.sky.sky_material = effect
    camera.environment = env
""",
    "fog": """
    var env := Environment.new()
    env.background_mode = Environment.BG_COLOR
    env.background_color = Color.BLACK
    env.volumetric_fog_enabled = true
    env.volumetric_fog_density = 0.0
    env.volumetric_fog_length = 6
    env.volumetric_fog_temporal_reprojection_enabled = false
    camera.environment = env
    var volume := FogVolume.new()
    volume.size = Vector3(2, 2, 2)
    volume.material = effect
    add_child(volume)
""",
}


@pytest.mark.parametrize(("kind", "entry", "body"), [
    ("particles", "process", "TRANSFORM = mat4(1.0); COLOR = vec4(c, 0., 0., 1.);"),
    ("texture_blit", "blit", "COLOR0 = vec4(c, 0., 0., 1.);"),
    ("canvas_item", "fragment", "COLOR = vec4(c, 0., 0., 1.);"),
    ("sky", "sky", "COLOR = vec3(c, 0., 0.);"),
    ("fog", "fog", "DENSITY = 1.; EMISSION = vec3(c, 0., 0.);"),
])
def test_drawing_a_rejected_effect_and_repairing_it(bridge, tmp_path, kind, entry, body):
    scene = """[gd_scene format=3]
[ext_resource type="Script" path="res://main.gd" id="1"]
[node name="Main" type="Node3D"]
script = ExtResource("1")
"""
    script = """extends Node3D
var effect := ShaderMaterial.new()
func _ready():
    var camera := Camera3D.new()
    camera.position.z = 3.
    add_child(camera)
    effect.shader = load("res://effect.gdshader")
""" + DRAW_EFFECT[kind]
    code = (f"shader_type {kind};\nuniform float weight = 1.0;\nconst int FW_BAD_INDEX = 7;\n"
            f"void {entry}() {{ float a[3]; a[0] = 1.0; float c = VALUE * weight; {body} }}\n")
    display = ("--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", "160x90", "--fixed-fps", "60")
    client = bridge(scene, display=display, main_gd=script, effect_gdshader=code.replace("VALUE", "0.12"))

    def pixel():
        call(client, "step_frames", count=18)
        result = call(client, "render_pixel_probe", x=80, y=45, step=0)
        return result["render_valid"], result["pixel_rgba8"][:3]

    def replace(expression):
        (tmp_path / "game/effect.gdshader").write_text(code.replace("VALUE", expression))
        return call(client, "asset_reload", paths=["res://effect.gdshader"], lint=False)

    valid, before = pixel()
    log = tmp_path / "log"
    assert valid and before[0] > before[1] + 10 and "ERROR:" not in log.read_text(), (before, log.read_text()[-1000:])
    assert not replace("a[FW_BAD_INDEX]")["render_valid"]
    valid, fallback = pixel()
    assert not valid
    assert replace("1.0")["render_valid"]
    valid, after = pixel()
    assert valid and after[0] > before[0] + 20 and after[0] > after[1] + 10, (before, fallback, after)
    text = log.read_text()
    assert "Error compiling" in text and "FATAL:" not in text, text[-1400:]
    assert "rendering_device.cpp:" not in text and "is null." not in text, text[-1400:]


BRANCHES = """shader_type spatial;
void fragment() {
#if CURRENT_RENDERER == RENDERER_COMPATIBILITY
\tALBEDO = vec3(nonsense);
#endif
}
"""
SCENE = """[gd_scene format=3]
[sub_resource type="Shader" id="Shader_good"]
code = "shader_type spatial;
/* A \\"quoted\\" word, and a line that starts like a section:
[node name=\\"X\\"] */
void fragment() { ALBEDO = vec3(1.0); }
"
[sub_resource type="Shader" id="Shader_empty"]
[sub_resource type="Shader" id="Shader_bad"]
resource_name = "Bad"
code = "shader_type spatial;
void fragment() {
\tALBEDO = vec3(nonsense);
}
"
[node name="Main" type="Node3D"]
"""


def validate(folder, *options):
    done = subprocess.run([str(BINARY), "--headless", "--path", str(folder), *options], env=isolated_env(folder / f"home{len(options)}"), capture_output=True, text=True, timeout=120)
    return done.returncode, next(json.loads(line) for line in reversed(done.stdout.splitlines()) if line.startswith("{"))


def test_the_check_finds_shaders_inside_scenes_and_resources(tmp_path):
    (tmp_path / "project.godot").write_text("config_version=5\n")
    (tmp_path / "main.tscn").write_text(SCENE)
    (tmp_path / "own.tres").write_text('[gd_resource type="Shader" format=3]\n\n[resource]\ncode = "shader_type canvas_item;\nvoid fragment() { COLOR = nonsense; }\n"\n')
    code, summary = validate(tmp_path, "--validate-shaders")
    assert (code, summary["scanned"], summary["passed"]) == (1, 3, 1), summary
    found = {(failure["file"], int(failure["line"])) for failure in summary["failures"]}
    assert found == {("res://main.tscn::Shader_bad", 3), ("res://own.tres", 2)}, summary


def test_the_check_names_shaders_that_it_saw_for_one_renderer_only(tmp_path):
    (tmp_path / "project.godot").write_text("config_version=5\n")
    (tmp_path / "branches.gdshader").write_text(BRANCHES)
    (tmp_path / "plain.gdshader").write_text("shader_type spatial;\n")
    code, summary = validate(tmp_path, "--validate-shaders")
    assert code == 0 and summary["checked_for_this_renderer_only"] == ["res://branches.gdshader"], summary
    code, summary = validate(tmp_path, "--rendering-method", "gl_compatibility", "--validate-shaders")
    assert code == 1 and summary["renderer"] == "gl_compatibility", summary
