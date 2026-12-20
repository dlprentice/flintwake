#!/usr/bin/env bash
# Reproducible Phase 2D Agentic Core verification runner for Flintwake Engine.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
unset DISPLAY WAYLAND_DISPLAY

python3 "$ROOT/tools/flintwake/tests/phase2d_agentic_verify.py"
echo "AGENTIC_VERIFY_ALL_PASS"
