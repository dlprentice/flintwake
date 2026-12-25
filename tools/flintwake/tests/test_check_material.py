"""check_material.py must stay quiet about a good material or model and name each fault that's built in on purpose."""
from __future__ import annotations

import json
import math
import pathlib
import struct
import subprocess
import sys

import pytest

np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")

TOOL = pathlib.Path(__file__).resolve().parents[1] / "check_material.py"
SIZE = 256


def run(*args: object) -> tuple[int, list[str]]:
    done = subprocess.run([sys.executable, str(TOOL), *map(str, args)], capture_output=True, text=True, timeout=60)
    assert done.returncode in (0, 1), done.stderr
    return done.returncode, [line for line in done.stdout.splitlines() if line.startswith("WARN")]


def surface(seed: int, repeats: bool = True) -> np.ndarray:
    """Bumps of several sizes, 0 to 1, that continue over the edges."""
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:SIZE, 0:SIZE] / SIZE * 2 * math.pi
    total = np.zeros((SIZE, SIZE))
    for _ in range(60):
        a, b = rng.integers(-14, 15, 2)
        if not repeats:
            a, b = a + 0.5, b + 0.5
        total += np.sin(a * x + b * y + rng.uniform(0, 7)) / (2 + math.hypot(a, b))
    return (total - total.min()) / (total.max() - total.min())


def normal_of(height: np.ndarray, green: int = 1) -> np.ndarray:
    across = (np.roll(height, 1, 1) - np.roll(height, -1, 1)) * 6
    along = (np.roll(height, -1, 0) - np.roll(height, 1, 0)) * 6 * green
    vector = np.stack([across, along, np.ones_like(height)], 2)
    return vector / np.linalg.norm(vector, axis=2, keepdims=True) / 2 + 0.5


@pytest.fixture
def material(tmp_path):
    height, paint = surface(1), surface(2)
    maps = {
        "albedo": np.stack([0.30 + 0.1 * paint, 0.35 + 0.1 * paint, 0.2 + 0.1 * paint], 2),
        "normal": normal_of(height),
        "height": height,
        "roughness": 0.4 + 0.4 * surface(3),
        "ao": 0.7 + 0.3 * height,
    }

    def check(*extra: object, **changed: np.ndarray) -> list[str]:
        args: list[object] = []
        for name, values in (maps | changed).items():
            Image.fromarray((np.clip(values, 0, 1) * 255 + 0.5).astype(np.uint8)).save(tmp_path / f"{name}.png")
            args += [f"--{name}", tmp_path / f"{name}.png"]
        code, found = run(*args, *extra)
        assert code == bool(found)
        return found

    return maps, check


def test_a_good_material_gives_no_warning(material):
    assert material[1]("--metres", 0.25) == []


def test_seam(material):
    maps, check = material
    paint = surface(2, repeats=False)
    found = check(albedo=np.stack([0.2 + 0.5 * paint] * 3, 2))
    assert found and all("edge" in line and "colour" in line for line in found), found


def test_light_from_one_side_in_the_colour(material):
    maps, check = material
    light = (maps["normal"][..., :1] - 0.5) * 0.6
    found = check(albedo=maps["albedo"] + light)
    assert len(found) == 1 and "slopes of the normal map" in found[0], found


def test_shadows_in_the_colour(material):
    maps, check = material
    found = check(albedo=maps["albedo"] * (0.3 + 0.7 * maps["height"][..., None]))
    assert any("dark where the surface is deep" in line for line in found), found


@pytest.mark.parametrize("shade, words", [("slope", "from one side to the other"), ("rim", "darker than the middle")])
def test_uneven_light(material, shade, words):
    maps, check = material
    y, x = np.mgrid[-1:1:SIZE * 1j, -1:1:SIZE * 1j]
    factor = 1 + 0.2 * x if shade == "slope" else 1.1 - 0.2 * (x * x + y * y)
    found = check("--no-tile", albedo=maps["albedo"] * factor[..., None])
    assert len(found) == 1 and words in found[0], found


def test_normal_map_with_green_down(material):
    maps, check = material
    found = check(normal=normal_of(maps["height"], green=-1))
    assert len(found) == 1 and "green points down" in found[0], found


def test_maps_of_two_different_surfaces(material):
    found = material[1](normal=normal_of(surface(9)))
    assert len(found) == 1 and "describe the same surface" in found[0], found


