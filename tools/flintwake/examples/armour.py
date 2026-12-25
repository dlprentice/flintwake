"""Modern armour in two forms: a plain box, and modelled panels. blender -b --factory-startup -P armour.py -- OUT_FOLDER"""
import math, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bmesh
from mathutils import Matrix, Vector
from panels import box, export, inset, make, prism, rod, start, tube
out = sys.argv[sys.argv.index("--") + 1]
paint, dark, glass, light = start("paint", "dark", "glass", "light")

plain = [(-1.1, 0), (1.1, 0), (1.1, 1.1), (-1.1, 1.1)]
make(prism(plain, 0.7), "Box", paint, Matrix.Translation((0, 0.35, 0))); export(out, "armour_plain")

# The body behind the panels: lower hull, sloped front, roof.
side = [(0.35, 0.06), (0.35, 1.0), (0.02, 1.0), (-0.42, 0.42), (-0.30, 0.06)]
bm = bmesh.new(); a = [bm.verts.new((-1.06, y, z)) for y, z in side]; b = [bm.verts.new((1.06, y, z)) for y, z in side]
bm.faces.new(a); bm.faces.new(b[::-1])
for i in range(5): bm.faces.new((a[i], b[i], b[(i + 1) % 5], a[(i + 1) % 5]))
bmesh.ops.recalc_face_normals(bm, faces=bm.faces); make(bm, "Body", dark, edge=0.012)
slope = Matrix.Translation((0, -0.42, 0.42)) @ Matrix.Rotation(-math.atan2(0.44, 0.58), 4, "X"); tall = math.hypot(0.44, 0.58)
# Panels on the slope: no two alike, 12 mm gaps, different thickness.
gap = 0.006
panels = [([(-1.08, 0.02), (-0.42, 0.02), (-0.30, 0.34), (-0.42, tall), (-1.08, tall)], 0.060, False),
          ([(-0.42, 0.02), (0.34, 0.02), (0.22, 0.34), (-0.30, 0.34)], 0.075, False), ([(-0.30, 0.34), (0.22, 0.34), (0.34, tall), (-0.42, tall)], 0.050, True),
          ([(0.34, 0.02), (1.08, 0.02), (1.08, 0.46), (0.268, 0.46), (0.22, 0.34)], 0.060, False), ([(0.268, 0.46), (1.08, 0.46), (1.08, tall), (0.34, tall)], 0.045, False)]
