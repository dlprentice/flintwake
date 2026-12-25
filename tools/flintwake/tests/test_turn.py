"""turn.py: does a program load without the card, stand still for somebody's timing, and play only when it's its turn?

Needs no graphics card: the lock is a file of its own, and the "game" is a small script that writes down when it was awake.
"""
from __future__ import annotations

import fcntl
import os
import pathlib
import re
import signal
import subprocess
import sys
import time

import pytest

TOOL = pathlib.Path(__file__).resolve().parents[1] / "turn.py"
sys.path.insert(0, str(TOOL.parent))
import turn as turn_tool  # noqa: E402
GAME = """
import os, sys, time
log = open(sys.argv[1], "a", buffering=1)
print("pid", os.getpid(), file=log)
def busy(what, steps):
    for i in range(steps):
        print(what, time.time(), file=log)
        time.sleep(0.05)
busy("load", int(sys.argv[2]))
print("READY")  # Not flushed on purpose: many programs don't.
busy("play", int(sys.argv[4]))
sys.exit(int(sys.argv[3]))
"""


@pytest.fixture
def place(tmp_path):
    (tmp_path / "game.py").write_text(GAME)
    (tmp_path / "card").touch()
    (tmp_path / "free").write_text("8000")
    (tmp_path / "nvidia-smi").write_text(f"#!/bin/sh\ncat {tmp_path}/free\n")
    (tmp_path / "nvidia-smi").chmod(0o755)
    return tmp_path


def turn(place, *options, load=10, code=0, through=(), play=10) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-B", str(TOOL), "--memory", "0", *options, "--", *through, sys.executable, str(place / "game.py"), str(place / "log"), str(load), str(code), str(play)],
                            env=os.environ | {"GPU_LOCK": str(place / "card"), "PATH": f"{place}:{os.environ['PATH']}"}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def awake(place, what: str) -> list[float]:
    return [float(x.split()[1]) for x in (place / "log").read_text().splitlines() if x.startswith(what)]


def test_a_slow_reader_still_gets_the_last_report_and_the_exit_code(place, monkeypatch):
    # One large final line. The program can exit while the relay is blocked on our pipe.
    monkeypatch.setenv("PYTHONUNBUFFERED", "1")
    (place / "game.py").write_text("""
import pathlib, sys, time
print("READY")
time.sleep(0.1)
print("X" * 1_000_000 + " REPORT-END")
pathlib.Path(sys.argv[1]).touch()
sys.exit(7)
""")
    process = turn(place, "--ready", "READY")
    try:
        until = time.monotonic() + 10
        while not (place / "log").exists():
            assert process.poll() is None and time.monotonic() < until
            time.sleep(0.03)
        time.sleep(0.3)
        with open(place / "card") as card:
            fcntl.flock(card, fcntl.LOCK_EX | fcntl.LOCK_NB)
        output, errors = process.communicate(timeout=10)
        assert process.returncode == 7, errors
        assert len(output) == len("READY\n REPORT-END\n") + 1_000_000
        assert output == "READY\n" + "X" * 1_000_000 + " REPORT-END\n"
    finally:
        if process.poll() is None:
            process.terminate()
            process.communicate(timeout=15)


def test_it_loads_while_others_have_the_card_and_a_timing_plays_after_them(place):
    with open(place / "card", "a") as one:
        fcntl.flock(one, fcntl.LOCK_SH)
        run = turn(place, "--ready", "READY", "--alone", code=7)
        time.sleep(2.5)
        assert len(awake(place, "load")) == 10
        assert len(awake(place, "play")) <= 1  # It stands still at once.
        fcntl.flock(one, fcntl.LOCK_UN)
        free = time.time()
        out, err = run.communicate(timeout=20)
    assert run.returncode == 7 and "READY" in out, err
    assert awake(place, "play")[1] >= free
    had = float(re.search(r"had the card ([\d.]+) s", err)[1])
    assert 0.4 < had < 1.2, err


