"""A fresh or shared cache must never turn an empty engine run into success."""
from __future__ import annotations

import re
import subprocess

import pytest
from csharp_project import BINARY, ROOT, isolated_env


@pytest.mark.parametrize("state", ["absent", "unusable", "other-run"])
def test_engine_runner_owns_only_its_own_files(tmp_path, state):
    env = isolated_env(tmp_path)
    cache = tmp_path / "cold" / "cache"
    env["XDG_CACHE_HOME"] = str(cache)
    other = cache / "godot_test" / "other"
    if state == "unusable":
        cache.parent.mkdir()
        cache.write_text("not a directory")
    elif state == "other-run":
        other.parent.mkdir(parents=True)
        other.write_text("still in use")
    run = subprocess.run(
        [str(BINARY), "--headless", "--test", "--test-case=Always pass", "--no-colors"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    output = run.stdout + run.stderr
    if state == "unusable":
        assert run.returncode == 1 and "test directory" in output, output
        assert cache.read_text() == "not a directory"
    else:
        assert run.returncode == 0 and re.search(r"test cases:\s+1\s+\|\s+1 passed", output), output
        assert "Status: SUCCESS" in output, output
        if state == "other-run":
            assert other.is_file() and other.read_text() == "still in use"
        assert sorted(p.name for p in cache.glob("godot_test*")) == (["godot_test"] if state == "other-run" else [])
