"""A tree trunk in three forms: a plain tube, bark that moves the surface, and a whole trunk without visible repeats.
blender -b --factory-startup -P bark.py -- HEIGHT_OF_BARK OUT_FOLDER"""
import bpy, bmesh, math, sys
from mathutils import Vector, noise
bark_height, out = sys.argv[sys.argv.index("--") + 1:]

def reset():
    bpy.ops.wm.read_factory_settings(use_empty=True)

def finish(bm, name, smooth_angle):
    me = bpy.data.meshes.new(name); bm.to_mesh(me); bm.free(); me.materials.append(bpy.data.materials.new("surface"))
    ob = bpy.data.objects.new(name, me); bpy.context.collection.objects.link(ob)
    me.shade_smooth(); me.set_sharp_from_angle(angle=math.radians(smooth_angle)); return ob

def export(name):
    bpy.ops.export_scene.gltf(filepath=f"{out}/{name}.glb", export_format="GLB", export_normals=True, export_tangents=True, export_vertex_color="ACTIVE")
    print("BUILT", name, sum(len(p.vertices) - 2 for o in bpy.data.objects if o.type == "MESH" for p in o.data.polygons), "triangles")

def trunk(rings, sides, radius=0.35, tall=2.2, turns=2):
    """A trunk that flares at the root. The bark repeats twice around, so one repeat is 1.1 m."""
    bm = bmesh.new(); layer = bm.loops.layers.uv.verify(); rows = []
    for j in range(rings + 1):
        z = tall * j / rings; r = radius * (1 + 0.55 * math.exp(-z / 0.22))
        rows.append([bm.verts.new((r * math.cos(2 * math.pi * i / sides), r * math.sin(2 * math.pi * i / sides), z)) for i in range(sides)])
    for j in range(rings):
        for i in range(sides):
            f = bm.faces.new((rows[j][i], rows[j][(i + 1) % sides], rows[j + 1][(i + 1) % sides], rows[j + 1][i]))
            for l, (a, b) in zip(f.loops, ((i, j), (i + 1, j), (i + 1, j + 1), (i, j + 1))): l[layer].uv = (turns * a / sides, tall * b / rings / 1.1)
    return bm

reset(); finish(trunk(12, 24), "Trunk", 60); export("bark_plain")
reset(); ob = finish(trunk(200, 200), "Trunk", 180)
def bark_relief():
    tex = bpy.data.textures.new("bark", "IMAGE"); tex.image = bpy.data.images.load(bark_height); tex.image.colorspace_settings.name = "Non-Color"; tex.extension = "REPEAT"; return tex
m = ob.modifiers.new("Bark", "DISPLACE"); m.texture = bark_relief(); m.texture_coords = "UV"; m.uv_layer = ob.data.uv_layers[0].name; m.strength = 0.05; m.mid_level = 0.6
bpy.context.view_layer.objects.active = ob; bpy.ops.object.modifier_apply(modifier="Bark"); export("bark_worked")

# A whole trunk, 5.5 m. It leans and thins, the bark turns slowly around it, and moss and old damp make every metre different.
reset(); bm = trunk(420, 180, tall=5.5); layer = bm.loops.layers.uv.active
for f in bm.faces:
    for l in f.loops: l[layer].uv.x += 0.10 * l.vert.co.z + 0.05 * math.sin(1.7 * l.vert.co.z)
for v in bm.verts:
    z = v.co.z; k = 1 - 0.055 * z; a = math.atan2(v.co.y, v.co.x)
    k *= 1 + 0.05 * math.sin(3 * a + 0.6 * z) + 0.03 * math.sin(5 * a - 1.1 * z)
    v.co.x, v.co.y = v.co.x * k + 0.10 * math.sin(0.7 * z), v.co.y * k + 0.05 * math.sin(1.1 * z)
ob = finish(bm, "Trunk", 180); m = ob.modifiers.new("Bark", "DISPLACE"); m.texture = bark_relief(); m.texture_coords = "UV"; m.uv_layer = ob.data.uv_layers[0].name; m.strength = 0.05; m.mid_level = 0.6
bpy.context.view_layer.objects.active = ob; bpy.ops.object.modifier_apply(modifier="Bark")
colours = ob.data.color_attributes.new("soil", "BYTE_COLOR", "CORNER")
ob.data.color_attributes.active_color_name = "soil"; ob.data.color_attributes.render_color_index = ob.data.color_attributes.active_color_index
for l in ob.data.loops:
    p = ob.data.vertices[l.vertex_index].co; n = noise.noise(p * 1.3) + 0.5 * noise.noise(p * 3.7)
    moss = max(0.0, min(1.0, 0.9 * n + 0.5 * max(0, 1 - p.z / 1.2) + 0.25 * (p.y > 0))); shade = 0.86 + 0.28 * noise.noise(p * 0.8 + Vector((9, 0, 0)))
    colours.data[l.index].color = (shade * (1 - 0.50 * moss), shade * (1 - 0.22 * moss), shade * (1 - 0.58 * moss), 1)
export("bark_tall")
