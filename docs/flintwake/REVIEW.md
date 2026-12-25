# Have a film of your game reviewed, and know what the answer is worth

`tools/flintwake/review.py` measures what can be measured, prepares a film so that models really see and hear it, and hides a
false picture and a false sound in the copy they get. A reviewer who misses them has missed others of that kind too.

Tried on six seconds of a tank game: both models found both hidden faults and named the same real one, a cabin that flashes white 3.75 times
a second, with the exact pictures. The measurement had already found it without a model. Each answer took 11 to 12 minutes on a busy evening.

```bash
review.py prepare film.mp4 look-1 --from 20 --seconds 6
#   read the facts, look at look-1/sheet.jpg yourself
review.py ask look-1 "Which moments would disturb a player, and why?" --context "The gunner's seat of a tank, then below deck"
review.py show look-1                               # every answer again
```

## In this order

1. **Facts first.** `prepare` prints them, and they need no model: repeated and black pictures, sudden changes of brightness, silence,
   clipping, loudness, and the part of the picture that flashes more than three times a second. From about 0.25 on that can
   hurt people with photosensitive epilepsy.
2. **Then your own eyes.** `sheet.jpg` shows 20 pictures of the piece. `pictures/` holds every one, by number.
3. **Then the models,** for what can't be measured: is it clear, does it feel right, what is ugly, what is confusing.
4. **Then the strips.** Each finding comes with a strip of the pictures it names, taken from your film without the hidden faults. Open
   it before you change anything. What isn't in the strip isn't in the game.

## What makes an answer good

- **Short pieces.** Six seconds at 30 pictures a second arrive picture by picture. Above 240 pictures only every second, third or later one is shown.
- **A question about the player,** not about your code: "Can you tell where the shot came from?"
- **Context, but no hope.** Say what happens. Don't say what you changed or what you want to hear.
- **"No findings"** counts only from a reviewer who found the hidden faults.
- **The judgement may speak of the hidden faults** as if they were yours. The lines above it say what was hidden, and where.
- **`NO ANSWER`** is no result. Ask again; don't take it for approval.

A model is no player. Whether a game is fun, only people can say.
