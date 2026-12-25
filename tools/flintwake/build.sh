#!/usr/bin/env bash
# Flintwake Engine build wrapper (Linux x86_64).
# Keeps SCons temp files in /var/tmp/flintwake-build and enforces BUILD_NAME=flintwake.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MODE="${1:-editor}"
shift || true

JOBS="${FLINTWAKE_JOBS:-14}"
TMP_ROOT="/var/tmp/flintwake-build"
mkdir -p "$TMP_ROOT"

export BUILD_NAME="flintwake"
export TMPDIR="$TMP_ROOT"

if command -v scons >/dev/null 2>&1; then
  SCONS=(scons)
else
  SCONS=(uvx --from scons --with zstandard scons)
fi

LINKER="${FLINTWAKE_LINKER:-gold}"
if command -v mold >/dev/null 2>&1 && [[ -z "${FLINTWAKE_LINKER:-}" ]]; then
  LINKER="mold"
elif command -v ld.lld >/dev/null 2>&1 && [[ -z "${FLINTWAKE_LINKER:-}" ]]; then
  LINKER="lld"
fi

COMMON_FLAGS=(
  "platform=linuxbsd"
  "arch=x86_64"
  "module_mono_enabled=yes"
  "use_llvm=yes"
  "linker=${LINKER}"
  "lto=none"
)

editor_bin() {
  local bin
  bin="$(ls -1 "$ROOT"/bin/godot.linuxbsd.editor.x86_64*.mono 2>/dev/null | head -n 1 || true)"
  if [[ -z "$bin" || ! -x "$bin" ]]; then
    echo "flintwake build: editor binary not found in $ROOT/bin (run '$0 editor' first)" >&2
    exit 1
  fi
  echo "$bin"
}

cd "$ROOT"

