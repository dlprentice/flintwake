"""Ogg Vorbis music must go on after a damaged packet.

Needs ffmpeg to make the sound, but no graphics card. See test_camera_cut.py for how to test another build.
"""
from __future__ import annotations

import shutil
import subprocess

import pytest
from csharp_project import BINARY, isolated_env

MAIN_GD = """
extends SceneTree
func _initialize() -> void:
\tvar music := AudioStreamOggVorbis.load_from_file("res://tone.ogg")
\tmusic.loop = OS.get_cmdline_user_args()[0] == "loop"
\tvar pages: Array = music.packet_sequence.packet_data
\tvar all: Array[Vector2i] = []
\tfor page in pages.size():
\t\tfor packet in pages[page].size():
\t\t\tall.append(Vector2i(page, packet))
\tvar damaged: Array = {"middle": [all.size() / 2], "last": [all.size() - 1], "first": [3], "every": range(3, all.size())}[OS.get_cmdline_user_args()[1]]
\tfor i in damaged: # The first three hold the header.
\t\tpages[all[i].x][all[i].y] = PackedByteArray()
\tmusic.packet_sequence.packet_data = pages
\tvar playback := music.instantiate_playback()
\tplayback.start()
\tvar loud := [] # One value for each tenth of a second.
\tfor i in 45: # The tone is 2 s long.
\t\tvar peak := 0.0
\t\tfor frame in playback.mix_audio(1.0, int(AudioServer.get_mix_rate() / 10)):
\t\t\tpeak = maxf(peak, absf(frame.x))
\t\tloud.append(int(peak > 0.05))
\tprint("LOUD ", "".join(loud), " ", playback.is_playing())
\tquit()
"""


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.parametrize("mode, damaged, tenths, playing", [
    ("loop", "middle", 45, "true"), ("loop", "first", 45, "true"), ("loop", "last", 45, "true"), ("once", "middle", 19, "false"), ("loop", "every", 0, "false")])
def test_music_goes_on_after_a_damaged_packet(tmp_path, mode, damaged, tenths, playing):
    game = tmp_path / "game"
    game.mkdir()
    (game / "project.godot").write_text('config_version=5\n[application]\nconfig/name="VorbisTest"\n')
    (game / "main.gd").write_text(MAIN_GD)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=2", "-c:a", "libvorbis", str(game / "tone.ogg")], check=True)
    done = subprocess.run([str(BINARY), "--headless", "--path", str(game), "-s", "main.gd", "--", mode, damaged],
                          env=isolated_env(tmp_path), capture_output=True, text=True, errors="replace", timeout=120)
    said = done.stdout + done.stderr
    assert "LOUD " in said, said[-3000:]
    loud, still = said.split("LOUD ")[1].split()[:2]
    assert loud.count("1") >= tenths and still == playing, said[-3000:]
