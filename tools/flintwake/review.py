#!/usr/bin/env python3
"""review.py: let models review a film of a game, and find out whether they really saw and heard it.

    review.py prepare FILM FOLDER [--from SECONDS] [--seconds 6]
    review.py ask FOLDER "What should they judge?" [--model gemini-4-neon-xhigh] [--context "What the player is doing"]
    review.py show FOLDER

`prepare` writes a film in which every picture stands for half a second and carries its number, the sound with its spectrogram, and
facts.json: what can be measured (repeated and black pictures, flashing, loudness, clipping, gaps). Read the facts first, they need no model.
It also hides one false picture and, if there is sound, one false sound in the copy for the reviewers. Your film stays as it is.
`ask` asks each model once, and says whether it found the hidden faults. Who missed one has missed others of that kind too: don't take
"no faults" from such an answer. Every finding gets a strip of the pictures it names, so that you can see at once whether it's true.
Needs Linux, Python 3 with numpy and Pillow, ffmpeg, and for `ask` the signed-in program `agy`.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import pathlib
import random
import re
import subprocess
import sys
import time

MODELS = ["gemini-4-neon-xhigh", "gemini-helium-xhigh"]
MOST = 240  # Numbered pictures: two minutes at half a second each. More doesn't arrive whole.
PART = 60  # In one file. A reviewer who opens a longer one in pieces can ask for a time after its end, and that ends the whole review.
LARGEST = 13_000_000  # Bytes. Larger files are left out by the reviewer's program without a word.
WIDTH = 1280
RATE = 48000

SCHEMA = {
    "type": "object",
    "required": ["watched_to_the_end", "heard", "findings", "judgement"],
    "properties": {
        "watched_to_the_end": {"type": "boolean"},
        "heard": {"type": "string", "description": "Three sounds with their time in seconds, or: no sound"},
        "findings": {"type": "array", "items": {
            "type": "object",
            "required": ["kind", "first", "last", "what", "weight"],
            "properties": {
                "kind": {"type": "string", "enum": ["picture", "sound", "play"]},
                "first": {"type": "number", "description": "picture and play: number of the first picture. sound: second where it begins"},
                "last": {"type": "number", "description": "the same for the end"},
                "what": {"type": "string"},
                "weight": {"type": "string", "enum": ["breaks it", "disturbs", "small"]},
            }}},
        "judgement": {"type": "string", "description": "The answer to the question that was asked"},
    },
}
PROMPT = """ASSIGNMENT: review a piece of a game. You are a reviewer; change nothing and run no commands. Use only your file viewer, on the files in this folder.

{files}

{context}THE QUESTION: {question}

