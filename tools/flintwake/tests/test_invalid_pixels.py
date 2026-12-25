"""One pixel with an invalid number must not brighten or darken the picture around it.

pow() of a slightly negative value gives such numbers. With MSAA, colors and UVs can be slightly negative at the edge of a
thin triangle. Needs Vulkan, a software driver is enough. The Compatibility renderer also needs xvfb-run.
See test_camera_cut.py for how to pick the card or test another build.
"""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest
from csharp_project import BINARY, isolated_env

BLACK, BRIGHT = 0, 0x447A0000  # The bits of 0.0 and 1000.0.
INVALID = {"NaN": 0x7FC00000, "-infinity": 0xFF800000 - (1 << 32), "-12, which the glow would divide by zero": 0xC1400000 - (1 << 32)}
MAIN_GD = """
extends SceneTree
# Arguments: glow or exposure, the bits of the small square's color, and the output file.
const SHADER := "shader_type spatial;
render_mode unshaded;
uniform int bits;
void fragment() { ALBEDO = vec3(intBitsToFloat(bits)); }"

func _initialize():
    var args := OS.get_cmdline_user_args()
    root.use_hdr_2d = RenderingServer.get_current_rendering_method() != "forward_plus"  # Without it, only Forward+ can store such numbers.
    var camera := Camera3D.new()
    camera.projection = Camera3D.PROJECTION_ORTHOGONAL
    camera.size = 2
    if args[0] == "exposure":
        camera.attributes = CameraAttributesPractical.new()
        camera.attributes.auto_exposure_enabled = true
        camera.attributes.auto_exposure_speed = 20
    root.add_child(camera)
    var world := WorldEnvironment.new()
    world.environment = Environment.new()
    world.environment.background_mode = Environment.BG_COLOR
    world.environment.background_color = Color(0.3, 0.3, 0.3)
    world.environment.glow_enabled = args[0] == "glow"
    world.environment.glow_hdr_threshold = 0.5
    root.add_child(world)
    var square := MeshInstance3D.new()
    square.mesh = QuadMesh.new()
    square.mesh.size = Vector2(0.05, 0.05)
    square.position.z = -2
    var shader := Shader.new()
    shader.code = SHADER  # Before a material uses it: Godot 4.8 keeps drawing the default material otherwise.
    var material := ShaderMaterial.new()
    material.shader = shader
    material.set_shader_parameter("bits", int(args[1]))
    square.material_override = material
    root.add_child(square)
    for i in 40:
        await RenderingServer.frame_post_draw
    var image := root.get_texture().get_image()
    image.convert(Image.FORMAT_RGB8)
    image.fill_rect(Rect2i(image.get_size() / 2 - Vector2i(6, 6), Vector2i(12, 12)), Color.BLACK)
    FileAccess.open(args[2], FileAccess.WRITE).store_buffer(image.get_data())
    quit()
""".replace("    ", "\t")


@pytest.mark.parametrize("renderer, effect", [
    ("forward_plus", "glow"), ("mobile", "glow"), ("gl_compatibility", "glow"), ("forward_plus", "exposure"),  # The other two have no automatic exposure.
])
def test_an_invalid_pixel_does_not_change_the_picture_around_it(tmp_path, renderer, effect):
    window = ["--display-driver", "offscreen"]
    start = [str(BINARY)]
    if renderer == "gl_compatibility":
        if not shutil.which("xvfb-run"):
            pytest.skip("no xvfb-run")
        start, window = ["xvfb-run", "-a", *start], ["--display-driver", "x11", "--rendering-driver", "opengl3"]
    (tmp_path / "project.godot").write_text('config_version=5\n[application]\nconfig/name="InvalidPixels"\n')
    (tmp_path / "main.gd").write_text(MAIN_GD)
    env = isolated_env(tmp_path)

    def picture(bits: int) -> bytes:
        output = tmp_path / str(bits)
        run = subprocess.run(
            [*start, *window, "--rendering-method", renderer, "--audio-driver", "Dummy", "--resolution", "320x180",
             "--fixed-fps", "60", "--path", str(tmp_path), "--script", "res://main.gd", "--", effect, str(bits), str(output)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", timeout=300,
        )
        assert run.returncode == 0 and output.exists(), f"exit {run.returncode}\n{run.stdout}"
        return output.read_bytes()

    def difference(one: bytes, two: bytes) -> int:
        return max(abs(a - b) for a, b in zip(one, two, strict=True))

    black = picture(BLACK)
    assert len(black) == 320 * 180 * 3
    changed = {name: difference(black, picture(bits)) for name, bits in INVALID.items() if effect == "glow" or bits != INVALID["-12, which the glow would divide by zero"]}
    assert max(changed.values()) <= 2, changed
    assert difference(black, picture(BRIGHT)) > 10  # The effect is really on.


SHADER = """shader_type spatial;
varying float height;
varying flat float level;
#include "res://part.gdshaderinc"
void vertex() { height = VERTEX.y; level = pow(COLOR.r, 2.0); }
void fragment() {
    vec3 tint = COLOR.rgb;
    float limited = max(height, 0.0);
    ALBEDO = pow(tint, vec3(2.2)); // WARN pow
    ALBEDO += pow(max(tint, vec3(0.0)), vec3(2.2)) + sqrt(limited) + sqrt(level) + sqrt(UV.x * UV.x) + pow(0.5 + UV.y, 2.0);
    if (UV.x > 0.5) {
        ALPHA = sqrt(1.0 - UV.x); // WARN sqrt
        tint = clamp(tint, 0.0, 1.0);
        EMISSION = log2(tint);
    }
    ROUGHNESS = inversesqrt(mix(height, 1.0, 0.5)); // WARN inversesqrt
    CURVE
}
"""
PART = "#define CURVE METALLIC = log(UV2.x);\n"


def test_the_shader_check_names_values_that_can_become_invalid(tmp_path):
    (tmp_path / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Check"\n')
    (tmp_path / "main.gdshader").write_text(SHADER)
    (tmp_path / "part.gdshaderinc").write_text(PART)
    run = subprocess.run([str(BINARY), "--headless", "--path", str(tmp_path), "--validate-shaders"], env=isolated_env(tmp_path), capture_output=True, text=True, timeout=60)
    summary = json.loads(next(line for line in run.stdout.splitlines() if line.startswith("{")))
    lines = SHADER.splitlines()
    expected = {(i + 1, line.split("WARN ")[1]) for i, line in enumerate(lines) if "WARN " in line}
    expected.add((next(i + 1 for i, line in enumerate(lines) if "CURVE" in line), "log"))
    found = {(w["line"], w["message"].split("`")[1].rstrip("()")) for w in summary["possible_invalid_numbers"]}
    assert run.returncode == 0 and found == expected
