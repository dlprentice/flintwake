# Look at a running game instead of starting it again

`tools/flintwake/look.py` keeps one game waiting at the moment you care about. You change a shader, a texture or a model, and
see old beside new a few seconds later. It needs no engine change and works from `4.8.0.1-flintwake.4` on, with a project or
an export, in C# or GDScript.

Measured with a large C# game at 1920x1080 on an RTX 4060 Laptop:

| | A new start for every picture | A waiting game |
|---|---|---|
| From a changed shader to the picture | 37 to 63 s, plus any wait for the card | about 10 s, no line |
| One more camera | another start | 1 to 2 s |
| Which object and which shader is this pixel? | reading code | 0.5 s |

A waiting game takes 0 % of the processor, about 3 GB of memory and 0.9 GB on the card.

## Give your game a moment to stop at

Let the game go to the place by itself behind an option of its own, and say so in the log:

```csharp
public override void _Ready()
{
    foreach (string option in OS.GetCmdlineUserArgs())   // everything after "--"
        if (option.StartsWith("--moment="))
            GoTo(option["--moment=".Length..]);
}

private async void GoTo(string moment)
{
    LoadMoment(moment);                                  // your own code: place the player, the enemies, the time of day
    for (int i = 0; i < 30; i++)
        await ToSignal(GetTree(), SceneTree.SignalName.ProcessFrame);   // not RenderingServer.FramePostDraw
    GD.Print($"MOMENT {moment}");
}
```

## A round of work

```bash
export FLINTWAKE_ENGINE=/path/to/godot.linuxbsd.editor.x86_64.llvm.mono    # for an export: the ...llvm.profile.mono program
dotnet build
look.py start hull . --until "MOMENT bridge" --skip-drawing -- --moment=bridge
look.py sheet hull before --view game --view "side:3,1.5,4>0,1,0@50" --around Tank/Hull --radius 4
look.py pixel hull 960 540                          # node, surface, shader and what lies behind it
#   ... edit Shaders/Hull.gdshader and paint a new res://art/hull.png ...
look.py reload hull res://Shaders/Hull.gdshader res://art/hull.png
look.py sheet hull rust-1                           # the same views, old beside new, with a receipt (.json)
look.py set hull Sun rotation_degrees=[-20,40,0]    # try a value without touching a file
look.py step hull 30                                # play on for half a second
look.py stop hull
```

Then open the sheet `look-hull/rust-1.png`. `--view NAME:CAMERA>TARGET@FOV` stands anywhere, `--around NODE` gives six fixed
views, so a model always looks out of the same angles.

Check the exit code. A reload returns 1 if a file changed no live resource, a model kept a part in its old place,
or the engine reported a shader failure. It checks each file separately. The next sheet still saves the pictures for
diagnosis. On an incomplete reload or invalid render it returns 1 and leaves the last good comparison in place.
Read the JSON fields `reload_issues`, `invalid_views` and `render_valid`. Fix the file and reload it again, or restart if
the edit needs a fresh import. A good result only covers errors the engine can detect. Older builds may miss a
graphics compiler rejecting a shader.

The sheet also says how much of each picture changed. 0.1 to 0.2 % is nothing: between two looks a few pictures pass, so grain,
smoothing and whatever moves by itself differ a little, also when no file changed.

## What `pixel` tells you

The nearest surfaces along the ray with node, triangle, material and shader. From `4.8.0.1-flintwake.5` on also: the values set on that shader,
the HUD elements drawn over the pixel (topmost first), and particles, decals, fog, labels and sprites that may lie in front. Of those
only the outline is known, so the pixel itself can still be transparent.

## What it can't do

- **C# code** needs `dotnet build` and a new start after edits. For a project with a root `.csproj`, `start` checks the
  game's own Debug assembly against local C# and MSBuild files, including add-ons. This timestamp check cannot see
  external projects, deleted files or edits that preserve timestamps. Rebuild when in doubt. Use `--anyway` to override it.
- **Go back in time:** plain C# fields aren't saved by `snapshot_restore`. Start again with `--until`; with `--skip-drawing`
  that is mostly loading time.
- **`--skip-drawing`** leaves out what one picture hands to the next: GPU particles, eye adaptation, SDFGI and other light
  that builds up. If they matter, start without it.
- **Timings, films and tests** belong into a run of their own.

## Films, tests and timings: load first, then take the card

A run of its own should hold the card only while it draws. `turn.py` starts the program at once, lets it load, stops it when it says that it's ready,
gets in line, and lets it go on when it's its turn. Shared runs draw side by side, so that line is short unless somebody times something:

```bash
turn.py --ready "MOMENT bridge" -- $FLINTWAKE_ENGINE --path . --display-driver offscreen --audio-driver Dummy --fixed-fps 60 --write-movie film.avi -- --moment=bridge
turn.py --ready "MOMENT bridge" --alone -- ...      # a timing: nobody else on the card
turn.py -- python3 my_test.py                       # nothing to load: waits for room and its turn, then starts
```

- **`--ready`** is any text your game prints when everything is loaded. It stands still right after that line, perhaps for minutes, so don't measure
  real time across it. Leave some pictures between the line and the first one that counts.
- **Shared is the default:** any number of runs draw at once. Timings need the card alone (`--alone`), and so does a run that fills
  or loses the card on purpose, because it takes the programs of the others with it.
- **One program loads at a time.** Loading waits for an existing exclusive turn. If a timing starts later, the
  loader checks every 100 ms and pauses the process. For strict measurements, start the timing before any loaders.
- **A program that stands still keeps its memory,** on the card too. The next one therefore loads only when 3 GB are free there (`--card-memory`).
- **Room first.** Without `--ready` it starts when 1.5 GB are free on the card. `--memory` (6) is the system memory it waits for.
- At the end it says how long it loaded, waited and had the card. Exit code 75 means no turn: no result, try again later.

## Several agents on one card

Runs share the card (`flock -s` on `/var/tmp/godot-gpu.lock`); each starts once 1.5 GB of its memory and 4 GB of system memory are free.
`look.py start` also waits for `--memory` (6 GB). A look waits for nobody who shares the card, never runs beside somebody who has it
alone, and leaves a gap of 20 s when somebody waits for the card alone. Aim for at most 10 s per look. A slow draw keeps
the lock while finishing. If it still hasn't finished after 30 s the game ends. At most two games wait on one machine.
Commands for one named game run one at a time. Its 10 idle minutes start when the last command finishes, including
any wait in line. Pictures of a run beside it stay the same bit by bit, and a waiting
game doesn't change timings (at most 0.012 ms between the medians of three views). It does keep its 0.9 GB on the card: before
you time a game that nearly fills the card, end the waiting ones (`look.py list`, `look.py stop NAME`).