def test_maps_of_different_size(material):
    maps, check = material
    found = check(roughness=maps["roughness"][::2, ::2])
    assert len(found) == 1 and "size" in found[0], found


def test_too_few_pixels_for_the_distance(material):
    found = material[1]("--metres", 4)
    assert len(found) == 1 and "64 pixels per metre" in found[0], found


@pytest.mark.parametrize("name, setting, words", [
    ("albedo", "mipmaps/generate=false", "shimmers"),
    ("albedo", "compress/mode=0", "not compressed"),
    ("normal", "compress/normal_map=0", "not marked as a normal map"),
])
def test_import_settings_of_a_run_without_the_editor(material, tmp_path, name, setting, words):
    good = {"compress/mode": "2", "mipmaps/generate": "true", "compress/normal_map": "1" if name == "normal" else "0"}
    settings = tmp_path / f"{name}.png.import"
    settings.write_text("[params]\n" + "\n".join("=".join(pair) for pair in good.items()))
    assert material[1]() == []
    key, value = setting.split("=")
    settings.write_text("[params]\n" + "\n".join("=".join(pair) for pair in (good | {key: value}).items()))
    found = material[1]()
    assert len(found) == 1 and words in found[0], found
    del good[key]  # Godot's default is the wrong value for each of the three.
    settings.write_text("[params]\n" + "\n".join("=".join(pair) for pair in good.items()))
    assert material[1]() == found


def test_maps_made_from_a_height_map_pass_the_check(tmp_path):
    (tmp_path / "project.godot").write_text("config_version=5\n")
    paint, height = 0.35 + 0.1 * surface(2), surface(1)
    Image.fromarray((np.stack([paint] * 3, 2) * 255).astype(np.uint8)).save(tmp_path / "colour.png")
    Image.fromarray((height * 255).astype(np.uint8)).save(tmp_path / "drawn.png")
    subprocess.run([sys.executable, str(TOOL.with_name("height_to_maps.py")), "--colour", str(tmp_path / "colour.png"), "--height", str(tmp_path / "drawn.png"),
                    "--out", str(tmp_path / "maps" / "wall"), "--metres", "0.25", "--relief-mm", "6", "--flatten-light", "0"], check=True, timeout=60)
    maps = {name: tmp_path / "maps" / f"wall_{name}.png" for name in ("basecolor", "normal", "orm", "height")}
    assert run("--albedo", maps["basecolor"], "--normal", maps["normal"], "--orm", maps["orm"], "--height", maps["height"], "--metres", 0.25) == (0, [])
    assert "compress/normal_map=1" in pathlib.Path(f"{maps['normal']}.import").read_text()
    assert 'roughness/src_normal="res://maps/wall_normal.png"' in pathlib.Path(f"{maps['orm']}.import").read_text()
    # A slope of 45 degrees must come out as 45 degrees: 6 mm of height over the same length of surface.
    normal = np.asarray(Image.open(maps["normal"]), float) / 127.5 - 1
    real = np.asarray(Image.open(maps["height"]), float) / 255 * 6 / 1000 / (0.25 / SIZE)
    expected = np.roll(real, 1, 1) - np.roll(real, -1, 1)
    found = 2 * normal[..., 0] / normal[..., 2]
    assert np.polyfit(expected.ravel(), found.ravel(), 1)[0] == pytest.approx(1, abs=0.06)


def test_one_colour_follows_the_height_map_and_not_the_drawing(tmp_path):
    """The threads of a drawn weave lie beside those of its height map. With --one-colour, only the average colour counts."""
    height = surface(3)
    height = (height - height.min()) / np.ptp(height)
    drawn = np.random.default_rng(1).uniform(-0.2, 0.2, height.shape)[..., None] + np.array([0.5, 0.4, 0.3])
    for name, values in (("colour", drawn), ("drawn", height)):
        Image.fromarray((np.clip(values, 0, 1) * 255).astype(np.uint8)).save(tmp_path / f"{name}.png")
    follows = {}
    for option in ("--metres=1", "--one-colour"):
        subprocess.run([sys.executable, str(TOOL.with_name("height_to_maps.py")), "--colour", str(tmp_path / "colour.png"), "--height", str(tmp_path / "drawn.png"),
                        "--out", str(tmp_path / "out"), "--metres", "1", "--relief-mm", "5", option], check=True, capture_output=True)
        made = np.asarray(Image.open(tmp_path / "out_basecolor.png"), dtype=float) / 255
        follows[option] = np.corrcoef(made.mean(2).ravel(), height.ravel())[0, 1]
        assert made.mean((0, 1)) == pytest.approx([0.5, 0.4, 0.3], abs=0.06)
    assert follows["--one-colour"] > 0.95 and follows["--metres=1"] < 0.5, follows


