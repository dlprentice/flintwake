"""Edits made through the agent bridge must last, and its answers must match the scene. Runs headless, on Linux.

See csharp_project.py for how to test another build.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import resource
import socket
import struct
import subprocess
import sys
import time
import zlib

import pytest
from csharp_project import BINARY, isolated_env

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from agent_cli import FlintwakeMcpClient  # noqa: E402

BODIES = """[gd_scene format=3]
[node name="Main" type="Node"]
[node name="Body3D" type="RigidBody3D" parent="."]
gravity_scale = 0.0
[node name="Body2D" type="RigidBody2D" parent="."]
gravity_scale = 0.0
"""
BROKEN_SHADER = """[gd_scene load_steps=3 format=3]
[sub_resource type="Shader" id="1"]
code = "shader_type canvas_item;
void fragment() { COLOR = nonsense; }"
[sub_resource type="ShaderMaterial" id="2"]
shader = SubResource("1")
[node name="Main" type="ColorRect"]
material = SubResource("2")
"""

# A scene whose script changes it as soon as it runs, with an instance of another scene. Nothing of that belongs in the file.
MAIN = """[gd_scene format=3 uid="uid://cw1i4ta5kyb6x"]
[ext_resource type="Script" path="res://main.gd" id="1"]
[ext_resource type="PackedScene" uid="uid://bd2xm7a3nq5rk" path="res://sub.tscn" id="2"]
[node name="Main" type="Node2D"]
script = ExtResource("1")
[node name="Own" type="Node2D" parent="."]
position = Vector2(1, 2)
[node name="Old" type="Node2D" parent="."]
[node name="Sub" parent="." instance=ExtResource("2")]
"""
MAIN_GD = """extends Node2D
@export var hp := 100
func _ready():
\thp = 55
\tmodulate = Color.RED
\t$Own.rotation = 0.5
\t$Sub.speed = 1.0
\tvar spawned := Node2D.new()
\tspawned.name = "Spawned"
\tadd_child(spawned)
func _process(_delta):
\t$Sub.position.x += 1
"""
SUB = """[gd_scene format=3 uid="uid://bd2xm7a3nq5rk"]
[ext_resource type="Script" path="res://sub.gd" id="1"]
[node name="Sub" type="Node2D"]
script = ExtResource("1")
[node name="Door" type="Node2D" parent="."]
[node name="Win" type="Node2D" parent="."]
"""
# These properties are only listed as stored once they are set.
LATE_PROPERTIES = """[gd_scene load_steps=3 format=3]
[sub_resource type="Shader" id="1"]
code = "shader_type canvas_item;
instance uniform float glow = 0.0;
void fragment() { COLOR.r += glow; }"
[sub_resource type="ShaderMaterial" id="2"]
shader = SubResource("1")
[node name="Main" type="Control"]
[node name="Text" type="Label" parent="."]
text = "Hello"
[node name="Paint" type="ColorRect" parent="."]
material = SubResource("2")
"""
SCENE = {"main_gd": MAIN_GD, "sub_tscn": SUB, "sub_gd": "extends Node2D\n@export var speed := 7.5\n"}
RUNNING_STATE = ["hp", "modulate", "rotation", "speed", "Spawned"]


@pytest.fixture
def bridge(tmp_path):
    """Starts an engine with this scene. A second call starts it again with the same journal."""
    engines = []
    env = isolated_env(tmp_path)

    def start(main_scene: str, imported: dict[str, bytes] | None = None, display: tuple[str, ...] = ("--headless",), **files: str) -> FlintwakeMcpClient:
        for engine in engines:
            engine.kill()
            engine.wait()
        game = tmp_path / "game"
        game.mkdir(exist_ok=True)
        (game / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Bridge"\nrun/main_scene="res://main.tscn"\n')
        (game / "main.tscn").write_text(main_scene)
        (game / "good.gdshader").write_text("shader_type canvas_item;\n")
        for name, text in files.items():
            (game / name.replace("_", ".")).write_text(text)
        if imported:
            for name, data in imported.items():
                (game / name).write_bytes(data)
            subprocess.run([str(BINARY), "--headless", "--path", str(game), "--import"], env=env, capture_output=True, timeout=120, check=True)
        address = tmp_path / "s"
        address.unlink(missing_ok=True)
        with (tmp_path / "log").open("w") as log:
            engine = subprocess.Popen(
                [str(BINARY), *display, "--path", str(game), f"--mcp-socket={address}", f"--agent-journal={tmp_path / 'journal'}", "--mcp-paused"],
                env=env, stdout=log, stderr=subprocess.STDOUT,
                restore_signals=False,  # So that a write beyond a size limit fails instead of ending the engine.
            )
        engines.append(engine)
        deadline = time.monotonic() + 30
        while not address.exists():
            assert engine.poll() is None and time.monotonic() < deadline, (tmp_path / "log").read_text()
            time.sleep(0.05)
        client = FlintwakeMcpClient(str(address))
        client.connect()
        client.engine = engine.pid
        return client

    yield start
    for engine in engines:
        engine.kill()
        engine.wait()


def call(client: FlintwakeMcpClient, tool: str, **arguments):
    answer, is_error, _ = client.call_tool(tool, arguments)
    assert not is_error, (tool, answer)
    return answer


@pytest.mark.parametrize("path, position", [("Body3D", [10.0, 5.0, 0.0]), ("Body2D", [100.0, 50.0])])
def test_a_moved_rigid_body_stays_where_it_was_put(bridge, path, position):
    client = bridge(BODIES)
    call(client, "step_frames", count=3)
    call(client, "node_set", path=path, set={"position": position})
    call(client, "step_frames", count=8)
    now = call(client, "node_inspect", path=path, include_defaults=True)["properties"]["position"]
    assert now == pytest.approx(position)


def test_a_failed_load_or_restore_does_not_hide_shader_errors(bridge):
    client = bridge(BROKEN_SHADER)
    call(client, "step_frames", count=2)
    assert call(client, "asset_reload", paths=["res://good.gdshader"])["render_valid"] is False
    assert client.call_tool("snapshot_restore", {"snapshot_id": "nope"})[1]
    assert client.call_tool("scene_load", {"path": "res://missing.tscn"})[1]
    assert call(client, "asset_reload", paths=["res://good.gdshader"])["render_valid"] is False


def test_a_scene_that_could_not_be_loaded_leaves_no_shader_errors_behind(bridge):
    client = bridge(BODIES, empty_tscn=BROKEN_SHADER.split("[node")[0])
    call(client, "step_frames", count=2)
    assert client.call_tool("scene_load", {"path": "res://empty.tscn"})[1]
    assert call(client, "asset_reload", paths=["res://good.gdshader"])["render_valid"] is True


def test_a_rewind_does_not_hide_shader_errors(bridge):
    client = bridge(BROKEN_SHADER)
    call(client, "step_frames", count=2)
    call(client, "replay_tape", op="bookmark", label="start")
    assert call(client, "asset_reload", paths=["res://good.gdshader"])["render_valid"] is False
    call(client, "replay_tape", op="rewind", bookmark="start")
    call(client, "step_frames", count=2)
    assert call(client, "asset_reload", paths=["res://good.gdshader"])["render_valid"] is False


def test_saving_a_scene_writes_only_the_edits(bridge, tmp_path):
    client = bridge(MAIN, **SCENE)
    call(client, "step_frames", count=5)
    call(client, "node_set", path="Own", set={"position": [3, 4]})
    call(client, "step_frames", count=1)
    call(client, "scene_save")
    saved = (tmp_path / "game/main.tscn").read_text()
    assert "position = Vector2(3, 4)" in saved and saved.count("position") == 1
    assert not [word for word in RUNNING_STATE if word in saved], saved
    assert 'uid="uid://cw1i4ta5kyb6x"' in saved and 'uid="uid://bd2xm7a3nq5rk" path="res://sub.tscn"' in saved, saved
    assert "ERROR" not in (tmp_path / "log").read_text()


@pytest.mark.parametrize("change", ["edit", "delete", "occupied", "edit-after-save", "snapshot", "explicit-load", "live", "before-first-edit"])
def test_scene_save_preserves_other_writers_changes(bridge, tmp_path, change):
    client = bridge(MAIN, **SCENE)
    call(client, "step_frames", count=1)
    if change == "explicit-load":
        call(client, "scene_load", path="res://main.tscn")
    if change not in ("before-first-edit", "live"):
        call(client, "node_set", path="Own", set={"position": [3, 4]})
    path = tmp_path / "game/main.tscn"
    args = {"live": True} if change == "live" else {}
    if change == "occupied":
        path = path.with_name("sub.tscn")
        args["path"] = "res://sub.tscn"
    elif change == "delete":
        path.unlink()
    else:
        if change == "edit-after-save":
            call(client, "scene_save")
        if change == "snapshot":
            snap = call(client, "snapshot_create")["snapshot_id"]
            call(client, "snapshot_restore", snapshot_id=snap)
        stamp = path.stat().st_mtime_ns
        path.write_text(path.read_text().replace('name="Old"', 'name="New"'))
        os.utime(path, ns=(stamp, stamp))  # Same size and timestamp. Only the contents differ.
        if change == "before-first-edit":
            call(client, "node_set", path="Own", set={"position": [3, 4]})
    before = path.read_bytes() if path.exists() else None
    reply, error, _ = client.call_tool("scene_save", args)
    assert error and "changed" in reply["error"] and "force" in reply["error"], reply
    assert (path.read_bytes() if path.exists() else None) == before
    call(client, "scene_save", path="res://recovered.tscn")
    call(client, "node_set", path="Own", set={"position": [5, 6]})
    call(client, "scene_save")
    assert "Vector2(5, 6)" in (tmp_path / "game/recovered.tscn").read_text()
    assert (path.read_bytes() if path.exists() else None) == before


def test_the_generated_save_help_explains_overwrite_and_recovery(tmp_path):
    docs = tmp_path / "skills"
    subprocess.run([str(BINARY), "--headless", "--dump-skills", str(docs)], env=isolated_env(tmp_path), check=True, timeout=30)
    reference = (docs / "tools_reference.md").read_text().split("### `scene_save`", 1)[1].split("### ", 1)[0]
    force = next(line for line in reference.splitlines() if line.startswith("- `force`"))
    assert "overwrite" in force and "edits" in force, force
    skill = (docs / "SKILL.md").read_text()
    assert "new path" in skill and "force=true" in skill


def test_explicit_replacement_of_a_changed_file_sets_the_next_save_baseline(bridge, tmp_path):
    client = bridge(MAIN, **SCENE)
    call(client, "node_set", path="Own", set={"position": [3, 4]})
    call(client, "scene_save", path="res://copy.scn")
    path = tmp_path / "game/copy.scn"
    path.write_bytes(path.read_bytes() + b"external")
    assert client.call_tool("scene_save", {})[1] and path.read_bytes().endswith(b"external")
    call(client, "scene_save", force=True)
    assert not path.read_bytes().endswith(b"external")
    call(client, "scene_save")


@pytest.mark.parametrize("sub", [SUB, SUB.replace(' uid="uid://bd2xm7a3nq5rk"', "")], ids=["uid-in-the-file", "no-uid-in-the-file"])
def test_an_old_uid_list_does_not_change_the_uids_in_the_file(bridge, tmp_path, sub):
    entries = [(12345, b"res://main.tscn"), (67890, b"res://sub.tscn")]
    cache = tmp_path / "game/.godot/uid_cache.bin"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(struct.pack("<I", len(entries)) + b"".join(struct.pack("<QI", uid, len(path)) + path for uid, path in entries))
    client = bridge(MAIN, **SCENE | {"sub_tscn": sub})
    call(client, "node_set", path="Own", set={"position": [3, 4]})
    call(client, "scene_save")
    saved = (tmp_path / "game/main.tscn").read_text()
    line = next(line for line in saved.splitlines() if 'path="res://sub.tscn"' in line)
    assert 'uid="uid://cw1i4ta5kyb6x"' in saved and ('uid="uid://bd2xm7a3nq5rk"' in line if sub == SUB else "uid://" not in line), saved


def section(path: pathlib.Path, name: str) -> str:
    """What a scene file says about one node."""
    return next((part for part in path.read_text().split("[node ")[1:] if part.startswith(f'name="{name}"')), "")


@pytest.mark.parametrize("operation", ["create", "rename"])
@pytest.mark.parametrize("force", [False, True])
def test_a_name_that_only_the_running_scene_has_free_is_refused_until_it_changes(bridge, tmp_path, operation, force):
    client = bridge(MAIN, **(SCENE | {"main_gd": MAIN_GD.replace("hp = 55", "hp = 55\n\t$Old.free()")}))
    call(client, "step_frames", count=1)
    if operation == "rename":
        call(client, "node_set", path="Own", set={"name": "Old"})
    else:
        call(client, "node_create", class_name="Node2D", name="Old")
    call(client, "node_set", path="Old", set={"position": [8, 8]})
    path = tmp_path / "game/main.tscn"
    original = path.read_bytes()
    reply, error, _ = client.call_tool("scene_save", {"force": force})
    assert error and "Old" in reply["error"] and "conflict" in reply["error"], reply
    assert path.read_bytes() == original
    call(client, "node_set", path="Old", set={"name": "Mine"})
    call(client, "scene_save")
    assert "Vector2(8, 8)" in section(path, "Mine") and section(path, "Old") and "Vector2" not in section(path, "Old"), path.read_text()


def test_deleting_an_own_node_leaves_its_namesake_in_the_file(bridge, tmp_path):
    client = bridge(MAIN, **(SCENE | {"main_gd": MAIN_GD.replace("hp = 55", "hp = 55\n\t$Old.free()")}))
    call(client, "step_frames", count=1)
    call(client, "node_create", class_name="Node2D", name="Old")
    call(client, "node_delete", path="Old")
    call(client, "scene_save")
    assert section(tmp_path / "game/main.tscn", "Old")


# The game replaces a node of the file with one of the same type and name.
REPLACE = """$Old.free()
\tvar copy := Node2D.new()
\tcopy.name = "Old"
\tadd_child(copy)
\tcopy.owner = self"""


@pytest.mark.parametrize("start", ["boot", "after-load", "game-loads", "snapshot"])
@pytest.mark.parametrize("operation", ["set", "no-owner", "remove", "child", "rename"])
def test_an_edit_of_a_node_from_the_game_never_reaches_its_namesake_in_the_file(bridge, tmp_path, start, operation):
    replace = "$Old.free()" if operation == "rename" else REPLACE.replace("\n\tcopy.owner = self", "") if operation == "no-owner" else REPLACE
    code = MAIN_GD.replace("hp = 55", "hp = 55\n\t" + replace)
    if start == "game-loads":
        code = code.replace("_delta):", '_delta):\n\tif go: get_tree().change_scene_to_file("res://main.tscn")').replace("func _ready", "@export var go := false\nfunc _ready", 1)
    client = bridge(MAIN, **(SCENE | {"main_gd": code}))
    if start == "after-load":
        call(client, "scene_load", path="res://main.tscn")
    call(client, "step_frames", count=1)
    if start == "game-loads":
        call(client, "node_set", path="/root/Main", set={"go": True})
        call(client, "step_frames", count=3)
    if start == "snapshot" and operation in ("set", "remove", "child"):  # The others aren't in a snapshot, because nothing owns them.
        call(client, "snapshot_restore", snapshot_id=call(client, "snapshot_create")["snapshot_id"])
    if operation == "rename":
        call(client, "node_set", path="Spawned", set={"name": "Old"})
    if operation == "remove":
        call(client, "node_delete", path="Old")
    elif operation == "child":
        call(client, "node_create", parent_path="Old", name="Child", class_name="Node2D")
        call(client, "node_set", path="Old/Child", set={"position": [8, 8]})
    else:
        call(client, "node_set", path="Old", set={"position": [8, 8]})
    call(client, "node_set", path="Own", set={"position": [3, 4]})
    path = tmp_path / "game/main.tscn"
    original = path.read_bytes()
    reply, error, _ = client.call_tool("scene_save", {})
    assert error and "Old" in reply["error"] and "force" in reply["error"], reply
    assert path.read_bytes() == original
    assert any("Old" in lost for lost in call(client, "scene_save", force=True)["not_saved"])
    assert section(path, "Old") and "Vector2(3, 4)" in section(path, "Own"), path.read_text()
    assert not [word for word in ("Vector2(8, 8)", "Child") if word in path.read_text()], path.read_text()


def test_an_edit_follows_its_node_when_the_game_swaps_names(bridge, tmp_path):
    swap = '$Old.name = "Parked"\n\t$Own.name = "Old"\n\t$Parked.name = "Own"'
    client = bridge(MAIN, **(SCENE | {"main_gd": MAIN_GD.replace("$Own.rotation = 0.5", swap)}))
    call(client, "step_frames", count=1)
    assert call(client, "node_inspect", path="Old")["properties"]["position"] == [1, 2]  # The file calls it Own.
    call(client, "node_set", path="Old", set={"position": [8, 8]})
    call(client, "scene_save")
    path = tmp_path / "game/main.tscn"
    assert "Vector2(8, 8)" in section(path, "Own") and "Vector2" not in section(path, "Old"), path.read_text()


def test_deleting_a_node_does_not_take_what_the_game_moved_out_of_it(bridge, tmp_path):
    main = MAIN + '[node name="Kept" type="Node2D" parent="Old"]\n'
    client = bridge(main, **(SCENE | {"main_gd": MAIN_GD.replace("hp = 55", "hp = 55\n\t$Old/Kept.reparent(self)")}))
    call(client, "step_frames", count=1)
    call(client, "node_delete", path="Old")
    reply, error, _ = client.call_tool("scene_save", {})
    assert error and "Old" in reply["error"], reply
    call(client, "scene_save", force=True)
    assert section(tmp_path / "game/main.tscn", "Kept")


# The game does this once, when it's told to.
ONCE = "func _process(_delta):\n\tif go:\n\t\tgo = false\n\t\t"


def on_request(code: str) -> str:
    return MAIN_GD.replace("func _ready", "@export var go := false\nfunc _ready", 1).replace("func _process(_delta):\n", ONCE + code.replace("\n", "\n\t\t") + "\n")


def let_the_game_act(client: FlintwakeMcpClient) -> None:
    call(client, "node_set", path="/root/Main", set={"go": True})
    call(client, "step_frames", count=2)


def refused(client: FlintwakeMcpClient, path: str) -> list[str]:
    reply, error, _ = client.call_tool("scene_save", {})
    assert error and path in reply["error"] and "force" in reply["error"], reply
    return call(client, "scene_save", force=True)["not_saved"]


def test_a_part_of_an_instance_cannot_be_deleted_or_renamed_in_the_file(bridge, tmp_path):
    client = bridge(MAIN, **(SCENE | {"main_gd": MAIN_GD.replace("$Sub.speed = 1.0", "$Sub.speed = 1.0\n\t$Sub/Door.reparent(self)")}))
    call(client, "step_frames", count=1)
    call(client, "node_delete", path="Door")
    call(client, "node_set", path="Sub/Win", set={"name": "Gate"})
    assert refused(client, "Door") == ["Door", "Sub/Win"]
    call(client, "scene_load", path="res://main.tscn")
    call(client, "node_inspect", path="Sub/Win")


def test_deleting_a_node_does_not_take_a_new_node_that_the_game_moved_out_of_it(bridge, tmp_path):
    client = bridge(MAIN, **(SCENE | {"main_gd": on_request("$Old/New.reparent(self)")}))
    call(client, "step_frames", count=1)
    call(client, "node_create", class_name="Node2D", name="New", parent_path="Old")
    let_the_game_act(client)
    call(client, "node_delete", path="Old")
    assert refused(client, "Old") == ["Old"]
    assert section(tmp_path / "game/main.tscn", "New")


@pytest.mark.parametrize("live", [False, True])
def test_parts_of_an_instance_with_swapped_names_do_not_get_mixed_up(bridge, tmp_path, live):
    client = bridge(MAIN, **(SCENE | {"main_gd": on_request('$Sub/Door.name = "Broken"\n$Sub/Win.name = "Door"')}))
    call(client, "step_frames", count=1)
    let_the_game_act(client)
    if live:
        call(client, "scene_save", live=True, force=True)
        call(client, "node_set", path="Sub/Door", set={"position": [8, 8]})  # Really the window.
        assert refused(client, "Sub/Door") == ["Sub/Door"]
        return
    call(client, "snapshot_restore", snapshot_id=call(client, "snapshot_create")["snapshot_id"])
    call(client, "node_set", path="Sub/Door", set={"position": [8, 8]})  # The restored instance has its own names again.
    call(client, "scene_save")
    call(client, "scene_load", path="res://main.tscn")
    assert call(client, "node_inspect", path="Sub/Door", include_defaults=True)["properties"]["position"] == [8, 8]
    assert call(client, "node_inspect", path="Sub/Win", include_defaults=True)["properties"]["position"] == [0, 0]


def test_two_deletions_in_one_pause_are_both_saved(bridge, tmp_path):
    main = MAIN + '[node name="Kept" type="Node2D" parent="Old"]\n[node name="Leaf" type="Node2D" parent="Old/Kept"]\n'
    client = bridge(main, **SCENE)
    call(client, "step_frames", count=1)
    call(client, "node_delete", path="Old/Kept")
    call(client, "node_delete", path="Old")
    call(client, "scene_save")
    assert not section(tmp_path / "game/main.tscn", "Old") and not section(tmp_path / "game/main.tscn", "Leaf")


@pytest.mark.parametrize("away", ["$Old.free()", 'set_meta("pool", $Old)\nremove_child($Old)'])
def test_a_taken_name_of_a_node_that_is_gone_does_not_block_every_later_save(bridge, tmp_path, away):
    client = bridge(MAIN, **(SCENE | {"main_gd": on_request(away).replace("hp = 55", "hp = 55\n\t$Old.free()")}))
    call(client, "step_frames", count=1)
    call(client, "node_create", class_name="Node2D", name="Old")
    let_the_game_act(client)
    call(client, "node_set", path="Own", set={"position": [8, 8]})
    assert refused(client, "Old") == ["Old"]
    assert "Vector2(8, 8)" in section(tmp_path / "game/main.tscn", "Own")


def test_a_scene_put_into_an_empty_tree_can_be_edited_and_saved(bridge, tmp_path):
    client = bridge(MAIN, **(SCENE | {"main_gd": on_request("queue_free()\nreturn"), "own_tscn": '[gd_scene format=3]\n[node name="Main2" type="Node2D"]\n[node name="Part" type="Node2D" parent="."]\n'}))
    call(client, "step_frames", count=1)
    let_the_game_act(client)
    call(client, "node_create", scene_path="res://own.tscn")
    call(client, "node_set", path="Part", set={"position": [8, 8]})
    call(client, "scene_save")
    assert "Vector2(8, 8)" in section(tmp_path / "game/own.tscn", "Part")


def test_the_game_opens_the_saved_scene_and_not_an_old_one_from_memory(bridge, tmp_path):
    code = on_request("get_tree().reload_current_scene()").replace("hp = 55", 'hp = 55\n\tget_tree().root.set_meta("held", load("res://main.tscn"))')
    client = bridge(MAIN, **(SCENE | {"main_gd": code}))
    call(client, "step_frames", count=1)
    for old, new in (("Own", "Tmp"), ("Old", "Own"), ("Tmp", "Old")):
        call(client, "node_set", path=old, set={"name": new})
    call(client, "scene_save")
    let_the_game_act(client)
    assert call(client, "node_inspect", path="Old")["properties"]["position"] == [1, 2]
    call(client, "node_set", path="Own", set={"position": [8, 8]})
    call(client, "scene_save")
    path = tmp_path / "game/main.tscn"
    assert "Vector2(8, 8)" in section(path, "Own") and "Vector2(1, 2)" in section(path, "Old"), path.read_text()


def test_names_that_are_in_each_others_way_are_sorted_out(bridge, tmp_path):
    client = bridge(MAIN, **(SCENE | {"main_gd": MAIN_GD.replace("hp = 55", 'hp = 55\n\t$Old.name = "Parked"')}))
    call(client, "step_frames", count=1)
    call(client, "node_create", class_name="Node2D", name="Tmp")
    call(client, "node_create", class_name="Node2D", name="Old")  # Becomes Old2 in the file as long as the first one is there.
    call(client, "node_set", path="Tmp", set={"name": "Old2", "position": [8, 8]})
    call(client, "node_delete", path="Parked")
    call(client, "scene_save")
    path = tmp_path / "game/main.tscn"
    assert "Vector2(8, 8)" in section(path, "Old2") and section(path, "Old") and "Vector2" not in section(path, "Old"), path.read_text()


@pytest.mark.parametrize("path, name, value, saved", [
    ("Text", "theme_override_colors/font_color", [1, 0, 0, 1], "theme_override_colors/font_color = Color(1, 0, 0, 1)"),
    ("Text", "theme_override_font_sizes/font_size", 40, "theme_override_font_sizes/font_size = 40"),
    ("Paint", "instance_shader_parameters/glow", 0.5, "instance_shader_parameters/glow = 0.5"),
])
def test_a_property_that_the_file_does_not_have_yet_is_saved(bridge, tmp_path, path, name, value, saved):
    client = bridge(LATE_PROPERTIES)
    call(client, "step_frames", count=1)
    call(client, "node_set", path=path, set={name: value})
    answer = call(client, "scene_save")
    assert saved in section(tmp_path / "game/main.tscn", path), (answer, section(tmp_path / "game/main.tscn", path))


BROKEN_GD = "extends Node2D\n@export var power := 1\n@export var speed := 1.0\nfunc broken(:\n"
LAMP = '[node name="Lamp" type="Node2D" parent="."]\nscript = ExtResource("3")\npower = 5\n[node name="Old"'
STORE = """[gd_scene load_steps=3 format=3]
[ext_resource type="Script" path="res://main.gd" id="1"]
[ext_resource type="Script" path="res://item.gd" id="2"]
[sub_resource type="Resource" id="3"]
script = ExtResource("2")
price = 7
[node name="Main" type="Node2D"]
script = ExtResource("1")
item = SubResource("3")
[node name="Own" type="Node2D" parent="."]
"""
STORE_GD = "extends Node2D\n@export var item: Resource\n"


@pytest.mark.parametrize("live", [False, True], ids=["edits", "live"])
@pytest.mark.parametrize("where", ["node", "instance", "resource", "unknown uid", "created"])
def test_a_script_with_an_error_is_not_deleted_from_the_file(bridge, tmp_path, where, live):
    main = MAIN.replace('[node name="Main"', '[ext_resource type="Script" path="res://lamp.gd" id="3"]\n[node name="Main"').replace('[node name="Old"', LAMP)
    client = {
        "node": lambda: bridge(main, **(SCENE | {"lamp_gd": BROKEN_GD})),
        "instance": lambda: bridge(MAIN, **(SCENE | {"sub_gd": BROKEN_GD, "main_gd": "extends Node2D\n@export var hp := 100\n"})),
        "resource": lambda: bridge(STORE, main_gd=STORE_GD, item_gd="extends Resource\n@export var price := 1\nfunc broken(:\n"),
        "unknown uid": lambda: bridge(STORE.replace('path="res://item.gd"', 'uid="uid://bqk3x7w2a1c4d" path="res://item.gd"'), main_gd=STORE_GD,
                                      item_gd="extends Resource\n@export var price := 1\nfunc broken(:\n"),
        "created": lambda: bridge(MAIN, **(SCENE | {"other_tscn": SUB.replace("sub.gd", "lamp.gd").replace(' uid="uid://bd2xm7a3nq5rk"', ""), "lamp_gd": BROKEN_GD})),
    }[where]()
    path = tmp_path / "game/main.tscn"
    before = path.read_bytes()
    call(client, "step_frames", count=1)
    if where == "created":
        call(client, "node_create", scene_path="res://other.tscn", name="New")
    call(client, "node_set", path="Own", set={"position": [8, 8]})
    answer, is_error, _ = client.call_tool("scene_save", {"live": live, "force": live})
    script = {"node": "lamp", "instance": "sub", "resource": "item", "unknown uid": "item", "created": "lamp"}[where]
    assert is_error and f"res://{script}.gd" in answer["error"], (answer, path.read_text())
    assert path.read_bytes() == before


def test_a_repaired_script_can_be_saved_again(bridge, tmp_path):
    main = MAIN.replace('[node name="Main"', '[ext_resource type="Script" path="res://lamp.gd" id="3"]\n[node name="Main"').replace('[node name="Old"', LAMP)
    client = bridge(main, **(SCENE | {"lamp_gd": BROKEN_GD}))
    (tmp_path / "game/lamp.gd").write_text(BROKEN_GD.replace("func broken(:\n", ""))
    call(client, "scene_load", path="res://main.tscn")
    call(client, "node_set", path="Own", set={"position": [8, 8]})
    call(client, "scene_save")
    lamp = section(tmp_path / "game/main.tscn", "Lamp")
    assert "script = " in lamp and "power = 5" in lamp and "Vector2(8, 8)" in section(tmp_path / "game/main.tscn", "Own")


@pytest.mark.parametrize("setter", ["await ready\n\t\tpower = value", "power = value\n\t\tif not is_inside_tree(): power = 0",
                                    "await get_tree().process_frame\n\t\tpower = value"])
def test_a_value_that_only_the_running_node_takes_is_named(bridge, tmp_path, setter):
    main = MAIN.replace('[node name="Main"', '[ext_resource type="Script" path="res://lamp.gd" id="3"]\n[node name="Main"').replace('[node name="Old"', LAMP)
    lamp = "extends Node2D\n@export var power := 1:\n\tset(value):\n\t\t%s\n" % setter.replace("await ready", "if not is_node_ready(): await ready")
    client = bridge(main, **(SCENE | {"lamp_gd": lamp}))
    call(client, "step_frames", count=1)
    call(client, "node_set", path="Lamp", set={"power": 9})
    call(client, "step_frames", count=2)
    assert refused(client, "Lamp") == ["Lamp"]


@pytest.mark.parametrize("taken", ["value", "value.duplicate() if value else null"], ids=["as it is", "as a copy"])
def test_a_resource_that_the_file_does_not_get_is_named(bridge, tmp_path, taken):
    main = ('[gd_scene load_steps=3 format=3]\n[ext_resource type="Script" path="res://main.gd" id="1"]\n[ext_resource type="Gradient" path="res://a.tres" id="2"]\n'
            '[node name="Main" type="Node2D"]\nscript = ExtResource("1")\nitem = ExtResource("2")\n')
    code = "extends Node2D\n@export var item: Resource:\n\tset(value):\n\t\tif item == null or is_inside_tree(): item = %s\n" % taken
    files = {f"{name}_tres": f'[gd_resource type="Gradient" format=3]\n[resource]\noffsets = PackedFloat32Array(0, {end})\n' for name, end in (("a", 0.5), ("b", 0.25))}
    client = bridge(main, main_gd=code, **files)
    call(client, "step_frames", count=1)
    call(client, "node_set", path="/root/Main", set={"item": "res://b.tres"})
    assert refused(client, ".") == ["."]


OWN = '[sub_resource type="Gradient" id="2"]\n', 'item = SubResource("2")\n'
SHARED = '[ext_resource type="Gradient" path="res://base.tres" id="2"]\n', 'item = ExtResource("2")\n'


@pytest.mark.parametrize("has, setter, saved", [
    (OWN, "item.offsets = value.offsets", True), (OWN, "if is_node_ready(): item.offsets = value.offsets", False),
    (SHARED, "item.offsets = value.offsets", False),  # The value is in base.tres then, and nothing writes that file.
    (("", ""), "if is_node_ready(): item.offsets = value.offsets", False), (("", ""), "item = value.duplicate()", True),
], ids=["own", "own, only in the game", "of another file", "new, only in the game", "copy"])
def test_a_resource_that_a_setter_fills_is_only_saved_with_its_content(bridge, tmp_path, has, setter, saved):
    main = f'[gd_scene format=3]\n[ext_resource type="Script" path="res://main.gd" id="1"]\n{has[0]}[node name="Main" type="Node2D"]\nscript = ExtResource("1")\n{has[1]}'
    code = ("extends Node2D\n@export var item: Gradient:\n\tset(value):\n\t\tif value and value.resource_path != 'res://a.tres':\n\t\t\titem = value\n\t\t\treturn\n"
            f"\t\tif item == null: item = Gradient.new()\n\t\t{setter}\n")
    gradient = '[gd_resource type="Gradient" format=3]\n[resource]\noffsets = PackedFloat32Array(0, %s)\n'
    client = bridge(main, main_gd=code, a_tres=gradient % 0.25, base_tres=gradient % 0.75)
    call(client, "step_frames", count=1)
    call(client, "node_set", path="/root/Main", set={"item": "res://a.tres"})
    answer, is_error, _ = client.call_tool("scene_save", {})
    assert is_error != saved and ("0.25" in (tmp_path / "game/main.tscn").read_text()) == saved, answer


@pytest.mark.parametrize("has, setter", [(OWN, "item.offsets = value.offsets"), (("", ""), "item = value.duplicate()\n\t\titem.interpolation_mode = 1")], ids=["own", "copy"])
def test_a_resource_that_the_game_goes_on_changing_can_be_saved(bridge, tmp_path, has, setter):
    main = f'[gd_scene format=3]\n[ext_resource type="Script" path="res://main.gd" id="1"]\n{has[0]}[node name="Main" type="Node2D"]\nscript = ExtResource("1")\n{has[1]}'
    code = ("extends Node2D\n@export var go := false\n@export var item: Gradient:\n\tset(value):\n\t\tif value and not value.resource_path.ends_with('.tres'):\n\t\t\titem = value\n\t\t\treturn\n"
            f"\t\t{setter}\nfunc _process(_delta):\n\tif go: item.offsets = PackedFloat32Array([0, 0.5])\n")
    gradient = '[gd_resource type="Gradient" format=3]\n[resource]\noffsets = PackedFloat32Array(0, %s)\n'
    client = bridge(main, main_gd=code, a_tres=gradient % 0.75, b_tres=gradient % 0.25)
    call(client, "step_frames", count=1)
    for name in "ab":
        call(client, "node_set", path="/root/Main", set={"item": f"res://{name}.tres"})
    let_the_game_act(client)
    assert "not_saved" not in call(client, "scene_save") and "0, 0.25)" in (tmp_path / "game/main.tscn").read_text()


def test_a_value_that_was_limited_first_can_be_saved_later(bridge, tmp_path):
    main = '[gd_scene format=3]\n[ext_resource type="Script" path="res://main.gd" id="1"]\n[node name="Main" type="Node2D"]\nscript = ExtResource("1")\n'
    client = bridge(main, main_gd="extends Node2D\n@export var most := 100\n@export var hp := 100:\n\tset(value): hp = mini(value, most)\n")
    call(client, "step_frames", count=1)
    for values in ({"hp": 150}, {"most": 200}, {"hp": 150}):
        call(client, "node_set", path="/root/Main", set=values)
    assert "not_saved" not in call(client, "scene_save") and "hp = 150" in (tmp_path / "game/main.tscn").read_text()


def test_a_property_of_a_resource_is_not_ignored_for_its_name(bridge, tmp_path):
    main = ('[gd_scene format=3]\n[ext_resource type="Script" path="res://main.gd" id="1"]\n[ext_resource type="Script" path="res://stock.gd" id="2"]\n'
            '[sub_resource type="Resource" id="3"]\nscript = ExtResource("2")\n[node name="Main" type="Node2D"]\nscript = ExtResource("1")\nitem = SubResource("3")\n')
    code = ("extends Node2D\n@export var item: Resource:\n\tset(value):\n\t\tif item == null: item = value\n"
            "\t\telif is_node_ready(): item.resource_count = value.resource_count\n")
    stock = '[gd_resource type="Resource" format=3]\n[ext_resource type="Script" path="res://stock.gd" id="1"]\n[resource]\nscript = ExtResource("1")\nresource_count = 7\n'
    client = bridge(main, main_gd=code, stock_gd="extends Resource\n@export var resource_count := 1\n", a_tres=stock)
    call(client, "step_frames", count=1)
    call(client, "node_set", path="/root/Main", set={"item": "res://a.tres"})
    assert refused(client, ".") == ["."]


REFUSES_GD = """extends Node2D
func _get_property_list(): return [{"name": "refused", "type": TYPE_INT, "usage": PROPERTY_USAGE_DEFAULT}]
"""


def test_a_failed_node_set_leaves_nothing_behind(bridge):
    main = '[gd_scene load_steps=2 format=3]\n[ext_resource type="Script" path="res://main.gd" id="1"]\n[node name="Main" type="Node2D"]\nscript = ExtResource("1")\n'
    client = bridge(main, main_gd=REFUSES_GD)
    # The name is known and the value fits, but the node doesn't take it. By then the first property is set.
    answer, is_error, _ = client.call_tool("node_set", {"path": "/root/Main", "set": {"position": [9, 9], "refused": 1}})
    assert is_error and "prior values restored" in str(answer), answer
    assert call(client, "node_inspect", path="/root/Main", include_defaults=True)["properties"]["position"] == [0, 0]


REFERENCES = """[gd_scene load_steps=2 format=3]
[ext_resource type="Script" path="res://main.gd" id="1"]
[node name="Main" type="Node2D" node_paths=PackedStringArray("target", "others")]
script = ExtResource("1")
target = NodePath("A")
others = [NodePath("A")]
[node name="A" type="Node2D" parent="."]
[node name="B" type="Node2D" parent="."]
"""
REFERENCES_GD = """extends Node2D
@export var target: Node
@export var others: Array[Node]
var hp := 1
var aim := "":
\tset(value):
\t\taim = value
\t\tif value == "new": add_child(Node.new())
\t\ttarget = get_child(-1) if value == "new" else get_node(value)
\t\tothers.assign([target])
"""


def test_a_reference_to_a_node_reaches_the_file(bridge, tmp_path):
    client = bridge(REFERENCES, main_gd=REFERENCES_GD)
    call(client, "step_frames", count=1)
    call(client, "node_set", path="/root/Main", set={"aim": "B"})
    assert call(client, "scene_save")["not_saved"] == [".:aim (a scene file doesn't store this value)"]  # But what its setter did.
    main = section(tmp_path / "game/main.tscn", "Main")
    assert 'target = NodePath("B")' in main and '[NodePath("B")]' in main, main
    call(client, "node_set", path="/root/Main", set={"aim": "new"})  # The file can't have that one.
    assert "." in refused(client, ".")


@pytest.mark.parametrize("live", [False, True], ids=["edits", "live"])
def test_a_scene_with_a_reference_to_a_deleted_node_can_be_saved(bridge, tmp_path, live):
    client = bridge(REFERENCES, main_gd=REFERENCES_GD)
    call(client, "step_frames", count=1)
    call(client, "node_delete", path="A")
    call(client, "step_frames", count=1)
    call(client, "scene_save", live=live, force=live)
    file = tmp_path / "game/main.tscn"
    assert 'name="A"' not in file.read_text() and "target" not in section(file, "Main").split("\n", 1)[1], file.read_text()


PACK = """extends SceneTree
func _init():
\tfor i in 50:
\t\tvar main := Node2D.new()
\t\tmain.set_script(load("res://main.gd"))
\t\tvar child := Node2D.new()
\t\tmain.add_child(child)
\t\tmain.target = child
\t\tmain.others.assign([child])
\t\tchild.free()
\t\tassert(PackedScene.new().pack(main) == OK)
\t\tmain.free()
\tprint("PACKED")
\tquit()
"""


def test_packing_a_reference_to_a_freed_node_does_not_end_the_program(tmp_path):
    (tmp_path / "project.godot").write_text("config_version=5\n")
    (tmp_path / "main.gd").write_text(REFERENCES_GD)
    (tmp_path / "pack.gd").write_text(PACK)
    # The pattern fills freed memory with ones. Without it, reading a freed node often goes well by luck.
    run = subprocess.run([str(BINARY), "--headless", "--path", str(tmp_path), "--script", "res://pack.gd"],
                         env=isolated_env(tmp_path) | {"MALLOC_PERTURB_": "255"}, capture_output=True, text=True, errors="replace", timeout=120)
    assert run.returncode == 0 and "PACKED" in run.stdout, (run.returncode, run.stdout[-1500:] + run.stderr[-1500:])


@pytest.mark.parametrize("kind, values", [
    ("Node2D", {"hp": 5}), ("Node2D", {"hp": 5, "position": [1, 2]}), ("Node2D", {"hp": 5, "rotation": 0.1}), ("Node2D", {"global_position": [3, 0], "hp": 5}),
    ("Node3D", {"position": [1, 2, 3], "hp": 5}), ("Node3D", {"hp": 5, "global_position": [1, 2, 3]})])
def test_a_value_that_no_scene_stores_is_named(bridge, tmp_path, kind, values):
    main = f'[gd_scene format=3]\n[ext_resource type="Script" path="res://main.gd" id="1"]\n[node name="Main" type="{kind}"]\nscript = ExtResource("1")\n'
    client = bridge(main, main_gd=f"extends {kind}\nvar hp := 1\n")
    call(client, "step_frames", count=1)
    call(client, "node_set", path="/root/Main", set=values)
    answer = call(client, "scene_save")
    assert [place.split(" ")[0] for place in answer["not_saved"]] == [".:hp"], answer
    assert "hp" not in section(tmp_path / "game/main.tscn", "Main") and "not_saved" not in call(client, "scene_save")
    if len(values) > 1:
        assert re.search("position = Vector2|rotation = 0.1|transform = Transform3D", section(tmp_path / "game/main.tscn", "Main"))
    client = bridge(REFERENCES, main_gd=REFERENCES_GD)
    call(client, "step_frames", count=1)
    call(client, "node_set", path="A", set={"global_position": [3, 0]})
    assert "not_saved" not in call(client, "scene_save")


def test_a_script_taken_off_on_purpose_is_not_called_lost(bridge, tmp_path):
    main = MAIN.replace('[node name="Main"', '[ext_resource type="Script" path="res://lamp.gd" id="3"]\n[node name="Main"').replace('[node name="Old"', LAMP)
    client = bridge(main, **(SCENE | {"lamp_gd": BROKEN_GD.replace("func broken(:\n", "")}))
    call(client, "step_frames", count=1)
    call(client, "node_set", path="Lamp", set={"script": None})
    call(client, "scene_save", live=True)
    assert "script" not in section(tmp_path / "game/main.tscn", "Lamp")


def test_edits_are_still_named_after_a_restore_that_failed(bridge, tmp_path):
    files = SCENE | {"main_gd": on_request("get_tree().reload_current_scene()")}
    main = MAIN + '[node name="Body" type="RigidBody2D" parent="."]\n'
    client = bridge(main, **files)
    call(client, "step_frames", count=3)
    snapshot = call(client, "snapshot_create", label="start")["snapshot_id"]
    # The snapshot says that it has a body which its scene doesn't have.
    state = next((tmp_path / "journal").rglob("*.physics.json"))
    old = state.read_bytes()
    state.write_bytes(old.replace(b'"Body"', b'"Nobody"'))
    assert state.read_bytes() != old
    for file in (tmp_path / "journal").rglob("*"):
        if file.is_file() and (digest := hashlib.sha256(old).hexdigest().encode()) in file.read_bytes():
            file.write_bytes(file.read_bytes().replace(digest, hashlib.sha256(state.read_bytes()).hexdigest().encode()))
    client = bridge(main, **files)
    call(client, "step_frames", count=1)
    call(client, "node_set", path="Own", set={"position": [8, 8]})
    answer, is_error, _ = client.call_tool("snapshot_restore", {"snapshot_id": snapshot})
    assert is_error and "Nobody" in answer["error"], answer
    let_the_game_act(client)
    answer, is_error, _ = client.call_tool("scene_save", {})
    assert is_error and "Own" in answer["error"], answer


def test_edits_that_the_game_threw_away_are_not_reported_as_saved(bridge, tmp_path):
    client = bridge(MAIN, **(SCENE | {"main_gd": on_request("get_tree().reload_current_scene()")}))
    path = tmp_path / "game/main.tscn"
    before = path.read_bytes()
    call(client, "step_frames", count=1)
    call(client, "node_set", path="Own", set={"position": [8, 8]})
    let_the_game_act(client)
    answer, is_error, _ = client.call_tool("scene_save", {})
    assert is_error and "gone" in answer["error"] and "Own" in answer["error"] and path.read_bytes() == before, answer
    call(client, "node_set", path="Own", set={"position": [9, 9]})
    assert "not_saved" not in call(client, "scene_save")
    call(client, "node_set", path="Old", set={"position": [7, 7]})
    let_the_game_act(client)
    call(client, "node_set", path="Own", set={"position": [6, 6]})
    assert any("Old" in lost for lost in call(client, "scene_save")["not_saved"])
    assert "Vector2(6, 6)" in section(path, "Own") and "Vector2(7, 7)" not in path.read_text()


def test_a_save_that_the_disk_cuts_off_leaves_the_old_file(bridge, tmp_path):
    client = bridge(MAIN, **SCENE)
    path = tmp_path / "game/main.tscn"
    call(client, "step_frames", count=1)
    call(client, "node_set", path="Own", set={"position": [8, 8]})
    call(client, "scene_save", path="res://whole.tscn", force=True)
    before, whole = path.read_bytes(), len((tmp_path / "game/whole.tscn").read_bytes())
    for limit in range(0, whole, 20):
        resource.prlimit(client.engine, resource.RLIMIT_FSIZE, (limit, resource.RLIM_INFINITY))
        answer, is_error, _ = client.call_tool("scene_save", {"path": "res://main.tscn", "force": True})
        resource.prlimit(client.engine, resource.RLIMIT_FSIZE, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
        assert is_error and path.read_bytes() == before, (limit, answer, path.read_text())
    assert not list((tmp_path / "game").glob("*.tmp*")) and not list(tmp_path.rglob(".scene_save*"))


@pytest.mark.parametrize("leave", ["get_parent().remove_child(self)", 'reparent(get_node("../Own"))'])
def test_a_created_scene_that_leaves_while_it_is_added_does_not_end_the_game(bridge, tmp_path, leave):
    client = bridge(MAIN.replace('[node name="Sub" parent="." instance=ExtResource("2")]\n', ""),
                    **(SCENE | {"main_gd": MAIN_GD.replace("$Sub.speed = 1.0", "pass").replace("$Sub.position.x += 1", "pass"),
                                "sub_gd": f"extends Node2D\nfunc _ready():\n\tif name == &\"New\": {leave}\n"}))
    call(client, "step_frames", count=1)
    reply, error, _ = client.call_tool("node_create", {"scene_path": "res://sub.tscn", "name": "New"})
    assert error and "while it was added" in reply["error"], reply
    call(client, "node_set", path="Own", set={"position": [8, 8]})
    call(client, "scene_save")
    assert "Vector2(8, 8)" in section(tmp_path / "game/main.tscn", "Own")


def test_a_created_scene_that_replaces_its_own_part_keeps_the_part_of_the_file(bridge, tmp_path):
    sub_gd = 'extends Node2D\n@export var speed := 7.5\nfunc _enter_tree():\n\t$Door.free()\n\tvar door := Node2D.new()\n\tdoor.name = "Door"\n\tadd_child(door)\n'
    client = bridge(MAIN, **(SCENE | {"sub_gd": sub_gd}))
    call(client, "step_frames", count=1)
    call(client, "node_create", scene_path="res://sub.tscn", name="New")
    call(client, "node_set", path="New/Door", set={"position": [8, 8]})
    call(client, "node_set", path="New/Win", set={"position": [3, 4]})
    reply, error, _ = client.call_tool("scene_save", {})
    assert error and "New/Door" in reply["error"], reply
    call(client, "scene_save", force=True)
    saved = (tmp_path / "game/main.tscn").read_text()
    assert "Vector2(3, 4)" in saved and "Vector2(8, 8)" not in saved, saved


def test_a_scene_that_the_game_put_in_place_itself_needs_force(bridge, tmp_path):
    code = MAIN_GD.replace("func _process(_delta):", """func _process(_delta):
