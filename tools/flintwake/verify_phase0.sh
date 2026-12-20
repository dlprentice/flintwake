#!/usr/bin/env bash
# Reproducible Phase 0 verification runner for Flintwake Engine.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TESTS="$ROOT/tools/flintwake/tests"
BIN="$(ls -1 "$ROOT"/bin/godot.linuxbsd.editor.x86_64*.mono 2>/dev/null | head -n 1 || true)"
resolve_offscreen() {
  if [[ -n "${GODOT_OFFSCREEN_BIN:-}" ]]; then
    printf '%s\n' "$GODOT_OFFSCREEN_BIN"
  elif [[ -n "${GODOT_OFFSCREEN:-}" ]]; then
    printf '%s\n' "$GODOT_OFFSCREEN"
  elif command -v godot-offscreen >/dev/null 2>&1; then
    command -v godot-offscreen
  elif [[ -x "$HOME/.local/opt/game-pipeline/bin/godot-offscreen" ]]; then
    printf '%s\n' "$HOME/.local/opt/game-pipeline/bin/godot-offscreen"
  fi
}

OFFSCREEN="$(resolve_offscreen)"
QA_BASE="/var/tmp/flintwake-qa/verify-phase0"
CMD="${1:-all}"

require_bin() {
  if [[ -z "$BIN" || ! -x "$BIN" ]]; then
    echo "verify_phase0: missing editor binary (run ./tools/flintwake/build.sh editor first)" >&2
    exit 1
  fi
}

require_offscreen() {
  if [[ -z "$OFFSCREEN" || ! -x "$OFFSCREEN" ]]; then
    echo "verify_phase0: missing godot-offscreen wrapper (set GODOT_OFFSCREEN_BIN or add godot-offscreen to PATH)" >&2
    exit 1
  fi
}

run_taa_format() {
  require_bin
  require_offscreen
  local out="$QA_BASE/taa_format"
  rm -rf "$out" && mkdir -p "$out"
  FLINTWAKE_TAA_OUT="$out" "$OFFSCREEN" \
    --binary "$BIN" --qa "$out/qa" --pass FLINTWAKE_ \
    --timeout 60 -- --path "$TESTS/taa_test" --verbose --quit-after 15 >/dev/null
  if grep -q "needs to have the same texture format" "$out/qa/run.log"; then
    echo "FAIL P0-TAA-FMT: texture format mismatch detected" >&2
    exit 1
  fi
  grep "FLINTWAKE_TAA_DONE" "$out/qa/run.log"
}

run_taa_revz() {
  require_bin
  require_offscreen
  local out="$QA_BASE/taa_revz"
  rm -rf "$out" && mkdir -p "$out"
  FLINTWAKE_REVZ_OUT="$out" "$OFFSCREEN" \
    --binary "$BIN" --qa "$out/qa" --pass FLINTWAKE_ \
    --timeout 60 -- --path "$TESTS/taa_revz" --verbose --quit-after 15 >/dev/null
  grep "FLINTWAKE_REVZ_DONE" "$out/qa/run.log"
}

run_shadow_center() {
  require_bin
  require_offscreen
  local out="$QA_BASE/shadow_center"
  rm -rf "$out" && mkdir -p "$out"
  FLINTWAKE_SHADOW_OUT="$out" "$OFFSCREEN" \
    --binary "$BIN" --qa "$out/qa" --pass FLINTWAKE_ \
    --timeout 60 -- --path "$TESTS/shadow_test" --quit-after 20 >/dev/null
  local line
  line="$(grep "FLINTWAKE_SHADOW_DONE" "$out/qa/run.log")"
  echo "$line"
  [[ "$line" == *"missed_blocker_px=0 "* ]] || { echo "FAIL P0-SHADOW-CTR: missed blocker pixels > 0" >&2; exit 1; }
}

run_cs_keepalive() {
  require_bin
  local work="$QA_BASE/cs_keepalive"
  rm -rf "$work" && mkdir -p "$work"
  cp -r "$TESTS/cs_keepalive/." "$work/"
  export FLINTWAKE_NUPKGS="$ROOT/local-data/nupkgs"
  (cd "$work" && dotnet build CsKeepAliveTest.csproj -c Debug -p:FlintwakeGodotSharpVersion="${FLINTWAKE_GODOTSHARP_VER:-4.8.0.1-flintwake.3}" --nologo >/dev/null)
  env -u DISPLAY -u WAYLAND_DISPLAY \
    DOTNET_TieredCompilation=0 \
    FLINTWAKE_GC_ITERS="${FLINTWAKE_GC_ITERS:-2000}" \
    "$BIN" --headless --path "$work" | tee "$work/run.log"
  if grep -iE "ERROR:|Exception|Segmentation fault|ARRAY_MAX|MISMATCH" "$work/run.log"; then
    echo "FAIL P0-CS-GC: errors detected during GC stress run" >&2
    exit 1
  fi
  grep -q "FLINTWAKE_CS_PASS" "$work/run.log"
}

run_hygiene() {
  python3 "$ROOT/tools/flintwake/check_hygiene.py"
}

case "$CMD" in
  taa_format) run_taa_format ;;
  taa_revz) run_taa_revz ;;
  shadow_center) run_shadow_center ;;
  cs_keepalive) run_cs_keepalive ;;
  hygiene) run_hygiene ;;
  all)
    run_taa_format
    run_taa_revz
    run_shadow_center
    run_cs_keepalive
    run_hygiene
    echo "PHASE0_ALL_PASS"
    ;;
  *)
    echo "Usage: $0 {taa_format|taa_revz|shadow_center|cs_keepalive|hygiene|all}" >&2
    exit 2
    ;;
esac
