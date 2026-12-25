"""The crew cabin of a modern armoured vehicle, 2.2 x 2.2 x 1.9 m: as plain boxes, and built from panels.
blender -b --factory-startup -P cabin.py -- OUT_FOLDER"""
import math, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bpy, bmesh
from mathutils import Matrix, Vector
import panels
from panels import box, export, inset, make, prism, repeats, rod, start, tube
out = sys.argv[sys.argv.index("--") + 1]
move = Matrix.Translation
def turn(degrees, axis): return Matrix.Rotation(math.radians(degrees), 4, axis)

# Plain: the same room and the same furniture as boxes.
paint, = start("paint")
for i, (size, at) in enumerate((((2.2, 0.06, 1.9), (0, 0.93, 0.95)), ((0.06, 2.2, 1.9), (-1.13, -0.2, 0.95)), ((0.06, 2.2, 1.9), (1.13, -0.2, 0.95)), ((2.2, 2.2, 0.06), (0, -0.2, -0.03)), ((2.2, 2.2, 0.06), (0, -0.2, 1.93)),
                                 ((1.15, 0.45, 0.75), (0.42, 0.68, 0.95)), ((0.5, 0.5, 0.5), (-0.74, 0.25, 0.25)), ((0.12, 0.5, 0.75), (-1.0, 0.25, 0.85)))):
    make(box(size, at), f"Box{i}", paint)
export(out, "cabin_plain")

paint, dark, cloth, screen_map, screen_state, light, glow, accent, plastic, legend = start("paint", "dark", "cloth", "screen_map", "screen_state", "light", "glow", "accent", "plastic", "legend")
repeats["cloth"] = 5.0
def dirt(p, n):
    """Dirt gathers on the floor along the walls and a little on everything that lies flat. The middle is walked clean."""
    corner = max(0.0, 1 - min(1.1 - abs(p.x), 0.9 - p.y) / 0.35)
    return (0.25 + 0.55 * corner if p.z < 0.03 else 0.55 * max(0.0, 1 - p.z / 0.35) ** 2) + 0.12 * max(0.0, n.z)
panels.soil_rule[0] = dirt

make(box((2.3, 0.06, 2.0), (0, 0.95, 0.95)), "Back", dark); make(box((0.06, 2.2, 2.0), (-1.15, -0.2, 0.95)), "Left", dark); make(box((0.06, 2.2, 2.0), (1.15, -0.2, 0.95)), "Right", dark)
make(box((2.3, 2.2, 0.06), (0, -0.2, -0.04)), "Floor", dark); make(box((2.3, 2.2, 0.06), (0, -0.2, 1.95)), "Roof", dark)