Open one file at a time: of several at once, some are left out. Open all numbered films, in order, each with 2 pictures a second (FPS=2). Go through them picture by
picture. Compare each picture with the one before it: something that jumps, stands still, is missing, is the
wrong way round, flickers or doesn't belong there is a finding, also when it lasts for only a few pictures. {sound}Name pictures by the number that is burned into them.
Only write down what you have seen or heard yourself. If you aren't sure, leave it out. If there is nothing, an empty list is a good answer.
Then answer the question in `judgement`, in plain words, with the numbers of the pictures that led you to it."""


def end(text: str, code: int = 1):
    print(text, file=sys.stderr)
    raise SystemExit(code)


def ffmpeg(*words, **options) -> subprocess.CompletedProcess:
    done = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-y", *map(str, words)], capture_output=True, **options)
    if done.returncode:
        end("ffmpeg: " + done.stderr.decode(errors="replace")[-1500:])
    return done


# --- What can be measured -----------------------------------------------------------------------------------------------

def runs(flags) -> list[tuple[int, int]]:
    """First and last index of each stretch of true values."""
    found, begin = [], None
    for i, flag in enumerate([*flags, False]):
        if flag and begin is None:
            begin = i
        elif not flag and begin is not None:
            found.append((begin, i - 1))
            begin = None
    return found


def flashing(tiles, fps: float) -> float:
    """The largest part of the picture that flashes more than three times within one second. A rough check: from 0.25 on have it tested properly."""
    import numpy as np

    count, parts = tiles.shape
    pairs = np.zeros((count, parts))
    for part in range(parts):  # A flash is a change of brightness by a tenth and back again.
        low = high = tiles[0, part]
        direction = 0
        for i in range(1, count):
            value = tiles[i, part]
            low, high = min(low, value), max(high, value)
            if direction <= 0 and value - low >= 0.1:
                pairs[i, part] = direction != 0
                direction, high, low = 1, value, value
            elif direction >= 0 and high - value >= 0.1:
                pairs[i, part] = direction != 0
                direction, high, low = -1, value, value
    second = max(1, round(fps))
    total = np.vstack([np.zeros((1, parts)), np.cumsum(pairs, 0)])
    windows = total[np.minimum(np.arange(count) + second, count)] - total[:count]
    return float((windows / 2 > 3).mean(1).max())


def measure_sound(sound, begin: float) -> dict:
    import numpy as np

    level = np.abs(sound).max(1)
    step = RATE // 100
    loud = np.array([level[i:i + step].max() for i in range(0, len(level) - step, step)] or [0.0])
    gaps = [(round(begin + a / 100, 2), round(begin + (b + 1) / 100, 2)) for a, b in runs(loud < 0.001) if b - a >= 30]
    cut = [a for a, b in runs(level >= 0.999) if b - a >= 2]
    sides = np.sqrt((sound ** 2).mean(0)) + 1e-9
    return {
        "silent_from_to_s": gaps[:20], "clipped_places": len(cut), "first_clipped_s": round(begin + cut[0] / RATE, 2) if cut else None,
        "left_louder_than_right_db": round(float(20 * np.log10(sides[0] / sides[1])), 1),
    }


# --- Preparing ----------------------------------------------------------------------------------------------------------

def spoil_picture(picture, before, how: str, place: tuple[int, int]):
    import numpy as np

    if how == "mirrored":
        return picture[:, ::-1]
    if how == "frozen":
        return before
    size, (x, y) = picture.shape[0] // 9, place
    spoiled = picture.copy()
    squares = (np.indices((size, size)).sum(0) // max(1, size // 4)) % 2
    spoiled[y:y + size, x:x + size] = np.where(squares[..., None], (200, 40, 200), (25, 25, 25))
    return spoiled


def finish(encoder) -> None:
    if encoder:
        encoder.stdin.close()
        if encoder.wait():
            end("ffmpeg could not write the film for the reviewers")


def prepare(o) -> None:
    import numpy as np
    from PIL import Image, ImageDraw

    film, folder = pathlib.Path(o.film).resolve(), pathlib.Path(o.folder)
    if folder.exists() and any(folder.iterdir()):
        end(f"{folder} isn't empty. Take a new folder for each film, so that old and new answers stay apart.")
    told = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(film)], capture_output=True, check=True).stdout)
    video = next((x for x in told["streams"] if x["codec_type"] == "video"), None) or end(f"{film}: no picture")
    has_sound = any(x["codec_type"] == "audio" for x in told["streams"])
    up, down = map(int, video["avg_frame_rate"].split("/"))
    fps = up / down
    width = min(WIDTH, video["width"]) // 2 * 2
    height = round(video["height"] * width / video["width"]) // 2 * 2
    first = round(o.begin * fps)
    count = round(o.seconds * fps)
    every = max(1, -(-count // MOST))
    given = folder / "in"
    given.mkdir(parents=True)
    dice = random.Random(o.seed)

    raw = ["-ss", o.begin, "-i", film, "-frames:v", count, "-vf", f"scale={width}:{height}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    small, tiles, same = [], [], []
    before = b""
    source = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", *map(str, raw)], stdout=subprocess.PIPE)
    size = width * height * 3
    while len(data := source.stdout.read(size)) == size:  # First look: only measure.
        picture = np.frombuffer(data, np.uint8).reshape(height, width, 3)
        grey = (picture[::4, ::4] @ np.array([0.2126, 0.7152, 0.0722])) / 255
        rows, columns = grey.shape[0] // 8 * 8, grey.shape[1] // 8 * 8
        tiles.append((grey[:rows, :columns] ** 2.2).reshape(8, rows // 8, 8, columns // 8).mean((1, 3)).ravel())
        small.append(grey[::4, ::4])
        same.append(data == before)
        before = data
    source.wait()
    count = len(small)
    if count < 8:
        end(f"Only {count} pictures from second {o.begin} on.")
    small, tiles = np.array(small), np.array(tiles)
    moving = np.abs(np.diff(small, axis=0, prepend=small[:1])).mean((1, 2))
    light = small.mean((1, 2))
    facts = {
        "film": str(film), "from_s": o.begin, "seconds": round(count / fps, 2), "fps": round(fps, 3), "size": [video["width"], video["height"]],
        "first_picture": first, "pictures": count, "every": every,
        "repeated_pictures": [[first + a, first + b] for a, b in runs(same)][:40],
        "black_pictures": [[first + a, first + b] for a, b in runs(small.max((1, 2)) < 0.02)][:20],
        "brightness_jumps": [first + i for i in range(1, count) if abs(light[i] - light[i - 1]) > 0.1][:40],
        "part_of_the_picture_that_flashes": round(flashing(tiles, fps), 2),
    }

    # One false picture, not at the ends, where something moves. It lasts long enough to be in the numbered film.
    lasts = max(3, every * 2)
    places = [i for i in range(count // 8, max(count // 8 + 1, count - count // 8 - lasts))]
    how = dice.choice(["mirrored", "strange square"] + (["frozen"] if moving.mean() > 0.004 else []))
    if how == "frozen":
        lasts = max(6, every * 3)
        places.sort(key=lambda i: -moving[i:i + lasts].mean())
        places = places[:max(1, len(places) // 5)]
    at = dice.choice(places)
    corner = (dice.randrange(width // 6, width * 5 // 6 - height // 9), dice.randrange(height // 6, height * 5 // 6 - height // 9))
    hidden = {"picture": {"how": how, "first": first + at, "last": first + at + lasts - 1}}

    numbers = "drawtext=text='%{{eif\\:n*{every}+{begin}\\:d}}'" + f":x=12:y=12:fontsize={height // 18}:fontcolor=yellow:box=1:boxcolor=black:boxborderw=6"
    rgb = ["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}"]
    rate = f"{int(LARGEST * 8 * 0.9 / (PART / 2) / 1000)}k"
    encoder = ["-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p"]
    real = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-y", *rgb, "-r", f"{up}/{down}", "-i", "-", *encoder, "-crf", "23", "-maxrate",
                             f"{min(9000, int(LARGEST * 8 * 0.8 / (count / fps) / 1000))}k", "-bufsize", "4000k", str(folder / "silent.mp4")], stdin=subprocess.PIPE)
    source = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", *map(str, raw)], stdout=subprocess.PIPE)
    (folder / "pictures").mkdir()
    before = slow = None
    for i in range(count):
        picture = np.frombuffer(source.stdout.read(size), np.uint8).reshape(height, width, 3)
        Image.fromarray(picture).resize((480, round(480 * height / width))).save(folder / f"pictures/{first + i}.jpg", quality=88)  # The true ones, for the strips.
        if at <= i < at + lasts:
            picture = spoil_picture(picture, before, how, corner)
        else:
            before = picture
        data = picture.tobytes()
        real.stdin.write(data)
        if i % (every * PART) == 0:
            finish(slow)
            last = min(i + every * PART, count) - 1
            slow = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-y", *rgb, "-r", "2", "-i", "-", "-vf", numbers.format(every=every, begin=first + i), *encoder, "-g", "4", "-crf", "20",
                                     "-maxrate", rate, "-bufsize", rate, str(given / f"pictures-{first + i:06}-to-{first + last:06}.mp4")], stdin=subprocess.PIPE)
        if i % every == 0:
            slow.stdin.write(data)
    source.stdout.close()
    source.wait()
    finish(slow)
    finish(real)

    if has_sound:
        data = ffmpeg("-v", "error", "-ss", o.begin, "-t", count / fps, "-i", film, "-vn", "-ac", 2, "-ar", RATE, "-f", "f32le", "-").stdout
        sound = np.frombuffer(data, np.float32).reshape(-1, 2).copy()
        facts["sound"] = measure_sound(sound, o.begin)
        report = ffmpeg("-ss", o.begin, "-t", count / fps, "-i", film, "-vn", "-af", "ebur128=peak=true", "-f", "null", "-").stderr.decode(errors="replace").split("Summary:")[-1]
        for key, word in (("loudness_lufs", "I:"), ("loudness_range_lu", "LRA:"), ("true_peak_db", "Peak:")):
            value = re.search(rf"{word}\s+(-?[\d.]+|-?inf)", report)
            facts["sound"][key] = float(value[1]) if value else None
        piece = int(0.18 * RATE)  # A hole of 0.18 s where it's loud.
        spots = range(RATE // 2, len(sound) - RATE // 2 - piece, RATE // 20)
        power = sorted(spots, key=lambda i: -float((sound[i - piece:i + 2 * piece] ** 2).mean()))
        if power and float(np.abs(sound[power[0]:power[0] + piece]).max()) > 0.02:
            i = dice.choice(power[:max(1, len(power) // 5)])
            sound[i:i + piece] = 0
            hidden["sound"] = {"how": "a hole of 0.18 s", "first": round(o.begin + i / RATE, 2), "last": round(o.begin + (i + piece) / RATE, 2)}
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i", "-", "-sample_fmt", "s16", str(given / "sound.flac")], input=sound.tobytes(), check=True)
        ffmpeg("-i", given / "sound.flac", "-lavfi", "showspectrumpic=s=1600x600:legend=1:scale=log:fscale=log", given / "spectrogram.png")
        ffmpeg("-i", given / "sound.flac", "-lavfi", "showwavespic=s=1600x300:split_channels=1", "-frames:v", 1, given / "waveform.png")
        ffmpeg("-i", folder / "silent.mp4", "-i", given / "sound.flac", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", given / "clip.mp4")
        (folder / "silent.mp4").unlink()
    else:
        (folder / "silent.mp4").replace(given / "clip.mp4")

    shown = sorted({round(i * (count - 1) / 19) for i in range(20)})
    tall = round(480 * height / width)
    sheet = Image.new("RGB", (4 * 480, -(-len(shown) // 4) * tall))
    for n, i in enumerate(shown):
        one = Image.open(folder / f"pictures/{first + i}.jpg")
        ImageDraw.Draw(one).text((6, 4), str(first + i), fill="yellow", stroke_width=2, stroke_fill="black", font_size=22)
        sheet.paste(one, (n % 4 * 480, n // 4 * tall))
    sheet.save(folder / "sheet.jpg", quality=88)
    for file in given.iterdir():
        if file.stat().st_size > LARGEST:
            end(f"{file} is too large for the reviewers ({file.stat().st_size / 1e6:.1f} MB). Take a shorter piece.")
    (folder / "facts.json").write_text(json.dumps(facts, indent=1))  # `ask` starts only with these: not after a refusal.
    (folder / "hidden.json").write_text(json.dumps(hidden, indent=1))
    print(json.dumps(facts, indent=1))
    print(f"\nLook at {folder / 'sheet.jpg'} yourself first. Then: review.py ask {folder} \"QUESTION\"")


# --- Asking -------------------------------------------------------------------------------------------------------------

def near(found: dict, fault: dict, slack: float) -> bool:
    return found["first"] - slack <= fault["last"] and found["last"] + slack >= fault["first"] and found["last"] - found["first"] <= 6 * (fault["last"] - fault["first"] + slack)


def judge(answer: dict, hidden: dict, every: int) -> dict:
    """Which hidden faults did it find? They are taken out of the findings, because the film doesn't have them."""
    seen, left = {}, []
    for found in answer["findings"]:
        kind = found["kind"]
        fault = hidden.get(kind)  # None for "play": that is about the game, never about a false picture, and always stays.
        if fault and near(found, fault, 0.35 if kind == "sound" else 2 * every + 1):
            seen[kind] = True
        else:
            left.append(found)
    return {"found_hidden": {kind: seen.get(kind, False) for kind in hidden}, "findings": left}


