#!/usr/bin/env python3
"""look.py: keep a game running at one moment and look at it, instead of starting it again for every picture.

    look.py start NAME GAME [--engine PROGRAM] [--to STEP | --until TEXT] [-- the game's own options]
    look.py sheet NAME LABEL [--view game] [--view "side:3,1,4>0,1,0@50"] [--around Pike --radius 4]
    look.py reload NAME res://Shaders/Hull.gdshader res://art/paint.png
    look.py pixel NAME X Y            what is at this pixel, and what lies behind it?
    look.py step NAME 30              play on
    look.py set NAME NODE PROPERTY=VALUE ...
    look.py say NAME TOOL '{"any": "agent tool"}'
    look.py stop NAME | look.py list

GAME is a project folder or the folder of an export. A sheet shows the last sheet with the same views beside the new one.
`start` waits for memory and in line for the graphics card, and refuses a build that is older than its source. A look at the
waiting game takes seconds and doesn't wait in line: it goes beside a shared run, and never beside one that has the card alone.
Every sheet gets a receipt (.json) with commit, engine, card and load. At most two games wait at a time, and one that nobody
uses for 10 minutes is ended. Not for timings, films or tests.
--skip-drawing reaches a late moment much faster: steps run without a picture, only looks are drawn. What a picture carries over to the
next one is missing then: GPU particles, eye adaptation, light that builds up, and everything that the game itself does only when a
picture is drawn. Code that waits for RenderingServer.frame_post_draw stands still.
Needs Linux, Python 3, Pillow, and a Flintwake editor or profile program. No engine change: works from 4.8.0.1-flintwake.4 on.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from agent_cli import FlintwakeMcpClient  # noqa: E402

HOME = pathlib.Path(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/user-{os.getuid()}")) / "flintwake-look"
CARD = pathlib.Path(os.environ.get("GPU_LOCK", "/var/tmp/godot-gpu.lock"))
LONGEST, GRACE, GAP, PARKED = 10.0, 20.0, 20.0, 2  # Agreed with everybody who uses the card on this machine.
NVIDIA = "/usr/share/vulkan/icd.d/nvidia_icd.json"
SKIP = {".godot", ".git", ".lane", ".worktrees", "bin", "obj", "local-data"}


def end(text: str, code: int = 1):
    print(text, file=sys.stderr)
    raise SystemExit(code)


# --- Memory and the graphics card -------------------------------------------------------------------------------------

def free_gb() -> float:
    line = next(x for x in open("/proc/meminfo") if x.startswith("MemAvailable"))
    return int(line.split()[1]) / 1048576


def wait_for_memory(need: float, seconds: float) -> None:
    begun = time.time()
    while free_gb() < need:
        if time.time() - begun > seconds:
            end(f"NOT STARTED: only {free_gb():.1f} GB of memory free for {seconds:.0f} s, {need} GB needed. This is no result; try again later.", 75)
        time.sleep(3)


def wait_for_card_memory(need: float, seconds: float) -> None:
    """A program that stands still keeps its memory on the card. So the next one waits before it loads, not after."""
    begun = time.time()
    while True:
        try:
            told = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20).stdout
            free = float(told.split()[0]) / 1024
        except (OSError, IndexError, ValueError, subprocess.TimeoutExpired):
            return  # No such card here.
        if free >= need:
            return
        if time.time() - begun > seconds:
            end(f"NOT STARTED: only {free:.1f} GB free on the card for {seconds:.0f} s, {need} GB needed. This is no result; try again later.", 75)
        time.sleep(1)


def wait_for_room(seconds: float = 3000) -> None:
    """The card is shared: whoever shares it starts only when there is room. Not for timings."""
    wait_for_card_memory(1.5, seconds)
    wait_for_memory(4, seconds)


def take(handle, how, seconds: float) -> None:
    """Really waits in line. Whoever only asks again and again is passed by everybody who waits."""
    def too_long(*_) -> None:
        end("NO TURN: the graphics card was busy the whole time. This is no result; try again later, or let `start` wait longer with --patience SECONDS.", 75)

    signal.signal(signal.SIGALRM, too_long)
    signal.setitimer(signal.ITIMER_REAL, max(0.1, seconds))
    try:
        fcntl.flock(handle, how)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def card_locks(*words: str) -> int:
    """How many hold ("READ", "WRITE") or wait for ("->") the card?"""
    inode = f":{CARD.stat().st_ino} "
    return sum(1 for x in open("/proc/locks") if "FLOCK" in x and inode in x and all(w in x for w in words) and ("->" in x) == ("->" in words))


@contextlib.contextmanager
def card(use: bool, seconds: float = 3000, alone: bool = False):
    """A turn on the card in the usual line: shared with whoever else shares it, or alone for a timing."""
    if not use:
        yield
        return
    begun = time.time()
    with open(f"{CARD}.gate", "a") as gate, open(CARD, "a") as place:
        take(gate, fcntl.LOCK_EX, seconds)
        take(place, fcntl.LOCK_EX if alone else fcntl.LOCK_SH, seconds - (time.time() - begun))
        fcntl.flock(gate, fcntl.LOCK_UN)
        yield


@contextlib.contextmanager
def glance(game: "Game"):
    """One short look without the line. Keep the shared lock through any final draw."""
    if game.info["card"] != "nvidia":
        yield
        return
    with open(f"{CARD}.look", "a") as only, open(CARD, "a") as place:
        take(only, fcntl.LOCK_EX, 600)
        # New shared runs pass somebody who waits for the card alone. So that they get their turn, looks keep their distance then.
        while card_locks("->", "WRITE") and time.time() - os.stat(only.name).st_mtime < GAP:
            time.sleep(0.2)
        take(place, fcntl.LOCK_SH, 1500)

        def stuck(*_) -> None:
            game.quit(at_once=True)
            end(f"The look took more than {LONGEST + GRACE:.0f} s, so the game was ended. Start it again, and ask for less at once.", 4)

        signal.signal(signal.SIGALRM, stuck)
        signal.setitimer(signal.ITIMER_REAL, LONGEST + GRACE)
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            fcntl.flock(place, fcntl.LOCK_UN)
            os.utime(only.name)


# --- The parked game --------------------------------------------------------------------------------------------------

def check_name(name: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
        end("NAME: letters, digits, - and _ only")


@contextlib.contextmanager
def command_lock(name: str, wait: bool = True):
    """The lock survives a stop/start. Closing a client releases it even after a crash."""
    check_name(name)
    locks = HOME.with_name(HOME.name + "-locks")
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (locks / name).open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


class Game:
    def __init__(self, name: str):
        check_name(name)
        self.dir = HOME / name
        self.file = self.dir / "game.json"
        self.name = name
        if self.file.exists():
            self.info = json.loads(self.file.read_text())

    def alive(self) -> bool:
        if not self.file.exists():
            return False
        try:
            stat = pathlib.Path(f"/proc/{self.info['pid']}/stat").read_text().rsplit(")", 1)[1].split()
        except OSError:
            return False
        return stat[19] == self.info["born"] and stat[0] != "Z"  # The same process, and not another one with its number.

    def save(self) -> None:
        self.info["used"] = time.time()
        part = self.dir / "game.part"
        part.write_text(json.dumps(self.info, indent=1))
        part.replace(self.file)

    def open(self) -> "Game":
        if not self.alive():
            end(f"'{self.name}' isn't running. Start it with: look.py start {self.name} GAME" + (f"\nIts log: {self.info['log']}" if self.file.exists() else ""))
        self.client = FlintwakeMcpClient(str(self.dir / "socket"), 600)
        try:
            self.client.connect()
        except OSError:
            self.gone()
        self.save()
        return self

    def gone(self) -> None:
        log = pathlib.Path(self.info["log"])
        lines = [x for x in log.read_text(errors="replace").splitlines() if x.strip()]
        self.quit()
        end(f"The game has ended by itself. The end of its log ({log}):\n" + "\n".join(lines[-12:]), 4)

    def ask(self, tool: str, may_fail: bool = False, **options):
        try:
            answer = self.client.request("tools/call", {"name": tool, "arguments": options})
        except (OSError, EOFError):
            self.gone()
        except RuntimeError as problem:
            if "engine_exiting" not in str(problem) and self.alive():
                raise
            self.gone()
        text = next((x["text"] for x in answer.get("content", []) if x.get("type") == "text"), "{}")
        try:
            value = answer.get("structuredContent") or json.loads(text)
        except ValueError:
            value = {"error": text}
        if answer.get("isError") and not may_fail:
            end(f"{tool}: {value.get('error', value)}")
        return value

    def quit(self, at_once: bool = False) -> None:
        if self.alive():
            os.kill(self.info["pid"], signal.SIGKILL if at_once else signal.SIGTERM)
            for _ in range(100):
                if not self.alive():
                    break
                time.sleep(0.1)
            else:
                os.kill(self.info["pid"], signal.SIGKILL)
        if self.file.exists() and self.info.get("links"):
            shutil.rmtree(self.info["links"], ignore_errors=True)
        shutil.rmtree(self.dir, ignore_errors=True)


def debug_assembly(project: pathlib.Path) -> pathlib.Path:
    """Mirror Path::get_csharp_project_name and GodotSharpDirs for a source project."""
    section = ""
    settings = {}
    for raw in (project / "project.godot").read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        key, _, value = line.partition("=")
        name = f"{section}/{key.strip()}"
        if name in ("application/config/name", "dotnet/project/assembly_name", "application/config/use_hidden_project_data_directory"):
            try:
                settings[name] = json.JSONDecoder().raw_decode(value.lstrip())[0]
            except ValueError:
                end(f"STALE: cannot determine the C# assembly from {name}. Check project.godot or use --anyway.", 3)
    assembly = settings.get("dotnet/project/assembly_name")
    if not assembly:
        assembly = re.sub(r"""[:*?"<>|/\\;'=,]""", "-", settings.get("application/config/name", "").strip()) or "UnnamedProject"
    if assembly in ("GodotSharp", "GodotSharpEditor", "Godot.SourceGenerators"):
        assembly += "_"
    if "/" in assembly or "\\" in assembly:
        end("STALE: project/assembly_name must name an assembly, without a path. Check project.godot or use --anyway.", 3)
    data = ".godot" if settings.get("application/config/use_hidden_project_data_directory", True) else "godot"
    return project / data / "mono/temp/bin/Debug" / f"{assembly}.dll"


