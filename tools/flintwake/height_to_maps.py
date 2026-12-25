#!/usr/bin/env python3
"""Calculates the maps of a material from its colour picture and a height map of the same surface.

  height_to_maps.py --colour plate.png --height plate_drawn_height.png --out maps/plate --metres 1.0 --relief-mm 25 --wear 0.5 --dirt 0.4

Writes OUT_basecolor.png, OUT_normal.png (green points up, as Godot expects), OUT_orm.png (red AO, green roughness,
blue metal, for ORMMaterial3D) and OUT_height.png. --wear lays bare metal on raised edges, --dirt fills the recesses.
Inside a Godot project it also writes the import settings: an import without the editor window leaves pictures without
mipmaps, uncompressed and not marked as normal maps, so they shimmer and take four to eight times the memory.
All maps come from one height map, so they always fit together. The height map itself is an estimate: check it by eye.
Needs numpy and Pillow.
"""
from __future__ import annotations

import argparse
import pathlib

import numpy as np
from PIL import Image

from check_material import blur, load


def stretch(values: np.ndarray, low: float, high: float) -> np.ndarray:
    """0 at `low`, 1 at `high`, with soft ends."""
    t = np.clip((values - low) / max(high - low, 1e-9), 0, 1)
    return t * t * (3 - 2 * t)