@pytest.mark.parametrize("options", [("--ready", "READY"), ()])
def test_a_shared_run_plays_beside_any_number_of_others(place, options):
    with open(place / "card", "a") as one, open(place / "card", "a") as two:
        fcntl.flock(one, fcntl.LOCK_SH)
        fcntl.flock(two, fcntl.LOCK_SH)
        run = turn(place, *options)
        try:
            assert run.wait(20) == 0
        finally:
            if run.poll() is None:
                run.terminate()
                run.wait(15)


def test_without_ready_it_does_not_start_while_the_card_is_full(place):
    (place / "free").write_text("1400")
    run = turn(place)
    time.sleep(1.5)
    assert not (place / "log").exists()
    (place / "free").write_text("1600")
    assert run.wait(20) == 0


def test_loading_stands_still_during_a_timing(place):
    with open(place / "card", "a") as timing:
        run = turn(place, "--ready", "READY", load=30)
        time.sleep(0.8)
        fcntl.flock(timing, fcntl.LOCK_EX)
        begun = time.time()
        time.sleep(1.5)
        ended = time.time()
        fcntl.flock(timing, fcntl.LOCK_UN)
        out, err = run.communicate(timeout=20)
    assert run.returncode == 0, err
    seen = awake(place, "load")
    assert len(seen) == 30 and seen[0] < begun
    assert not [x for x in seen if begun + 0.4 < x < ended], err
    assert 1.0 < float(re.search(r"stood still ([\d.]+) s", err)[1]) < 2.0, err


def test_loading_does_not_begin_during_an_existing_timing(place):
    with open(place / "card", "a") as timing:
        fcntl.flock(timing, fcntl.LOCK_EX)
        run = turn(place, "--ready", "READY", through=("sh", "-c", 'touch "$0"; exec "$@"', str(place / "started")))
        try:
            time.sleep(1)
            assert not (place / "started").exists()
        finally:
            fcntl.flock(timing, fcntl.LOCK_UN)
            _, err = run.communicate(timeout=20)
    assert run.returncode == 0 and (place / "started").exists(), err


def test_alone_means_alone(place):
    with open(place / "card", "a") as other:
        fcntl.flock(other, fcntl.LOCK_SH)
        run = turn(place, "--ready", "READY", "--alone")
        time.sleep(1.5)
        assert len(awake(place, "play")) <= 1
        fcntl.flock(other, fcntl.LOCK_UN)
        time.sleep(0.3)
        with pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
        assert run.wait(20) == 0


