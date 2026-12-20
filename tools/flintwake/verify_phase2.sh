#!/usr/bin/env bash
# Reproducible Phase 2 verification runner for Flintwake Engine.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CMD="${1:-all}"

run_2a() {
  python3 "$ROOT/tools/flintwake/tests/phase2a_verify.py"
}

run_2b() {
  if [[ -f "$ROOT/tools/flintwake/tests/phase2b_verify.py" ]]; then
    python3 "$ROOT/tools/flintwake/tests/phase2b_verify.py"
  else
    echo "phase2b_verify.py not yet implemented" >&2
    exit 1
  fi
}

run_2c() {
  if [[ -f "$ROOT/tools/flintwake/tests/phase2c_verify.py" ]]; then
    python3 "$ROOT/tools/flintwake/tests/phase2c_verify.py"
  else
    echo "phase2c_verify.py not yet implemented" >&2
    exit 1
  fi
}

case "$CMD" in
  2a)
    run_2a
    ;;
  2b)
    run_2b
    ;;
  2c)
    run_2c
    ;;
  all)
    run_2a
    run_2b
    run_2c
    python3 "$ROOT/tools/flintwake/check_hygiene.py" --require-binary
    echo "PHASE2_ALL_PASS"
    ;;
  *)
    echo "Usage: $0 {2a|2b|2c|all}" >&2
    exit 2
    ;;
esac
