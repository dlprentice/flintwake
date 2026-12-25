#!/usr/bin/env bash
# Reproducible Phase 0 verification runner for Flintwake Engine.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TESTS="$ROOT/tools/flintwake/tests"
BIN="${FLINTWAKE_TEST_BINARY:-$ROOT/bin/godot.linuxbsd.editor.x86_64.llvm.mono}"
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
QA_BASE="${FLINTWAKE_TEST_QA:-/var/tmp/flintwake-qa}/verify-phase0"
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
  local line
  line="$(grep "FLINTWAKE_REVZ_DONE" "$out/qa/run.log")"
  echo "$line"
  # The bar is about 100 px wide. Without the fix it drags a ghost of 2 px behind it.
  if ! [[ "$line" =~ bar=\[([0-9]+)\.\.([0-9]+)\]\ trail_dark=([0-9]+)\ .*\ lead_smear=([0-9]+)\ tl=\(1\.000,1\.000,1\.000\) ]] ||
    ((BASH_REMATCH[1] <= 20 || BASH_REMATCH[2] - BASH_REMATCH[1] < 60 || BASH_REMATCH[3] > 1 || BASH_REMATCH[4] > 2)); then
    echo "FAIL P0-TAA-REVZ: no bar, a ghost beside it, or a damaged corner" >&2
    exit 1
  fi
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
  [[ "$line" == *" lit_beside=1.0000"* ]] || { echo "FAIL P0-SHADOW-CTR: the floor beside the shadow isn't lit, so a black picture would pass" >&2; exit 1; }
}

run_cs_keepalive() {
  require_bin
  local work="$QA_BASE/cs_keepalive"
  rm -rf "$work" && mkdir -p "$work"
  cp -r "$TESTS/cs_keepalive/." "$work/"
  export FLINTWAKE_NUPKGS="${FLINTWAKE_TEST_NUPKGS:-$(dirname "$BIN")/GodotSharp/Tools/nupkgs}"
  export FLINTWAKE_TEST_BINARY="$BIN" FLINTWAKE_TEST_NUPKGS="$FLINTWAKE_NUPKGS"
  export NUGET_PACKAGES="$work/packages" NUGET_HTTP_CACHE_PATH="$work/http" DOTNET_CLI_HOME="$work/home"
  export DOTNET_CLI_TELEMETRY_OPTOUT=1 MSBUILDDISABLENODEREUSE=1
  PYTHONPATH="$TESTS" python3 - "$work/global.json" <<'PY'
import json, os, pathlib, sys
from csharp_project import engine_sdk
sdk = engine_sdk()
if os.environ.get("FLINTWAKE_GODOTSHARP_VER", sdk) != sdk:
    raise SystemExit(f"Requested GodotSharp does not match the editor's {sdk}")
path = pathlib.Path(sys.argv[1])
path.write_text(json.dumps(json.loads(path.read_text()) | {"msbuild-sdks": {"Godot.NET.Sdk": sdk}}))
PY
  (cd "$work" && dotnet build CsKeepAliveTest.csproj -c Debug -p:UseSharedCompilation=false --nologo -v:q)
  env -u DISPLAY -u WAYLAND_DISPLAY \
    DOTNET_TieredCompilation=0 \
    FLINTWAKE_GC_ITERS="${FLINTWAKE_GC_ITERS:-2000}" \
    "$BIN" --headless --isolated-xdg "$work/xdg" --path "$work" 2>&1 | tee "$work/run.log"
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
