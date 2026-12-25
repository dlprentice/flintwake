"""What the example models share: plates with rounded edges, wear and dirt in the vertex colours, one mesh per material."""
import bpy, bmesh, math
from mathutils import Matrix, Vector

repeats = {}   # material name -> repeats of its texture per metre, if it isn't 1
soil_rule = [lambda p, n: max(0.0, 1 - max(p.z, 0) / 0.5) ** 1.5 + max(0.0, n.z) * 0.45]   # dirt from position and direction: low down, and on top

def start(*names):
    """An empty scene, and one material for each name."""
    bpy.ops.wm.read_factory_settings(use_empty=True); return [bpy.data.materials.new(n) for n in names]

def make(bm, name, material, place=Matrix(), edge=0.0, band=0.022, second=False, segments=2, worn=0.0):
    """Rounds the edges and writes the wear: 1 on every rounded edge, fading to 0 within `band` metres on the flat parts.
    `worn` is the wear of the flat parts, for tread plates and the like."""
    bm.normal_update(); layer = bm.verts.layers.float.new("edge")
    if edge:
        bmesh.ops.bevel(bm, geom=bm.edges[:], offset=edge, segments=segments, affect="EDGES", profile=0.6)
        flat = [f for f in bm.faces if f.calc_area() > (3 * edge) ** 2 and min(e.calc_length() for e in f.edges) > 2.5 * band]
        for v in bm.verts: v[layer] = 1
        bmesh.ops.inset_individual(bm, faces=flat, thickness=band, use_even_offset=True)
        for f in flat:
            for v in f.verts: v[layer] = worn
    else:
        for v in bm.verts: v[layer] = worn
    bm.normal_update(); uv = bm.loops.layers.uv.new("UVMap"); soil = bm.loops.layers.color.new("soil"); turn = place.to_3x3(); k = repeats.get(material.name, 1.0)
    for f in bm.faces:
        n = turn @ f.normal; a = max(range(3), key=lambda i: abs(n[i]))
        for l in f.loops:
            p = place @ l.vert.co   # UVs from the finished position: neighbouring panels never show the same piece of paint
            u = {0: (p.y + 0.31, p.z), 1: (p.x, p.z + 0.17), 2: (p.x + 0.53, p.y)}[a]; l[uv].uv = (u[0] * k, u[1] * k)
            l[soil] = (l.vert[layer], max(0.0, min(1.0, soil_rule[0](p, n))), 1.0 if second else 0.0, 1)
    me = bpy.data.meshes.new(name); bm.to_mesh(me); bm.free(); me.materials.append(material); me.shade_smooth(); me.set_sharp_from_angle(angle=math.radians(35))
    me.attributes.remove(me.attributes["edge"])
    # Without these two lines Blender exports an all-white set first, and Godot reads only the first one.
    me.color_attributes.active_color_name = "soil"; me.color_attributes.render_color_index = me.color_attributes.active_color_index
    ob = bpy.data.objects.new(name, me); ob.matrix_world = place; bpy.context.collection.objects.link(ob); return ob

def prism(points, depth):
    """A plate from its outline, seen from the front. It grows towards the viewer (-Y)."""
    bm = bmesh.new(); f = bm.faces.new([bm.verts.new((x, 0, z)) for x, z in points])
    top = [g for g in bmesh.ops.extrude_face_region(bm, geom=[f])["geom"] if isinstance(g, bmesh.types.BMVert)]
    bmesh.ops.translate(bm, vec=(0, -depth, 0), verts=top); bmesh.ops.recalc_face_normals(bm, faces=bm.faces); return bm

def rod(sides, radius, length):
    bm = bmesh.new(); bmesh.ops.create_cone(bm, cap_ends=True, segments=sides, radius1=radius, radius2=radius, depth=length, matrix=Matrix.Rotation(math.pi / 2, 4, "X")); return bm

def join():
    """One object per material. 60 loose parts would be 60 draw calls for every vehicle, and again for its shadow."""
    for material in bpy.data.materials:
        parts = [o for o in bpy.data.objects if o.type == "MESH" and o.data.materials[0] == material]
        if len(parts) > 1:
            with bpy.context.temp_override(active_object=parts[0], object=parts[0], selected_objects=parts, selected_editable_objects=parts): bpy.ops.object.join()
        if parts: parts[0].name = material.name.capitalize()

def export(out, name, joined=True):
    if joined: join()
    bpy.ops.export_scene.gltf(filepath=f"{out}/{name}.glb", export_format="GLB", export_tangents=True, export_vertex_color="ACTIVE")
    print("BUILT", name, sum(len(p.vertices) - 2 for o in bpy.data.objects if o.type == "MESH" for p in o.data.polygons), "triangles")
    for o in list(bpy.data.objects): bpy.data.objects.remove(o)

def box(size, at=(0, 0, 0)):
    bm = bmesh.new(); bmesh.ops.create_cube(bm, size=1.0); bmesh.ops.scale(bm, vec=Vector(size), verts=bm.verts); bmesh.ops.translate(bm, vec=Vector(at), verts=bm.verts); return bm

def tube(points, radius, sides=10, steps=6):
    """A cable or a bent handle along a soft curve through the points."""
    p = [Vector(q) for q in points]; p = [2 * p[0] - p[1]] + p + [2 * p[-1] - p[-2]]; line = []
    for i in range(1, len(p) - 2):
        for s in range(steps + (i == len(p) - 3)):
            t = s / steps; line.append(0.5 * (2 * p[i] + (p[i + 1] - p[i - 1]) * t + (2 * p[i - 1] - 5 * p[i] + 4 * p[i + 1] - p[i + 2]) * t * t + (3 * p[i] - p[i - 1] - 3 * p[i + 1] + p[i + 2]) * t ** 3))
    bm = bmesh.new(); rings = []; side = Vector((0, 0, 1)) if abs((line[1] - line[0]).normalized().z) < 0.9 else Vector((1, 0, 0))
    for i, q in enumerate(line):
        d = (line[min(i + 1, len(line) - 1)] - line[max(i - 1, 0)]).normalized(); a = d.cross(side).normalized(); side = a.cross(d)
        rings.append([bm.verts.new(q + radius * (a * math.cos(2 * math.pi * k / sides) + side * math.sin(2 * math.pi * k / sides))) for k in range(sides)])
    for m, n in zip(rings, rings[1:]):
        for k in range(sides): bm.faces.new((m[k], m[(k + 1) % sides], n[(k + 1) % sides], n[k]))
    bm.faces.new(rings[0][::-1]); bm.faces.new(rings[-1]); bmesh.ops.recalc_face_normals(bm, faces=bm.faces); return bm

def inset(outline, gap):
    """The outline moved inwards, so that a gap stays between neighbouring panels."""
    c = Vector((sum(p[0] for p in outline) / len(outline), sum(p[1] for p in outline) / len(outline)))
    return [(x - gap * (1 if x > c.x else -1), z - gap * (1 if z > c.y else -1)) for x, z in outline]
