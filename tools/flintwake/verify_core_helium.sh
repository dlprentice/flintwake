#!/usr/bin/env bash
# Reproducible verification runner for Flintwake Helium core engine upgrades.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
unset DISPLAY WAYLAND_DISPLAY
python3 "$ROOT/tools/flintwake/tests/test_core_helium.py"
