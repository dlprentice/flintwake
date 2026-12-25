"""What render_pixel_probe and scene_lint say about a scene must be true, or say what is missing.

Renders without a window; a software driver such as llvmpipe is enough.

See csharp_project.py for how to test another build.
"""
from __future__ import annotations

import pytest
from test_agent_bridge import bridge, call  # noqa: F401

DISPLAY = ("--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", "320x180")
MAIN = """[gd_scene format=3]
[ext_resource type="Script" path="res://main.gd" id="1"]
[node name="Main" type="Node3D"]
script = ExtResource("1")
[node name="Camera" type="Camera3D" parent="."]
"""
# Each case has its own place along the x axis.
MAIN_GD = """extends Node3D

func add(label: String, mesh: Mesh, at: Vector3, parent: Node3D = self) -> MeshInstance3D:
	var node := MeshInstance3D.new()
	node.name = label
	node.mesh = mesh
	node.position = at
	parent.add_child(node)
	return node

func cube_arrays() -> Array:
	var from := BoxMesh.new().get_mesh_arrays()
	var arrays := []
	arrays.resize(Mesh.ARRAY_MAX)
	arrays[Mesh.ARRAY_VERTEX] = from[Mesh.ARRAY_VERTEX]
	arrays[Mesh.ARRAY_INDEX] = from[Mesh.ARRAY_INDEX]
	return arrays

func _ready() -> void:
	# x = 0: a wall of 320,000 triangles comes first in the tree, but a box stands before it.
	var wall := PlaneMesh.new()
	wall.orientation = PlaneMesh.FACE_Z
	wall.subdivide_width = 399
	wall.subdivide_depth = 399
	add("Wall", wall, Vector3(0, 0, -20)).scale = Vector3(20, 20, 1)
	add("Near", BoxMesh.new(), Vector3.ZERO)
	# x = 100: twelve boxes in a row.
	for i in 12:
		add("Row%d" % i, BoxMesh.new(), Vector3(100, 0, -2 * i))
	# x = 200: a bone moves this box here from x = 198.
	var skeleton := Skeleton3D.new()
	skeleton.position.x = 198
	add_child(skeleton)
	skeleton.add_bone("bone")
	var skinned := cube_arrays()
	var count: int = skinned[Mesh.ARRAY_VERTEX].size()
	var bones := PackedInt32Array()
	bones.resize(count * 4)
	var weights := PackedFloat32Array()
	weights.resize(count * 4)
	for i in count:
		weights[i * 4] = 1.0
	skinned[Mesh.ARRAY_BONES] = bones
	skinned[Mesh.ARRAY_WEIGHTS] = weights
	var skinned_mesh := ArrayMesh.new()
	skinned_mesh.add_surface_from_arrays(Mesh.PRIMITIVE_TRIANGLES, skinned)
	var body := add("Body", skinned_mesh, Vector3.ZERO, skeleton)
	body.skin = Skin.new()
	body.skin.add_bind(0, Transform3D.IDENTITY)
	body.skeleton = NodePath("..")
	skeleton.set_bone_pose_position(0, Vector3(2, 0, 0))
	# x = 300: a blend shape moves this box here from x = 298.
	var offsets := PackedVector3Array()
	offsets.resize(count)
	offsets.fill(Vector3(2, 0, 0))
	var shape := []
	shape.resize(Mesh.ARRAY_MAX)
	shape[Mesh.ARRAY_VERTEX] = offsets
	var shaped_mesh := ArrayMesh.new()
	shaped_mesh.add_blend_shape("aside")
	shaped_mesh.blend_shape_mode = Mesh.BLEND_SHAPE_MODE_RELATIVE
	shaped_mesh.add_surface_from_arrays(Mesh.PRIMITIVE_TRIANGLES, cube_arrays(), [shape])
	add("Shaped", shaped_mesh, Vector3(298, 0, 0)).set_blend_shape_value(0, 1.0)
	# x = 400: the front box is only drawn from less than one metre away.
	add("Hidden", BoxMesh.new(), Vector3(400, 0, 0)).visibility_range_end = 1.0
	add("Shown", BoxMesh.new(), Vector3(400, 0, -4))
	# x = 500: particles and a decal before a box, a label behind it, and a value in its shader.
	var painted := add("Painted", BoxMesh.new(), Vector3(500, 0, 0))
	var shader := Shader.new()
	shader.code = "shader_type spatial; uniform float wear = 0.1; uniform float unused = 0.5; void fragment() { ALBEDO = vec3(wear); }"
	painted.material_override = ShaderMaterial.new()
	painted.material_override.shader = shader
	painted.material_override.set_shader_parameter("wear", 0.75)
	for place in [["Sparks", GPUParticles3D.new(), 2], ["Stain", Decal.new(), 1], ["Behind", Label3D.new(), -3]]:
		place[1].name = place[0]
		place[1].position = Vector3(500, 0, place[2])
		if place[1] is Label3D:
			place[1].text = "text"
		add_child(place[1])
	# x = 600: eight such walls, the farthest first, are more than the probe may test. The box before them comes last.
	for i in 8:
		add("Deep%d" % i, wall, Vector3(600, 0, -36 + 2 * i)).scale = Vector3(20, 20, 1)
	add("Front", BoxMesh.new(), Vector3(600, 0, 0))
	# 2D: a panel over the left half, on it a label in a higher layer. An empty container and a hidden panel draw nothing.
	var low := CanvasLayer.new()
	add_child(low)
	for box in [["Panel", Vector2(0, 0), Vector2(100, 180), true], ["HiddenPanel", Vector2(0, 0), Vector2(320, 180), false]]:
		var rect := ColorRect.new()
		rect.name = box[0]
		rect.position = box[1]
		rect.size = box[2]
		rect.visible = box[3]
		low.add_child(rect)
	var empty := Control.new()
	empty.size = Vector2(320, 180)
	low.add_child(empty)
	var high := CanvasLayer.new()
	high.layer = 5
	add_child(high)
	var sprite := Sprite2D.new()
	sprite.name = "Icon"
	sprite.texture = ImageTexture.create_from_image(Image.create(20, 20, false, Image.FORMAT_RGBA8))
	sprite.position = Vector2(50, 90)
	high.add_child(sprite)
"""