for i, (outline, depth, second) in enumerate(panels):
    c = Vector((sum(p[0] for p in outline) / len(outline), sum(p[1] for p in outline) / len(outline))); small = inset(outline, gap)
    make(prism(small, depth), f"Panel{i}", paint, slope, 0.007, second=second)
    for x, z in (small[0], small[len(small) // 2]):   # two sunk fasteners per panel: more look like a construction kit
        q = Vector((x, z)) + (c - Vector((x, z))).normalized() * 0.075
        make(rod(20, 0.017, 0.004), f"Socket{i}{x:.2f}{z:.2f}", dark, slope @ Matrix.Translation((q.x, -depth - 0.0005, q.y)), 0.001, 0.001)
        make(rod(6, 0.009, 0.006), f"Screw{i}{x:.2f}{z:.2f}", paint, slope @ Matrix.Translation((q.x, -depth - 0.002, q.y)), 0.001, 0.001)
for i, (x0, x1) in enumerate(((-1.08, -0.38), (-0.38, 0.52), (0.52, 1.08))):   # lower apron
    make(prism([(x0 + gap, 0.07), (x1 - gap, 0.07), (x1 - gap, 0.40), (x0 + gap, 0.40)], 0.05), f"Apron{i}", paint, Matrix.Translation((0, -0.335, 0)) @ Matrix.Rotation(math.radians(-18), 4, "X"), 0.007, second=i == 2)
# The sensor head is a shell around a dark opening. Glass sits deep inside it, behind a hood: flat black shapes on a wall look like holes.
at = Matrix.Translation((0.62, 0.24, 1.0))
def ring(name, outer, inner, depth, material, place, edge, band):
    """A frame: everything between two outlines with the same number of corners."""
    bm = bmesh.new(); rows = [[bm.verts.new((x, y, z)) for x, z in o] for o, y in ((outer, 0), (outer, -depth), (inner, -depth), (inner, 0))]; n = len(outer)
    for a, b in zip(rows, rows[1:] + rows[:1]):
        for i in range(n): bm.faces.new((a[i], a[(i + 1) % n], b[(i + 1) % n], b[i]))
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces); make(bm, name, material, place, edge, band)
def dome(name, radius, height, place):
    """A curved lens."""
    bm = bmesh.new(); bmesh.ops.create_uvsphere(bm, u_segments=32, v_segments=16, radius=radius)
    bmesh.ops.delete(bm, geom=[v for v in bm.verts if v.co.z < -1e-5], context="VERTS"); bmesh.ops.scale(bm, vec=(1, 1, height / radius), verts=bm.verts)
    make(bm, name, glass, place @ Matrix.Rotation(math.pi / 2, 4, "X"))
make(prism([(-0.27, 0.01), (0.27, 0.01), (0.22, 0.14), (-0.22, 0.14)], 0.18), "SensorCore", dark, at, 0.004, 0.006)
ring("SensorShell", [(-0.31, 0), (0.31, 0), (0.25, 0.165), (-0.25, 0.165)], [(-0.262, 0.022), (0.262, 0.022), (0.215, 0.135), (-0.215, 0.135)], 0.27, paint, at, 0.007, 0.010)
make(box((0.24, 0.02, 0.078), (-0.085, -0.185, 0.075)), "Window", glass, at, 0.004, 0.004)
for x, r in ((0.095, 0.036), (0.178, 0.024)):
    circle = [(x + r * math.cos(k * math.pi / 14), 0.075 + r * math.sin(k * math.pi / 14)) for k in range(28)]
    ring(f"Barrel{x}", [(x + (a - x) * 1.25, 0.075 + (b - 0.075) * 1.25) for a, b in circle], circle, 0.05, dark, at @ Matrix.Translation((0, -0.18, 0)), 0.002, 0.002); dome(f"Lens{x}", r, r * 0.45, at @ Matrix.Translation((x, -0.195, 0.075)))
# A light lies in a dark channel. Without one it looks like tape.
make(prism([(-0.97, 0.585), (-0.485, 0.585), (-0.465, 0.63), (-0.97, 0.63)], 0.004), "Channel", dark, slope @ Matrix.Translation((0, -0.0592, 0)), 0.0015, 0.002)
make(prism([(-0.955, 0.598), (-0.49, 0.598), (-0.48, 0.617), (-0.955, 0.617)], 0.003), "Strip", light, slope @ Matrix.Translation((0, -0.0632, 0)), 0)
# An access hatch, so that one panel has a reason: a lid in a gap, two hinges and a sunk grip.
make(prism([(0.44, 0.515), (0.80, 0.515), (0.80, 0.685), (0.44, 0.685)], 0.004), "HatchGap", dark, slope @ Matrix.Translation((0, -0.0445, 0)), 0.001, 0.001)
make(prism([(0.447, 0.522), (0.793, 0.522), (0.793, 0.678), (0.447, 0.678)], 0.016), "Hatch", paint, slope @ Matrix.Translation((0, -0.0445, 0)), 0.005, 0.008)
for x in (0.52, 0.72): make(rod(14, 0.010, 0.07), f"Hinge{x}", dark, slope @ Matrix.Translation((x, -0.060, 0.687)) @ Matrix.Rotation(math.pi / 2, 4, "Z"), 0.002, 0.003)
make(prism([(0.575, 0.545), (0.665, 0.545), (0.665, 0.570), (0.575, 0.570)], 0.003), "Grip", dark, slope @ Matrix.Translation((0, -0.0600, 0)), 0.001, 0.002)
# Tow lugs and a bumper bar give the empty lower edge something to do.
nose = Matrix.Translation((0, -0.405, 0.335))
make(box((1.30, 0.05, 0.07), (0, 0, 0)), "Bar", dark, nose, 0.010, 0.012)
for x in (-0.78, 0.78):
    make(box((0.13, 0.05, 0.13), (x, 0.01, 0)), f"LugPlate{x}", paint, nose, 0.008, 0.010)
    for s in (-0.028, 0.028): make(box((0.018, 0.10, 0.085), (x + s, -0.055, 0)), f"Lug{x}{s}", dark, nose, 0.007, 0.006)
    make(rod(18, 0.013, 0.10), f"Pin{x}", paint, nose @ Matrix.Translation((x, -0.080, 0)) @ Matrix.Rotation(math.pi / 2, 4, "Z"), 0.003, 0.004)
    make(tube([(x - 0.022, -0.080, 0.0), (x - 0.030, -0.13, -0.055), (x, -0.15, -0.095), (x + 0.030, -0.13, -0.055), (x + 0.022, -0.080, 0.0)], 0.012, 12), f"Shackle{x}", dark, nose)
for i in range(7): make(prism([(-0.90 + 0.07 * i, 0), (-0.86 + 0.07 * i, 0), (-0.86 + 0.07 * i, 0.05), (-0.90 + 0.07 * i, 0.05)], 0.26), f"Rib{i}", dark, Matrix.Translation((0, 0.32, 1.0)), 0.004, 0.006)
export(out, "armour_parts" if "parts" in sys.argv else "armour_worked", "parts" not in sys.argv)
