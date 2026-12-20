#!/usr/bin/env bash
# Reproducible Phase 1 verification runner for Flintwake Engine.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CMD="${1:-all}"

run_1a() {
  python3 "$ROOT/tools/flintwake/tests/phase1a_verify.py"
}

run_1b() {
  python3 "$ROOT/tools/flintwake/tests/phase1b_verify.py"
}

run_1c() {
  python3 "$ROOT/tools/flintwake/tests/phase1c_verify.py"
}

case "$CMD" in
  1a)
    run_1a
    ;;
  1b)
    run_1b
    ;;
  1c)
    run_1c
    ;;
  all)
    run_1a
    run_1b
    run_1c
    python3 "$ROOT/tools/flintwake/check_hygiene.py" --require-binary
    echo "PHASE1_ALL_PASS"
    ;;
  *)
    echo "Usage: $0 {1a|1b|1c|all}" >&2
    exit 2
    ;;
esac
