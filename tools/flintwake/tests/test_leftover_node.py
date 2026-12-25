"""A node that is never freed must not crash the game while it closes, also when it has a material of its own.

The renderer hears that the material goes, at a moment when the renderer itself is gone. Needs Vulkan, a software driver is enough.
"""
from __future__ import annotations

import subprocess

import pytest
from csharp_project import BINARY, isolated_env

MAIN_GD = """extends SceneTree
func _initialize() -> void:
	root.add_child(Camera3D.new())
	var forgotten := MeshInstance3D.new()  # Never in the tree and never freed.
	forgotten.mesh = BoxMesh.new()
	forgotten.material_override = StandardMaterial3D.new()
	for i in 5:
		await process_frame
	quit()
"""


@pytest.mark.parametrize("renderer", ["forward_plus", "mobile"])
def test_a_forgotten_node_does_not_crash_the_exit(tmp_path, renderer):
    (tmp_path / "project.godot").write_text("config_version=5\n")
    (tmp_path / "main.gd").write_text(MAIN_GD)
    run = subprocess.run(
        ["bash", "-c", 'ulimit -c 0; exec "$0" "$@"', str(BINARY), "--display-driver", "offscreen", "--rendering-method", renderer, "--audio-driver", "Dummy",
         "--resolution", "160x90", "--path", str(tmp_path), "--script", "main.gd"],
        env=isolated_env(tmp_path), capture_output=True, text=True, timeout=120,
    )
    assert run.returncode == 0, run.stdout[-1500:] + run.stderr[-3000:]
