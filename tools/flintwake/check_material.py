#!/usr/bin/env python3
"""Checks the maps of a material, or a .glb model, for faults that only show up later in the game.

  check_material.py --albedo A.png --normal N.png --orm O.png --height H.png --metres 1.0
  check_material.py --model tank.glb --length 7.5

Maps: seams, light that is painted into the colour, maps that don't belong together, a flipped normal map, sizes.
Model: real size, missing or stretched UVs, parts with much finer or coarser textures than the rest, triangles, memory.
Every map is optional except the colour. Exit code 0: nothing found, 1: at least one WARN line, 2: a file can't be read.
A warning is a reason to look, not proof. Needs numpy and Pillow.
"""
from __future__ import annotations

import argparse
import json
import math
import pathlib
import struct
import sys

import numpy as np
from PIL import Image

BAND = 8  # A seam is a step between two bands of this many pixels.
warnings = 0


def say(ok: bool, text: str) -> None:
    global warnings
    warnings += not ok
    print(("ok    " if ok else "WARN  ") + text)


def fault(bad: bool, text: str) -> bool:
    """For models with many parts: only the faults are worth a line."""
    if bad:
        say(False, text)
    return bad


def load(path: str, colour: bool = False) -> np.ndarray:
    """0 to 1, as height x width x 3 for colours and height x width for everything else."""
    image = Image.open(path)
    if colour:
        return np.asarray(image.convert("RGB"), np.float32) / 255
    values = np.asarray(image, np.float32)
    values = values if values.ndim == 2 else values[..., 0]
    return values / (65535 if image.mode.startswith("I") else 255)


