#!/usr/bin/env bash
# Builds the examples of docs/flintwake/MODELS_AND_MATERIALS.md from nothing, and draws them.
#   make.sh build ENGINE PICTURES OUT      maps, models and import; needs no graphics card
#   make.sh draw ENGINE OUT SHOT...        one picture OUT/look-SHOT.png each: armour armour_close cabin_plain cabin cabin_close bark bark_close bark_tall
# ENGINE is the editor program. PICTURES holds paint.png, paint_height.png, and the same for bark and cloth, drawn as the guide describes.
# OUT is a new folder. The Godot project ends up in OUT/game. Needs Blender 5.3 and Python 3 with numpy and Pillow.
# On a machine that several programs share, hold the lock of the graphics card around "draw".
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"; tools="$here"; [ -f "$tools/height_to_maps.py" ] || tools="$here/.."
unset DISPLAY WAYLAND_DISPLAY; export PYTHONDONTWRITEBYTECODE=1
mode="$1"; engine="$2"; shift 2

if [ "$mode" = build ]; then
  pictures="$1"; out="$2"; game="$out/game"; mkdir -p "$game/screens"
  cp "$here"/{project.godot,show.gd,dress.gd,measure.gd,worn_paint.gdshader} "$game/"
  maps() { python3 "$tools/height_to_maps.py" --colour "$pictures/$1.png" --height "$pictures/$1_height.png" --out "$game/$1/$1" "${@:2}"; }
  maps paint --metres 1 --relief-mm 1.2 --roughness 0.6 --grain 1 --flatten-light 0
  maps bark --metres 1.1 --relief-mm 40 --roughness 0.9 --grain 0.35
  maps cloth --metres 0.2 --relief-mm 0.8 --roughness 0.85 --one-colour --flatten-light 0
  python3 "$here/screens.py" "$game/screens"
  model() { blender -t "${THREADS:-4}" -b --factory-startup --python-exit-code 1 -P "$here/$1.py" -- "${@:2}" 2>&1 | { grep -E '^BUILT|Error|Traceback' || true; }; }
  model armour "$game"; model armour "$game" parts; model cabin "$game"; model bark "$game/bark/bark_height.png" "$game"
  "$engine" --headless --path "$game" --isolated-xdg "$out/home" --import
elif [ "$mode" = draw ]; then
  out="$1"; shift
  for shot in "$@"; do
    "$engine" --display-driver offscreen --audio-driver Dummy --resolution 1600x900 --path "$out/game" --isolated-xdg "$out/home" -s show.gd -- "$shot" "$out/look-$shot.png"
  done
else
  sed -n '2,7p' "$0"; exit 2
fi
