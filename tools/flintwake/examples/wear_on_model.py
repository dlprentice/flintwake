"""Prepares a finished model for worn_paint.gdshader: rounds hard edges, and writes wear and dirt into the vertex colours.

  blender -b --factory-startup -P wear_on_model.py -- IN.glb OUT.glb [--bevel-mm 6] [--metres-uv] [--join] [--second MATERIAL,...] [--replace]

Vertex colours: red = near an outer edge, green = dirt collects here (low, on top, in corners), blue = second paint colour.
--bevel-mm N   rounds every outer edge that has room for it. For models built from clean flat parts. 0 leaves the shape alone.
--metres-uv    replaces the texture coordinates: one repeat per metre, for a repeating paint texture. For models without their own texture.
               Without it the old ones stay, and the ones in metres go into UV2, for worn_texture.gdshader.
--join         one mesh per material instead of many parts. Not for models whose parts move by themselves.
--replace      a model that already has vertex colours or a UV2 loses them. Without this, the tool stops and says so.
--second A,B   the parts with these materials get the second paint colour.
Moving parts keep their names and places. Models with bones keep their shape, too: only the colours are written.
The colours are only as fine as the model: a large flat plate has corners and nothing between them. --bevel-mm adds a narrow border there.
"""
import argparse, math, random, sys
import bpy, bmesh
from mathutils import Vector
from mathutils.bvhtree import BVHTree

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("source"); parser.add_argument("target"); parser.add_argument("--bevel-mm", type=float, default=0); parser.add_argument("--metres-uv", action="store_true")
parser.add_argument("--join", action="store_true"); parser.add_argument("--second", default=""); parser.add_argument("--replace", action="store_true"); parser.add_argument("--edge-angle", type=float, default=30, help="degrees; flatter edges don't wear (default 30)")
args = parser.parse_args(sys.argv[sys.argv.index("--") + 1:])
bpy.ops.wm.read_factory_settings(use_empty=True); bpy.ops.import_scene.gltf(filepath=args.source)
objects = [o for o in bpy.data.objects if o.type == "MESH" and not (o.name.startswith("Icosphere") and not o.users_scene)]
rigged = any(o.find_armature() or o.data.shape_keys for o in objects); second = set(filter(None, args.second.split(","))); limit = math.radians(args.edge_angle)
if rigged and (args.bevel_mm or args.join): print("NOTE the model has bones or shape keys: its shape stays as it is"); args.bevel_mm = 0; args.join = False
taken = []
for mesh in dict.fromkeys(o.data for o in objects):
    if any(min(c.color) < 0.99 for layer in mesh.color_attributes for c in layer.data): taken.append(f"{mesh.name} has vertex colours")
    if len(mesh.uv_layers) > 1 and not args.metres_uv: taken.append(f"{mesh.name} has a UV2")
if taken and not args.replace: sys.exit("STOPPED, nothing written: " + ", ".join(sorted(taken)) + ". --replace overwrites them.")
triangles = lambda: sum(len(p.vertices) - 2 for o in objects for p in o.data.polygons)
before, parts = triangles(), len(objects)

def outer(edge):
    return edge.is_manifold and edge.is_convex and edge.calc_face_angle(0) > limit

def soften(ob, offset, band):
    """Rounds the outer edges and marks them: 1 on the rounded edge, 0 on the flat parts a hand's breadth away."""
    k = sum(ob.matrix_world.to_scale()) / 3; offset, band = offset / k, band / k
    bm = bmesh.new(); bm.from_mesh(ob.data); worn = bm.verts.layers.float.new("edge")
    if args.bevel_mm:   # A GLB has separate corners at every hard edge, and only triangles. Both get in the way of rounding.
        bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=offset * 0.02)
        bmesh.ops.dissolve_limit(bm, angle_limit=math.radians(1), verts=bm.verts, edges=bm.edges, delimit={"MATERIAL", "UV"}); bm.normal_update()
        room = {f: 2 * f.calc_area() / max(f.calc_perimeter(), 1e-9) for f in bm.faces}   # about the width of a long face
        sharp = [e for e in bm.edges if outer(e) and all(room[f] > 3 * offset for f in e.link_faces) and e.calc_length() > 2 * offset]
        if sharp:
            for f in bmesh.ops.bevel(bm, geom=sharp, offset=offset, segments=2, affect="EDGES", profile=0.6, clamp_overlap=True)["faces"]:
                for v in f.verts: v[worn] = 1
            bm.normal_update(); wide = [f for f in bm.faces if f.calc_area() > (3 * band) ** 2 and min(e.calc_length() for e in f.edges) > 2.5 * band and any(v[worn] for v in f.verts)]
            bmesh.ops.inset_individual(bm, faces=wide, thickness=band, use_even_offset=True, use_interpolate=True)
            for f in wide:
                for v in f.verts: v[worn] = 0
    else:
        same = {}   # corners at the same place belong together, although the file separates them
        for v in bm.verts: same.setdefault(tuple(round(c * k * 5000) for c in v.co), []).append(v)
        whole = bm.copy(); bmesh.ops.remove_doubles(whole, verts=whole.verts, dist=0.0002 / k); whole.normal_update()
        for v in whole.verts:
            sharpest = max((e.calc_face_angle(0) for e in v.link_edges if outer(e)), default=0); value = min(1, max(0, (sharpest - limit) / math.radians(35)))
            for twin in same.get(tuple(round(c * k * 5000) for c in v.co), []): twin[worn] = value
        whole.free()
    bm.to_mesh(ob.data); bm.free()
    if args.bevel_mm: ob.data.shade_smooth(); ob.data.set_sharp_from_angle(angle=math.radians(35))