def ask_one(model: str, folder: pathlib.Path, prompt: str, limit: int) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "DISPLAY", "WAYLAND_DISPLAY")}
    given = (folder / "in").resolve()
    begun = time.time()
    problem = ""
    for _ in range(2):
        try:
            done = subprocess.run([os.environ.get("AGY", "agy"), "--model", model, "--mode", "plan", "--add-dir", str(given), "--print-timeout", f"{limit}s", "--output-format", "json",
                                   "--json-schema", json.dumps(SCHEMA), "-p", prompt], cwd=given, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=limit + 60)
        except subprocess.TimeoutExpired:
            problem = f"no answer within {limit} s"
            continue
        answer = read_answer(done.stdout)
        if answer:
            print(f"{model} answered after {time.time() - begun:.0f} s", file=sys.stderr, flush=True)
            return {"model": model, "seconds": round(time.time() - begun), "answer": answer}
        problem = (done.stdout[-600:] + done.stderr[-600:]).strip() or "an empty answer"
    return {"model": model, "seconds": round(time.time() - begun), "problem": problem}


def read_answer(text: str) -> dict | None:
    """The object with the findings, wherever the program has packed it."""
    def look(value):
        if isinstance(value, dict):
            if isinstance(value.get("findings"), list) and "judgement" in value:
                return value
            value = list(value.values())
        if isinstance(value, list):
            return next((x for x in map(look, value) if x), None)
        if isinstance(value, str) and "findings" in value:
            for begin in [m.start() for m in re.finditer(r"\{", value)][:50]:
                try:
                    if found := look(json.JSONDecoder().raw_decode(value[begin:])[0]):
                        return found
                except ValueError:
                    pass
        return None

    found = look(text)
    if found:
        found["findings"] = [x for x in found["findings"] if isinstance(x, dict) and all(isinstance(x.get(k), (int, float)) for k in ("first", "last"))]
    return found


