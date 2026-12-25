# Better light with Flintwake

Which kind of bounced light fits which game, how to set it up, and what goes wrong. Measured on 22 December 2026 on an NVIDIA GeForce RTX 4060
Laptop GPU at 1920×1080 unless a line says otherwise. Works with `4.8.0.1-flintwake.4`; what needs `.5` is marked. Not run on stock Godot.

| You want | Use | Costs |
|---|---|---|
| no flat grey shadows outdoors | [light from the sky](#light-from-the-sky) | next to nothing |
| bounce in corners and under things, seen close up | SSIL (`ssil_enabled`) | about 0.5 ms |
| sun that comes back from sand, walls and floors, in a world that changes | [SDFGI](#sdfgi) | about 1 ms, 350 to 370 MB |
| a room, a cabin or a cave that stays dark | [a reflection probe that sets the light inside](#closed-rooms) | nearly nothing |
| the best light in a place that never changes | baked light (`LightmapGI`, or your own) | memory, and time to bake |

Placed lamps stay the right answer where the darkness is the point, as in horror. Bounced light fills in exactly what you left dark.

## Light from the sky

One flat ambient colour lights a chin as brightly as a forehead. With the sky as the source, faces that look up get sky colour and undersides
stay darker:

    environment.ambient_light_source = Environment.AMBIENT_SOURCE_SKY
    environment.ambient_light_sky_contribution = 0.6    # the rest stays your flat colour, if that carries the mood

First take painted bounce out of `EMISSION`, or the light counts twice.

## SDFGI

It divides the space around the camera into cells, notes what is solid and how bright, and lets light bounce between them. Nothing is baked, so it
follows the time of day and buildings that fall. It needs the Forward+ renderer. In the test scene it changed an alley and a room a lot, and open
forest hardly at all.

    environment.sdfgi_enabled = true
    environment.sdfgi_use_occlusion = true    # off by default; without it, light comes through walls
    environment.sdfgi_min_cell_size = 0.2     # smaller is finer and reaches less far

Half resolution is a project setting, `rendering/global_illumination/gi/use_half_resolution`.

**Check these in every game:**

1. **Moving things don't belong in the cells.** Every mesh starts with `gi_mode` *Static* and then counts as a wall, also a tank or a person. Set
   everything that moves to *Dynamic* or *Disabled*. It still receives bounced light but gives none.
2. **Lamps:** the default bake mode *Dynamic* works for lamps that move, flicker or go out. *Static* is cheaper, but such a lamp only lights cells
   that are being made, so changing it later does nothing until the camera moves on (`.5`: or until `sdfgi_refresh()`).
3. **A lamp nobody sees directly:** with `light_cull_mask = 0`, a lamp lights only the cells. The room then gets its bounced light and no visible spot.
4. **Take out what faked it before:** fill lamps, bright ambient colour, painted bounce.
5. **Offer it as a graphics setting,** and look at the game with it off, too.

### Light through walls

A closed room with white walls in full sun; mean brightness of the picture inside. For comparison, the sunlit outside of the same room: 0.64. The colours of a
picture run from 0 (black) to 1 (white).

| wall | cells | without occlusion | with occlusion |
|---|---|---|---|
| 0.1 m | 0.2 m | 0.086 | 0.010 |
| 0.2 m | 0.2 m | 0.050 | 0.006 |
| 0.4 m | 0.2 m | 0.013 | 0.002 |
| 0.2 m | 0.1 m | 0.022 | 0.003 |
| 0.1 m inside an invisible one of 0.4 m | 0.2 m | 0.002 | 0.0003 |

What is left with occlusion is mostly a bright line in the corners: up to 0.45 at a wall of 0.1 m, 0.34 at 0.2 m, 0.12 at 0.4 m, and 0.02 with the
invisible thicker wall. In a dark room you still see that line. An open room gets a little darker with occlusion, 0.095 instead of 0.115.

- **Turn occlusion on.** It costs about 0.06 ms at half resolution.
- **Make walls at least two cells thick,** 0.4 m with the default cells. If the wall you see must be thin, put a thicker box without
  a picture around the room: `cast_shadow = SHADOW_CASTING_SETTING_SHADOWS_ONLY` with `gi_mode` *Static*.
  In the table this worked better than anything else.
- **Close the room completely,** floor and roof included. One-sided planes don't count as walls from both sides.

### What it costs

A scene with an alley, a room and 1,300 trees; median of 3 rounds.

| | standing | moving, slowest 5 % | video memory |
|---|---|---|---|
| nothing | 2.6 to 2.9 ms | 2.9 to 3.0 ms | |
| SSIL | +0.5 ms | +0.5 ms | about 50 MB |
| SDFGI, 4 cascades | +0.9 to 1.1 ms | +2.6 to 2.9 ms | 350 to 370 MB |
| SDFGI at half resolution | +0.6 to 0.7 ms | +2.3 to 2.4 ms | about 350 MB |
| SDFGI, 6 cascades | +1.1 to 1.2 ms | +2.8 to 3.0 ms | about 500 MB |

**The known weak spot: single slow frames while the camera moves,** because new cells are made in one go. Judge the slowest frames of a run, not the
average. In a finished game with a forest (RTX 4060 Laptop, 1080p, *High*, 1,800 frames in motion):

| | half of the frames below | 95 % below | slowest |
|---|---|---|---|
| without SDFGI | 17.4 ms | 20.0 ms | 21 to 22 ms |
| with SDFGI, `.4` | 18.7 ms | 21.4 ms | 30 to 31 ms |
| with SDFGI, `.5` | 18.9 ms | 21.7 ms | 31 ms |

So a game that needs an even 60 frames per second should leave room for about 10 ms more in such a frame, or offer SDFGI only for strong cards. `.5` costs
0.3 ms more than `.4`, because it lights what `.4` left dark. Without SDFGI both cost the same.

## Closed rooms

Neither thick walls nor occlusion help if the room can't have them. A reflection probe can set the light inside instead:

    var probe := ReflectionProbe.new()
    probe.interior = true
    probe.ambient_mode = ReflectionProbe.AMBIENT_COLOR
    probe.ambient_color = Color(0.01, 0.01, 0.012)
    probe.intensity = 1.0           # the ambient colour is multiplied by it
    probe.blend_distance = 0.0      # otherwise daylight comes back at the walls
    probe.size = inside + Vector3.ONE * wall_thickness    # ends in the middle of the walls

In the closed room above this left nothing of the daylight, with walls of 0.1 m and of 0.2 m (mean 0.0000; the brightest spot 0.005 and 0). It also
replaces the bounced light of lamps in the room, so give those rooms their own small fill light. The probe can travel with a
moving cabin.

## What `.5` changes

- **After something large has changed while the camera stands still** (a wall blown away, a lamp with static light switched), tell SDFGI:
  `RenderingServer.sdfgi_refresh(AABB(...))`. On `.4` the old light stays until the camera has moved on.
- **Dense scenes:** a tree every 2 m filled the list of cells, and the rest stayed dark. The list now grows.
- **A project that already uses SDFGI may look different,** because these were faults: static lamps no longer get brighter each time the cells move,
  lamps reach as far up and down as sideways, fog takes its light from the right height, clear parts of leaf cards are no longer solid,
  fading objects stay in the cells, and a new sky takes effect. One view of a forest became 5 % darker, mostly among the leaves.
- With SDFGI, the renderer always draws depth first, even where a project turned that off.

## Look at it properly

- On the card that players will use, and in motion: walk in and out of rooms, turn quickly, pass doorways.
- Give it a second to settle before a still picture. A new place gets its light over about 30 pictures.
- `llvmpipe` can't show what occlusion does on `.4`: it can't read that picture, so everything just gets darker (fixed in `.5`).
- The debug views *SDFGI Cascades* and *SDFGI Probes* show what counts as solid: `get_viewport().debug_draw = Viewport.DEBUG_DRAW_SDFGI` or `DEBUG_DRAW_SDFGI_PROBES`.