if args.bevel_mm:
    for mesh in dict.fromkeys(o.data for o in objects):   # Bevels need one mesh per part and even scales.
        users = [o for o in objects if o.data == mesh]
        for o in users[1:]: o.data = mesh.copy()
for mesh, ob in {o.data: o for o in objects}.items(): soften(ob, args.bevel_mm / 1000, 0.022)

# Dirt: low down, on top, and where the surroundings leave little sky.
bpy.context.view_layer.update(); corners, faces = [], []
for o in objects:
    first = len(corners); corners += [o.matrix_world @ v.co for v in o.data.vertices]; faces += [[first + i for i in p.vertices] for p in o.data.polygons]
tree = BVHTree.FromPolygons(corners, faces); ground = min(p.z for p in corners); size = max(max(p[i] for p in corners) - min(p[i] for p in corners) for i in range(3)); reach = min(0.4, size * 0.12)
random.seed(1); rays = [Vector((random.gauss(0, 1), random.gauss(0, 1), random.gauss(0, 1))).normalized() for _ in range(32)]; known = {}
def dirt(p, n):
    key = (*(round(c * 500) for c in p), *(round(c * 4) for c in n))
    if key not in known:
        start = p + n * reach * 0.02; closed = sum(tree.ray_cast(start, d if d.dot(n) > 0 else -d, reach)[0] is not None for d in rays) / len(rays)
        known[key] = max(0.0, min(1.0, max(0.0, 1 - (p.z - ground) / min(0.5, size * 0.25)) ** 1.5 + max(0.0, n.z) * 0.45 + 1.3 * max(0.0, closed - 0.3)))
    return known[key]

for mesh, o in {o.data: o for o in objects}.items():
    while len(mesh.uv_layers) > 1: mesh.uv_layers.remove(mesh.uv_layers[-1])   # Godot reads the second set as UV2, and further ones only as custom data.
    while mesh.color_attributes: mesh.color_attributes.remove(mesh.color_attributes[0])
    turn = o.matrix_world.to_3x3().inverted_safe().transposed(); name = mesh.uv_layers[0].name if args.metres_uv and mesh.uv_layers else ("UVMap" if not mesh.uv_layers else "metres")
    if name not in mesh.uv_layers: mesh.uv_layers.new(name=name)
    uv = mesh.uv_layers[name].data; soil = mesh.color_attributes.new("soil", "BYTE_COLOR", "CORNER").data; edge = [a.value for a in mesh.attributes["edge"].data]
    for p in mesh.polygons:
        n = (turn @ p.normal).normalized(); a = max(range(3), key=lambda i: abs(n[i])); blue = 1.0 if mesh.materials and mesh.materials[p.material_index].name in second else 0.0
        for i in p.loop_indices:
            v = mesh.loops[i].vertex_index; q = o.matrix_world @ mesh.vertices[v].co; uv[i].uv = {0: (q.y + 0.31, q.z), 1: (q.x, q.z + 0.17), 2: (q.x + 0.53, q.y)}[a]
            soil[i].color_srgb = (edge[v], dirt(q, n), blue, 1)
    mesh.attributes.remove(mesh.attributes["edge"])
    # Without these two lines Blender exports an all-white set first, and Godot reads only the first one.
    mesh.color_attributes.active_color_name = "soil"; mesh.color_attributes.render_color_index = mesh.color_attributes.active_color_index

if args.join:
    groups = {}
    for o in objects: groups.setdefault(tuple(m.name for m in o.data.materials), []).append(o)
    for group in groups.values():
        if len(group) > 1:
            with bpy.context.temp_override(active_object=group[0], object=group[0], selected_objects=group, selected_editable_objects=group): bpy.ops.object.join()
    objects = [o for o in bpy.data.objects if o.type == "MESH"]
bpy.ops.export_scene.gltf(filepath=args.target, export_format="GLB", export_tangents=True, export_vertex_color="ACTIVE", export_extras=True)
print(f"BUILT {args.target}: {before} -> {triangles()} triangles, {parts} -> {len(objects)} parts")
