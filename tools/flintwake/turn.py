#!/usr/bin/env python3
"""turn.py: run something on a graphics card that several agents share, and hold the card only while it draws.

    turn.py --ready "MOMENT bridge" -- GODOT --path . --display-driver offscreen ...     loads first, then waits for its turn, then plays
    turn.py --ready "MOMENT bridge" --alone -- GODOT ...                                 the same for a timing: nobody else on the card
    turn.py -- python3 test.py                                                           waits for its turn, then starts (nothing to load)

With --ready the program starts at once and loads without the card's line. As soon as it prints a line with that text, it's stopped, gets in line,
and goes on when it has the card. While somebody has the card alone for a timing, the loading stops too, so that it can't disturb it. One program loads
at a time. Shared is the default, for right-or-wrong runs that are fixed by their number of pictures (--fixed-fps, --quit-after); any number of them share.
The program must not measure real time across the line it prints: it stands still there, for minutes if need be.
Linux only. Needs look.py beside it. Exit code: the program's own; 75 = no turn or no memory, 124 = it took too long, 3 = it was never ready.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from look import CARD, NVIDIA, card, card_locks, end, take, wait_for_card_memory, wait_for_memory  # noqa: E402


# prctl reaches only the direct child, not what a shell or `timeout` starts. So a second program runs beside: its input ends when turn.py is gone,
# however it went. Unless turn.py has said "over" by then, it ends the whole session.
WATCH = """import signal, sys
sys.path.insert(0, sys.argv[1])
import turn
said = sys.stdin.read().split()  # The program's number and birth, which it writes itself before it runs anything.
if said and "over" not in said:
    turn.tell(int(said[0]), said[1], signal.SIGKILL)
