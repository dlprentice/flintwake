"""The Intel chip is left alone, and the suites say so, unless this machine allows it. Needs no build and no card."""
import os
import pathlib
import subprocess
import sys

import pytest

TOOLS = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
from forge.blender_worker import _clean_blender_env  # noqa: E402
from forge.orchestrator import FlintwakeSession, ForgeError  # noqa: E402
from forge.providers import minimal_external_env  # noqa: E402


def suite(allowed: bool) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if key != "FLINTWAKE_TEST_INTEL"} | ({"FLINTWAKE_TEST_INTEL": "1"} if allowed else {})
    code = "import intel_chip; raise SystemExit(3 if intel_chip.skipped('the suite') else 0)"
    return subprocess.run([sys.executable, "-c", code], cwd=TOOLS / "tests", env=env, capture_output=True, text=True, timeout=60)


def test_the_suites_skip_it_by_default_and_say_so():
    done = suite(allowed=False)
    assert done.returncode == 3 and "SKIPPED the suite: the Intel chip is not available here" in done.stdout, done
    done = suite(allowed=True)
    assert done.returncode == 0 and done.stdout == "", done


def test_the_upscaler_suite_starts_nothing_on_it():
    env = {key: value for key, value in os.environ.items() if key != "FLINTWAKE_TEST_INTEL"}
    done = subprocess.run([sys.executable, str(TOOLS / "tests/temporal_upscaler_verify.py"), "--require-device", "Intel"], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "SKIPPED" in done.stdout and "Captures" not in done.stdout and "PASS" not in done.stdout, done


def test_a_session_says_why_it_does_not_start(monkeypatch, tmp_path):
    monkeypatch.setenv("VK_LOADER_DRIVERS_DISABLE", "*radeon*, *intel*")
    with pytest.raises(ForgeError, match="its driver is switched off"):
        FlintwakeSession(tmp_path, gpu="intel", editor_bin=tmp_path / "none", run_dir=tmp_path / "run")
    assert not (tmp_path / "run").exists()
    monkeypatch.setenv("VK_LOADER_DRIVERS_DISABLE", "*radeon*")
    FlintwakeSession(tmp_path, gpu="intel", editor_bin=tmp_path / "none", run_dir=tmp_path / "run")


@pytest.mark.parametrize("environment", [_clean_blender_env, minimal_external_env])
def test_programs_that_the_tools_start_are_kept_away_from_it_too(monkeypatch, environment):
    switches = {"VK_LOADER_DRIVERS_DISABLE": "*intel*", "LIBGL_ALWAYS_SOFTWARE": "1", "GBM_ALWAYS_SOFTWARE": "1"}
    for name, value in switches.items():
        monkeypatch.setenv(name, value)
    assert switches.items() <= environment().items()