\tif go:
\t\tgo = false
\t\tvar other = load("res://own.tscn").instantiate()
\t\tget_tree().root.add_child(other)
\t\tget_tree().current_scene = other
\t\treturn""").replace("func _ready", "@export var go := false\nfunc _ready", 1)
    own = '[gd_scene format=3]\n[node name="Main2" type="Node2D"]\n[node name="Part" type="Node2D" parent="."]\n'
    client = bridge(MAIN, **(SCENE | {"main_gd": code, "own_tscn": own}))
    call(client, "step_frames", count=1)
    call(client, "node_set", path="/root/Main", set={"go": True})
    call(client, "step_frames", count=2)
    call(client, "node_set", path="Part", set={"position": [8, 8]})
    reply, error, _ = client.call_tool("scene_save", {})
    assert error and "scene_load" in reply["error"] and (tmp_path / "game/own.tscn").read_text() == own, reply
    call(client, "scene_save", force=True, path="res://copy.tscn")
    assert "Vector2(8, 8)" in section(tmp_path / "game/copy.tscn", "Part")


def test_restored_edits_still_follow_the_same_nodes(bridge, tmp_path):
    client = bridge(MAIN, **SCENE)
    call(client, "step_frames", count=1)
    call(client, "node_set", path="Old", set={"name": "Renamed"})
    call(client, "node_create", scene_path="res://sub.tscn", name="New")
    snap = call(client, "snapshot_create", label="identity")["snapshot_id"]
    call(client, "node_delete", path="New")
    call(client, "snapshot_restore", snapshot_id=snap)
    call(client, "node_set", path="Renamed", set={"position": [6, 7]})
    call(client, "node_set", path="New/Door", set={"position": [8, 9]})
    call(client, "scene_save")
    call(client, "scene_load", path="res://main.tscn")
    for path, pos in (("Renamed", [6, 7]), ("New/Door", [8, 9])):
        assert call(client, "node_inspect", path=path, include_defaults=True)["properties"]["position"] == pos


def test_every_kind_of_edit_is_saved(bridge, tmp_path):
    client = bridge(MAIN, **SCENE)
    call(client, "step_frames", count=2)
    call(client, "node_create", class_name="Node2D", name="New", parent_path="Own")
    call(client, "node_set", path="Own/New", set={"position": [5, 6], "name": "Newer"})
    call(client, "node_set", path="Own/Newer", set={"rotation": 0.25})
    call(client, "node_create", scene_path="res://sub.tscn", name="Second")
    call(client, "node_set", path="Second", set={"global_position": [70, 80]})
    call(client, "node_set", path="Sub/Door", set={"position": [9, 9]})
    call(client, "node_delete", path="Old")
    call(client, "scene_save")
    saved = (tmp_path / "game/main.tscn").read_text()
    assert "Old" not in saved and "Win" not in saved
    call(client, "scene_load", path="res://main.tscn")
    at = {path: call(client, "node_inspect", path=path, include_defaults=True)["properties"] for path in ("Own/Newer", "Second", "Sub/Door")}
    assert at["Own/Newer"]["position"] == [5, 6] and at["Own/Newer"]["rotation"] == pytest.approx(0.25)
    assert at["Second"]["position"] == [70, 80] and at["Sub/Door"]["position"] == [9, 9]


def test_an_inherited_scene_stays_inherited(bridge, tmp_path):
    child = """[gd_scene format=3]
