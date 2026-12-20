#!/usr/bin/env bash
# Reproducible Phase 3 (Offline Forge & Dual-Council Workflow) verification runner.
# Supports:
#   offline : 100% zero-API-key, zero-GPU portable CI mode (no engine binary required)
#   forge   : full zero-API-key + live RTX 4060 playable vertical-slice verification
#   all     : full verification + check_hygiene.py --require-binary
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CMD="${1:-all}"

run_py() {
  env -u GEMINI_API_KEY -u GOOGLE_API_KEY -u OPENAI_API_KEY -u CODEX_API_KEY -u CODEX_ACCESS_TOKEN \
      -u ANTHROPIC_API_KEY -u FLINTWAKE_ELEVENLABS_KEY_FILE -u PYTHONOPTIMIZE \
      -u DISPLAY -u WAYLAND_DISPLAY \
      FLINTWAKE_FORGE_OFFLINE=1 \
      python3 "$ROOT/tools/flintwake/tests/phase3_verify.py" "$@"
}

case "$CMD" in
  offline)
    run_py --offline-only
    echo "PHASE3_VERIFY_OFFLINE_PASS"
    ;;
  forge|verify)
    run_py
    ;;
  all)
    run_py
    python3 "$ROOT/tools/flintwake/check_hygiene.py" --require-binary
    echo "PHASE3_VERIFY_SCRIPT_PASS"
    ;;
  *)
    echo "Usage: $0 {offline|forge|all}" >&2
    exit 2
    ;;
esac
