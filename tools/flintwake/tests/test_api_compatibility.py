"""Public API expected for the .5 Linux editor. Check additions against the frozen .4 API."""
import hashlib
import json
import subprocess

from csharp_project import BINARY, isolated_env

EXPECTED_CORE_HASH = "232671167"
EXPECTED_EDITOR_HASH = "4127424438"
# SHA-256 of the canonical, single-precision Linux --dump-extension-api from frozen .4.
FROZEN_API = "c0c3465443c4237a1b40c9f9fda293230c8545f54634fcc5da88a7475c30233c"


def test_the_rendering_additions_leave_the_existing_public_api_intact(tmp_path):
    subprocess.run([str(BINARY), "--headless", "--dump-extension-api"], cwd=tmp_path, env=isolated_env(tmp_path),
                   capture_output=True, timeout=90, check=True)
    api = json.loads((tmp_path / "extension_api.json").read_bytes())
    server = next(c for c in api["classes"] if c["name"] == "RenderingServer")
    info = next(e for e in server["enums"] if e["name"] == "RenderingInfo")
    assert info["values"].pop() == {"name": "RENDERING_INFO_PIPELINE_COMPILATIONS_PENDING", "value": 11}
    refresh = next(m for m in server["methods"] if m["name"] == "sdfgi_refresh")
    assert refresh["hash"] == 259215842 and refresh["arguments"] == [{"name": "region", "type": "AABB"}]
    server["methods"].remove(refresh)
    normalized = json.dumps(api, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert hashlib.sha256(normalized).hexdigest() == FROZEN_API