def newest_source(project: pathlib.Path):
    newest = (0, "")
    for folder, folders, files in os.walk(project):
        # The resource importer honors .gdignore, MSBuild still compiles C# under it.
        folders[:] = [x for x in folders if x not in SKIP]
        for file in files:
            if file.endswith((".cs", ".csproj", ".props", ".targets")):
                path = pathlib.Path(folder) / file
                newest = max(newest, (path.stat().st_mtime_ns, str(path.relative_to(project))))
    return newest


def git(project: pathlib.Path, *words: str) -> str:
    return subprocess.run(["git", "-C", str(project), *words], capture_output=True, text=True).stdout.strip()


def checksum(path: pathlib.Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def beside_an_export(engine: pathlib.Path, folder: pathlib.Path, home: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """The engine looks for the C# part of a game beside its own program. So the program gets a folder with links to the export, which stays as it is."""
    packs = sorted(folder.glob("*.pck")) or [x for x in folder.iterdir() if x.is_file() and os.access(x, os.X_OK) and x.suffix not in (".sh", ".so")]
    if len(packs) != 1:
        end(f"{folder}: expected one .pck file, or one program with the game inside, found {len(packs)}")
    store = pathlib.Path(os.environ.get("XDG_CACHE_HOME", pathlib.Path.home() / ".cache")) / "flintwake-look" / checksum(engine)[:16]
    program = store / "program"
    if not program.exists():  # Without its debug symbols it is a tenth of the size.
        store.mkdir(parents=True, exist_ok=True)
        part = store / f"part-{os.getpid()}"
        if not shutil.which("strip") or subprocess.run(["strip", "--strip-debug", "-o", str(part), str(engine)], capture_output=True).returncode:
            shutil.copy2(engine, part)
        part.replace(program)
    run = store / home.name
    shutil.rmtree(run, ignore_errors=True)
    run.mkdir()
    os.link(program, run / "game")
    for item in folder.iterdir():
        if item.is_dir() or item.suffix == ".so":
            (run / item.name).symlink_to(item.resolve())
    return run / "game", packs[0]


def room_for_one_more() -> None:
    waiting = [x.name for x in HOME.iterdir() if Game(x.name).alive()]
    if len(waiting) >= PARKED:
        end(f"NOT STARTED: {PARKED} games are waiting already: {', '.join(waiting)}. End yours with look.py stop NAME, or wait: unused ones end by themselves.", 75)


def start(o) -> None:
    game = Game(o.name)
    if game.alive():
        end(f"'{o.name}' is running already. look.py stop {o.name} ends it.")
    shutil.rmtree(game.dir, ignore_errors=True)
    place = pathlib.Path(o.game).resolve()
    is_project = (place / "project.godot").exists()
    engine = o.engine or os.environ.get("FLINTWAKE_ENGINE")
    if not engine:
        end("Which engine? --engine PROGRAM or FLINTWAKE_ENGINE: the editor program for a project, the ...profile.mono program for an export.")
    engine = pathlib.Path(engine).resolve()
    if is_project and not o.anyway and any(place.glob("*.csproj")):
        dll = debug_assembly(place)
        if not dll.is_file():
            end(f"STALE: missing {dll}. Run dotnet build in {place}, or say --anyway.", 3)
        changed, file = newest_source(place)
        if changed > dll.stat().st_mtime_ns:
            end(f"STALE: {file} is newer than {dll}. Run dotnet build in {place}, or say --anyway.", 3)
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    room_for_one_more()
    game.dir.mkdir(mode=0o700)
    out = pathlib.Path(o.out or f"look-{o.name}").resolve()
    out.mkdir(parents=True, exist_ok=True)
    (out / ".gdignore").touch()  # The engine must not import our pictures.
    program, target = (engine, ["--path", str(place)]) if is_project else (lambda p: (p[0], ["--main-pack", str(p[1])]))(beside_an_export(engine, place, game.dir))
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
    kind = "software" if o.software else "nvidia" if os.path.exists(NVIDIA) else "default"
    if kind != "default":
        env["VK_DRIVER_FILES"] = NVIDIA if kind == "nvidia" else "/usr/share/vulkan/icd.d/lvp_icd.json"
    log = out / "game.log"
    command = [str(program), *target, "--display-driver", "offscreen", "--audio-driver", "Dummy", "--resolution", o.size, "--fixed-fps", "60",
               "--isolated-xdg", str(out / "profile"), f"--mcp-socket={game.dir / 'socket'}", "--mcp-paused", *(["--disable-render-loop"] if o.skip_drawing else []), f"--agent-journal={game.dir / 'journal'}", "--", *o.options]
    wait_for_memory(o.memory, o.patience)
    if kind == "nvidia":
        wait_for_card_memory(1.5, o.patience)
    receipt = {"game": str(place), "commit": git(place, "rev-parse", "--short", "HEAD"), "changed_files": len(git(place, "status", "--porcelain").splitlines()),
               "engine": str(engine), "engine_sha256": checksum(engine)[:16], "options": o.options}  # Before the locks: it can take a while.
    begun = time.time()
    with card(kind == "nvidia", o.patience), open(HOME.with_name(HOME.name + "-starting"), "a") as turn:
        ours = time.time()
        take(turn, fcntl.LOCK_EX, o.patience)  # Others may have started while this one waited, and no two may take the last place.
        room_for_one_more()
        with open(log, "w") as f:
            process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, start_new_session=True, cwd=program.parent if not is_project else None)
        game.info = {
            "pid": process.pid, "born": pathlib.Path(f"/proc/{process.pid}/stat").read_text().rsplit(")", 1)[1].split()[19], "log": str(log), "out": str(out), "card": kind, "idle": o.idle, "undrawn": o.skip_drawing, "links": None if is_project else str(program.parent),
            "receipt": receipt | {"started": time.strftime("%F %T")},
        }
        game.save()
        fcntl.flock(turn, fcntl.LOCK_UN)
        # The guard starts now: a start that is killed while the game loads mustn't leave it behind. It waits for this command to end.
        subprocess.Popen([sys.executable, __file__, "guard", o.name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        while not (game.dir / "socket").exists():
            if process.poll() is not None or time.time() - ours > 180:
                tail = log.read_text(errors="replace")[-2000:]
                game.quit()
                end(f"The game ended or said nothing for 180 s. The end of its log ({log}):\n{tail}")
            time.sleep(0.05)
        game.open()
        game.ask("step_frames", count=1)
        name = game.ask("scene_info").get("gpu_device", "?")
        game.info["receipt"]["card"] = name
        if kind == "nvidia" and "NVIDIA" not in name:
            game.quit()
            end(f"The game chose the wrong card: {name}")
        play(game, o.to, o.until)
        if o.skip_drawing:  # The first picture builds all shaders. That takes too long for a short look.
            shutil.rmtree(game.ask("orbit_sweep", poses=[{"name": "first"} | own_camera(game)], settle=8)["dir"], ignore_errors=True)
        if kind == "nvidia" and time.time() - ours > 700:
            print(f"(This start held the card for {time.time() - ours:.0f} s. A turn should end after 12 minutes: try --skip-drawing.)")
    game.save()
    print(f"'{o.name}' stands at step {steps(game)} on {name}: {time.time() - ours:.1f} s, after {ours - begun:.0f} s in line. Pictures go to {out}")


def steps(game: Game) -> int:
    return game.ask("scene_info").get("process_frames", -1)


def play(game: Game, to: int | None, until: str | None, most: int = 60000) -> None:
    if to:
        while (left := to - steps(game)) > 0:
            game.ask("step_frames", count=min(left, 600))
    if until:
        log = pathlib.Path(game.info["log"])
        while until not in log.read_text(errors="replace"):
            if steps(game) > most or not game.alive():
                end(f"The log never said '{until}' within {most} steps.")
            game.ask("step_frames", count=5)


# --- Pictures ----------------------------------------------------------------------------------------------------------

def point(text: str) -> list[float]:
    values = [float(x) for x in text.split(",")]
    if len(values) != 3:
        raise ValueError
    return values


def read_view(text: str) -> dict:
    if text == "game":
        return {"name": "game"}
    try:
        name, rest = text.split(":", 1)
        rest, _, fov = rest.partition("@")
        place, target = rest.split(">")
        return {"name": name, "pos": point(place), "look_at": point(target)} | ({"fov": float(fov)} if fov else {})
    except ValueError:
        end(f"--view: '{text}' should be 'game' or 'NAME:x,y,z>x,y,z@FOV' (camera > target)")


def own_camera(game: Game) -> dict:
    """Where the game's camera is. Only needed when steps aren't drawn: then nothing but a camera of our own makes a picture."""
    camera = game.ask("render_pixel_probe", x=0, y=0, max_hits=1)["camera"]
    if camera["is_orthogonal"] or camera["has_custom_projection"]:
        end("The game's own view can't be drawn after --skip-drawing, because its camera has no ordinary perspective. Start without it, or name a --view.")
    return {"pos": camera["origin"], "look_at": [a + b for a, b in zip(camera["origin"], camera["forward"])], "fov": camera["fov"]}


def around(game: Game, target: str, radius: float) -> list[dict]:
    try:
        c = point(target)
    except ValueError:
        c = [0.0, 0.0, 0.0]
        parts = target.rstrip("/").split("/")
        above = ["/".join(parts[:i]) for i in range(len(parts), 0, -1)] + ([] if target.startswith("/") else ["."])
        for path in above:  # From the node up to the scene: each transform is relative to the one above.
            if path in ("", "/root"):
                continue
            shown = game.ask("node_inspect", path=path)["properties"]
            if t := shown.get("transform"):
                c = [t[9 + i] + sum(t[3 * j + i] * c[j] for j in range(3)) for i in range(3)]
            if shown.get("top_level"):
                break
    r = radius
    views = {"front": (0, .25, 1), "side": (1, .25, 0), "back": (-.5, .5, -.8), "above": (.02, 1, .02), "low": (.6, .03, .75), "close": (.28, .12, .33)}
    return [{"name": n, "pos": [c[i] + r * d[i] for i in range(3)], "look_at": list(c)} for n, d in views.items()]


def sheet(o) -> None:
    from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat

    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", o.label):
        end("LABEL: letters, digits, dot, - and _ only")
    game = Game(o.name).open()
    views = [read_view(x) for x in o.view or []] + (around(game, o.around, o.radius) if o.around else [])
    for i, view in enumerate(views):  # Each view has a file of its own.
        while view["name"] in [x["name"] for x in views[:i]]:
            view["name"] += "-2"
    views = views or game.info.get("views") or [{"name": "game"}]
    out = pathlib.Path(game.info["out"])
    folder = out / o.label
    if folder.exists():
        end(f"There is a sheet '{o.label}' already. Take a new label, so that old and new stay apart.")
    folder.mkdir()
    begun, took, left = time.time(), 0.0, list(views)
    invalid = []
    while left:
        with glance(game):
            ours = time.time()
            while left and time.time() - ours < LONGEST / 2:  # Then somebody else gets a chance.
                view = left.pop(0)
                if game.info["undrawn"] and "pos" not in view:
                    view = view | own_camera(game)
                if "pos" in view:
                    frame = game.ask("orbit_sweep", poses=[view], settle=min(o.settle, 8))
                    shutil.move(pathlib.Path(frame["dir"]) / frame["views"][0]["file"], folder / f"{view['name']}.png")
                    shutil.rmtree(frame["dir"], ignore_errors=True)
                else:
                    frame = game.ask("capture_frame", step=o.settle, name=f"{o.label}.png")
                    shutil.move(frame["path"], folder / f"{view['name']}.png")
                if frame.get("render_valid") is not True:
                    invalid.append(view["name"])
            took += time.time() - ours
    waited = time.time() - begun - took
    # since_seq is inclusive and next_seq already points to the first unread record.
    errors = game.ask("errors_tail", since_seq=game.info.get("seen", 0), max=256)
    game.info["seen"] = errors.get("next_seq", game.info.get("seen", 0))
    old = None if o.old == "none" else out / o.old if o.old else out / game.info["last"] if game.info.get("last") and game.info.get("views") == views else None
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 18)
    except OSError:
        font = ImageFont.load_default(18)
    rows, notes = [], []
    for view in views:
        new = Image.open(folder / f"{view['name']}.png").convert("RGB")
        before = Image.open(old / f"{view['name']}.png").convert("RGB") if old and (old / f"{view['name']}.png").exists() else None
        note = view["name"] + (" (invalid render)" if view["name"] in invalid else "")
        if before and before.size == new.size:
            difference = ImageChops.difference(before, new)
            changed = ImageStat.Stat(difference.convert("L").point(lambda v: 255 if v > 6 else 0)).mean[0] / 2.55
            note += f": {changed:.1f} % of the picture changed"
        notes.append(note)
        wide = min(o.width, new.width)
        rows.append([x.resize((wide, round(x.height * wide / x.width)), Image.LANCZOS) for x in (before, new) if x])
    columns = max(len(x) for x in rows)
    width, height = columns * (rows[0][0].width + 6), 30 + sum(x[0].height + 28 for x in rows)
    page = Image.new("RGB", (width, height), (24, 24, 26))
    draw = ImageDraw.Draw(page)
    title = f"{old.name}  |  {o.label}" if columns == 2 else o.label
    draw.text((6, 4), f"{o.name}: {title}   step {steps(game)}", font=font, fill=(255, 255, 255))
    y = 30
    for row, note in zip(rows, notes):
        draw.text((6, y + 3), note + ("   (left: before, right: now)" if len(row) == 2 else ""), font=font, fill=(255, 214, 120))
        for i, picture in enumerate(row):
            page.paste(picture, (i * (picture.width + 6), y + 26))
        y += row[0].height + 28
    path = out / f"{o.label}.png"
    page.save(path)
    receipt = game.info["receipt"] | {"label": o.label, "step": steps(game), "views": views, "before": old.name if old else None, "notes": notes, "reloaded": game.info.get("reloaded", []),
                                      "render_valid": not invalid, "invalid_views": invalid, "reload_issues": list(game.info.get("reload_issues", {}).values()),
                                      "load": os.getloadavg()[0], "taken": time.strftime("%F %T"), "seconds": round(took, 2), "new_errors": errors.get("count", 0),
                                      "dropped_errors": errors.get("dropped_gap", 0)}
    (out / f"{o.label}.json").write_text(json.dumps(receipt, indent=1))
    if not invalid and not receipt["reload_issues"]:
        game.info |= {"views": views, "last": o.label}
    game.save()
    print(f"{path}   ({took:.1f} s on the card, {waited:.0f} s waiting for it)")
    for note in notes:
        print("  " + note)
    if receipt["dropped_errors"]:
        print(f"  The engine dropped {receipt['dropped_errors']} older records. Check the full game log.")
    for record in errors.get("records", [])[:5]:
        print("  NEW ERROR:", str(record.get("message") or record.get("rationale") or record)[:300])
    for issue in receipt["reload_issues"]:
        print("  INCOMPLETE RELOAD:", *issue["paths"], file=sys.stderr)
    if invalid:
        end(f"Saved for diagnosis only. Invalid rendering in {', '.join(invalid)}.")
    if receipt["reload_issues"]:
        end("Saved for diagnosis only. Retry the incomplete reloads or restart the game.")


def reload(o) -> None:
    game = Game(o.name).open()
    begun, failed = time.time(), False
    # The engine gives totals for the whole request. Check each path independently
    # so changing one live resource cannot hide an unused second file.
    for i, path in enumerate(o.paths):
        with glance(game):
            answer = game.ask("asset_reload", paths=[path], lint=False, may_fail=True)
            if i == len(o.paths) - 1:
                game.ask("step_frames", count=2)
        problems = [*answer.get("failed", []), *answer.get("shader_errors", []), *answer.get("not_applied", [])]
        if "error" in answer:
            problems.append(answer["error"])
        for entry in answer.get("kept_from_import", []):
            print(f"note: {entry['node']} keeps its {' and '.join(entry['parts'])} from the last import. If {path} changes them, import it and start the game again")
        missing = answer.get("not_applied_count", 0) - len(answer.get("not_applied", []))
        if missing > 0:
            problems.append(f"{missing} more changes could not be applied")
        if answer.get("render_valid") is not True:
            problems.append("rendering is invalid, check the shader errors")
        if not problems and (not answer.get("reloaded") or not answer.get("mutated") or
                             not (answer.get("updated_resources") or answer.get("updated_nodes"))):
            problems.append("no live resource or node changed")
        issues = game.info.setdefault("reload_issues", {})
        applied = game.info.setdefault("reloaded", [])
        if path in applied:
            applied.remove(path)
        if problems:
            failed = True
            issues[path] = {"paths": [path], "problems": problems, "not_applied_count": answer.get("not_applied_count", 0)}
            for problem in problems:
                print(f"FAILED {path}:", json.dumps(problem) if isinstance(problem, dict) else problem)
        else:
            issues.pop(path, None)
            applied.append(path)
            print(f"new: {path}")
        game.save()
    print(f"({time.time() - begun:.1f} s)")
    if failed:
        raise SystemExit(1)


def pixel(o) -> None:
    game = Game(o.name).open()
    view = read_view(o.view) if o.view else {}
    camera = {"camera_pos": view["pos"], "camera_look_at": view["look_at"], "camera_fov": view.get("fov", 75.0)} if "pos" in view else {}
    with glance(game):
        if game.info["undrawn"] and not camera:
            at = own_camera(game)
            camera = {"camera_pos": at["pos"], "camera_look_at": at["look_at"], "camera_fov": at["fov"]}
        a = game.ask("render_pixel_probe", x=o.x, y=o.y, max_hits=o.behind + 1, step=0, **camera)
    r, g, b = a["pixel_rgba8"][:3]
    print(f"pixel {o.x},{o.y} of {a['viewport_size'][0]}x{a['viewport_size'][1]}: colour {r} {g} {b} (#{r:02x}{g:02x}{b:02x}), step {steps(game)}")
    for i, hit in enumerate(a["hits"]):
        where = f"{hit['node_path']}" + (f" copy {hit['instance_index']}" if "instance_index" in hit else "") + f", surface {hit['surface_index']}"
        material = hit.get("shader_path") or hit.get("material_path") or ("no material" if hit.get("material_class") == "none" else hit.get("material_class", "?") + " made in code")
        at = ", ".join(f"{x:.2f}" for x in hit["world_pos"])
        print(f"  {'in front' if i == 0 else 'behind  '} {hit['distance']:7.2f} m  {where}: {material}   at {at}" + ("   (seen from its back)" if hit.get("backfacing") else ""))
    values = a["hits"][0].get("shader_parameters") if a["hits"] else None
    if values:
        print("  its shader values: " + ", ".join(f"{k} = {json.dumps(v)}" for k, v in values.items())[:600])
    for hit in a.get("maybe_in_front", []):
        print(f"  maybe in front {hit['distance']:7.2f} m  {hit['node_path']} ({hit['class']}): only its bounds were tested")
    for hit in a.get("hits_2d", []):
        print(f"  drawn over it  {hit['node_path']} ({hit['class']}), layer {hit['layer']}, opacity {hit['opacity']:.2f}: may be transparent here")
    if not a["hits"]:
        print("  No node with a mesh lies here. Then it is sky" + (", or something that is drawn without a node." if "hits_2d" in a else ", 2D (HUD), particles, or something that is drawn without a node."))
    elif a.get("truncated"):
        print("  Not everything was checked (too many triangles), so something could still lie in front.")
    if a["hits"] and "hits_2d" not in a:  # Before 4.8.0.1-flintwake.5.
        print("  2D (HUD), particles and things drawn without a node aren't looked for: if the colour doesn't fit, one of those lies in front.")
    if a.get("render_valid") is not True:
        end("Invalid rendering. The pixel may show a fallback material.")


def change(o) -> None:
    values = {}
    for item in o.values:
        key, _, value = item.partition("=")
        try:
            values[key] = json.loads(value)
        except ValueError:
            values[key] = value
    print(json.dumps(Game(o.name).open().ask("node_set", path=o.node, set=values)))


def say(o) -> None:
    game = Game(o.name).open()
    quiet = o.tool in ("scene_info", "scene_tree", "node_inspect", "node_set", "errors_tail", "snapshot_list", "diag_viewports")
    with contextlib.nullcontext() if quiet else card(game.info["card"] == "nvidia"):
        answer = game.ask(o.tool, may_fail=True, **json.loads(o.values))
    print(json.dumps(answer, indent=1))
    raise SystemExit("error" in answer)


def step(o) -> None:
    game = Game(o.name).open()
    short = o.count and o.count <= 60 and not o.until  # Playing on for longer isn't a look any more.
    with glance(game) if short else card(game.info["card"] == "nvidia"):
        play(game, steps(game) + o.count if o.count else None, o.until)
    print(f"step {steps(game)}")


def stop(o) -> None:
    Game(o.name).quit()
    print(f"'{o.name}' has ended.")


def show(o) -> None:
    for folder in sorted(HOME.glob("*")) if HOME.exists() else []:
        game = Game(folder.name)
        if game.alive():
            memory = int(open(f"/proc/{game.info['pid']}/statm").read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e9
            print(f"{folder.name}: {memory:.1f} GB, unused for {(time.time() - game.info['used']) / 60:.0f} min, {game.info['receipt']['game']}")


def guard(o) -> None:
    """Runs beside each game and ends it when nobody has used it for a while."""
    game = Game(o.name)
    if not game.alive():
        return
    pid, born = game.info["pid"], game.info["born"]
    while True:
        time.sleep(20)
        with command_lock(o.name, wait=False) as free:
            if not free:
                continue
            game = Game(o.name)
            if not game.alive() or (game.info["pid"], game.info["born"]) != (pid, born):
                return
            if time.time() - game.info["used"] > game.info["idle"] * 60:
                return game.quit()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(word: str, run, *names: str):
        p = commands.add_parser(word)
        p.set_defaults(run=run)
        for name in ("name", *names):
            p.add_argument(name)
        return p

    p = add("start", start, "game")
    p.add_argument("--engine")
    p.add_argument("--size", default="1280x720")
    p.add_argument("--out", help="folder for the pictures (look-NAME)")
    p.add_argument("--to", type=int, help="play up to this step")
    p.add_argument("--until", help="play until the game's log says this")
    p.add_argument("--skip-drawing", action="store_true", help="draw only the looks, not the steps: see above")
    p.add_argument("--memory", type=float, default=6, help="GB that must be free")
    p.add_argument("--patience", type=float, default=3000, help="seconds to wait for memory and card")
    p.add_argument("--idle", type=float, default=10, help="minutes without use after which the game is ended")
    p.add_argument("--software", action="store_true", help="llvmpipe instead of a card: right or wrong, but slow")
    p.add_argument("--anyway", action="store_true", help="also with a build that is older than its source")
    p = add("sheet", sheet, "label")
    p.add_argument("--view", action="append")
    p.add_argument("--around", help="node or x,y,z: six views of it")
    p.add_argument("--radius", type=float, default=4)
    p.add_argument("--old", help="label to compare with (the last sheet with the same views), or none")
    p.add_argument("--settle", type=int, default=8, help="pictures drawn before the one that counts")
    p.add_argument("--width", type=int, default=900, help="width of one picture on the sheet")
    p = add("reload", reload)
    p.add_argument("paths", nargs="+")
    p = add("pixel", pixel)
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--behind", type=int, default=3)
    p.add_argument("--view", help="as in sheet, instead of the game's camera")
    p = add("step", step)
    p.add_argument("count", type=int, nargs="?")
    p.add_argument("--until")
    p = add("set", change, "node")
    p.add_argument("values", nargs="+")
    p = add("say", say, "tool")
    p.add_argument("values", nargs="?", default="{}")
    add("stop", stop)
    add("guard", guard)
    commands.add_parser("list").set_defaults(run=show)
    words = sys.argv[1:]
    options = words[words.index("--") + 1:] if "--" in words else []
    o = parser.parse_args(words[:words.index("--")] if "--" in words else words)
    o.options = options
    if o.command in ("list", "guard"):
        o.run(o)
        return
    with command_lock(o.name):
        try:
            o.run(o)
        finally:
            # Idle time starts when the command finishes, including any queue wait.
            game = Game(o.name)
            if game.alive():
                game.save()


if __name__ == "__main__":
    main()