@pytest.fixture
def probe(bridge):  # noqa: F811
    client = bridge(MAIN, display=DISPLAY, main_gd=MAIN_GD)
    call(client, "step_frames", count=3)

    def at(x: float, column: int = 160, **arguments) -> dict:
        return call(client, "render_pixel_probe", x=column, y=90, camera_pos=[x, 0, 5], camera_look_at=[x, 0, 0], **arguments)

    return at


def names(answer: dict) -> list[str]:
    return [hit["node_path"].rsplit("/", 1)[-1] for hit in answer["hits"]]


def test_a_dense_mesh_behind_does_not_hide_the_nearest_one(probe):
    answer = probe(0)
    assert names(answer) == ["Near", "Wall"] and answer["truncated"] is False, answer


def test_the_nearest_mesh_is_tested_before_the_triangles_run_out(probe):
    answer = probe(600, max_hits=1)
    assert names(answer) == ["Front"] and answer["truncated"] is False, answer


def test_more_hits_than_asked_for_do_not_make_the_answer_doubtful(probe):
    answer = probe(100, max_hits=3)
    assert names(answer) == ["Row0", "Row1", "Row2"], answer
    assert answer["truncated"] is False and answer["more_hits"] is True, answer


@pytest.mark.parametrize("x, name", [(200, "Body"), (300, "Shaped")], ids=["bones", "blend-shape"])
def test_an_animated_mesh_is_hit_where_it_is_drawn(probe, x, name):
    assert names(probe(x)) == [name]
    assert names(probe(x - 2)) == []


def test_a_mesh_outside_its_visibility_range_is_not_hit(probe):
    assert names(probe(400)) == ["Shown"]


def test_what_has_no_triangles_is_named_as_possible(probe):
    answer = probe(500)
    assert names(answer) == ["Painted"], answer
    assert [x["class"] for x in answer["maybe_in_front"]] == ["GPUParticles3D", "Decal"], answer
    assert answer["hits"][0]["shader_parameters"] == {"wear": 0.75}, answer
    assert probe(0)["maybe_in_front"] == []


def test_what_is_drawn_over_the_picture_is_named_from_the_top(probe):
    assert probe(0)["hits_2d"] == [] and "not_seen" not in probe(0) and "far_note" not in probe(0)
    over = [x["node_path"].rsplit("/", 1)[-1] for x in probe(0, column=50)["hits_2d"]]
    assert over == ["Icon", "Panel"]
    assert [x["class"] for x in probe(0, column=80)["hits_2d"]] == ["ColorRect"]