[ext_resource type="PackedScene" path="res://sub.tscn" id="1"]
[node name="Main" instance=ExtResource("1")]
"""
    client = bridge(child, **SCENE)
    call(client, "step_frames", count=1)
    call(client, "node_set", path="Door", set={"position": [2, 2]})
    call(client, "scene_save")
    saved = (tmp_path / "game/main.tscn").read_text()
    assert "instance=ExtResource" in saved and "Vector2(2, 2)" in saved and "Win" not in saved, saved


def test_a_restored_snapshot_also_takes_back_the_edits(bridge, tmp_path):
    client = bridge(MAIN, **SCENE)
    call(client, "node_set", path="Own", set={"position": [3, 4]})
    snapshot = call(client, "snapshot_create", label="before")["snapshot_id"]
    call(client, "node_set", path="Old", set={"position": [8, 8]})
    call(client, "scene_save")
    assert "Vector2(8, 8)" in (tmp_path / "game/main.tscn").read_text()
    call(client, "snapshot_restore", snapshot_id=snapshot)
    call(client, "scene_save")
    saved = (tmp_path / "game/main.tscn").read_text()
    assert "Vector2(3, 4)" in saved and "Vector2(8, 8)" not in saved
    assert not [word for word in RUNNING_STATE if word in saved], saved


@pytest.mark.parametrize("lossy", [False, True])
def test_a_restore_names_the_state_that_it_does_not_bring_back(bridge, lossy):
    autoload = '[autoload]\nScore="*res://score.gd"\n' if lossy else ""
    project = 'config_version=5\n[application]\nconfig/name="Bridge"\nrun/main_scene="res://main.tscn"\n' + autoload
    script = "extends Node\n@export var kept := 1\n" + ("var hits := 0\n" if lossy else "")
    scene = '[gd_scene format=3]\n[ext_resource type="Script" path="res://main.gd" id="1"]\n[node name="Main" type="Node"]\nscript = ExtResource("1")\n'
    client = bridge(scene, main_gd=script, score_gd="extends Node\nvar total := 0\n", project_godot=project)
    snapshot = call(client, "snapshot_create")["snapshot_id"]
    call(client, "replay_tape", op="bookmark")
    lost = {"autoloads": ["Score"], "autoload_count": 1, "script_variables": [".:hits"], "script_variable_count": 1} if lossy else None
    assert call(client, "snapshot_restore", snapshot_id=snapshot).get("not_restored") == lost
    assert call(client, "replay_tape", op="rewind").get("not_restored") == lost


def test_replay_and_rewind_name_the_pause_and_speed_that_they_leave(bridge):
    script = "extends Node\n@export var go := false\nfunc _process(_delta):\n\tif go:\n\t\tget_tree().paused = true\n\t\tEngine.time_scale = 0.5\n"
    scene = '[gd_scene format=3]\n[ext_resource type="Script" path="res://main.gd" id="1"]\n[node name="Main" type="Node"]\nprocess_mode = 3\nscript = ExtResource("1")\n'
    client = bridge(scene, main_gd=script)
    call(client, "replay_tape", op="record_start")
    call(client, "step_frames", count=2)
    call(client, "replay_tape", op="record_stop")
    call(client, "replay_tape", op="bookmark")
    assert "kept_as_now" not in call(client, "replay_tape", op="rewind")
    assert "kept_as_now" not in call(client, "replay_tape", op="play", from_step=0)
    call(client, "replay_tape", op="play_stop")
    call(client, "node_set", path="/root/Main", set={"go": True})
    call(client, "step_frames", count=1)
    kept = {"paused": True, "time_scale": 0.5}
    assert call(client, "replay_tape", op="rewind").get("kept_as_now") == kept
    assert call(client, "replay_tape", op="play", from_step=0).get("kept_as_now") == kept


def test_an_edit_that_cannot_be_saved_is_named(bridge, tmp_path):
    client = bridge(MAIN, **SCENE)
    call(client, "step_frames", count=1)
    call(client, "node_set", path="Spawned", set={"position": [3, 4]})
    call(client, "node_set", path="Own", set={"position": [6, 7]})
    answer, is_error, _ = client.call_tool("scene_save", {})
    assert is_error and "Spawned" in answer["error"] and (tmp_path / "game/main.tscn").read_text() == MAIN
    assert call(client, "scene_save", force=True)["not_saved"] == ["Spawned"]
    assert "Vector2(6, 7)" in (tmp_path / "game/main.tscn").read_text()


def test_the_running_state_is_saved_on_request(bridge, tmp_path):
    client = bridge(MAIN, **SCENE)
    call(client, "step_frames", count=3)
    call(client, "scene_save", path="res://live.tscn", live=True)
    saved = (tmp_path / "game/live.tscn").read_text()
    assert "hp = 55" in saved and "modulate" in saved


def test_a_part_of_an_instanced_scene_cannot_be_deleted(bridge):
    client = bridge(MAIN, **SCENE)
    call(client, "step_frames", count=1)
    answer, is_error, _ = client.call_tool("node_delete", {"path": "Sub/Door"})
    assert is_error and "res://sub.tscn" in answer["error"]
    call(client, "node_delete", path="Spawned")
    call(client, "node_delete", path="Sub")


# Holders of one picture, most of which no list of node types would name.
TEXTURES_GD = """extends Node2D
var kept: Texture2D = load("res://t.png")
@export var seen := {}
func _ready():
\tvar atlas := AtlasTexture.new()
\tatlas.atlas = kept
\t$Patch.texture = kept
\t$Bar.texture_progress = kept
\t$Decal.texture_albedo = kept
\tvar box := StyleBoxTexture.new()
\tbox.texture = kept
\t$Panel.add_theme_stylebox_override("panel", box)
\tset_meta("atlas", atlas)
\tset_meta("private", ResourceLoader.load("res://t.png", "", ResourceLoader.CACHE_MODE_IGNORE))
func _process(_delta):
\tvar all := {"kept": kept, "patch": $Patch.texture, "bar": $Bar.texture_progress, "decal": $Decal.texture_albedo,
\t\t"box": $Panel.get_theme_stylebox("panel").texture, "atlas": get_meta("atlas").atlas, "private": get_meta("private"),
\t\t"loaded": load("res://t.png")}
\tseen = {}
\tfor holder in all: seen[holder] = "%dx%d %s" % [all[holder].get_width(), all[holder].get_height(), all[holder].resource_path]
"""
TEXTURES = """[gd_scene format=3]
[ext_resource type="Script" path="res://main.gd" id="1"]
[node name="Main" type="Node2D"]
script = ExtResource("1")
[node name="Patch" type="NinePatchRect" parent="."]
[node name="Bar" type="TextureProgressBar" parent="."]
[node name="Decal" type="Decal" parent="."]
[node name="Panel" type="Panel" parent="."]
"""


def png(size: int, *color: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = (b"\0" + bytes(color) * size) * size
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def test_a_reloaded_texture_changes_for_everything_that_uses_it(bridge, tmp_path):
    client = bridge(TEXTURES, imported={"t.png": png(32, 255, 0, 0, 128)}, main_gd=TEXTURES_GD)
    call(client, "step_frames", count=2)
    seen = call(client, "node_inspect", path="/root/Main", include_defaults=True)["properties"]["seen"]
    assert set(seen.values()) == {"32x32 res://t.png"} and len(seen) == 8, seen
    (tmp_path / "game/t.png").write_bytes(png(64, 0, 255, 0, 128))
    assert call(client, "asset_reload", paths=["res://t.png"])["failed"] == []
    call(client, "step_frames", count=1)
    seen = call(client, "node_inspect", path="/root/Main", include_defaults=True)["properties"]["seen"]
    assert set(seen.values()) == {"64x64 res://t.png"}, seen


def glb(*nodes: dict, paint=()) -> bytes:
    """A model with one triangle for each node that has a "size". "children" are numbers of nodes, and node 0 holds the others. "paint" is one material for all."""
    data, meshes, views, accessors = b"", [], [], []
    for node in nodes:
        if size := node.pop("size", None):
            node["mesh"] = len(meshes)
            meshes.append({"primitives": [{"attributes": {"POSITION": len(accessors)}} | ({"material": 0} if paint else {})]})
            views.append({"buffer": 0, "byteOffset": len(data), "byteLength": 36})
            accessors.append({"bufferView": len(views) - 1, "componentType": 5126, "count": 3, "type": "VEC3", "min": [0, 0, 0], "max": [size, size, 0]})
            data += struct.pack("<9f", 0, 0, 0, size, 0, 0, 0, size, 0)
    text = json.dumps({"asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}], "nodes": nodes, "meshes": meshes,
                       "bufferViews": views, "accessors": accessors, "buffers": [{"byteLength": len(data)}]} | ({"materials": [paint]} if paint else {})).encode()
    text += b" " * (-len(text) % 4)
    return struct.pack("<4sII", b"glTF", 2, 28 + len(text) + len(data)) + struct.pack("<I4s", len(text), b"JSON") + text + struct.pack("<I4s", len(data), b"BIN\0") + data


def tank(hull=(0, 0, 0), turret=(0, 1, 0), size=1, more=(), wall=True) -> bytes:
    """Hull and turret, and a wall whose name asks the importer for a collision shape. Without the wall a reload replaces the whole instance."""
    extra = [{"name": "Wall-col", "translation": [0, 0, 5], "size": size}] * wall + [dict(node) for node in more]
    return glb({"name": "Tank", "children": [1, 2] + [3] * wall}, {"name": "Hull", "translation": hull, "size": size},
               {"name": "Turret", "translation": turret, "size": size, "children": list(range(3 + wall, 3 + len(extra)))}, *extra)


MODEL = """[gd_scene format=3]
[ext_resource type="PackedScene" path="res://tank.glb" id="1"]
[ext_resource type="Script" path="res://main.gd" id="2"]
[node name="Main" type="Node3D"]
script = ExtResource("2")
[node name="Tank" parent="." groups=["targets"] instance=ExtResource("1")]
"""
MODEL_GD = """extends Node3D
@export var seen := {}
@export var turn_turret := false
func _process(_delta):
\tif turn_turret: $Tank.find_child("Turret").rotation.y = 0.5
\tseen = {}
\tfor node in $Tank.find_children("*", "Node3D"):
\t\tseen[str($Tank.get_path_to(node))] = [node.position, node.mesh.get_aabb().size.x if node is MeshInstance3D else 0.0, node.owner == $Tank]
"""


def parts(client: FlintwakeMcpClient) -> dict[str, tuple]:
    call(client, "step_frames", count=1)
    seen = call(client, "node_inspect", path="/root/Main", include_defaults=True)["properties"]["seen"]
    return {path.split("/")[-1]: (tuple(place), size, owned) for path, (place, size, owned) in seen.items()}


def test_a_replaced_model_can_still_move_after_the_game_adds_a_group(bridge, tmp_path):
    def model(x):
        return glb({"name": "Tank", "children": [1]}, {"name": "Hull", "translation": [x, 0, 0], "size": 1})

    script = MODEL_GD.replace("func _process", "@export var mark := false\nfunc _process") + """
