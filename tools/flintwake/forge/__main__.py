"""Module entrypoint for `python3 -m tools.flintwake.forge`."""
from __future__ import annotations

import signal
import sys

from .cli import main


def _stop(signum: int, _frame: object) -> None:
    """End like Ctrl+C, so that rented machines are stopped and half-written files are rolled back."""
    signal.signal(signum, signal.SIG_IGN)
    print("Stopped by a signal. Cleaning up, which can take two minutes if a Colab machine has to be stopped.", file=sys.stderr, flush=True)
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _stop)
    raise SystemExit(main())