# A grid map with one cell, an empty tile layer and a hidden grid map.
UNSEEN_GD = """extends Node3D

func _ready() -> void:
	var library := MeshLibrary.new()
	library.create_item(0)
	library.set_item_mesh(0, BoxMesh.new())
	for label in ["Grid", "HiddenGrid"]:
		var grid := GridMap.new()
		grid.name = label
		grid.mesh_library = library
		grid.visible = label == "Grid"
		add_child(grid)
		grid.set_cell_item(Vector3i(0, 0, -3), 0)
	var source := TileSetAtlasSource.new()
	source.texture = ImageTexture.create_from_image(Image.create(16, 16, false, Image.FORMAT_RGBA8))
	source.create_tile(Vector2i.ZERO)
	var tiles := TileSet.new()
	tiles.add_source(source, 0)
	for label in ["Ground", "Bare"]:
		var layer := TileMapLayer.new()
		layer.name = label
		layer.tile_set = tiles
		add_child(layer)
		if label == "Ground":
			layer.set_cell(Vector2i.ZERO, 0, Vector2i.ZERO)
"""


def unseen(bridge, script: str) -> list[tuple]:  # noqa: F811
    client = bridge(MAIN, display=DISPLAY, main_gd=script)
    call(client, "step_frames", count=2)
    answer = call(client, "render_pixel_probe", x=160, y=90)
    assert answer.get("not_seen_count", 0) == len(answer.get("not_seen", [])), answer
    return [(x["node_path"].rsplit("/", 1)[-1], x["class"]) for x in answer.get("not_seen", [])]


def test_a_grid_map_that_the_probe_cannot_test_is_named(bridge):  # noqa: F811
    assert [x for x in unseen(bridge, UNSEEN_GD) if x[1] == "GridMap"] == [("Grid", "GridMap")]


def test_a_tile_layer_that_the_probe_cannot_test_is_named(bridge):  # noqa: F811
    assert [x for x in unseen(bridge, UNSEEN_GD) if x[1] == "TileMapLayer"] == [("Ground", "TileMapLayer")]


def test_a_far_limit_that_stops_every_ray_is_named(bridge):  # noqa: F811
    client = bridge(MAIN, display=DISPLAY, main_gd="extends Node3D\nfunc _ready() -> void:\n\t$Camera.far = 200000.0\n")
    call(client, "step_frames", count=2)
    answer = call(client, "render_pixel_probe", x=160, y=90)
    assert answer["hit_count"] == 0 and "100000" in answer.get("far_note", ""), answer


LINT_GD = """extends Node3D

func add(mesh: Mesh, at: Vector3, parent: Node) -> void:
	var node := MeshInstance3D.new()
	node.mesh = mesh
	node.position = at
	parent.add_child(node)

func _ready() -> void:
	var arrays := []
	arrays.resize(Mesh.ARRAY_MAX)
	arrays[Mesh.ARRAY_VERTEX] = BoxMesh.new().get_mesh_arrays()[Mesh.ARRAY_VERTEX]
	arrays[Mesh.ARRAY_INDEX] = BoxMesh.new().get_mesh_arrays()[Mesh.ARRAY_INDEX]
	var without_uv := ArrayMesh.new()
	without_uv.add_surface_from_arrays(Mesh.PRIMITIVE_TRIANGLES, arrays)
	for i in 100:
		add(without_uv, Vector3(3 * i, 0, 0), self)
	add(BoxMesh.new(), Vector3(0, 10, 0), self)
	add(BoxMesh.new(), Vector3(0.5, 10.25, 0.25), self)
"""


def test_many_findings_of_one_kind_do_not_hide_another(bridge):  # noqa: F811
    client = bridge(MAIN, display=DISPLAY, main_gd=LINT_GD)
    call(client, "step_frames", count=2)
    answer = call(client, "scene_lint")
    shown = [finding["code"] for finding in answer["findings"]]
    assert len(shown) == 64 and shown.count("mesh_clipping") == 1 and answer["meshes_checked"] == 102, answer
    assert answer["budget_truncated"] is True and answer["finding_totals"]["uv_missing"] == 100, answer