def strip(folder: pathlib.Path, facts: dict, found: dict, target: pathlib.Path) -> bool:
    from PIL import Image, ImageDraw

    first, last = facts["first_picture"], facts["first_picture"] + facts["pictures"] - 1
    a, b = found["first"], found["last"]
    if found["kind"] == "sound":
        a, b = a * facts["fps"], b * facts["fps"]
    a, b = max(first, int(a) - 2), min(last, int(b) + 2)
    if a > b:
        return False
    shown = sorted({round(a + (b - a) * i / 7) for i in range(8)})
    images = [Image.open(folder / f"pictures/{i}.jpg") for i in shown]
    wide, tall = images[0].size
    out = Image.new("RGB", (4 * wide, -(-len(images) // 4) * tall))
    for n, (i, image) in enumerate(zip(shown, images)):
        ImageDraw.Draw(image).text((6, 4), str(i), fill="yellow", stroke_width=2, stroke_fill="black", font_size=22)
        out.paste(image, (n % 4 * wide, n // 4 * tall))
    out.save(target, quality=88)
    return True


def ask(o) -> None:
    folder = pathlib.Path(o.folder)
    if not (folder / "facts.json").exists():
        end(f"{folder}: first run review.py prepare FILM {folder}")
    facts, hidden = json.loads((folder / "facts.json").read_text()), json.loads((folder / "hidden.json").read_text())
    sound = "sound" in facts
    parts = ", ".join(sorted(x.name for x in (folder / "in").glob("pictures-*.mp4")))
    files = f"- {parts}: every {'picture' if facts['every'] == 1 else str(facts['every']) + '. picture'} of the piece, each for half a second, with its number\n- clip.mp4: the same in real time ({facts['fps']:g} pictures a second, {facts['seconds']:g} s long)"
    if sound:
        files += f"\n- sound.flac, spectrogram.png, waveform.png: the sound. It begins at second {facts['from_s']:g} of the film, so add that to your times"
    listen = "Listen to sound.flac to the end as well, and look at the two pictures of the sound: holes, clicks, cuts and sounds at the wrong moment are findings. " if sound else ""
    prompt = PROMPT.format(files=files, question=o.question, sound=listen, context=f"WHAT HAPPENS: {o.context}\n\n" if o.context else "")
    models = o.model or MODELS
    with concurrent.futures.ThreadPoolExecutor(len(models)) as pool:
        answers = list(pool.map(lambda model: ask_one(model, folder, prompt, o.limit), models))
    number = len(list(folder.glob("answers-*.json"))) + 1
    for a in answers:
        if "answer" not in a:
            continue
        a |= judge(a["answer"], hidden, facts["every"])
        for i, found in enumerate(a["findings"], 1):
            name = f"answers-{number}-{a['model'].split('-')[1]}-{i}.jpg"
            if strip(folder, facts, found, folder / name):
                found["strip"] = name
    (folder / f"answers-{number}.json").write_text(json.dumps({"question": o.question, "context": o.context, "asked": time.strftime("%F %T"), "answers": answers}, indent=1, ensure_ascii=False))
    tell(folder, number)
    if not any(a.get("answer", {}).get("watched_to_the_end") is True for a in answers):
        raise SystemExit(1)


def tell(folder: pathlib.Path, number: int) -> None:
    asked, hidden = json.loads((folder / f"answers-{number}.json").read_text()), json.loads((folder / "hidden.json").read_text())
    print(f"QUESTION: {asked['question']}")
    for a in asked["answers"]:
        print(f"\n=== {a['model']}, {a['seconds']} s")
        if "answer" not in a:
            print(f"NO ANSWER: {a['problem']}\nThis is no result. It says nothing about the film.")
            continue
        for kind, found in a["found_hidden"].items():
            fault = hidden[kind]
            print(f"hidden {kind} fault ({fault['how']}, {fault['first']:g} to {fault['last']:g}): " + ("found" if found else f"MISSED. Its silence about the {kind} proves nothing."))
        full = a["answer"].get("watched_to_the_end") is True
        if not full:
            print("NOT A FULL REVIEW: it doesn't say that it watched to the end. That it names no other fault proves nothing.")
        print(f"heard: {a['answer'].get('heard', '')}")
        for found in a["findings"]:
            unit = " s" if found["kind"] == "sound" else ""
            print(f"- [{found['weight']}] {found['kind']} {found['first']:g} to {found['last']:g}{unit}: {found['what']}" + (f"   -> {folder / found['strip']}" if "strip" in found else "   -> NOT IN THE FILM"))
        if full and not a["findings"]:
            print("- no findings of its own")
        print(f"judgement (where it speaks of a hidden fault, leave that out): {a['answer']['judgement']}")
    print("\nOpen the strip of each finding before you act on it: they show your own film, without the hidden faults.")


def show(o) -> None:
    folder = pathlib.Path(o.folder)
    numbers = sorted(int(x.stem.split("-")[1]) for x in folder.glob("answers-*.json"))
    for number in numbers or end(f"{folder}: nobody was asked yet"):
        tell(folder, number)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("prepare")
    p.add_argument("film")
    p.add_argument("folder")
    p.add_argument("--from", dest="begin", type=float, default=0.0, help="second of the film where the piece begins")
    p.add_argument("--seconds", type=float, default=6.0, help="length of the piece (6). Short pieces are seen best; above 4 s at 60 pictures a second, only every second picture or fewer")
    p.add_argument("--seed", type=int, help="the same hidden faults again")
    p.set_defaults(run=prepare)
    p = commands.add_parser("ask")
    p.add_argument("folder")
    p.add_argument("question")
    p.add_argument("--context", default="", help="what the player is doing, what is meant to happen. Don't say what you hope to hear")
    p.add_argument("--model", action="append", help=f"again for each model ({' and '.join(MODELS)})")
    p.add_argument("--limit", type=int, default=780, help="seconds for one answer")
    p.set_defaults(run=ask)
    p = commands.add_parser("show")
    p.add_argument("folder")
    p.set_defaults(run=show)
    o = parser.parse_args()
    o.run(o)


if __name__ == "__main__":
    main()
