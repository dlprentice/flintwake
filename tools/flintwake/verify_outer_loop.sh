#!/usr/bin/env bash
# Reproducible live RTX 4060 verification runner for Flintwake Outer-Loop C++/MCP deliverables.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
unset DISPLAY WAYLAND_DISPLAY
python3 "$ROOT/tools/flintwake/tests/test_outer_cpp.py"