def test_an_orm_map_is_read_by_its_channels(material, tmp_path):
    material[1]()  # Writes the pictures.
    Image.fromarray(np.stack([(surface(3) * 255).astype(np.uint8), np.full((SIZE, SIZE), 150, np.uint8), np.zeros((SIZE, SIZE), np.uint8)], 2)).save(tmp_path / "orm.png")
    code, found = run("--albedo", tmp_path / "albedo.png", "--orm", tmp_path / "orm.png")
    assert code == 1 and len(found) == 1 and "roughness: from 0.59 to 0.59" in found[0], found


def test_old_import_settings_are_corrected_and_the_rest_is_kept(tmp_path):
    (tmp_path / "project.godot").write_text("config_version=5\n")
    for name in ("colour", "drawn"):
        Image.fromarray((surface(1) * 200).astype(np.uint8)).save(tmp_path / f"{name}.png")
    old = tmp_path / "wall_normal.png.import"
    old.write_text('[remap]\n\nimporter="texture"\nuid="uid://abc"\n\n[params]\n\ncompress/mode=0\ncompress/normal_map=0\nmipmaps/generate=false\nprocess/size_limit=512\n')
    subprocess.run([sys.executable, str(TOOL.with_name("height_to_maps.py")), "--colour", str(tmp_path / "colour.png"), "--height", str(tmp_path / "drawn.png"),
                    "--out", str(tmp_path / "wall"), "--metres", "1", "--relief-mm", "6"], check=True, timeout=60)
    lines = old.read_text().splitlines()
    assert {'uid="uid://abc"', "process/size_limit=512", "compress/mode=2", "compress/normal_map=1", "mipmaps/generate=true"} <= set(lines)
    assert len([line for line in lines if line.startswith(("compress/mode", "mipmaps/generate", "compress/normal_map"))]) == 3, lines


def test_a_file_that_is_not_there(tmp_path):
    done = subprocess.run([sys.executable, str(TOOL), "--albedo", str(tmp_path / "no.png")], capture_output=True, text=True, timeout=60)
    assert done.returncode == 2 and "can't check this" in done.stderr


def write_plates(path: pathlib.Path, plates: list[tuple[float, float, float, float, bool]], scale: float = 1.0, colours: tuple[float, ...] = (), textured: bool = True) -> pathlib.Path:
    """One flat plate per entry: width, height, and how often the texture repeats along each, with or without UVs."""
    picture = path.with_suffix(".png")
    Image.new("RGB", (256, 256), (90, 100, 60)).save(picture)
    blob, views, accessors, meshes, nodes = b"", [], [], [], []

    def add(data: bytes, kind: int, count: int, shape: str) -> int:
        nonlocal blob
        views.append({"buffer": 0, "byteOffset": len(blob), "byteLength": len(data)})
        accessors.append({"bufferView": len(views) - 1, "componentType": kind, "count": count, "type": shape})
        blob += data
        return len(accessors) - 1

    for w, h, u, v, has_uv in plates:
        attributes = {"POSITION": add(struct.pack("<12f", 0, 0, 0, w, 0, 0, w, h, 0, 0, h, 0), 5126, 4, "VEC3")}
        if has_uv:
            attributes["TEXCOORD_0"] = add(struct.pack("<8f", 0, 0, u, 0, u, v, 0, v), 5126, 4, "VEC2")
        for number, shade in enumerate(colours):
            whole = isinstance(shade, int)
            attributes[f"COLOR_{number}"] = add(bytes([shade, shade, shade, 255] * 4) if whole else struct.pack("<4f", shade, shade, shade, 1) * 4, 5121 if whole else 5126, 4, "VEC4")
        order = add(struct.pack("<6I", 0, 1, 2, 0, 2, 3), 5125, 6, "SCALAR")
        meshes.append({"primitives": [{"attributes": attributes, "indices": order, "material": 0}]})
        nodes.append({"mesh": len(meshes) - 1, "name": f"plate{len(meshes)}", "scale": [scale] * 3})
    data = json.dumps({
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": list(range(len(nodes)))}], "nodes": nodes, "meshes": meshes,
        "materials": [{"name": "paint", "pbrMetallicRoughness": {"baseColorTexture": {"index": 0}} if textured else {}}],
        "textures": [{"source": 0}], "images": [{"uri": picture.name}],
        "accessors": accessors, "bufferViews": views, "buffers": [{"byteLength": len(blob)}],
    }).encode()
    data += b" " * (-len(data) % 4)
    path.write_bytes(struct.pack("<4sIIII", b"glTF", 2, 28 + len(data) + len(blob), len(data), 0x4E4F534A) + data + struct.pack("<II", len(blob), 0x004E4942) + blob)
    return path