def blur(values: np.ndarray, size: int) -> np.ndarray:
    """A box blur that wraps around, like a repeated texture."""
    for axis in (0, 1):
        total = np.cumsum(np.concatenate([values, np.take(values, range(size), axis)], axis), axis, dtype=np.float64)
        n = values.shape[axis]
        values = (np.take(total, range(size - 1, size - 1 + n), axis) - np.concatenate([np.zeros_like(np.take(total, [0], axis)), np.take(total, range(n - 1), axis)], axis)) / size
        values = np.roll(values, size // 2, axis)
    return values


def correlation(a: np.ndarray, b: np.ndarray) -> float:
    a, b = a - a.mean(), b - b.mean()
    return float((a * b).mean() / max(a.std() * b.std(), 1e-9))


def check_seams(name: str, values: np.ndarray) -> None:
    """Compares the step over the edge with the steps everywhere inside the picture."""
    for axis, sides in ((1, "left and right"), (0, "top and bottom")):
        rows = np.moveaxis(values, axis, 0)
        rows = rows[:, : rows.shape[1] // BAND * BAND].reshape(rows.shape[0], -1, BAND).mean(2)  # Fine grain isn't a seam.
        total = np.cumsum(np.concatenate([rows, rows[: 2 * BAND]]), 0, dtype=np.float64)
        bands = (total[BAND:] - total[:-BAND]) / BAND
        steps = np.abs(bands[BAND:] - bands[:-BAND]).mean(1)  # steps[i] lies between the rows i + BAND and i + BAND + 1.
        n = rows.shape[0]
        edge = steps[n - BAND - 1]
        usual = np.percentile(np.delete(steps[:n], range(n - 2 * BAND, n)), 99)
        say(edge <= 1.3 * usual or edge < 0.004, f"{name}: step between {sides} edge {edge:.3f}, inside at most {usual:.3f}")


def check_import_settings(name: str, picture: str) -> None:
    """An import without the editor window never marks a picture as used in 3D."""
    settings = pathlib.Path(f"{picture}.import")
    if not settings.is_file():
        return
    found = dict(line.split("=", 1) for line in settings.read_text().splitlines() if "=" in line)
    wrong = [text for key, default, good, text in (  # Godot uses the default for a setting that isn't there.
        ("mipmaps/generate", "false", ("true",), "no mipmaps, so it shimmers in the distance"),
        ("compress/mode", "0", ("2", "3", "4"), "not compressed for the card, so it takes four to eight times the memory"),
        ("compress/normal_map", "0", ("1",) if name == "normal" else ("0", "1", "2"), "not marked as a normal map"),
    ) if found.get(key, default) not in good]
    say(not wrong, f"{name}: import settings" + (": " + ", ".join(wrong) if wrong else ""))


def check_maps(args: argparse.Namespace) -> None:
    colour = load(args.albedo, colour=True)
    light = colour @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    height, width = light.shape
    maps = {"colour": light}
    for name in ("height", "roughness", "ao"):
        if getattr(args, name):
            maps[name] = load(getattr(args, name))
    if args.orm:
        orm = load(args.orm, colour=True)
        maps |= {"ao": orm[..., 0], "roughness": orm[..., 1]}
    normal = load(args.normal, colour=True) * 2 - 1 if args.normal else None
    if normal is not None:
        maps |= {"normal x": normal[..., 0] / 2, "normal y": normal[..., 1] / 2}
    print(f"{width} x {height} pixels")
    sizes = {name: f"{m.shape[1]} x {m.shape[0]}" for name, m in maps.items() if m.shape != light.shape}
    say(not sizes, f"all maps have the size of the colour {sizes or ''}")
    if not args.no_tile:
        for name, values in maps.items():
            check_seams(name, values)

    for name in ("albedo", "normal", "orm", "height", "roughness", "ao"):
        if getattr(args, name):
            check_import_settings(name, getattr(args, name))

    # Light in the colour: a slope over the whole picture, a dark rim, or a bright side on every bump.
    y, x = np.mgrid[-1:1:height * 1j, -1:1:width * 1j]
    base = np.stack([np.ones(light.size), x.ravel(), y.ravel(), (x * x + y * y).ravel()], 1)
    fit = np.linalg.lstsq(base, light.ravel(), rcond=None)[0] / max(light.mean(), 1e-6)
    slope, rim = 2 * math.hypot(fit[1], fit[2]), -2 * fit[3]
    say(slope < 0.15, f"colour: brightness changes by {slope:.0%} from one side to the other")
    say(rim < 0.15, f"colour: the corners are {max(rim, 0):.0%} darker than the middle")
    if normal is not None and normal.shape[:2] == light.shape:
        detail = blur(light, 3) - blur(light, 31)
        parts = [blur(normal[..., i], 3) - blur(normal[..., i], 31) for i in (0, 1)]
        side = [correlation(detail, p) for p in parts]
        strength = math.hypot(*side)
        say(strength < 0.25, f"colour: {strength:.2f} of the detail follows the slopes of the normal map (light from one side gives more than 0.25)")
    if "height" in maps and maps["height"].shape == light.shape:
        deep = correlation(blur(light, 5) - blur(light, 63), blur(maps["height"], 5) - blur(maps["height"], 63))
        say(deep < 0.5, f"colour: dark where the surface is deep, {deep:.2f} (above 0.5 it may hold shadows that the AO map adds again)")
    if normal is not None and "height" in maps and normal.shape[:2] == maps["height"].shape:
        h = maps["height"]
        pairs = []
        for slope_of_height, channel in ((np.roll(h, 1, 1) - np.roll(h, -1, 1), 0), (np.roll(h, -1, 0) - np.roll(h, 1, 0), 1)):
            pairs.append(correlation(blur(slope_of_height, 3), blur(normal[..., channel], 3)))
        say(pairs[0] > 0.3 and abs(pairs[1]) > 0.3, f"normal and height map describe the same surface: {pairs[0]:.2f} across, {abs(pairs[1]):.2f} along")
        say(pairs[1] > -0.3, "normal map: green points up, as Godot expects" if pairs[1] > -0.3 else "normal map: green points down. Invert the green channel")
    if normal is not None:
        length = np.linalg.norm(normal, axis=2)
        say(abs(float(np.median(length)) - 1) < 0.1 and normal[..., 2].mean() > 0.5, f"normal map: vectors have length {np.median(length):.2f} and point outwards")
    dark, bright = float((light < 30 / 255).mean()), float((light > 240 / 255).mean())
    say(dark < 0.05, f"colour: {dark:.0%} is darker than any real paint, stone or wood")
    say(bright < 0.05, f"colour: {bright:.0%} is brighter than fresh snow")
    if "roughness" in maps:
        low, high = np.percentile(maps["roughness"], [5, 95])
        say(high - low > 0.05, f"roughness: from {low:.2f} to {high:.2f}")
    if args.metres:
        density = width / args.metres
        near = density_distance(density)
        say(near <= args.nearest, f"scale: {density:.0f} pixels per metre, sharp from {near:.1f} m away (1080p, 75 degrees). Asked for: {args.nearest} m")
    texture_memory([(width, height, name == "normal") for name in ("albedo", "normal", "orm", "height", "roughness", "ao") if getattr(args, name)])


def density_distance(pixels_per_metre: float) -> float:
    """How near a 1080p picture with a vertical field of view of 75 degrees can come before one texel covers more than one pixel."""
    return 1080 / (2 * math.tan(math.radians(75 / 2)) * pixels_per_metre)


def texture_memory(pictures: list[tuple[int, int, bool]]) -> None:
    """Width, height, and whether it is a normal map or has transparency: those take 1 byte per pixel instead of 1/2."""
    if pictures:
        packed = sum(w * h * (1 if full else 0.5) for w, h, full in pictures) * 4 / 3 / 2**20
        plain = sum(w * h * 4 for w, h, _ in pictures) * 4 / 3 / 2**20
        print(f"info  {packed:.1f} MB of card memory as VRAM Compressed, {plain:.1f} MB as Lossless, both with mipmaps")


def read_glb(path: str) -> tuple[dict, bytes]:
    data = pathlib.Path(path).read_bytes()
    if data[:4] != b"glTF":
        raise ValueError(f"{path} isn't a .glb file")
    length = struct.unpack_from("<I", data, 12)[0]
    return json.loads(data[20 : 20 + length]), data[28 + length :]


def check_model(args: argparse.Namespace) -> None:
    gltf, blob = read_glb(args.model)
    kinds = {5120: "i1", 5121: "u1", 5122: "<i2", 5123: "<u2", 5125: "<u4", 5126: "<f4"}
    widths = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}

    def values(index: int) -> np.ndarray:
        a = gltf["accessors"][index]
        view = gltf["bufferViews"][a["bufferView"]]
        kind, n = np.dtype(kinds[a["componentType"]]), widths[a["type"]]
        start = view.get("byteOffset", 0) + a.get("byteOffset", 0)
        stride = view.get("byteStride") or kind.itemsize * n
        raw = np.lib.stride_tricks.as_strided(np.frombuffer(blob, "u1")[start:], (a["count"], kind.itemsize * n), (stride, 1))
        return np.ascontiguousarray(raw).view(kind).reshape(a["count"], n)

    def picture_size(material: dict) -> tuple[int, int]:
        info = material.get("pbrMetallicRoughness", {}).get("baseColorTexture") or material.get("normalTexture")
        if not info:
            return (0, 0)
        image = gltf["images"][gltf["textures"][info["index"]]["source"]]
        if "bufferView" not in image:
            return Image.open(pathlib.Path(args.model).with_name(image["uri"])).size
        view = gltf["bufferViews"][image["bufferView"]]
        import io
        return Image.open(io.BytesIO(blob[view.get("byteOffset", 0) :][: view["byteLength"]])).size

    low, high = np.full(3, np.inf), np.full(3, -np.inf)
    triangles, parts = 0, []

    def visit(index: int, parent: np.ndarray) -> None:
        nonlocal low, high, triangles
        node = gltf["nodes"][index]
        if "matrix" in node:
            local = np.array(node["matrix"], float).reshape(4, 4).T
        else:
            qx, qy, qz, qw = node.get("rotation", (0, 0, 0, 1))
            turn = np.array([[1 - 2 * (qy * qy + qz * qz), 2 * (qx * qy - qz * qw), 2 * (qx * qz + qy * qw)],
                             [2 * (qx * qy + qz * qw), 1 - 2 * (qx * qx + qz * qz), 2 * (qy * qz - qx * qw)],
                             [2 * (qx * qz - qy * qw), 2 * (qy * qz + qx * qw), 1 - 2 * (qx * qx + qy * qy)]])
            local = np.eye(4)
            local[:3, :3] = turn * np.array(node.get("scale", (1, 1, 1)))
            local[:3, 3] = node.get("translation", (0, 0, 0))
        world = parent @ local
        for number, part in enumerate(gltf["meshes"][node["mesh"]]["primitives"] if "mesh" in node else []):
            if part.get("mode", 4) != 4:
                continue
            points = values(part["attributes"]["POSITION"]) @ world[:3, :3].T + world[:3, 3]
            order = values(part["indices"]).ravel().astype(int) if "indices" in part else np.arange(len(points))
            low, high = np.minimum(low, points.min(0)), np.maximum(high, points.max(0))
            triangles += len(order) // 3
            name = f"{node.get('name', index)}, surface {number}"
            if "COLOR_0" in part["attributes"]:
                paint = values(part["attributes"]["COLOR_0"])[:, :3]
                if paint.min() >= (1 if paint.dtype.kind == "f" else np.iinfo(paint.dtype).max):
                    if "COLOR_1" in part["attributes"]:
                        fault(True, f"{name}: the first set of vertex colours is all white. Godot ignores the second one")
                    else:
                        print(f"info  {name}: the vertex colours are all white, as if there were none")
            material = gltf["materials"][part["material"]] if "material" in part else {}
            if "TEXCOORD_0" not in part["attributes"]:
                parts.append((name, None, None, 0.0, material))
                continue
            p, uv = points[order].reshape(-1, 3, 3), values(part["attributes"]["TEXCOORD_0"])[order].reshape(-1, 3, 2).astype(float)
            a, b = p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]
            along = a / np.maximum(np.linalg.norm(a, axis=1, keepdims=True), 1e-12)
            across = np.cross(np.cross(a, b), along)
            across /= np.maximum(np.linalg.norm(across, axis=1, keepdims=True), 1e-12)
            flat = np.stack([np.stack([(a * along).sum(1), (a * across).sum(1)], 1), np.stack([(b * along).sum(1), (b * across).sum(1)], 1)], 1)
            area = np.abs(np.linalg.det(flat)) / 2
            good = area > 1e-10
            stretch = np.linalg.svd(np.linalg.solve(flat[good], np.stack([uv[:, 1] - uv[:, 0], uv[:, 2] - uv[:, 0]], 1)[good]), compute_uv=False)
            parts.append((name, stretch, area[good], float(area.sum()), material))
        for child in node.get("children", []):
            visit(child, world)

    for root in gltf["scenes"][gltf.get("scene", 0)]["nodes"]:
        visit(root, np.eye(4))
    if not parts:
        say(False, "no triangle mesh in this model")
        return
    size = high - low
    print(f"{triangles:,} triangles in {len(parts)} surfaces, {size[0]:.2f} x {size[1]:.2f} x {size[2]:.2f} m (width, height, depth)")
    if args.length:
        longest = float(size.max())
        say(abs(longest / args.length - 1) < 0.1, f"size: the longest side is {longest:.2f} m, the real thing is {args.length} m")
    densities, pictures, faulty = {}, {}, 0
    for name, stretch, area, whole, material in parts:
        if stretch is None:
            faulty += fault(True, f"{name}: no UVs, so no texture can be put on it")
            continue
        if not area.size:  # Every triangle is a line or a point, so there is nothing to measure.
            faulty += fault(True, f"{name}: no triangle has any area")
            continue
        pixels = picture_size(material)
        if material:
            pictures[material.get("name", name)] = pixels
        empty = area[stretch[:, 1] < 1e-6].sum() / max(whole, 1e-12)
        missing = fault(empty >= 0.02, f"{name}: {empty:.0%} of the surface has UVs without any area")
        pulled = area[stretch[:, 0] > 3 * np.maximum(stretch[:, 1], 1e-9)].sum() / max(whole, 1e-12)
        faulty += fault(pulled >= 0.1, f"{name}: the texture is stretched to more than three times its width on {pulled:.0%} of the surface") or missing
        side = math.sqrt(max(pixels[0] * pixels[1], 1)) if pixels[0] else 1.0
        per_metre = np.sqrt(stretch[:, 0] * np.maximum(stretch[:, 1], 1e-9)) * side
        order = np.argsort(per_metre)
        densities[name] = (float(per_metre[order][np.searchsorted(np.cumsum(area[order]), area.sum() / 2)]), whole, bool(pixels[0]))
    say(True, f"{len(parts) - faulty} of {len(parts)} surfaces have usable UVs")
    with_picture = {n: d for n, (d, _, has) in densities.items() if has}
    if with_picture:
        middle = float(np.median(list(with_picture.values())))
        print(f"info  {middle:.0f} pixels per metre on most parts, sharp from {density_distance(middle):.1f} m away")
        for name, d in with_picture.items():
            fault(not middle / 3 < d < middle * 3, f"{name}: {d:.0f} pixels per metre, most parts have {middle:.0f}. It will look {'blurred' if d < middle else 'too fine'} beside them")
    without = {n: d for n, (d, _, has) in densities.items() if not has}
    if without:  # The game adds the texture later, so its size is unknown here.
        each = ", ".join(f"{n}: {d:.2g}" for n, d in without.items())
        print(f"info  no texture inside these surfaces. How often one would repeat per metre: {each}")
    texture_memory([(*size, False) for size in pictures.values() if size[0]])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--albedo", help="the colour map")
    for name in ("normal", "height", "roughness", "ao"):
        parser.add_argument(f"--{name}")
    parser.add_argument("--orm", help="one picture with AO in red, roughness in green and metal in blue, instead of --ao and --roughness")
    parser.add_argument("--no-tile", action="store_true", help="the texture isn't repeated, so don't look for seams")
    parser.add_argument("--metres", type=float, help="how many metres of real surface the width of the texture shows")
    parser.add_argument("--nearest", type=float, default=1.0, help="how near the player's eye comes, in metres (default 1)")
    parser.add_argument("--model", help="a .glb file")
    parser.add_argument("--length", type=float, help="the longest side of the real thing, in metres")
    args = parser.parse_args()
    if not args.albedo and not args.model:
        parser.error("give --albedo or --model")
    try:
        if args.albedo:
            check_maps(args)
        if args.model:
            check_model(args)
    except (OSError, ValueError, KeyError) as error:
        print(f"can't check this: {error}", file=sys.stderr)
        return 2
    print(f"{warnings} warnings" if warnings else "nothing found")
    return 1 if warnings else 0


if __name__ == "__main__":
    sys.exit(main())
