"""Whether the tests may use this machine's Intel graphics chip.

They leave it alone by default: in many laptops it also draws the desktop, and a hang there takes the desktop with it.
Set FLINTWAKE_TEST_INTEL=1 on a machine where that is fine.
"""
import os
import pathlib

LOCK = pathlib.Path("/var/tmp/godot-igpu.lock")
DRIVER = pathlib.Path("/usr/share/vulkan/icd.d/intel_icd.json")


def skipped(what: str) -> bool:
    """True, and says so, when the part named `what` can't run here."""
    if os.environ.get("FLINTWAKE_TEST_INTEL") == "1":
        return False
    print(f"  SKIPPED {what}: the Intel chip is not available here (FLINTWAKE_TEST_INTEL=1 allows it)", flush=True)
    return True
