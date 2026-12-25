# Better models and materials with Flintwake

How to get from a plain box to something that looks real, and how to improve a model that you already have. Every step was run on 22 December 2026
with `4.8.0.1-flintwake.4`, and every picture was taken on an NVIDIA GeForce RTX 4060 Laptop GPU (8 GB). None of it needs `.5`. It uses nothing
that only Flintwake has, but it wasn't run on stock Godot.

| You want to | Read |
|---|---|
| improve a model that you have | [A model that you already have](#a-model-that-you-already-have) |
| make a new material | [From a picture to a material](#from-a-picture-to-a-material) |
| know why surfaces shimmer or fill the memory | [Import settings](#import-settings-check-these-in-every-game) |
| see how a vehicle, a room, a tree or a hand was made | [Four examples](#four-examples) |

`$MM` is the folder with the tools: `tools/flintwake` in a source checkout, or the `models-and-materials` folder beside the release. That one also
holds the source pictures and the results (`look-*.png`). The scripts are in `$MM/examples`. All need Python 3 with numpy and Pillow, and Blender 5.3.

    $MM/examples/make.sh build ENGINE PICTURES OUT    # everything from nothing in about a minute, without a graphics card
    $MM/examples/make.sh draw ENGINE OUT armour cabin bark    # OUT/look-armour.png and so on; for the card see below

Several programs may use the card at once. `card.sh` in the `models-and-materials` folder picks the NVIDIA card and starts as soon as enough memory is free.
`ALONE=1` before the command waits until the others are done and keeps the card to itself: only for timings.
It ends a run after 300 seconds; `LIMIT=600` before the command allows more.

    $MM/card.sh $MM/examples/make.sh draw ...

A script of your own draws under `flock -s /var/tmp/godot-gpu.lock`, so that a timing can see it.

Then look for `Using Device` in the output. It must name the card that you meant.

## What made the difference

1. **Model what has an outline, and texture what is flat.** Panels, gaps, bolts and struts are geometry. A first tank plate with welds and
   bolts painted into the texture looked like a toy: the same six bolts every metre.
2. **One calm texture per kind of surface.** A paint texture should hold paint and nothing else. If one spot catches the eye, it catches the
   eye again on every repeat.
3. **Wear and dirt follow the model, not the texture.** Paint chips at edges, dust lies low, rain runs down. The model's vertex colours say
   where, and `worn_paint.gdshader` does the rest. One 1K paint set (2.8 MB on the card) then serves every vehicle in the game.
4. **All maps come from one height map.** Normal, AO and roughness that were made separately don't fit together, and the eye notices.
5. **Rounded edges everywhere.** No real edge is perfectly sharp. A 7 mm bevel catches the light, and a box without one looks like a box.

## A model that you already have

    blender -b --factory-startup -P $MM/examples/wear_on_model.py -- truck.glb truck_worn.glb --bevel-mm 5 --metres-uv --join
    blender -b --factory-startup -P $MM/examples/wear_on_model.py -- tank.glb tank_worn.glb

- **Clean parts without textures** (first line): rounds the outer edges, gives the paint 1 m per repeat, and joins the parts by material. A truck
  went from 95 parts to 16 and from 35,600 to 41,900 triangles, in half a minute.
- **One baked texture for the whole model** (second line): shape, parts and texture stay. Wear and dirt come as vertex colours, and `UV2` counts
  the metres, so the chips have the right size.
- **Leave `--join` out** for models with a turret, wheels or doors that move. Then all parts keep their name and place. Models with bones keep shape
  and bones in any case. Both were checked on one model each.
- **A model with vertex colours or a UV2 of its own** makes the tool stop, because it would overwrite them. `--replace` allows that.
- **The old file stays.** The tool writes a new one.

In the game, `dress.gd` gives the prepared model its worn paint. Colours, textures, glass and lights stay as they are:

    Dress.model(truck, Dress.paint("res://paint/paint"), 0.5, 0.6, ["Canvas", "Rubber"])    # wear, dirt, and what never chips

In C#, set the same values on a `ShaderMaterial` with `worn_paint.gdshader`. The shader needs grey clouds in `patches`, or nothing wears:

    var noise = new FastNoiseLite { NoiseType = FastNoiseLite.NoiseTypeEnum.SimplexSmooth, Frequency = 0.012f, FractalOctaves = 5 };
    Image clouds = noise.GetSeamlessImage(512, 512);
    clouds.GenerateMipmaps();
    material.SetShaderParameter("patches", ImageTexture.CreateFromImage(clouds));

Compare before and after, from the folder of a project with the paint set and the example scripts:

    ENGINE --display-driver offscreen --audio-driver Dummy --resolution 1600x900 --path . -s show.gd -- compare OUT.png truck.glb truck_worn.glb Canvas,Rubber

**What it can't do:** the truck gained a lot, a 3D-generated tank only a little. Wear makes a good shape believable, but soft, lumpy edges stay
soft and lumpy. Such a model is better built again from panels, as in the first example.

## From a picture to a material

**1. Draw the surface** with agy, in an ignored folder. The wording matters: flat, even light, no shadows, seamless, and the real size.

    env -u GEMINI_API_KEY -u GOOGLE_API_KEY agy --model gemini-4-neon-xhigh --mode auto --disable-slash-commands --print-timeout 300s -p 'Use only
    your built-in image generator, once. No API CLI and no other tools. Save the picture as FOLDER/paint.png, aspect 1:1. A surface texture for a
    3D game, seen exactly from above, filling the whole frame: matte light grey anti-reflective paint on composite armour, about one metre by one
    metre of real surface. Only the paint itself: fine sprayed grain, faint scratches, a few soft stains. No bolts, no seams, no edges, no text.
    Flat colour only: completely even light, no shadows, no highlights, no vignette. The pattern continues seamlessly over all four edges.'

**2. Draw its height map**, with the first picture as the reference. This works far better than reading height from brightness: hand marks,
stains and lichen disappear, and every screw stays where it was.

    ... -p 'Use only your built-in image generator, once, with the picture FOLDER/paint.png as the reference. [...] Draw the height map of
    exactly this surface: the same framing, every detail at the same place and the same size. Grey values only: white is the highest point,
    black is the deepest, flat areas an even middle grey. No light, no shadows, no colour; stains must not show. [Say what stands out and what
    lies deep.] Save it as FOLDER/paint_height.png'

**3. Calculate the maps.** `--metres` is the width of the real surface, `--relief-mm` the height from the deepest to the highest point. The three
materials of the examples:

    python3 $MM/height_to_maps.py --colour paint.png --height paint_height.png --out GAME/paint/paint --metres 1 --relief-mm 1.2 --roughness 0.6 --grain 1 --flatten-light 0
    python3 $MM/height_to_maps.py --colour bark.png --height bark_height.png --out GAME/bark/bark --metres 1.1 --relief-mm 40 --roughness 0.9 --grain 0.35
    python3 $MM/height_to_maps.py --colour cloth.png --height cloth_height.png --out GAME/cloth/cloth --metres 0.2 --relief-mm 0.8 --roughness 0.85 --one-colour --flatten-light 0

It writes `_basecolor`, `_normal`, `_orm` and `_height`, and the import settings beside them. `--flatten-light` takes drawn shadows out of the
colour, so leave it at 0 where there are none. `--one-colour` is for fine weaves. `--wear` and `--dirt` put bare metal and dirt into the maps
themselves, for surfaces without modelled edges, such as a floor.

**4. Check.**

    python3 $MM/check_material.py --albedo paint_basecolor.png --normal paint_normal.png --height paint_height.png --orm paint_orm.png --metres 1 --nearest 1
    python3 $MM/check_material.py --model tank.glb --length 7.5

A warning is a question, not a fault. The paint of the examples gets four: small steps at the edges of its height and AO maps, and stains that
happen to lie deep. None of them shows in the picture.

**5. Use it.** Without wear, an `ORMMaterial3D` with the three maps is enough. For painted metal, take `worn_paint.gdshader`.

**6. Look at it on the NVIDIA card**, from as near as the player gets, and once from far away to see repeats.

## Import settings: check these in every game

An import without the editor window (`--headless --import`) leaves pictures as "Lossless", without mipmaps and not marked as normal maps. The
editor corrects that when it first sees a picture used in 3D, but agents never open the editor. The result: surfaces that shimmer in the
distance and take four to eight times the memory. `height_to_maps.py` writes the right settings, and `check_material.py` reads them. For a
whole project:

    # Pictures without mipmaps: right for menus, wrong for surfaces.
    find PROJECT -name .godot -prune -o -name '*.png.import' -exec grep -L 'mipmaps/generate=true' {} +
    # Pictures that lie uncompressed on the card.
    find PROJECT -name .godot -prune -o -name '*.png.import' -exec grep -l 'compress/mode=0' {} +
    # Normal maps that aren't marked as such. Adjust the names to the project.
    find PROJECT -name .godot -prune -o \( -iname '*_n.png.import' -o -iname '*normal*.png.import' \) -exec grep -L 'compress/normal_map=1' {} +

A hit is a question here, too. A game that builds texture arrays in code may need "Lossless", and a lossless normal map is a little more
exact. It costs 5.6 MB instead of 1.4 MB for 1024 × 1024, though.

| Map | `compress/mode` | `mipmaps/generate` | `compress/normal_map` | also |
|---|---|---|---|---|
| Colour | 2 (VRAM Compressed) | true | 0 | |
| Normal | 2 | true | 1 | green points up; don't flip it |
| ORM | 2 | true | 2 | `roughness/mode=3`, `roughness/src_normal` = the normal map, so metal doesn't glitter far away |

## Four examples

### A tank plate (`armour.py`; `look-armour.png`, `look-armour_close.png`)

- **Model:** 12 → 21,448 triangles. Panels with real gaps over a dark hull, 7 mm bevels, a sensor head, a hatch, tow lugs, grilles, a light strip.
- **Material:** one calm grey paint, 1 m per repeat. The second colour comes from the vertex colours, so a team colour needs no new texture.
- **Vertex colours:** red = near an edge, green = dirt collects here, blue = second colour. They are masks, not colours. `make()` in `panels.py`
  calculates them from the shape. A mesh without them counts as white: worn, dirty and in the second colour everywhere.
- **Join the parts by material** before the export (`join()` in `panels.py`): 4 parts instead of 73. With 64 plates in the picture,
  the processor needed 0.36 ms per frame instead of 4.34 ms, and the card about the same (1.33 and 1.23 ms).
- **Glass:** flat black glass looks like a hole. Put it deep into a frame (`ring()`), curve it (`dome()`), and give it something to mirror: metallic
  1.0, roughness 0.05, a blue-grey colour and a trace of emission.
- **Lights** lie in a dark channel. Without one they look like tape.
- **What to look out for:** chips on every edge look as fake as none at all, so broad clouds in the shader leave long stretches untouched. A dark
  rim of the same width around every chip looks like a comic.
- **A marking gives the eye a size.** The "C-07" is a `Label3D` with `shaded` on. A `Decal` works too.
- **Modern instead of World War II:** cool light grey with one clear accent colour, slanted large panels, two sunk screws per panel, sensors, thin
  lights. Olive green with rows of rivets says 1943, however good the texture is.

### A cabin interior (`cabin.py`, `screens.py`; `look-cabin_plain.png`, `look-cabin.png`, `look-cabin_close.png`)

- **Model:** 96 → 83,878 triangles, the tread plate and the keys being the largest part. That's fine for a room that is only drawn while the
  player is inside.
- **Material:** the same grey paint as the tank plate, with less grain and hardly any wear (0.08, so only a few corners chip). Dark parts, plastic
  and orange accents need no texture of their own. The seat has a woven fabric, 20 cm per repeat, and the screens and keys have drawn pictures.
- **The first version was wrong:** cream walls with rivets in the texture looked like a submarine from 1943. Now the walls are panels with
  slanted joints and real gaps, and a thin light strip runs all around.
- **Things that somebody uses** make the room believable: screens with real contents, keys with legends, guarded switches, a stick, belts, cables
  with clamps, a handle, a fire extinguisher. Everything needs a visible mount. A headrest without posts seems to float, and belts that
  end on the cushion look like tape. They need a buckle and a place where they disappear.
- **Light does half the work:** one `AreaLight3D` in the roof lamp, a faint blue `OmniLight3D` for the glow of the screens, dim blue ambient light,
  and `ssil_enabled` for the corners. In even light the same room looks like a test scene. Screens must be matt (roughness 0.45, specular 0.2),
  or they show the lamp instead of the map.
- **Speckled shadows:** a large light makes soft shadows, and with the default quality they are grainy. This line under `[rendering]` in
  `project.godot` removes nearly all of it: `lights_and_shadows/positional_shadow/soft_shadow_filter_quality=5`. It takes more card time for
  every light with a shadow, so measure it in your own scene.

### Bark (`bark.py`; `look-bark.png`, `look-bark_close.png`, `look-bark_tall.png`)

- **Three stages in `look-bark.png`:** a plain tube, the same tube with the texture, and bark that really moves the surface, so the outline is rough
  as well. 576 → 80,000 triangles for 2.2 m of trunk. The texture alone does most of it.
- **Against repeats:** the texture turns slowly around the trunk as it rises, and moss is stronger on one side and near the foot. In
  `look-bark_tall.png`, 5.5 m high, the left trunk has the moss and the right one doesn't. From afar, the pattern still shows higher up.
- **For a forest that's too much.** Use this form for trees within a few metres and let Godot's automatic LOD do the rest, or use the
  height map only for the normal map.

### A gloved hand (folder `glove` beside the release; `glove/shots/`)

For something this close to the eye, repeating textures aren't enough. The fine shape is modelled once in full and then baked onto a light model:

1. **Bones first.** Each finger bone is a line that touches the stick. That gives a hand which really holds something, and not one that floats.
2. **A soft body around the bones** from distance fields on a 0.5 mm grid, then pads, seams, stitches and folds as heights on it: 1.2 million faces.
3. **A light model** of 12,000 triangles, onto which Blender bakes the normal map and the AO of the full one. Flat parts, hard rims and tiny
   stitches then cost nothing.
4. **Leather and knit** go into the normal map in millimetres, from pictures drawn with agy.

- **Every fold is a drawn line.** Folds from noise look like dents, and a noisy sleeve looks like fur.
- **Different materials need different brightness and roughness,** or pads, leather and cloth melt into one grey at arm's length.
- **Fine patterns need pixels.** Knit with 0.7 mm per stitch had under 5 pixels a stitch and showed ripples that aren't there. With 1.25 mm, 8 pixels
  and half the relief they're gone. Sample the pattern from a finer picture, and don't shrink it to the map's pixels first.
- **The left hand is the right one with scale x = -1.** Godot turns faces and normal maps the right way round: 0.03 % of the pixels differ.
- **Measure the grip:** the glove is pressed 0.9 mm into the stick at most, and no finger floats. `glove/scripts/measure.py` checks it.
- **Cost:** 9 minutes of processor time from nothing. It has no bones for animation: it holds one stick in one pose.

## What didn't work

| Tried | What happened | Do this instead |
|---|---|---|
| Bolts, welds and panel gaps in the repeating texture | The same bolts every metre. It looks like a toy. | Model them |
| Maps from the brightness of the colour picture | Stains become dents, and light bolts become holes | Let agy draw the height map from the picture |
| `forge pbr` (Tatami, Apache-2.0) on a rented T4: two sets in 9 minutes | Bark: good, with cleaner heights than drawn ones. Metal wall: raised screws became holes, and the relief is weak. L4 and A100 weren't available. | Fine for stone, bark and soil. Not needed for these examples. |
| `forge pbr`'s clean-up of the edges (`.4`) | It flattens real grooves near the border | `--keep-edges`, from `.5` on |
| TRELLIS 2 for a hand | Only what the picture showed came out right, with holes between the fingers, no bones and a wrong size. Its texture step uses `nvdiffrast`, whose licence allows research only. | Model it. Don't put TRELLIS results into a game before that is settled. |
| Vertex colours from Blender | Godot saw only white. Blender writes an all-white set first unless yours is active *and* the render colour. | Set `color_attributes.active_color_name` and `render_color_index`. The check warns. |
| Masks in the vertex colours, with the imported material | Bumpers in black and red: Godot multiplies vertex colours into the colour of every imported material | Turn `vertex_color_use_as_albedo` off. `dress.gd` does. |
| A height map for a fine, regular weave | agy drew the threads a little beside those in the colour picture | `--one-colour` |
| A shader that gets its code after the material is in use | The object stays grey without any message, as in Godot 4.8 | Set `shader.code` first. Fixed in `.5`. |
| Bare metal on all raised points | It covered whole bolts and looked like snow | Only at edges, broken up by clouds |
| agy, now and then | "503 No capacity available" | Wait. It tries again by itself. |

## Limits

- **Texture size:** agy draws 1024 × 1024. That is enough for 1 m of surface seen from 1 m away or more (about 10 pixels per centimetre).
  For something in the player's hand, use a smaller piece of surface per repeat rather than a bigger picture.
- **Memory for 1024 × 1024 with mipmaps:** colour or ORM 0.7 MB, normal map 1.4 MB, so 2.8 MB for a set. Four times that for 2048, sixteen
  times for 4096. Uncompressed it's 5.6 MB for each map.
- **An 8 GB card:** Flintwake keeps its own use below about 80 to 85% of the card's memory, so roughly 6.5 GB. Fifty 1K sets are 140 MB, but fifty 4K sets are
  2.2 GB. Prefer many small sets to a few huge ones.
- **Triangles** on the RTX 4060 Laptop, at 1920 × 1080 with one sun and its shadow. `measure.gd` puts the worn paint on every part. One run each, on a
  busy laptop:

  | In the picture | Triangles drawn | Card | Processor |
  |---|---|---|---|
  | 1 tank plate | 21,448 | 0.26 ms | 0.15 ms |
  | 64 plain boxes | 768 | 0.34 ms | 0.14 ms |
  | 64 tank plates, joined | 1,373,000 | 1.33 ms | 0.36 ms |
  | 64 tank plates in 73 parts each | 1,043,000 | 1.23 ms | 4.34 ms |
  | 64 trunks of 5.5 m with automatic LOD | 1,796,000 | 2.31 ms | 0.21 ms |
  | 64 trunks of 5.5 m without LOD | 9,677,000 | 9.41 ms | 0.44 ms |

  So finished vehicles are cheap, and separate parts are what costs. The joined plate got no simpler with distance: automatic LOD changed
  nothing there. For hundreds of vehicles, export a second, simple model.
- **Not tried:** AMD cards, Windows, skin with light shining through it, worn paint on moving figures, 4K sets.

## What the check can and can't see

`check_material.py` warns about seams at the edges, light painted into the colour, a normal map that doesn't fit the height map or whose
green channel is flipped, roughness that is the same everywhere, too few pixels per metre, wrong import settings and, for models, a wrong size,
missing or stretched UVs, parts with much finer or coarser textures than the rest, and vertex colours that Godot won't see.

- **Let the picture settle before you judge it.** With TAA and a still camera, `.4` needs 80 frames after a camera cut. Earlier, soft shadows show a
  checkerboard of single pixels: 1.05 % of the pixels were visibly off after 10 frames, 0.18 % after 40 and none after 80. `.5` settles within 17.
- **It can't see whether something looks good.** The first toy-like tank plate passed without a warning. Look at a picture on the NVIDIA card.
- **It can't see repeats.** A single stain in the middle is no seam, but it stands out on every repeat. Look at a large surface from afar.
- **Light from one side is an estimate.** A surface with a real gradient, such as a wall that gets darker below, also triggers it.
- **A rebuilt model in a running game:** `asset_reload`. On `.4`, an instance with a group, script or material of its own gets only the new
  meshes. New parts and moved parts are left out without a word, so load the scene again there. `.5` brings them.
- **Engine tools that help here:** `scene_lint` finds missing and stretched UVs in a running scene but no inside-out faces.
  `render_pixel_probe` finds those. In `visual_diff`, read `max_flip` and not the mean, which hides small changes.
