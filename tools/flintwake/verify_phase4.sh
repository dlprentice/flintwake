#!/usr/bin/env bash
# Reproducible Phase 4 (Opt-In Apex GPU-Driven Cluster-LOD Meshlet Renderer) verification runner.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CMD="${1:-all}"

case "$CMD" in
  hashes|rd_async|parity|benchmark|syncval)
    python3 "$ROOT/tools/flintwake/tests/phase4_verify.py" --only "$CMD"
    ;;
  all)
    python3 "$ROOT/tools/flintwake/tests/phase4_verify.py" --only all
    python3 "$ROOT/tools/flintwake/check_hygiene.py" --require-binary
    echo "PHASE4_ALL_PASS"
    ;;
  *)
    echo "Usage: $0 {hashes|rd_async|parity|benchmark|syncval|all}" >&2
    exit 2
    ;;
esac