def cladding(name, place, outlines, depth=0.045):
    for i, (outline, second) in enumerate(outlines):
        small = inset(outline, 0.007); make(prism(small, depth), f"{name}{i}", accent if second else paint, place, 0.009, 0.016)
        middle = Vector((sum(p[0] for p in small) / len(small), sum(p[1] for p in small) / len(small)))
        for x, z in (small[0], small[len(small) // 2]):   # two fasteners per panel are enough to say that it comes off
            q = Vector((x, z)) + (middle - Vector((x, z))).normalized() * 0.06
            make(rod(16, 0.012, 0.004), f"Bolt{name}{i}{x:.2f}{z:.2f}", dark, place @ move((q.x, -depth - 0.0005, q.y)), 0.001, 0.001)

# Walls: a row below, a light strip, a row above. The slanted joints keep it from looking like a kitchen.
back = [([(-1.1, 0.08), (-0.35, 0.08), (-0.25, 0.30), (-0.25, 1.22), (-1.1, 1.22)], False), ([(-0.35, 0.08), (1.1, 0.08), (1.1, 0.50), (-0.25, 0.50), (-0.25, 0.30)], False), ([(-0.25, 0.50), (1.1, 0.50), (1.1, 1.22), (-0.25, 1.22)], False),
        ([(-1.1, 1.30), (-0.42, 1.30), (-0.30, 1.52), (-0.30, 1.84), (-1.1, 1.84)], False), ([(-0.42, 1.30), (0.55, 1.30), (0.43, 1.52), (-0.30, 1.52)], False), ([(-0.30, 1.52), (0.43, 1.52), (0.43, 1.84), (-0.30, 1.84)], False), ([(0.55, 1.30), (1.1, 1.30), (1.1, 1.84), (0.43, 1.84), (0.43, 1.52)], False)]
side = [([(-1.3, 0.08), (-0.5, 0.08), (-0.4, 0.28), (-0.4, 1.22), (-1.3, 1.22)], False), ([(-0.5, 0.08), (0.9, 0.08), (0.9, 0.62), (-0.4, 0.62), (-0.4, 0.28)], False), ([(-0.4, 0.62), (0.35, 0.62), (0.22, 1.22), (-0.4, 1.22)], False), ([(0.35, 0.62), (0.9, 0.62), (0.9, 1.22), (0.22, 1.22)], False),
        ([(-1.3, 1.30), (0.1, 1.30), (0.0, 1.84), (-1.3, 1.84)], False), ([(0.1, 1.30), (0.9, 1.30), (0.9, 1.84), (0.0, 1.84)], False)]
cladding("BackPanel", move((0, 0.92, 0)), back)
cladding("LeftPanel", move((-1.12, 0, 0)) @ turn(90, "Z"), side)
cladding("RightPanel", move((1.12, 0, 0)) @ turn(-90, "Z"), [([(-x, z) for x, z in reversed(o)], s) for o, s in side])
make(prism([(-1.08, 1.245), (1.08, 1.245), (1.08, 1.275), (-1.08, 1.275)], 0.012), "GlowBack", glow, move((0, 0.92, 0)))
for x, a in ((-1.12, 90), (1.12, -90)): make(prism([(-1.3, 1.245), (1.3, 1.245), (1.3, 1.275), (-1.3, 1.275)], 0.012), f"Glow{a}", glow, move((x, 0, 0)) @ turn(a, "Z"))

# Roof: two padded fields and a lamp in a frame between them.
roof = move((0, 0, 1.92)) @ turn(90, "X")
cladding("RoofPanel", roof, [([(-1.05, -0.9), (-0.20, -0.9), (-0.20, 1.3), (-1.05, 1.3)], False), ([(0.20, -0.9), (1.05, -0.9), (1.05, 1.3), (0.20, 1.3)], False)], 0.05)
make(prism([(-0.17, -0.45), (0.17, -0.45), (0.17, 0.75), (-0.17, 0.75)], 0.045), "LampFrame", dark, roof, 0.008, 0.01); make(prism([(-0.11, -0.39), (0.11, -0.39), (0.11, 0.69), (-0.11, 0.69)], 0.049), "Lamp", light, roof, 0.003, 0.003)

# Floor: tread plate. The raised bars are worn bright by boots.
floor = bmesh.new()
for i in range(36):
    for j in range(36):
        place = move((-1.05 + 0.06 * i, -1.27 + 0.06 * j, -0.0085)) @ turn(45 if (i + j) % 2 else -45, "Z")
        r = bmesh.ops.create_cone(floor, cap_ends=True, segments=6, radius1=0.021, radius2=0.015, depth=0.004); bmesh.ops.scale(floor, vec=(1, 0.32, 1), verts=r["verts"]); bmesh.ops.transform(floor, matrix=place, verts=r["verts"])
make(floor, "Tread", dark, worn=0.62)

# The station: a console with a slanted front, two screens, keys and a control stick.
profile = [(0.88, 0.52), (0.88, 1.20), (0.74, 1.20), (0.56, 0.84), (0.30, 0.78), (0.28, 0.71), (0.52, 0.52)]
bm = bmesh.new(); a = [bm.verts.new((-0.14, y, z)) for y, z in profile]; b = [bm.verts.new((0.98, y, z)) for y, z in profile]
bm.faces.new(a); bm.faces.new(b)
for i in range(len(profile)): bm.faces.new((a[i], b[i], b[(i + 1) % len(profile)], a[(i + 1) % len(profile)]))
bmesh.ops.recalc_face_normals(bm, faces=bm.faces); make(bm, "Console", paint, edge=0.014, band=0.012)
slope = move((0, 0.56, 0.84)) @ turn(-math.degrees(math.atan2(0.18, 0.36)), "X")
for i, (x0, x1, material) in enumerate(((-0.09, 0.42, screen_map), (0.46, 0.93, screen_state))):
    make(prism([(x0, 0.04), (x1, 0.04), (x1, 0.37), (x0, 0.37)], 0.022), f"Bezel{i}", plastic, slope, 0.007, 0.006)
    bm = bmesh.new(); bm.faces.new([bm.verts.new((x, -0.0235, z)) for x, z in ((x0 + 0.022, 0.062), (x1 - 0.022, 0.062), (x1 - 0.022, 0.348), (x0 + 0.022, 0.348))]); ob = make(bm, f"Glass{i}", material, slope)
    for l in ob.data.loops:   # the picture on the screen fills it once
        v = ob.data.vertices[l.vertex_index].co; ob.data.uv_layers[0].data[l.index].uv = ((v.x - x0 - 0.022) / (x1 - x0 - 0.044), (v.z - 0.062) / 0.286)
desk = move((0, 0.43, 0.8095)) @ turn(math.degrees(math.atan2(0.06, 0.26)), "X")
def label(cell, width, height, x, y, z):
    """One legend from the sheet that screens.py draws (8 x 4 cells), lying flat on a key. The cell keeps its shape."""
    bm = bmesh.new(); bm.faces.new([bm.verts.new((x + a * width / 2, y + b * height / 2, z)) for a, b in ((-1, -1), (1, -1), (1, 1), (-1, 1))]); ob = make(bm, f"Legend{cell}{x:.3f}", legend, desk)
    k = min(width, height); w, h = width / k / 2, height / k / 2; column, row = cell % 8 + 0.5, 3.5 - cell // 8; w, h = min(w, 0.5), min(h, 0.5)
    for l in ob.data.loops:
        v = ob.data.vertices[l.vertex_index].co; ob.data.uv_layers[0].data[l.index].uv = ((column + (v.x - x) / width * 2 * w) / 8, (row + (v.y - y) / height * 2 * h) / 4)
def key(cell, width, height, x, y, material=None):
    make(box((width, height, 0.012), (x, y, 0.014)), f"Key{cell}", material or plastic, desk, 0.003, 0.003); label(cell, min(width, height) - 0.007, min(width, height) - 0.007, x, y, 0.0203)
make(box((0.47, 0.17, 0.012), (0.17, 0, 0.004)), "KeyPlate", dark, desk, 0.004, 0.004)
for i in range(8): key(i, 0.050, 0.034, -0.036 + 0.0588 * i, 0.058)          # one long row for the screens above
for i in range(12): key(8 + i, 0.036, 0.032, -0.043 + 0.040 * (i % 4), 0.016 - 0.036 * (i // 4))   # numbers
for i, cell in enumerate((25, 26, 27)):   # guarded switches, for what must not happen by accident
    x = 0.185 + 0.070 * i; make(box((0.054, 0.075, 0.006), (x, -0.012, 0.012)), f"SwitchPlate{i}", plastic, desk, 0.002, 0.003); label(cell, 0.030, 0.030, x, -0.037, 0.0155)
    make(rod(12, 0.008, 0.006), f"SwitchNut{i}", paint, desk @ move((x, 0.004, 0.017)) @ turn(90, "X"), 0.001, 0.002); make(tube([(x, 0.004, 0.015), (x, 0.010, 0.030), (x, 0.016, 0.042)], 0.0035, 10), f"Lever{i}", paint, desk)
    for s in (-1, 1): make(box((0.004, 0.044, 0.030), (x + s * 0.017, 0.004, 0.028)), f"Guard{i}{s}", accent, desk, 0.0015, 0.002)
make(rod(20, 0.035, 0.02), "StickFoot", plastic, desk @ move((0.62, 0, 0.012)) @ turn(90, "X"), 0.004, 0.004); make(tube([(0.62, 0, 0.01), (0.62, 0.005, 0.06), (0.62, -0.01, 0.13)], 0.015, 12), "Stick", plastic, desk)
make(box((0.036, 0.045, 0.075), (0.62, -0.012, 0.15)), "Grip", plastic, desk, 0.014, 0.004, segments=4); make(rod(14, 0.007, 0.01), "Trigger", accent, desk @ move((0.62, -0.036, 0.168)))
for i in range(4):   # knobs with a foot, a pointer and a name
    x = 0.735 + 0.058 * i; knob = desk @ move((x, 0.024, 0)) @ turn((-40, 15, 60, -10)[i], "Z")
    make(rod(28, 0.021, 0.004), f"KnobFoot{i}", dark, knob @ move((0, 0, 0.004)) @ turn(90, "X"), 0.001, 0.002); make(rod(14, 0.0145, 0.022), f"Knob{i}", plastic, knob @ move((0, 0, 0.016)) @ turn(90, "X"), 0.002, 0.002)
    make(box((0.0025, 0.012, 0.001), (0, 0.007, 0.0275)), f"Pointer{i}", light, knob); make(box((0.036, 0.020, 0.002), (x, -0.018, 0.0025)), f"KnobName{i}", dark, desk, 0.0006, 0.001); label(20 + i, 0.026, 0.026, x, -0.018, 0.0042)

# The seat: soft cushions in a hard shell, with belts.
seat = move((-0.72, 0.18, 0)); soft = dict(edge=0.035, band=0.01, segments=5)
make(box((0.30, 0.34, 0.30), (-0.02, 0, 0.15)), "SeatFoot", dark, seat, 0.012); make(box((0.52, 0.52, 0.05), (0, 0, 0.335)), "SeatPan", paint, seat, 0.014)
make(box((0.40, 0.30, 0.10), (0.03, 0, 0.405)), "Cushion", cloth, seat, **soft)
for y in (-0.205, 0.205): make(box((0.42, 0.095, 0.13), (0.03, y, 0.415)), f"Bolster{y}", cloth, seat, **soft)
lean = seat @ move((-0.23, 0, 0.40)) @ turn(-9, "Y")
make(box((0.05, 0.54, 0.86), (-0.05, 0, 0.44)), "Shell", paint, lean, 0.014)
for z, tall in ((0.15, 0.22), (0.385, 0.22), (0.60, 0.18)): make(box((0.09, 0.32, tall), (0.02, 0, z)), f"Pad{z}", cloth, lean, **soft)
for y in (-0.215, 0.215): make(box((0.13, 0.09, 0.60), (0.03, y, 0.36)), f"Wing{y}", cloth, lean, **soft)
make(box((0.10, 0.28, 0.16), (0.02, 0, 0.80)), "Head", cloth, lean, **soft)
for y in (-0.07, 0.07): make(tube([(-0.01, y, 0.62), (-0.01, y, 0.70), (0.0, y, 0.78)], 0.008, 10), f"Post{y}", dark, lean)
def strap(name, points, half=0.022, across=None):
    """A belt along a line of points: 4 mm thick, always flat against the seat."""
    points = [Vector(p) for p in points]; bm = bmesh.new(); rows = []
    for a, p, b in zip([points[0]] + points[:-1], points, points[1:] + [points[-1]]):
        w = Vector(across) if across else (b - a).cross(Vector((1, 0, 0))).normalized(); rows.append([bm.verts.new(p - w * half), bm.verts.new(p + w * half)])
    for m, n in zip(rows, rows[1:]): bm.faces.new((m[0], m[1], n[1], n[0]))
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces); bmesh.ops.solidify(bm, geom=bm.faces[:], thickness=0.004); bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    make(bm, name, accent, lean, 0.0012, 0.004)
for s in (-1, 1):   # Four belts that meet in one round buckle. Belts that end on the cushion look like tape.
    strap(f"Shoulder{s}", [(0.02, s * 0.085, 0.725), (0.060, s * 0.085, 0.700), (0.073, s * 0.083, 0.60), (0.076, s * 0.072, 0.45), (0.082, s * 0.045, 0.31), (0.094, s * 0.016, 0.215)])
    strap(f"Lap{s}", [(0.094, s * 0.014, 0.195), (0.092, s * 0.07, 0.155), (0.082, s * 0.125, 0.105), (0.055, s * 0.165, 0.045)])
    make(box((0.012, 0.056, 0.034), (0.080, s * 0.073, 0.46)), f"Adjuster{s}", plastic, lean @ move((0, 0, 0)), 0.004, 0.003)
make(rod(28, 0.036, 0.022), "Buckle", plastic, lean @ move((0.104, 0, 0.205)) @ turn(90, "Z"), 0.005, 0.004); make(rod(20, 0.015, 0.008), "Release", accent, lean @ move((0.117, 0, 0.205)) @ turn(90, "Z"), 0.002, 0.002)

# What a crew leaves on the walls: a cable run, a handle, a fire extinguisher, a first-aid box.
for i in range(4):
    z = 1.60 + 0.032 * i; make(tube([(1.06 - 0.01 * i, -1.3, z), (1.055, -0.6, z - 0.012), (1.06, 0.1, z), (1.045, 0.62, z), (0.98, 0.83, z - 0.03), (0.80, 0.855, z - 0.16 - 0.03 * i), (0.60 + 0.06 * i, 0.858, 1.36), (0.60 + 0.06 * i, 0.86, 1.10)], 0.012, 10, 8), f"Cable{i}", dark)
    make(rod(24, 0.021, 0.012), f"Grommet{i}", plastic, move((0.60 + 0.06 * i, 0.86, 1.202)) @ turn(90, "X"), 0.004, 0.003)   # a cable never just ends in a surface
for y in (-0.9, -0.3, 0.3): make(box((0.05, 0.03, 0.16), (1.062, y, 1.645)), f"Clamp{y}", paint, edge=0.006, band=0.004)
make(tube([(0.02, 0, 0), (-0.05, 0, 0), (-0.075, 0, 0.04), (-0.075, 0, 0.32), (-0.05, 0, 0.36), (0.02, 0, 0.36)], 0.014, 12), "Handle", accent, move((1.075, -0.15, 0.78)))
for z in (0.78, 1.14): make(rod(24, 0.032, 0.012), f"Flange{z}", accent, move((1.070, -0.15, z)) @ turn(90, "Z"), 0.003, 0.003)
make(rod(28, 0.058, 0.34), "Bottle", accent, move((0.99, 0.62, 0.33)) @ turn(90, "X"), 0.018, 0.006); make(rod(16, 0.02, 0.07), "Valve", dark, move((0.99, 0.62, 0.53)) @ turn(90, "X"), 0.004, 0.004)
make(tube([(0.99, 0.60, 0.55), (0.94, 0.55, 0.56), (0.915, 0.56, 0.44), (0.925, 0.60, 0.30)], 0.008, 8), "Hose", dark); make(box((0.10, 0.14, 0.03), (1.03, 0.62, 0.40)), "Strap", dark, edge=0.006, band=0.004)
make(box((0.12, 0.34, 0.24), (-1.03, -0.62, 0.95)), "Box", paint, edge=0.018); make(box((0.02, 0.10, 0.03), (-0.965, -0.62, 1.02)), "Latch", plastic, edge=0.005, band=0.004)
export(out, "cabin_worked")
