"""Draws what the two screens in the cabin show, and the lit legends of its keys. python3 screens.py OUT_FOLDER"""
import sys
import numpy as np
from PIL import Image, ImageDraw, ImageFont
out = sys.argv[1]; size = (1024, 640); cyan, dim, warm, red = (90, 215, 240), (28, 78, 92), (255, 176, 64), (255, 84, 60)
def font(n):
    return ImageFont.load_default(n)

def hills(seed, cells):
    """Smooth random heights from a few coarse grids."""
    rng = np.random.default_rng(seed); total = np.zeros((size[1], size[0]))
    for k, n in enumerate(cells):
        grid = Image.fromarray(rng.random((n, n * 8 // 5)).astype("float32")); total += np.asarray(grid.resize(size, Image.Resampling.BICUBIC)) / 2 ** k
    return total / total.max()

land = hills(4, (4, 8, 16)); steps = land * 14; edge = np.abs(steps - np.round(steps)) / np.maximum(np.hypot(*np.gradient(steps)), 1e-4)
base = np.zeros((*land.shape, 3)); base += np.array([4, 14, 18]) + land[..., None] * np.array([10, 34, 40])
base = np.where((edge < 0.9)[..., None], np.array([34, 104, 118]), base); water = land < 0.36; base[water] = np.array([5, 20, 40])
picture = Image.fromarray(base.astype("uint8")); d = ImageDraw.Draw(picture)
for x in range(0, size[0], 128): d.line((x, 0, x, size[1]), fill=dim); d.text((x + 5, 4), f"{41 + x // 128}", dim, font(18))
for y in range(0, size[1], 128): d.line((0, y, size[0], y), fill=dim); d.text((5, y + 4), f"{70 - y // 128}", dim, font(18))
d.line([(120, 545), (260, 480), (330, 380), (520, 330), (640, 210)], fill=warm, width=5)
for i, (x, y) in enumerate(((120, 545), (330, 380), (640, 210))): d.ellipse((x - 11, y - 11, x + 11, y + 11), outline=warm, width=4); d.text((x + 18, y - 14), f"WP{i + 1}", warm, font(26))
for x, y in ((420, 440), (480, 480), (370, 480)): d.polygon([(x, y - 14), (x + 13, y + 11), (x - 13, y + 11)], outline=cyan, fill=(12, 60, 74), width=3)
for x, y in ((770, 160), (840, 230)): d.polygon([(x, y - 16), (x + 16, y), (x, y + 16), (x - 16, y)], outline=red, width=4)
d.rectangle((0, 596, size[0], size[1]), fill=(3, 12, 16)); d.text((18, 604), "ROUTE 2  4.8 KM", cyan, font(28)); d.text((790, 604), "HDG 048", cyan, font(28)); picture.save(f"{out}/map.png")

picture = Image.new("RGB", size, (4, 12, 16)); d = ImageDraw.Draw(picture); d.text((30, 22), "VEHICLE", cyan, font(36)); d.text((800, 22), "C-07", warm, font(36)); d.line((30, 74, 994, 74), fill=dim, width=3)
for i, (name, value, colour) in enumerate((("POWER", 0.82, cyan), ("COOLANT", 0.64, cyan), ("HULL", 0.91, cyan), ("TRACK L", 0.38, warm), ("TRACK R", 0.77, cyan))):
    y = 108 + 66 * i; d.text((30, y), name, cyan, font(30)); d.text((880, y), f"{value * 100:.0f} %", colour, font(30))
    for k in range(24): d.rectangle((250 + 25 * k, y + 2, 268 + 25 * k, y + 32), fill=colour if k / 24 < value else (14, 40, 48))
d.rectangle((30, 450, 994, 610), outline=dim, width=3); wave = np.cumsum(np.random.default_rng(2).normal(0, 1, 236)); wave -= np.linspace(wave[0], wave[-1], 236); wave = wave / np.abs(wave).max() * 62
for y in (490, 530, 570): d.line((30, y, 994, y), fill=(12, 36, 44))
d.line([(40 + 4 * i, 530 - h) for i, h in enumerate(wave)], fill=cyan, width=4); picture.save(f"{out}/state.png")

# Legends: 8 x 4 cells of 128 pixels. cabin.py puts one cell on each key.
sheet = Image.new("RGB", (1024, 512), (0, 0, 0)); d = ImageDraw.Draw(sheet)
for row, names in enumerate((("MAP", "NAV", "COM", "DRV", "PWR", "SYS", "CAM", "MENU"), ("1", "2", "3", "CLR", "4", "5", "6", "0"), ("7", "8", "9", "ENT", "BRT", "VOL", "SQL", "DIM"), ("ICS", "ARM", "FIRE", "EXT", "", "", "", ""))):
    for column, name in enumerate(names):
        d.text((column * 128 + 64, row * 128 + 64), name, warm if name in ("ARM", "FIRE", "EXT") else (190, 225, 235), font(72 if len(name) == 1 else 46 if len(name) < 4 else 38), anchor="mm")
sheet.save(f"{out}/keys.png")