"""


def born(pid: int) -> str | None:
    """When the process with this number started, or None if there is none."""
    try:
        return pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except OSError:
        return None


def tell(session: int, started: str, what: int) -> None:
    """A signal to everything in the session of the program that began at `started`."""
    if born(session) not in (None, started):
        return  # The number has been used again: these are strangers.
    for pid in [int(x) for x in os.listdir("/proc") if x.isdigit()]:
        try:
            if os.getsid(pid) == session:
                os.kill(pid, what)
        except (ProcessLookupError, PermissionError):
            pass


class Program:
    """The program and everything it started, also behind `timeout` or a shell."""

    def __init__(self, command: list[str], ready: str | None):
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
        env.setdefault("VK_DRIVER_FILES", NVIDIA)
        env.setdefault("PYTHONUNBUFFERED", "1")  # Python has a buffer of its own that stdbuf doesn't reach.
        self.ready, self.is_ready, self.paused = (ready or "").encode(), threading.Event(), False
        self.lock = threading.Lock()
        libc = ctypes.CDLL(None)
        alive, self.held = os.pipe()  # Only turn.py holds `held`, until it ends.
        subprocess.Popen([sys.executable, "-B", "-c", WATCH, str(pathlib.Path(__file__).resolve().parent)], stdin=alive,  # First: turn.py may die at any time.
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        os.close(alive)

        def first() -> None:  # In the child. prctl: a stopped program must not outlive us.
            libc.prctl(1, signal.SIGKILL)
            os.write(self.held, f"{os.getpid()} {born(os.getpid())}\n".encode())

        self.child = subprocess.Popen(  # stdbuf: otherwise the line may stay in the program's buffer.
            ["stdbuf", "-oL", "nice", "-n", "5", *command], env=env, start_new_session=True, stdout=subprocess.PIPE if ready else None, preexec_fn=first)
        self.born, self.over = born(self.child.pid), False
        self.reader = None
        if ready:
            self.reader = threading.Thread(target=self.read, daemon=True)
            self.reader.start()

    def read(self) -> None:
        forwarding = True
        for line in self.child.stdout:
            if self.ready in line and not self.is_ready.is_set():
                with self.lock:
                    self.tell(signal.SIGSTOP)
                    self.is_ready.set()
            if forwarding:
                try:
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
                except BrokenPipeError:
                    forwarding = False  # Keep draining the game if our reader exited early.

    def tell(self, what: int) -> None:
        tell(self.child.pid, self.born, what)

    def pause(self, wanted: bool) -> None:
        with self.lock:
            if wanted != self.paused and not self.is_ready.is_set():
                self.tell(signal.SIGSTOP if wanted else signal.SIGCONT)
                self.paused = wanted

    def close(self) -> None:
        if self.over:
            return
        if self.child.poll() is None:
            self.tell(signal.SIGTERM)
            self.tell(signal.SIGCONT)
            try:
                self.child.wait(10)
            except subprocess.TimeoutExpired:
                pass
        self.tell(signal.SIGKILL)
        with contextlib.suppress(BrokenPipeError):
            os.write(self.held, b"over")
        os.close(self.held)
        self.over = True


def start_loading(command: list[str], ready: str, need: float, patience: float) -> Program:
    """Don't launch even the first instruction in somebody else's exclusive turn."""
    deadline = time.monotonic() + patience
    while True:
        # Wait without holding either queue lock. The gate then closes the
        # gap between the last check and starting the child.
        if not CARD.exists() or not card_locks("WRITE"):
            wait_for_card_memory(need, max(0, deadline - time.monotonic()))
            with open(f"{CARD}.gate", "a") as gate:
                take(gate, fcntl.LOCK_EX, deadline - time.monotonic())
                if not CARD.exists() or not card_locks("WRITE"):
                    return Program(command, ready)
        if time.monotonic() >= deadline:
            end("NOT STARTED: an exclusive graphics turn is in progress. Try again later.", 75)
        time.sleep(0.1)


def result(program: Program) -> int:
    code = program.child.wait()
    return code if code >= 0 else 128 - code


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ready", metavar="TEXT", help="the program prints a line with this text when everything is loaded")
    parser.add_argument("--alone", action="store_true", help="nobody else on the card: for timings, and for runs that fill or lose the card on purpose")
    parser.add_argument("--limit", type=float, default=300, help="seconds with the card (300). Turns should stay under 12 minutes")
    parser.add_argument("--loading", type=float, default=600, help="seconds for loading, without the time it stands still (600)")
    parser.add_argument("--patience", type=float, default=5000, help="seconds in each line (5000)")
    parser.add_argument("--memory", type=float, default=6, help="GB that must be free before it starts (6)")
    parser.add_argument("--card-memory", type=float, default=3, help="GB that must be free on the card before it loads (3). The program keeps them while it waits")
    parser.add_argument("command", nargs="+")
    o = parser.parse_args()
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda number, _: sys.exit(128 + number))
    program, loaded, stood = None, 0.0, 0.0
    begun = time.time()
    try:
        with open(f"{CARD}.load", "a") as loader:
            if o.ready:
                take(loader, fcntl.LOCK_EX, o.patience)
            wait_for_memory(o.memory, o.patience)
            if o.ready:
                program = start_loading(o.command, o.ready, o.card_memory, o.patience)
                started = time.time()
                while not program.is_ready.wait(0.1):
                    if program.child.poll() is not None:
                        if program.is_ready.wait(1):
                            break
                        print(f"turn.py: the program ended before it printed {o.ready!r}, without a turn on the card", file=sys.stderr)
                        raise SystemExit(result(program) or 3)
                    program.pause(CARD.exists() and card_locks("WRITE") > 0)
                    stood += 0.1 * program.paused
                    if time.time() - started - stood > o.loading:
                        end(f"turn.py: {o.ready!r} didn't appear within {o.loading:.0f} s of loading. Does the program print it, on stdout?", 3)
                loaded = time.time() - started - stood
            else:
                wait_for_card_memory(1.5, o.patience)
            waiting = time.time()
            with card(True, o.patience, o.alone):
                fcntl.flock(loader, fcntl.LOCK_UN)
                turn = time.time()
                if program:
                    program.tell(signal.SIGCONT)
                else:
                    program = Program(o.command, None)
                try:
                    program.child.wait(o.limit)
                except subprocess.TimeoutExpired:
                    end(f"turn.py: still running after {o.limit:.0f} s with the card, so it was ended", 124)
                finally:
                    program.close()
                    print(f"turn.py: loaded {loaded:.1f} s without the card, stood still {stood:.1f} s for somebody's timing, waited {turn - waiting:.1f} s in line, "
                          f"had the card {time.time() - turn:.1f} s ({'alone' if o.alone else 'shared'}), {time.time() - begun:.0f} s in all", file=sys.stderr)
        raise SystemExit(result(program))
    finally:
        if program:
            program.close()
            # A slow reader can still be receiving the last line after the game
            # exited. Wait outside both the loading and graphics card locks.
            if program.reader:
                program.reader.join()


if __name__ == "__main__":
    main()
