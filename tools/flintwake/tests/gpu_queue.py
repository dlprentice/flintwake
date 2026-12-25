"""The graphics card turn of the standalone verification suites: shared, or alone for a timing."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from look import wait_for_room  # noqa: E402


@contextmanager
def exclusive_card(lock: Path, alone: bool = False):
    """Yields whether timings count. `alone` waits for everyone else and lets nobody in meanwhile, so only FLINTWAKE_TEST_ALONE=1 allows it."""
    if alone and os.environ.get("FLINTWAKE_TEST_ALONE") != "1":
        print("  NOT JUDGED: timings, because the card is shared. FLINTWAKE_TEST_ALONE=1 waits for the card alone", flush=True)
        alone = False
    lock.parent.mkdir(parents=True, exist_ok=True)
    if not alone:
        wait_for_room()
    with lock.open("a") as card:
        with open(f"{lock}.gate", "a") as gate:
            fcntl.flock(gate, fcntl.LOCK_EX)
            fcntl.flock(card, fcntl.LOCK_EX if alone else fcntl.LOCK_SH)
        yield alone
