"""Reading buffers back from the graphics card.

Needs Vulkan, a software driver is enough. See test_camera_cut.py for how to pick the card or test another build.
"""
from __future__ import annotations

import json
import subprocess

from csharp_project import BINARY, isolated_env
from test_camera_cut import PROJECT

READ_GD = """
extends SceneTree
func _initialize() -> void:
\tvar device := RenderingServer.create_local_rendering_device()
\tvar data := PackedByteArray(range(64))
\tvar buffer := device.storage_buffer_create(data.size(), data)
\tvar found := []
\tfor part in [[0, 0], [16, 0], [16, 8], [64, 0], [65, 0]]:
\t\tfound.append(Array(device.buffer_get_data(buffer, part[0], part[1])))
\tdevice.free_rid(buffer)
\tdevice.free()
\tprint("FOUND ", JSON.stringify(found))
\tquit()
"""


def test_a_buffer_is_read_from_an_offset_to_its_end(tmp_path):
    game = tmp_path / "game"
    game.mkdir()
    (game / "project.godot").write_text(PROJECT)
    (game / "main.gd").write_text(READ_GD)
    done = subprocess.run([str(BINARY), "--display-driver", "offscreen", "--audio-driver", "Dummy", "--path", str(game), "-s", "main.gd"],
                          env=isolated_env(tmp_path), capture_output=True, text=True, errors="replace", timeout=120)
    said = done.stdout + done.stderr
    assert "FOUND " in said, said[-3000:]
    everything = list(range(64))
    assert json.loads(said.split("FOUND ")[1].splitlines()[0]) == [everything, everything[16:], everything[16:24], [], []], said[-3000:]
    assert said.count("Offset is larger than the buffer") == 1, said[-3000:]