\tif mark: $Tank.add_to_group("targets")
"""
    client = bridge(MODEL.replace(' groups=["targets"]', ""), imported={"tank.glb": model(0)}, main_gd=script)
    assert parts(client)["Hull"][0] == (0, 0, 0)
    for x in (7, 9):
        if x == 9:
            call(client, "node_set", path="/root/Main", set={"mark": True})
            call(client, "step_frames", count=1)
            call(client, "node_set", path="/root/Main", set={"mark": False})
        (tmp_path / "game/tank.glb").write_bytes(model(x))
        reply = call(client, "asset_reload", paths=["res://tank.glb"])
        assert not reply["failed"] and "not_applied" not in reply, reply
        assert parts(client)["Hull"][0] == (x, 0, 0)


def test_a_reloaded_model_brings_new_and_moved_parts_to_an_instance_with_its_own_settings(bridge, tmp_path):
    client = bridge(MODEL, imported={"tank.glb": tank()}, main_gd=MODEL_GD)
    before = parts(client)
    assert before["Hull"] == ((0, 0, 0), 1, True) and "Wall" in before and "Wall-col" not in before, before

    def reload(**changes) -> dict:
        (tmp_path / "game/tank.glb").write_bytes(tank(**changes))
        answer = call(client, "asset_reload", paths=["res://tank.glb"])
        assert answer["failed"] == [] and answer["reloaded"] == ["res://tank.glb"], answer
        return answer

    # An unchanged file changes nothing, and there is nothing to say about it.
    assert "not_applied" not in reload() and parts(client) == before
    antenna = {"name": "Antenna", "translation": [0, 0.5, 0], "size": 3}
    assert "not_applied" not in reload(hull=(7, 0, 0), size=2, more=[antenna])
    now = parts(client)
    assert now["Hull"] == ((7, 0, 0), 2, True) and now["Turret"] == ((0, 1, 0), 2, True) and now["Antenna"] == ((0, 0.5, 0), 3, True), now
    assert now.keys() == before.keys() | {"Antenna"}, now

    # The game turns the turret, so a new place in the file must not undo that. The answer has to say so.
    call(client, "node_set", path="/root/Main", set={"turn_turret": True})
    call(client, "step_frames", count=1)
    answer = reload(hull=(9, 0, 0), turret=(0, 4, 0), more=[antenna])
    now = parts(client)
    assert now["Hull"][0] == (9, 0, 0) and now["Turret"][0] == (0, 1, 0) and now.keys() == before.keys() | {"Antenna"}, now
    assert [entry["node"].split("/")[-1] for entry in answer["not_applied"]] == ["Turret"] and "moved it too" in answer["not_applied"][0]["reason"], answer
    answer = reload(hull=(9, 0, 0), turret=(0, 4, 0), more=[antenna, {"name": "Shield-col", "size": 1}])
    assert "importer" in answer["not_applied"][0]["reason"] and answer["not_applied_count"] == 1, answer


@pytest.mark.parametrize("wall", [False, True])
@pytest.mark.parametrize("edit_first", [False, True])
def test_edits_after_a_model_reload_reach_the_file_unless_only_the_new_model_has_the_part(bridge, tmp_path, wall, edit_first):
    client = bridge(MODEL.replace(' groups=["targets"]', ""), imported={"tank.glb": tank(wall=wall)}, main_gd=MODEL_GD)
    call(client, "step_frames", count=1)
    if edit_first:
        call(client, "node_set", path="/root/Main", set={"turn_turret": False})
    (tmp_path / "game/tank.glb").write_bytes(tank(size=2, more=[{"name": "Antenna", "translation": [0, 0.5, 0], "size": 3}], wall=wall))
    assert call(client, "asset_reload", paths=["res://tank.glb"])["failed"] == []
    call(client, "step_frames", count=1)
    edits = {"Tank": [1, 0, 0], "Tank/Tank/Hull": [2, 0, 0]}
    for path, position in (edits | {"Tank/Tank/Turret/Antenna": [3, 0, 0]}).items():
        call(client, "node_set", path=path, set={"position": position})
    reply, error, _ = client.call_tool("scene_save", {})
    assert error and "Antenna" in reply["error"] and "import" in reply["error"], reply
    assert call(client, "scene_save", force=True)["not_saved"] == ["Tank/Tank/Turret/Antenna"]
    call(client, "scene_load", path="res://main.tscn")
    for path, position in edits.items():
        assert call(client, "node_inspect", path=path, include_defaults=True)["properties"]["position"] == position


def test_a_reload_names_what_it_leaves_as_it_was_imported(bridge, tmp_path):
    script = MODEL_GD.replace("_delta):", "_delta):\n\tif has_node('Tank/Tank/Hull') and go: $Tank/Tank/Hull.reparent(self)").replace("func _process", "@export var go := false\nfunc _process")
    client = bridge(MODEL, imported={"tank.glb": tank()}, main_gd=script)
    call(client, "step_frames", count=1)
    (tmp_path / "game/tank.glb").write_bytes(tank(size=2))
    answer = call(client, "asset_reload", paths=["res://tank.glb"])
    assert answer["kept_from_import"] == [{"path": "res://tank.glb", "node": "Tank", "parts": ["collision shapes"]}] and "not_applied" not in answer, answer
    # What the scene put into the model isn't from its file.
    own = '[node name="Own" type="StaticBody3D" parent="Tank"]\n'
    client = bridge(MODEL + own, imported={"tank.glb": tank(wall=False)}, main_gd=script)
    call(client, "step_frames", count=1)
    (tmp_path / "game/tank.glb").write_bytes(tank(size=2, wall=False))
    assert "kept_from_import" not in call(client, "asset_reload", paths=["res://tank.glb"])
    client = bridge(MODEL, imported={"tank.glb": tank()}, main_gd=script)
    call(client, "step_frames", count=1)
    let_the_game_act(client)  # Takes the hull out of the model. Then the file calls it something else.
    (tmp_path / "game/tank.glb").write_bytes(tank(size=3).replace(b'"Hull"', b'"Body"'))
    answer = call(client, "asset_reload", paths=["res://tank.glb"])
    assert [entry["node"] for entry in answer["not_applied"] if "no mesh there" in entry["reason"]] == ["Hull"], answer


@pytest.mark.parametrize("instanced", [False, True])
def test_a_reload_of_an_inherited_scene_names_what_it_leaves_as_it_was_imported(bridge, tmp_path, instanced):
    inherited = '[gd_scene format=3]\n[ext_resource type="PackedScene" path="res://tank.glb" id="1"]\n[node name="Car" instance=ExtResource("1")]\n'
    outer = '[gd_scene format=3]\n[ext_resource type="PackedScene" path="res://car.tscn" id="1"]\n[node name="Main" type="Node3D"]\n[node name="Car" parent="." instance=ExtResource("1")]\n'
    main = outer if instanced else inherited
    client = bridge(main, imported={"tank.glb": tank()}, car_tscn=inherited) if instanced else bridge(main, imported={"tank.glb": tank()})
    call(client, "step_frames", count=1)
    (tmp_path / "game/tank.glb").write_bytes(tank(size=2))
    answer = call(client, "asset_reload", paths=["res://tank.glb"])
    assert answer["reloaded"] == ["res://tank.glb"] and answer["updated_nodes"] >= 2, answer
    assert answer.get("kept_from_import") == [{"path": "res://tank.glb", "node": "Car", "parts": ["collision shapes", "node places", "node list"]}], answer


def test_a_model_that_the_import_scales_is_not_reloaded_in_the_wrong_size(bridge, tmp_path):
    for start in range(2):  # The first one only makes the import settings.
        client = bridge(MODEL.replace(' groups=["targets"]', ""), imported={"tank.glb": tank(wall=False)}, main_gd=MODEL_GD)
        settings = tmp_path / "game/tank.glb.import"
        settings.write_text(settings.read_text().replace("nodes/root_scale=1.0", "nodes/root_scale=0.5"))
    before = parts(client)
    assert before["Hull"][1] == 0.5, before
    answer = call(client, "asset_reload", paths=["res://tank.glb"])
    assert "scales" in answer["failed"][0]["error"] and parts(client) == before, answer


@pytest.mark.parametrize("change", ["material", "script", "node"])
def test_a_model_that_the_import_changes_is_not_reloaded_without_that(bridge, tmp_path, change):
    model = glb({"name": "Tank", "children": [1, 2]}, {"name": "Hull", "size": 1}, {"name": "Turret", "size": 1}, paint={"name": "Paint", "pbrMetallicRoughness": {"baseColorFactor": [1, 0, 0, 1]}})
    new = {"material": '_subresources={"materials": {"Paint": {"use_external/enabled": true, "use_external/path": "res://a.tres"}}}', "script": 'import_script/path="res://after.gd"',
           "node": '_subresources={"nodes": {"PATH:Tank/Turret": {"import/skip_import": true}}}'}[change]
    look = MODEL_GD.replace("func _process", "@export var color := Color()\nfunc _process") + "\tcolor = $Tank.find_child('Hull').mesh.surface_get_material(0).albedo_color\n"
    for start in range(2):  # The first one only makes the import settings.
        client = bridge(MODEL.replace(' groups=["targets"]', ""), imported={"tank.glb": model}, main_gd=look,
                        a_tres='[gd_resource type="StandardMaterial3D" format=3]\n[resource]\nalbedo_color = Color(0, 0, 1, 1)\n',
                        after_gd="@tool\nextends EditorScenePostImport\nfunc _post_import(scene):\n\tscene.find_child('Hull').position.x = 7\n\treturn scene\n")
        settings = tmp_path / "game/tank.glb.import"
        settings.write_text(settings.read_text().replace({"script": 'import_script/path=""'}.get(change, "_subresources={}"), new))

    def seen():
        now = parts(client)
        return "Turret" in now, now["Hull"][0][0], call(client, "node_inspect", path="/root/Main", include_defaults=True)["properties"]["color"][:3]

    before = {"material": (True, 0, [0, 0, 1]), "script": (True, 7, [1, 0, 0]), "node": (False, 0, [1, 0, 0])}[change]
    assert seen() == before
    answer = call(client, "asset_reload", paths=["res://tank.glb"])
    assert {"material": "Paint", "script": "after.gd", "node": "Turret"}[change] in answer["failed"][0]["error"] and seen() == before, answer


def test_a_model_of_which_the_import_scales_only_the_root_is_reloaded(bridge, tmp_path):
    for start in range(2):  # The first one only makes the import settings.
        client = bridge(MODEL.replace(' groups=["targets"]', ""), imported={"tank.glb": tank(wall=False)}, main_gd=MODEL_GD)
        settings = tmp_path / "game/tank.glb.import"
        text = settings.read_text().replace("nodes/root_scale=1.0", "nodes/root_scale=0.5").replace("nodes/apply_root_scale=true", "nodes/apply_root_scale=false")
        assert "root_scale=0.5" in text and "apply_root_scale=false" in text
        settings.write_text(text)

    def root_scale():
        return call(client, "node_inspect", path="Tank", include_defaults=True)["properties"]["scale"]

    assert parts(client)["Hull"][1] == 1 and root_scale() == [0.5, 0.5, 0.5]
    (tmp_path / "game/tank.glb").write_bytes(tank(size=2, wall=False))
    answer = call(client, "asset_reload", paths=["res://tank.glb"])
    assert not answer["failed"] and parts(client)["Hull"][1] == 2 and root_scale() == [0.5, 0.5, 0.5], answer


@pytest.mark.parametrize("group", [False, True])
def test_a_reload_keeps_navigation_and_names_it(bridge, tmp_path, group):
    floor = {"name": "Floor-navmesh", "size": 4}
    client = bridge(MODEL if group else MODEL.replace(' groups=["targets"]', ""), imported={"tank.glb": tank(wall=False, more=[floor])}, main_gd=MODEL_GD)
    before = parts(client)
    assert "Floor" in before and "Floor-navmesh" not in before, before
    (tmp_path / "game/tank.glb").write_bytes(tank(size=2, wall=False, more=[floor]))
    answer = call(client, "asset_reload", paths=["res://tank.glb"])
    now = parts(client)
    assert answer["kept_from_import"][0]["parts"] == ["navigation meshes"] and now.keys() == before.keys() and now["Hull"][1] == 2, (answer, now)


def test_a_part_that_the_game_took_out_of_a_model_is_not_mixed_up_with_the_reloaded_one(bridge, tmp_path):
    script = MODEL_GD.replace("func _process(_delta):", "@export var go := false\nfunc _process(_delta):\n\tif go:\n\t\tgo = false\n\t\t$Tank/Tank/Hull.reparent(self)")
    client = bridge(MODEL.replace(' groups=["targets"]', ""), imported={"tank.glb": tank(wall=False)}, main_gd=script)
    call(client, "step_frames", count=1)
    let_the_game_act(client)
    (tmp_path / "game/tank.glb").write_bytes(tank(size=2, wall=False))
    call(client, "asset_reload", paths=["res://tank.glb"])
    call(client, "step_frames", count=1)
    call(client, "node_set", path="Tank/Tank/Hull", set={"position": [2, 0, 0]})
    call(client, "node_set", path="Hull", set={"position": [5, 0, 0]})
    assert refused(client, "Hull") == ["Hull"]
    call(client, "scene_load", path="res://main.tscn")
    assert call(client, "node_inspect", path="Tank/Tank/Hull", include_defaults=True)["properties"]["position"] == [2, 0, 0]


def test_a_file_that_nothing_in_the_scene_uses_is_not_called_reloaded(bridge, tmp_path):
    files = {"spare.png": png(8, 255, 0, 0, 255), "enemy.glb": glb({"name": "Enemy", "size": 1}), "tank.glb": tank(wall=False)}
    script = MODEL_GD.replace("@export var seen", "var enemy := preload(\"res://enemy.glb\")\n@export var seen")
    client = bridge(MODEL, imported=files, main_gd=script, spare_gdshader="shader_type canvas_item;\n", spare_gdshaderinc="// Nothing includes this.\n")
    call(client, "step_frames", count=1)
    spare = ["res://spare.gdshader", "res://spare.gdshaderinc", "res://spare.png", "res://enemy.glb"]
    answer = call(client, "asset_reload", paths=spare)
    assert answer["reloaded"] == [] and answer["failed"] == [] and not answer["mutated"], answer
    assert [entry["path"] for entry in answer["unused"]] == spare and all(entry["reason"] for entry in answer["unused"]), answer
    (tmp_path / "game/tank.glb").write_bytes(tank(size=2, wall=False))
    answer = call(client, "asset_reload", paths=["res://spare.png", "res://tank.glb"])
    assert answer["reloaded"] == ["res://tank.glb"] and [entry["path"] for entry in answer["unused"]] == ["res://spare.png"], answer
    assert "unused" not in call(client, "asset_reload", paths=["res://tank.glb"])


LISTS = """[gd_scene format=3]
[sub_resource type="GDScript" id="1"]
script/source = "extends Node
@export var long := range(300)
@export var short := [1, 2, 3]
@export var nested := {\\"list\\": range(300)}
@export var bytes := PackedByteArray()
func _ready(): bytes.resize(5000000); bytes.fill(255)
"
[node name="Main" type="Node"]
script = SubResource("1")
"""


def test_writing_a_shortened_list_back_does_not_delete_the_rest(bridge):
    client = bridge(LISTS.replace("bytes.resize(5000000); ", ""))
    seen = call(client, "node_inspect", path="/root/Main")
    assert sorted(seen["cut_to_128_entries"]) == ["long", "nested"]
    for name in ("long", "nested"):
        answer, is_error, _ = client.call_tool("node_set", {"path": "/root/Main", "set": {name: seen["properties"][name]}})
        assert is_error and "delete the others" in answer["error"], answer
    call(client, "node_set", path="/root/Main", set={"long": []})
    call(client, "node_set", path="/root/Main", set={"long": seen["properties"]["long"], "short": [1]})
    assert "long" not in call(client, "node_inspect", path="/root/Main")["cut_to_128_entries"]


def test_an_answer_that_is_too_large_gives_an_error(bridge):
    client = bridge(LISTS)
    with pytest.raises(Exception, match="too large"):
        client.call_tool("node_inspect", {"path": "/root/Main"})
    assert call(client, "scene_info")


def test_a_client_that_only_stops_sending_still_gets_its_answers(bridge, tmp_path):
    bridge(BODIES)
    calls = [("initialize", {}), ("tools/call", {"name": "step_frames", "arguments": {"count": 200}}), ("tools/call", {"name": "scene_info", "arguments": {}})]
    with socket.socket(socket.AF_UNIX) as raw:
        raw.settimeout(30)
        raw.connect(str(tmp_path / "s"))
        raw.sendall(b"".join(json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": p}).encode() + b"\n" for i, (m, p) in enumerate(calls)))
        raw.shutdown(socket.SHUT_WR)
        answers = [json.loads(line) for line in raw.makefile("rb")]
    assert sorted(a["id"] for a in answers) == [0, 1, 2] and all("result" in a for a in answers)


def test_a_full_disk_does_not_hide_a_later_snapshot(bridge, tmp_path):
    client = bridge(BODIES)
    call(client, "snapshot_create", label="first")
    journal = next(tmp_path.rglob("journal.jsonl"))
    resource.prlimit(client.engine, resource.RLIMIT_FSIZE, (journal.stat().st_size + 25, resource.RLIM_INFINITY))
    created = call(client, "node_create", class_name="Node3D", name="Unlogged")
    resource.prlimit(client.engine, resource.RLIMIT_FSIZE, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
    call(client, "snapshot_create", label="after")
    client.close()
    assert [s["label"] for s in call(bridge(BODIES), "snapshot_list")["snapshots"]] == ["first", "after"]
    assert "journal_error" in created


CONTAINERS_GD = """extends Node
@export var counts := [1, 2]
@export var waves := []
@export var table := {1: Vector2(3, 4), 2: Vector2(0, 0)}
@export var tree := {"cells": [1, 2], "spots": [Vector2i(1, 1)]}
@export var rows := [{"at": Vector2i(1, 1), "hp": 5}]
@export var mixed := [Vector2(1, 1), 2.5]
@export var ramps: Array = [load("res://a.tres")]
@export var same := [Rect2(1, 2, 3, 4), &"tag", 7]
@export var twice := {1: "a", "1": "b"}
@export var hp := 1.5
@export var title := "old"
@export var at := Vector3.ZERO
"""


@pytest.fixture
def containers(bridge):
    main = '[gd_scene format=3]\n[ext_resource type="Script" path="res://main.gd" id="1"]\n[node name="Main" type="Node"]\nscript = ExtResource("1")\n'
    ramp = '[gd_resource type="Gradient" format=3]\n[resource]\n'
    return bridge(main, main_gd=CONTAINERS_GD, a_tres=ramp, b_tres=ramp)


def shown(client: FlintwakeMcpClient) -> dict:
    return call(client, "node_inspect", path="/root/Main", include_defaults=True)["properties"]


def saved_after(client: FlintwakeMcpClient, tmp_path, **values) -> str:
    call(client, "node_set", path="/root/Main", set=values)
    call(client, "scene_save")
    return (tmp_path / "game/main.tscn").read_text()


def test_a_list_keeps_whole_numbers_and_vectors(containers, tmp_path):
    saved = saved_after(containers, tmp_path, counts=[3, 4, 5], waves=[8, 9], mixed=[[3, 3], 4, 5])
    for line in ("counts = [3, 4, 5]", "waves = [8, 9]", "mixed = [Vector2(3, 3), 4.0, 5.0]"):
        assert line in saved, (line, saved)


def test_an_object_keeps_whole_number_keys_and_vector_values(containers, tmp_path):
    saved = saved_after(containers, tmp_path, table={"1": [5, 6], "2": [1, 1], "3": [7, 8]})
    assert "1: Vector2(5, 6),\n2: Vector2(1, 1),\n3: Vector2(7, 8)\n" in saved, saved


def test_lists_and_objects_in_each_other_keep_their_types(containers, tmp_path):
    saved = saved_after(containers, tmp_path, tree={"cells": [3, 4, 5], "spots": [[2, 2], [3, 3]]}, rows=[{"at": [2, 2], "hp": 6}, {"at": [3, 3], "hp": 7}])
    for line in ('"cells": [3, 4, 5]', '"spots": [Vector2i(2, 2), Vector2i(3, 3)]', '"at": Vector2i(2, 2),\n"hp": 6\n}, {\n"at": Vector2i(3, 3),\n"hp": 7\n'):
        assert line in saved, (line, saved)


def test_what_is_sent_back_as_shown_and_resources_stay_what_they_were(containers, tmp_path):
    seen = shown(containers)["same"]
    saved = saved_after(containers, tmp_path, same=seen[:2] + [8], ramps=["res://a.tres", "res://b.tres"])
    assert 'same = [Rect2(1, 2, 3, 4), &"tag", 8]' in saved, saved
    assert re.search(r'ramps = \[ExtResource\("\w+"\), ExtResource\("\w+"\)\]', saved), saved


DEEP = [1]
for _ in range(80):
    DEEP = [DEEP]


@pytest.mark.parametrize("name, value, named", [
    ("counts", [5, 1.5], "counts[1]"),
    ("counts", [2**60], "counts[0]"),
    ("tree", {"cells": [7, 1.5]}, "tree['cells'][1]"),
    ("table", {"one": [0, 0]}, "table['one']"),
    ("table", {"1": [0, 0], "01": [0, 0]}, "table['01']"),
    ("twice", {"1": "c"}, "two keys read the same"),
    ("waves", DEEP, "nested too deeply"),
], ids=["fraction", "too-large", "in-a-list-in-an-object", "key", "two-keys-sent", "two-keys-there", "too-deep"])
def test_a_value_that_would_be_changed_is_refused(containers, name, value, named):
    before = shown(containers)
    answer, is_error, _ = containers.call_tool("node_set", {"path": "/root/Main", "set": {"hp": 7, name: value}})
    assert is_error and named in answer["error"], answer
    assert shown(containers) == before


def test_a_number_a_text_and_a_vector_are_set_as_before(containers, tmp_path):
    saved = saved_after(containers, tmp_path, hp=4, title="new", at=[1, 2, 3])
    for line in ("hp = 4.0", 'title = "new"', "at = Vector3(1, 2, 3)"):
        assert line in saved, (line, saved)
