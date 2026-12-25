"""The standalone verification scripts must join the same queue as the games."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import importlib
import os
from pathlib import Path
import subprocess
import threading

import pytest

from gpu_queue import exclusive_card
import phase2b_verify as suite


def test_standalone_suites_do_not_ask_pytest_for_engine_or_renderer_fixtures():
    for name in ("test_core_helium", "test_gles3_gpu", "test_outer_cpp"):
        script = importlib.import_module(name)
        assert callable(script.main)
        assert not [fn for fn, value in vars(script).items() if fn.startswith("test_") and callable(value)]


def test_no_verification_script_skips_the_gate():
    here = Path(__file__).parent
    scripts = [*here.glob("*verify.py"), here / "test_outer_cpp.py", here / "test_core_helium.py"]
    direct = [file.name for file in scripts if "fcntl.flock(" in file.read_text() or '"flock", "-x"' in file.read_text()]
    assert not direct, direct


@pytest.mark.parametrize("alone, allowed", [(False, True), (True, True), (True, False)])
def test_a_suite_shares_the_card_unless_it_may_time_something(tmp_path, monkeypatch, capsys, alone, allowed):
    monkeypatch.setenv("FLINTWAKE_TEST_ALONE", "1" if allowed else "0")
    lock = tmp_path / "card"
    with exclusive_card(lock, alone=alone) as timed, lock.open("a") as neighbour:
        assert timed == (alone and allowed)
        assert ("NOT JUDGED" in capsys.readouterr().out) == (alone and not allowed)
        if timed:
            with pytest.raises(BlockingIOError):
                fcntl.flock(neighbour, fcntl.LOCK_SH | fcntl.LOCK_NB)
        else:
            fcntl.flock(neighbour, fcntl.LOCK_SH | fcntl.LOCK_NB)


def test_a_shared_suite_waits_until_the_card_has_room(tmp_path, monkeypatch):
    free = tmp_path / "free"
    free.write_text("1400")
    (tmp_path / "nvidia-smi").write_text(f"#!/bin/sh\ncat {free}\n")
    (tmp_path / "nvidia-smi").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    entered = threading.Event()

    def check():
        with exclusive_card(tmp_path / "card"):
            entered.set()

    threading.Thread(target=check, daemon=True).start()
    assert not entered.wait(1.5), "it started on a full card"
    free.write_text("1600")
    assert entered.wait(10)


def test_each_temporal_probe_has_its_own_turn(tmp_path, monkeypatch):
    import temporal_upscaler_verify as temporal

    class Finished(Exception):
        pass

    lock = tmp_path / "card"
    monkeypatch.setattr(temporal, "GPU_LOCK", lock)
    monkeypatch.setattr("gpu_queue.wait_for_room", lambda: None)  # It asks nvidia-smi through the faked `run`; the line is what counts here.

    def run(command, **kwargs):
        assert Path(f"{lock}.gate").exists()
        with open(f"{lock}.gate", "a") as gate, lock.open("a") as card:
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(BlockingIOError):
                fcntl.flock(card, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise Finished

    monkeypatch.setattr(temporal.subprocess, "run", run)
    with pytest.raises(Finished):
        temporal.render(tmp_path / "editor", tmp_path, "example", "fsr2", "RTX")
    with lock.open("a") as card:
        fcntl.flock(card, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_long_diagnostics_are_not_dropped_while_the_suite_waits(tmp_path, monkeypatch):
    engine = tmp_path / "engine"
    engine.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "fd = int(sys.argv[1].split('=')[1])\n"
        "os.set_blocking(fd, False)\n"
        "for i in range(2048):\n"
        "    try:\n"
        "        os.write(fd, ('[%d,\"%s\"]\\n' % (i, 'x' * 512)).encode())\n"
        "    except BlockingIOError:\n"
        "        pass\n"
    )
    engine.chmod(0o700)
    monkeypatch.setattr(suite, "BIN", engine)
    process, records = suite.run_with_error_fd([], timeout=10)
    assert process.returncode == 0
    assert len(records) == 2048
    assert records[-1] == [2047, "x" * 512]


def test_a_graphics_check_waits_at_the_gate_then_releases_it_before_running(tmp_path, monkeypatch):
    lock = tmp_path / "card"
    monkeypatch.setattr(suite, "GPU_LOCK", lock, raising=False)
    monkeypatch.setattr("gpu_queue.wait_for_room", lambda: None)  # As above.
    entered = threading.Event()

    def run(command, **kwargs):
        entered.set()
        with open(f"{lock}.gate", "a") as gate, lock.open("a") as card:
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(card, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return subprocess.CompletedProcess(command, 0)
            raise AssertionError("The test ran without the graphics card lock")

    monkeypatch.setattr(suite.subprocess, "run", run)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with open(f"{lock}.gate", "a") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX)
            future = pool.submit(suite.run_with_error_fd, [], use_gpu=True)
            assert not entered.wait(0.3)
        assert future.result(timeout=5)[0].returncode == 0
    with lock.open("a") as card:
        fcntl.flock(card, fcntl.LOCK_EX | fcntl.LOCK_NB)