def test_without_ready_it_starts_when_it_has_the_card(place):
    with open(place / "card", "a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        run = turn(place)
        time.sleep(1)
        assert not (place / "log").exists()
        fcntl.flock(other, fcntl.LOCK_UN)
        assert run.wait(20) == 0


@pytest.mark.parametrize("first", [False, True])
def test_it_does_not_load_while_the_card_is_full(place, first):
    if first:
        (place / "card").unlink()
    (place / "free").write_text("2900")
    run = turn(place, "--ready", "READY")
    time.sleep(1.5)
    assert not (place / "log").exists()
    (place / "free").write_text("3200")
    assert run.wait(20) == 0
    (place / "free").write_text("2900")
    assert turn(place, "--ready", "READY", "--patience", "1").wait(20) == 75


def test_a_program_that_is_never_ready_is_ended(place):
    run = turn(place, "--ready", "SOMETHING ELSE", "--loading", "1", load=200)
    out, err = run.communicate(timeout=20)
    assert run.returncode == 3 and "didn't appear" in err


def test_a_program_that_fails_while_loading_keeps_its_exit_code(place):
    (place / "game.py").write_text("raise SystemExit(9)")
    assert turn(place, "--ready", "READY").wait(20) == 9


def runs(pid: int) -> bool:
    try:
        return pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def wait_until(condition, seconds: float) -> None:
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "it didn't happen"
        time.sleep(0.02)


@pytest.mark.parametrize("how, limit, through", [(signal.SIGTERM, "300", ("timeout", "100")), (signal.SIGKILL, "300", ()), (signal.SIGKILL, "300", ("sh", "-c", '"$0" "$@"; :')),
                                                  (None, "0.2", ("timeout", "100"))])
def test_nothing_stays_behind(place, how, limit, through):
    """A stopped or endless program must not outlive its turn, whatever ends turn.py, also behind a shell or `timeout`, which puts it into a group of its own."""
    game = 0
    with open(place / "card", "a") as other:
        fcntl.flock(other, fcntl.LOCK_SH)  # A neighbour on the card: the game runs beside it.
        run = turn(place, "--ready", "READY", "--limit", limit, load=1 if how is None else 200, play=200, through=through)
        try:
            wait_until(lambda: (place / "log").exists() and awake(place, "pid"), 20)
            game = int(awake(place, "pid")[0])
            if how:
                assert runs(game)
                run.send_signal(how)
            assert run.wait(20) == {signal.SIGTERM: 143, signal.SIGKILL: -9, None: 124}[how]
            wait_until(lambda: not runs(game), 5)  # Left alone, it would go on for 10 s.
        finally:
            if run.poll() is None:
                run.kill()
                run.wait()
            if game and runs(game):
                os.kill(game, signal.SIGKILL)


def test_a_normal_end_leaves_nothing_for_the_watcher_to_kill(place):
    """The number of an ended program can be somebody else's by the time turn.py exits."""
    for name in ("turn.py", "look.py", "agent_cli.py"):
        (place / name).write_text((TOOL.parent / name).read_text())
    with open(place / "turn.py", "a") as copy:  # Only the watcher gets this far: it imports the file, and `main` never returns.
        copy.write(f"\ndef tell(*told):\n    open({str(place / 'told')!r}, 'a').write('killed')\n")
    run = subprocess.run([sys.executable, "-B", str(place / "turn.py"), "--memory", "0", "--", "true"], env=os.environ | {"GPU_LOCK": str(place / "card"), "PATH": f"{place}:{os.environ['PATH']}"},
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    wait_until(lambda: subprocess.run(["pgrep", "-f", str(place)], capture_output=True).returncode == 1, 10)  # The watcher has gone too.
    assert not (place / "told").exists()


def test_a_number_that_was_used_again_is_left_alone():
    stranger = subprocess.Popen(["sleep", "30"], start_new_session=True)  # It has the number that our program had.
    try:
        turn_tool.tell(stranger.pid, "0", signal.SIGKILL)  # Ours was born at another time.
        time.sleep(0.3)
        assert stranger.poll() is None
    finally:
        stranger.kill()
        stranger.wait()


def test_an_ended_program_is_not_signalled_again(monkeypatch):
    program = turn_tool.Program(["true"], None)
    program.close()
    told = []
    monkeypatch.setattr(turn_tool, "tell", lambda *what: told.append(what))
    program.close()  # main() closes again on its way out.
    assert not told


def test_a_turn_killed_right_after_the_start_leaves_no_game_behind(place):
    """The shell has started the game, and turn.py dies before it does anything more."""
    kills_itself = """
import os, pathlib, signal, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
import turn
class Popen(subprocess.Popen):
    def __init__(self, command, *args, **options):
        super().__init__(command, *args, **options)
        if command[0] == "stdbuf":
            while not pathlib.Path(sys.argv[2]).exists():
                time.sleep(0.02)
            os.kill(os.getpid(), signal.SIGKILL)
turn.subprocess.Popen = Popen
turn.Program(["sh", "-c", 'sleep 30 & echo $! > "$0.part"; mv "$0.part" "$0"; wait', sys.argv[2]], None)
"""
    said = place / "game"
    run = subprocess.run([sys.executable, "-B", "-c", kills_itself, str(TOOL.parent), str(said)], timeout=30)
    game = int(said.read_text())
    try:
        assert run.returncode == -signal.SIGKILL
        wait_until(lambda: not runs(game), 5)
    finally:
        if runs(game):
            os.kill(game, signal.SIGKILL)