GOOD = (2.0, 1.0, 2.0, 1.0, True)


def test_a_good_model_gives_no_warning(tmp_path):
    assert run("--model", write_plates(tmp_path / "a.glb", [GOOD, GOOD]), "--length", 2) == (0, [])


@pytest.mark.parametrize("bad, words", [
    ((2.0, 1.0, 0.0, 0.0, False), "no UVs"),
    ((2.0, 1.0, 2.0, 0.0, True), "UVs without any area"),
    ((2.0, 1.0, 2.0, 0.2, True), "stretched"),
    ((2.0, 1.0, 0.2, 0.1, True), "pixels per metre"),
    ((0.0, 1.0, 2.0, 1.0, True), "no triangle has any area"),
])
def test_a_plate_with_bad_uvs(tmp_path, bad, words):
    code, found = run("--model", write_plates(tmp_path / "a.glb", [GOOD, GOOD, bad]))
    assert code == 1 and any(words in line and "plate3" in line for line in found), found
    assert not any("plate1" in line or "plate2" in line for line in found), found


def test_a_model_in_centimetres(tmp_path):
    code, found = run("--model", write_plates(tmp_path / "a.glb", [GOOD], scale=100), "--length", 2)
    assert code == 1 and "the longest side is 200.00 m" in found[0], found


def test_vertex_colours_that_godot_would_not_see(tmp_path):
    assert run("--model", write_plates(tmp_path / "a.glb", [GOOD], colours=(120,)))[0] == 0
    assert run("--model", write_plates(tmp_path / "a.glb", [GOOD], colours=(120, 255)))[0] == 0
    code, found = run("--model", write_plates(tmp_path / "a.glb", [GOOD], colours=(255, 120)))
    assert code == 1 and len(found) == 1 and "all white" in found[0], found
    code, found = run("--model", write_plates(tmp_path / "a.glb", [GOOD], colours=(1.0, 0.4)))
    assert code == 1 and len(found) == 1 and "all white" in found[0], found
    assert run("--model", write_plates(tmp_path / "a.glb", [GOOD], colours=(0.4,))) == (0, [])


def test_what_a_model_without_textures_and_with_white_vertex_colours_says(tmp_path):
    done = subprocess.run([sys.executable, str(TOOL), "--model", str(write_plates(tmp_path / "a.glb", [GOOD], colours=(255,), textured=False))], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "the vertex colours are all white, as if there were none" in done.stdout, done.stdout
    assert "How often one would repeat per metre: plate1, surface 0: 1" in done.stdout, done.stdout


def test_a_model_without_a_single_triangle(tmp_path):
    code, found = run("--model", write_plates(tmp_path / "a.glb", []))
    assert code == 1 and len(found) == 1 and "no triangle mesh" in found[0], found


@pytest.mark.parametrize("colour, drawn", [("colour", "wall_height"), ("wall_basecolor", "drawn")])
def test_the_maps_are_never_written_over_an_input(tmp_path, colour, drawn):
    for name in (colour, drawn):
        Image.fromarray((surface(1) * 200).astype(np.uint8)).save(tmp_path / f"{name}.png")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    done = subprocess.run([sys.executable, str(TOOL.with_name("height_to_maps.py")), "--colour", str(tmp_path / f"{colour}.png"), "--height", str(tmp_path / f"{drawn}.png"),
                           "--out", str(tmp_path / "wall"), "--metres", "1", "--relief-mm", "6"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and "input" in done.stderr and {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before, done.stdout + done.stderr
