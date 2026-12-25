"""review.py: does it measure what is wrong with a film, hide its own faults well, and tell a reviewer who saw them from one who didn't?

Needs ffmpeg, numpy and Pillow, but neither a graphics card nor a model: the reviewer here is a small script.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

TOOL = pathlib.Path(__file__).resolve().parents[1] / "review.py"
np = pytest.importorskip("numpy")
Image = pytest.importorskip("PIL.Image")
pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
W, H, FPS, COUNT, RATE = 320, 180, 30, 120, 48000


def film(path: pathlib.Path, flash_every: int = 0, sound: bool = True) -> pathlib.Path:
    """Four seconds of a moving square. Pictures 40 to 44 repeat, 70 is black, and the tone has a gap from 1.0 to 1.5 s."""
    frames = []
    for i in range(COUNT):
        shown = 40 if 40 <= i <= 44 else i
        frame = np.full((H, W, 3), 60, np.uint8)
        frame[:, :, 2] = np.linspace(20, 120, W).astype(np.uint8)
        frame[60:120, 10 + shown * 2:50 + shown * 2] = (220, 180, 40)
        if flash_every and i % flash_every == 0:
            frame[:] = 240
        if i == 70:
            frame[:] = 0
        frames.append(frame)
    t = np.arange(COUNT * RATE // FPS) / RATE
    tone = 0.3 * np.sin(2 * np.pi * 440 * t)
    tone[(t >= 1.0) & (t < 1.5)] = 0
    np.stack([tone, tone], 1).astype("<f4").tofile(path.with_suffix(".f32"))
    words = ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-"]
    if sound:
        words += ["-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i", str(path.with_suffix(".f32")), "-c:a", "flac"]
    subprocess.run([*words, "-c:v", "libx264rgb", "-qp", "0", str(path)], input=b"".join(f.tobytes() for f in frames), check=True)
    return path


def review(*words, agy: pathlib.Path | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, **({"AGY": str(agy)} if agy else {})}
    return subprocess.run([sys.executable, "-B", str(TOOL), *map(str, words)], capture_output=True, text=True, timeout=170, env=env)


@pytest.fixture
def prepared(tmp_path):
    source = film(tmp_path / "film.mkv")
    done = review("prepare", source, tmp_path / "out", "--seconds", 4, "--seed", 3)
    assert done.returncode == 0, done.stderr
    return tmp_path / "out"


def test_the_facts_name_what_is_wrong_with_the_film(prepared):
    facts = json.loads((prepared / "facts.json").read_text())
    assert facts["repeated_pictures"] == [[41, 44]]
    assert facts["black_pictures"] == [[70, 70]]
    assert facts["part_of_the_picture_that_flashes"] < 0.1
    gap = facts["sound"]["silent_from_to_s"]
    assert len(gap) == 1 and abs(gap[0][0] - 1.0) < 0.03 and abs(gap[0][1] - 1.5) < 0.03, gap


@pytest.mark.parametrize("every, flashes", [(6, True), (15, False)])  # Five and two flashes a second.
def test_flashing_is_measured(tmp_path, every, flashes):
    done = review("prepare", film(tmp_path / "film.mkv", flash_every=every), tmp_path / "out", "--seconds", 4)
    assert done.returncode == 0, done.stderr
    part = json.loads((tmp_path / "out/facts.json").read_text())["part_of_the_picture_that_flashes"]
    assert part > 0.9 if flashes else part < 0.1, part


def test_the_hidden_faults_are_only_in_the_copy(prepared):
    hidden = json.loads((prepared / "hidden.json").read_text())
    assert set(hidden) == {"picture", "sound"}
    # The reviewers get no file that gives the faults away.
    assert sorted(x.name for x in (prepared / "in").iterdir()) == ["clip.mp4", "pictures-000000-to-000059.mp4", "pictures-000060-to-000119.mp4", "sound.flac", "spectrogram.png", "waveform.png"]
    sound = np.frombuffer(subprocess.run(["ffmpeg", "-v", "error", "-i", str(prepared / "in/sound.flac"), "-f", "f32le", "-"], capture_output=True, check=True).stdout, "<f4").reshape(-1, 2)
    a, b = (int(hidden["sound"][k] * RATE) + d for k, d in (("first", 600), ("last", -600)))
    assert np.abs(sound[a:b]).max() == 0
    # The false pictures differ from the true ones, which the strips are made of.
    seen = b"".join(subprocess.run(["ffmpeg", "-v", "error", "-i", str(part), "-vf", "scale=480:270", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
                    for part in sorted((prepared / "in").glob("pictures-*.mp4")))
    seen = np.frombuffer(seen, np.uint8).reshape(-1, 270, 480, 3).astype(int)
    assert len(seen) == COUNT
    off = []
    for i in range(COUNT):  # In blocks, because the encoders change single pixels at sharp edges. The upper rows hold the number.
        apart = np.abs(seen[i, 45:] - np.asarray(Image.open(prepared / f"pictures/{i}.jpg")).astype(int)[45:]).mean(2)
        if apart.reshape(15, 15, 32, 15).mean((1, 3)).max() > 60:
            off.append(i)
    assert off == list(range(hidden["picture"]["first"], hidden["picture"]["last"] + 1)), (off, hidden)


def reviewer(tmp_path: pathlib.Path, findings: list, text: str = "", watched: bool = True) -> pathlib.Path:
    answer = {"watched_to_the_end": watched, "heard": "a tone", "findings": findings, "judgement": "fine"}
    script = tmp_path / "agy"
    script.write_text(f"#!/bin/sh\ncat <<'END'\n{text or json.dumps({'status': 'SUCCESS', 'response': json.dumps(answer)})}\nEND\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def finding(kind, first, last, what):
    return {"kind": kind, "first": first, "last": last, "what": what, "weight": "disturbs"}


def test_who_sees_the_hidden_faults_counts_and_they_leave_the_list(prepared, tmp_path):
    hidden = json.loads((prepared / "hidden.json").read_text())
    agy = reviewer(tmp_path, [finding("picture", hidden["picture"]["first"], hidden["picture"]["last"], "PLANTED"), finding("sound", hidden["sound"]["first"], hidden["sound"]["last"], "PLANTED"),
                              finding("picture", 70, 70, "one black picture"), finding("picture", 900, 905, "invented")])
    done = review("ask", prepared, "Is it good?", "--model", "one-model", agy=agy)
    assert done.returncode == 0, done.stderr
    assert done.stdout.count("): found") == 2 and f"hidden picture fault ({hidden['picture']['how']}, {hidden['picture']['first']} to" in done.stdout
    assert "PLANTED" not in done.stdout
    line = next(x for x in done.stdout.splitlines() if "one black picture" in x)
    assert pathlib.Path(line.split("-> ")[1]).exists()
    assert "NOT IN THE FILM" in next(x for x in done.stdout.splitlines() if "invented" in x)


def test_a_finding_about_the_play_is_never_taken_for_a_hidden_fault(monkeypatch):
    monkeypatch.syspath_prepend(str(TOOL.parent))
    import review as tool

    found = finding("play", 10, 12, "the gun fires late")
    assert tool.judge({"findings": [found]}, {"picture": {"first": 10, "last": 12}}, 1) == {"found_hidden": {"picture": False}, "findings": [found]}


def test_a_blind_reviewer_is_named_and_the_whole_film_is_no_hit(prepared, tmp_path):
    done = review("ask", prepared, "Is it good?", "--model", "one-model", agy=reviewer(tmp_path, [finding("picture", 0, COUNT - 1, "all of it"), finding("sound", 0, 4, "all of it")]))
    assert done.stdout.count("MISSED") == 2, done.stdout


def test_no_answer_is_no_result(prepared, tmp_path):
    done = review("ask", prepared, "Is it good?", "--model", "one-model", agy=reviewer(tmp_path, [], text="I have looked at everything."))
    assert done.returncode == 1 and "NO ANSWER" in done.stdout and "This is no result" in done.stdout


def test_who_did_not_watch_to_the_end_has_not_reviewed_the_film(prepared, tmp_path):
    done = review("ask", prepared, "Is it good?", "--model", "one-model", agy=reviewer(tmp_path, [], watched=False))
    assert done.returncode == 1 and "NOT A FULL REVIEW" in done.stdout and "no findings of its own" not in done.stdout, done.stdout


def test_a_file_that_the_reviewers_would_not_get_stops_the_preparation(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(TOOL.parent))
    import review as tool

    monkeypatch.setattr(tool, "LARGEST", 30_000)  # The sound and its spectrogram are larger than that.
    with pytest.raises(SystemExit):
        tool.prepare(SimpleNamespace(film=film(tmp_path / "film.mkv"), folder=tmp_path / "out", begin=0.0, seconds=4.0, seed=3))
    done = review("ask", tmp_path / "out", "Is it good?", "--model", "one-model", agy=reviewer(tmp_path, []))
    assert done.returncode == 1 and "first run review.py prepare" in done.stderr, done.stdout + done.stderr


def test_a_film_without_sound(tmp_path):
    done = review("prepare", film(tmp_path / "film.mkv", sound=False), tmp_path / "out", "--from", 1, "--seconds", 2)
    assert done.returncode == 0, done.stderr
    facts = json.loads((tmp_path / "out/facts.json").read_text())
    assert "sound" not in facts and facts["first_picture"] == 30 and facts["repeated_pictures"] == [[41, 44]]
    assert set(json.loads((tmp_path / "out/hidden.json").read_text())) == {"picture"}


def test_an_old_folder_is_not_written_over(prepared, tmp_path):
    done = review("prepare", tmp_path / "film.mkv", prepared)
    assert done.returncode == 1 and "isn't empty" in done.stderr
