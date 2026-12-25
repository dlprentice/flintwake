"""Freeing a streamed texture, or quitting, while other textures are still being reloaded must not freeze the game.

Runs headless. Set FLINTWAKE_TEST_BINARY to test another build.
"""
from __future__ import annotations

import os
import pathlib
import struct
import subprocess
import zlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]
BINARY = pathlib.Path(os.environ.get("FLINTWAKE_TEST_BINARY", ROOT / "bin/godot.linuxbsd.editor.x86_64.llvm.mono"))
COUNT = 6

MAIN_GD = """
extends SceneTree
# Loads every texture at low quality, asks for full quality, then does what the argument says while the reloads run.
var tex := []

func _initialize():
    var mode: String = OS.get_cmdline_user_args()[0]
    for i in COUNT:
        tex.append(load("res://tex%d.png" % i))
    print("CLASS ", tex[0].get_class())
    var streaming = Engine.get_singleton("TextureStreaming")
    if mode == "free-idle":
        tex[0].min_lod_override = 4 # Keeps this one at low quality, so it's never reloaded.
    for i in 3:
        await process_frame
    streaming.flush_texture_streaming()
    await streaming.flush_completed
    print("LOW ", streaming.get_memory_budget_bytes_used())
    streaming.max_lod_override = 0
    streaming.flush_texture_streaming()
    if mode == "wait":
        await streaming.flush_completed
        streaming.flush_texture_streaming()
        await streaming.flush_completed
        print("HIGH ", streaming.get_memory_budget_bytes_used())
    elif mode != "quit":
        tex[0] = null
        tex.clear()
        for i in 5:
            await process_frame
    print("DONE")
    quit()
""".replace("    ", "\t").replace("COUNT", str(COUNT))
IMPORT = """[remap]
importer="streamed_texture_2d"
type="StreamedTexture2D"
[deps]
source_file="res://NAME"
[params]
compress/mode=0
mipmaps/generate=true
mipmaps/limit=-1
detect_3d/compress_to=0
"""


def _png(size: int, seed: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    row = b"\0" + bytes((x * (seed + 1)) & 255 for x in range(size) for _ in range(3))
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(row * size, 1)) + chunk(b"IEND", b"")


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    work = tmp_path_factory.mktemp("texture_streaming")
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        env[var] = str(work / var.lower())
    game = work / "game"
    game.mkdir()
    (game / "project.godot").write_text(
        'config_version=5\n[application]\nconfig/name="Streaming"\nrun/flush_stdout_on_print=true\n'
        "[rendering]\ntextures/streaming/enabled=true\n"
    )
    (game / "main.gd").write_text(MAIN_GD)
    for i in range(COUNT):
        (game / f"tex{i}.png").write_bytes(_png(2048, i))
        (game / f"tex{i}.png.import").write_text(IMPORT.replace("NAME", f"tex{i}.png"))

    def engine(*args: str) -> str:
        command = [str(BINARY), "--headless", "--path", str(game), *args]
        try:
            done = subprocess.run(command, env=env, capture_output=True, text=True, errors="replace", timeout=60)
        except subprocess.TimeoutExpired as frozen:
            pytest.fail(f"frozen for 60 s: {args}\n{(frozen.stdout or b'').decode(errors='replace')}")
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout

    def play(mode: str) -> str:
        log = engine("--script", "main.gd", "--", mode)
        assert "CLASS StreamedTexture2D" in log, log
        return log

    engine("--import")
    return play


def test_reloads_reach_full_quality(run):
    log = run("wait")
    low, high = (int(line.split()[1]) for line in log.splitlines() if line.startswith(("LOW", "HIGH")))
    assert high > low * 4, log


@pytest.mark.parametrize("mode", ["free", "free-idle", "quit"])
def test_no_freeze_while_reloads_are_running(run, mode):
    # The freeze depends on timing, so one lucky run proves nothing.
    for _ in range(5):
        assert "DONE" in run(mode)