def write_import_settings(picture: pathlib.Path, name: str) -> str:
    """Godot fills in every setting that's missing here with its default. In a file that exists, only these settings change."""
    project = next((folder for folder in picture.resolve().parents if (folder / "project.godot").is_file()), None)
    settings = pathlib.Path(f"{picture}.import")
    if project is None:
        return "no import settings, because it isn't inside a Godot project"
    lines = ["compress/mode=2", "mipmaps/generate=true", "detect_3d/compress_to=0"]
    if name == "normal":
        lines.append("compress/normal_map=1")
    if name == "orm":  # Far away, small bumps turn into roughness. Without this, metal glitters in the distance.
        normal = picture.resolve().with_name(picture.name.replace("_orm.png", "_normal.png")).relative_to(project)
        lines += ["compress/normal_map=2", "roughness/mode=3", f'roughness/src_normal="res://{normal.as_posix()}"']
    text = settings.read_text() if settings.exists() else '[remap]\n\nimporter="texture"\n\n[params]\n\n'
    keys = tuple(line.split("=")[0] + "=" for line in lines)
    kept = [line for line in text.rstrip("\n").split("\n") if not line.startswith(keys)]
    settings.write_text("\n".join(kept + ([""] if kept[-1] == "[params]" else []) + lines) + "\n")
    return "import settings written"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--colour", required=True)
    parser.add_argument("--height", required=True)
    parser.add_argument("--out", required=True, help="folder and first part of the file names")
    parser.add_argument("--metres", type=float, required=True, help="how many metres of real surface the width of the picture shows")
    parser.add_argument("--relief-mm", type=float, required=True, help="how far the highest point lies above the deepest")
    parser.add_argument("--roughness", type=float, default=0.6, help="of the clean surface (default 0.6)")
    parser.add_argument("--grain", type=float, default=0.6, help="0 to 1: how much of the finest relief to keep (default 0.6)")
    parser.add_argument("--wear", type=float, default=0, help="0 to 1: bare metal on raised edges")
    parser.add_argument("--dirt", type=float, default=0, help="0 to 1: dirt in the recesses")
    parser.add_argument("--flatten-light", type=float, default=0.5, help="0 to 1: how much of the drawn shadow in recesses to take out of the colour (default 0.5)")
    parser.add_argument("--one-colour", action="store_true", help="use only the average colour, shaded by the height map: for a fine weave, whose drawn threads never lie exactly on the drawn heights")
    args = parser.parse_args()
    outputs = [pathlib.Path(f"{args.out}_{name}.png") for name in ("basecolor", "normal", "orm", "height")]
    for picture in (args.colour, args.height):
        if any(out.exists() and out.samefile(picture) for out in outputs):
            raise SystemExit(f"--out {args.out} would write over the input {picture}. Choose another name.")

    colour = load(args.colour, colour=True)
    height = load(args.height)
    if height.shape != colour.shape[:2]:
        raise SystemExit(f"the pictures have different sizes: {colour.shape[1]} x {colour.shape[0]} and {height.shape[1]} x {height.shape[0]}")
    if args.one_colour:
        colour = np.clip(colour.mean((0, 1)) * (0.62 + 0.76 * (height - height.min()) / max(np.ptp(height), 1e-6))[..., None], 0, 1)
    colour = colour ** 2.2
    broad = blur(height, 9)
    height = blur(broad + args.grain * (height - broad), 3)  # Drawn height maps carry the grain of the colour picture.
    low, high = height.min(), height.max()
    height = (height - low) / max(high - low, 1e-6)
    texel = args.metres / height.shape[1]
    metres = height * args.relief_mm / 1000

    # Slopes in metres per metre, so the light falls as it would on the real surface.
    normal = np.stack([(np.roll(metres, 1, 1) - np.roll(metres, -1, 1)) / (2 * texel), (np.roll(metres, -1, 0) - np.roll(metres, 1, 0)) / (2 * texel), np.ones_like(metres)], 2)
    normal /= np.linalg.norm(normal, axis=2, keepdims=True)

    # A point is shaded by how far it lies below its surroundings, near ones first.
    sizes = [size for size in (9, 25, 65) if size < min(height.shape)]
    below = sum(np.maximum(blur(metres, size) - metres, 0) / (size * texel) for size in sizes)
    ao = 1 / (1 + 5 * below)

    grain = blur(colour.mean(2), 3) - blur(colour.mean(2), 25)
    grain = np.clip(grain / max(3 * grain.std(), 1e-6), -1, 1)
    colour = colour / (ao[..., None] ** args.flatten_light)
    roughness = np.clip(args.roughness + 0.08 * grain, 0.05, 1)
    metal = np.zeros_like(height)

    if args.wear:
        # Edges stand out from both sides. Patches of the colour's own grain keep the wear from looking like an outline.
        edge = np.maximum(blur(metres, 3) - blur(metres, 9), 0) / (9 * texel)
        patches = blur(grain, 31)
        patches = np.clip(0.5 + patches / max(4 * patches.std(), 1e-6), 0, 1)
        rubbed = edge / max(np.percentile(edge, 99.5), 1e-9) * (0.25 + patches) + 0.12 * grain
        worn = stretch(rubbed, 1.05 - 0.7 * args.wear, 1.30 - 0.7 * args.wear)[..., None]
        colour = colour * (1 - worn) + np.array([0.42, 0.41, 0.39]) * worn
        metal, roughness = worn[..., 0], roughness * (1 - worn[..., 0]) + 0.38 * worn[..., 0]
    if args.dirt:
        deep = below + 0.03 * np.maximum(grain, 0) + 0.15 * (blur(grain, 65) - blur(grain, 65).min())
        dirty = args.dirt * stretch(deep, *np.percentile(deep, [55, 97]))[..., None]
        colour = colour * (1 - dirty) + np.array([0.060, 0.048, 0.034]) * dirty
        metal, roughness = metal * (1 - dirty[..., 0]), roughness * (1 - dirty[..., 0]) + 0.92 * dirty[..., 0]

    pathlib.Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    for name, values in (("basecolor", np.clip(colour, 0, 1) ** (1 / 2.2)), ("normal", normal / 2 + 0.5), ("orm", np.stack([ao, roughness, metal], 2)), ("height", height)):
        Image.fromarray((np.clip(values, 0, 1) * 255 + 0.5).astype(np.uint8)).save(f"{args.out}_{name}.png")
        print(f"{args.out}_{name}.png: {write_import_settings(pathlib.Path(f'{args.out}_{name}.png'), name)}")


if __name__ == "__main__":
    main()