case "$MODE" in
  editor)
    # use_static_cpp=no avoids leaking STB_GNU_UNIQUE libstdc++ symbols into the dynamic table,
    # which otherwise crashes VK_LAYER_KHRONOS_validation's std::ostream during --gpu-validation=sync.
    # template_release stays static (default) for distro portability.
    "${SCONS[@]}" "-j${JOBS}" "${COMMON_FLAGS[@]}" debug_symbols=no use_static_cpp=no target=editor tests=yes "$@"
    ;;
  template_release)
    "${SCONS[@]}" "-j${JOBS}" "${COMMON_FLAGS[@]}" debug_symbols=no target=template_release production=yes "$@"
    ;;
  template_release_profile)
    # use_static_cpp=no matches editor so --gpu-validation=sync also works on profile templates.
    "${SCONS[@]}" "-j${JOBS}" "${COMMON_FLAGS[@]}" target=template_release production=yes release_profile=yes debug_symbols=yes use_static_cpp=no disable_path_overrides=no extra_suffix=profile object_prefix=profile_ "$@"
    ;;
  glue)
    BIN="$(editor_bin)"
    GLUE_OUT="${1:-$ROOT/modules/mono/glue}"
    unset DISPLAY WAYLAND_DISPLAY
    "$BIN" --headless --generate-mono-glue "$GLUE_OUT"
    ;;
  assemblies)
    NUPKG_DIR="${1:-$ROOT/local-data/nupkgs}"
    FLINTWAKE_VER="${2:-4.8.0.1-flintwake.5-dev}" # Never a released number: one number, one build.
    NUGET_CACHE_DIR="${FLINTWAKE_NUGET_PACKAGES:-$TMP_ROOT/nuget-packages}"
    NUGET_HTTP_DIR="${FLINTWAKE_NUGET_HTTP_CACHE:-$TMP_ROOT/nuget-http}"
    DOTNET_HOME_DIR="${FLINTWAKE_DOTNET_HOME:-$TMP_ROOT/dotnet-home}"
    mkdir -p "$NUPKG_DIR" "$NUGET_CACHE_DIR" "$NUGET_HTTP_DIR" "$DOTNET_HOME_DIR"
    export NUGET_PACKAGES="$NUGET_CACHE_DIR"
    export NUGET_HTTP_CACHE_PATH="$NUGET_HTTP_DIR"
    export DOTNET_CLI_HOME="$DOTNET_HOME_DIR"
    python3 "$ROOT/modules/mono/build_scripts/build_assemblies.py" \
      --godot-output-dir="$ROOT/bin" \
      --godot-platform=linuxbsd \
      --push-nupkgs-local="$NUPKG_DIR" \
      --precision=single \
      --package-version="$FLINTWAKE_VER"
    for pkg in \
      "$ROOT/modules/mono/glue/GodotSharp/GodotSharp/bin/Release/GodotSharp.${FLINTWAKE_VER}.nupkg" \
      "$ROOT/modules/mono/glue/GodotSharp/GodotSharp/bin/Release/GodotSharp.${FLINTWAKE_VER}.snupkg" \
      "$ROOT/modules/mono/glue/GodotSharp/GodotSharpEditor/bin/Release/GodotSharpEditor.${FLINTWAKE_VER}.nupkg" \
      "$ROOT/modules/mono/glue/GodotSharp/GodotSharpEditor/bin/Release/GodotSharpEditor.${FLINTWAKE_VER}.snupkg" \
      "$ROOT/modules/mono/editor/Godot.NET.Sdk/Godot.NET.Sdk/bin/Release/Godot.NET.Sdk.${FLINTWAKE_VER}.nupkg" \
      "$ROOT/modules/mono/editor/Godot.NET.Sdk/Godot.SourceGenerators/bin/Release/Godot.SourceGenerators.${FLINTWAKE_VER}.nupkg"; do
      test -f "$pkg"
      cp -f "$pkg" "$NUPKG_DIR/"
    done
    # Remove colliding stock 4.8.0 and older 4.8.0.1-flintwake.* artifacts strictly inside Flintwake's own feeds.
    prune_flintwake_feed() {
      local dir="$1"
      [[ -d "$dir" ]] || return 0
      local real_dir real_root
      real_dir="$(realpath -m "$dir")"
      real_root="$(realpath -m "$ROOT")"
      case "$real_dir" in
        "$real_root/local-data/"*|"$real_root/bin/GodotSharp/Tools/nupkgs"|"/var/tmp/flintwake-"*)
          ;;
        *)
          echo "flintwake build: skipping stale package cleanup for external dir '$real_dir'" >&2
          return 0
          ;;
      esac
      local f base
      for f in \
        "$real_dir"/Godot.NET.Sdk.4.8.0.nupkg \
        "$real_dir"/GodotSharp.4.8.0.nupkg \
        "$real_dir"/GodotSharp.4.8.0.snupkg \
        "$real_dir"/GodotSharpEditor.4.8.0.nupkg \
        "$real_dir"/GodotSharpEditor.4.8.0.snupkg \
        "$real_dir"/Godot.SourceGenerators.4.8.0.nupkg \
        "$real_dir"/Godot.NET.Sdk.4.8.0.1-flintwake.*.nupkg \
        "$real_dir"/GodotSharp.4.8.0.1-flintwake.*.nupkg \
        "$real_dir"/GodotSharp.4.8.0.1-flintwake.*.snupkg \
        "$real_dir"/GodotSharpEditor.4.8.0.1-flintwake.*.nupkg \
        "$real_dir"/GodotSharpEditor.4.8.0.1-flintwake.*.snupkg \
        "$real_dir"/Godot.SourceGenerators.4.8.0.1-flintwake.*.nupkg; do
        [[ -e "$f" || -L "$f" ]] || continue
        base="$(basename "$f")"
        case "$base" in
          *.${FLINTWAKE_VER}.nupkg|*.${FLINTWAKE_VER}.snupkg) continue ;;
        esac
        rm -f "$f"
      done
    }
    prune_flintwake_feed "$NUPKG_DIR"
    prune_flintwake_feed "$ROOT/bin/GodotSharp/Tools/nupkgs"
    ;;
  tests)
    BIN="$(editor_bin)"
    unset DISPLAY WAYLAND_DISPLAY
    "$BIN" --headless --test "$@"
    ;;
  *)
    echo "Usage: $0 {editor|template_release|template_release_profile|glue [dir]|assemblies [nupkg_dir] [semver]|tests [doctest args...]}" >&2
    exit 2
    ;;
esac
