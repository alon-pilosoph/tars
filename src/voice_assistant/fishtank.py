"""A fish tank on the LED panel (display.py: fish_tank, feed_fish): a live simulation, never the same twice. Each of the
bigger fish makes up its own mind where to go and races for food, a school of tetras keeps together, a crab scuttles,
bubbles rise and weeds sway. Plain rules and chance, no model and nothing paid.

It runs in a process of its own, so drawing 20 frames a second never holds up the listening. The panel takes one
connection at a time, so the tank lets go of it every second, and while something else is to be shown (words, a picture,
a photo or a drawing from the TARS page, which is another process) it's held: it leaves the panel alone until that's
over, then the fish are back. It ends when it's turned off, when its time is up, or when TARS stops.

The colours are fixed and the sprites placed by hand: at 64x64, anything smoothed turns to mush."""

import fcntl
import math
import os
import random
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

N = 64  # LEDs a side
FLOOR_Y = 56  # where the sand starts

FPS = 20
TURN_S = 1.0  # how long the panel's one connection is held at a time: who else wants it waits no longer
RETRY_S = 5.0  # the panel gone mid-swim: tried again this often
START_S = 20.0  # how long asking for the tank waits for its first frame
# What the processes tell each other through (under the household's folder): any of them may show something.
RUN_FILE = Path("display") / "fishtank-until"  # there while the tank is wanted: until when (inf: until turned off)
HELD_FILE = Path("display") / "fishtank-held"  # something else has the panel, until when
FED_FILE = Path("display") / "fishtank-fed"  # written each time they're fed
LOCK_FILE = Path("display") / "fishtank-lock"  # locked by the tank's process while it runs

COLOURS = {
    "O": (255, 110, 0), "o": (200, 60, 0), "W": (255, 255, 255), "K": (0, 0, 0),
    "B": (110, 190, 255), "b": (20, 20, 120), "Y": (255, 220, 0), "y": (210, 140, 0),
    "R": (255, 30, 40), "C": (0, 240, 255), "P": (255, 90, 190), "p": (170, 40, 140),
    "G": (60, 220, 60), "g": (0, 120, 50), "S": (190, 200, 220),
}  # fmt: skip

# Facing right; two tail positions each.
CLOWN = (
    ["....oOOo....",
     "O..OWOOOWO..",
     "OOOOWOOOWOO.",
     ".OOOWOOOWKOO",
     "OOOOWOOOWOO.",
     "O..OWOOOWO..",
     "....oOOo...."],
    ["....oOOo....",
     "...OWOOOWO..",
     ".OOOWOOOWOO.",
     ".OOOWOOOWKOO",
     ".OOOWOOOWOO.",
     "...OWOOOWO..",
     "....oOOo...."],
)  # fmt: skip
TANG = (
    ["....bbbbb...",
     "Y..BBBBBBB..",
     "YYBBbbbBBBB.",
     ".YBbBBBbBKBB",
     "YYBBbbBBBBB.",
     "Y..BBBBBBB..",
     "....bbbb...."],
    ["....bbbbb...",
     "...BBBBBBB..",
     ".YBBbbbBBBB.",
     ".YBbBBBbBKBB",
     ".YBBbbBBBBB.",
     "...BBBBBBB..",
     "....bbbb...."],
)  # fmt: skip
ANGEL = (
    ["....yY....",
     "....YYY...",
     "...YYKY...",
     "Y..YYKYY..",
     "YYYYYKYYK.",
     ".YYYYKYYYY",
     "YYYYYKYYY.",
     "Y..YYKYY..",
     "...YYKY...",
     "....YYY...",
     "....yY...."],
    ["....yY....",
     "....YYY...",
     "...YYKY...",
     "...YYKYY..",
     ".YYYYKYYK.",
     ".YYYYKYYYY",
     ".YYYYKYYY.",
     "...YYKYY..",
     "...YYKY...",
     "....YYY...",
     "....yY...."],
)  # fmt: skip
TETRA = (["R.CCC", ".RRRC"], ["..CCC", "RRRRC"])
CRAB = (
    ["R.......R", "RR.W.W.RR", ".RRRRRRR.", "..RRRRR..", ".R.R.R.R."],
    ["RR.....RR", ".R.W.W.R.", ".RRRRRRR.", "..RRRRR..", "..R.R.R.."],
)
CORAL = (
    *((24, 56), (24, 55), (24, 54), (24, 53), (24, 52), (24, 51), (23, 54), (25, 54), (22, 53), (22, 52), (22, 51)),
    *((21, 51), (20, 50), (26, 53), (26, 52), (26, 51), (26, 50), (27, 52), (28, 51)),
)
BAYER = np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]]) / 16.0
WATER = np.array([(0, 110, 190), (0, 84, 165), (0, 62, 140), (0, 46, 115), (0, 36, 92)], float)


class Fish:
    """One fish: a sprite with a place it likes, a goal it swims to and changes its mind about, and an appetite."""

    def __init__(self, art, speed, home_y, rng):
        self.art, self.speed, self.home_y, self.rng = art, speed, home_y, rng
        self.h, self.w = len(art[0]), len(art[0][0])
        self.x, self.y = rng.uniform(10, 54), home_y
        self.vx, self.vy = rng.choice((-1, 1)) * speed, 0.0
        self.face = math.copysign(1, self.vx)  # -1 left .. 1 right, passing through 0 as it turns
        self.beat, self.think, self.full = rng.uniform(0, 9), 0.0, 0.0
        self.goal = (self.x, self.y)

    def bounds(self):
        return self.w / 2 - 1, N - self.w / 2, 5 + self.h / 2, FLOOR_Y - self.h / 2

    def step(self, dt, food):
        x0, x1, *_ = self.bounds()
        self.think -= dt
        self.full -= dt
        near = min(food, key=lambda f: math.hypot(f[0] - self.x, f[1] - self.y), default=None)
        hurry = 1.0
        if near and self.full <= 0:
            self.goal, hurry = (near[0], near[1]), 2.4
            mouth = self.x + self.face * self.w / 2
            if min(abs(near[0] - mouth), abs(near[0] - self.x)) < 2.5 and abs(near[1] - self.y) < 2.5:
                food.remove(near)
                self.full = self.rng.uniform(1.0, 2.5)
                self.think = 0
        elif self.think <= 0 or math.hypot(self.goal[0] - self.x, self.goal[1] - self.y) < 3:
            self.think = self.rng.uniform(3, 8)
            self.goal = (self.rng.uniform(x0, x1), self.home_y + self.rng.uniform(-9, 9))
            if self.rng.random() < 0.25:  # hangs still a moment
                self.goal = (self.x + self.face * 2, self.y)
        self.swim(dt, *self.goal, self.speed * hurry)

    def swim(self, dt, gx, gy, top):
        dx, dy = gx - self.x, gy - self.y
        far = math.hypot(dx, dy) or 1
        want = top * min(1, far / 8)
        ease = min(1, dt * 2.2)
        self.vx += (dx / far * want - self.vx) * ease
        self.vy += (dy / far * want * 0.6 - self.vy) * ease
        x0, x1, y0, y1 = self.bounds()
        self.x = min(x1, max(x0, self.x + self.vx * dt))
        self.y = min(y1, max(y0, self.y + self.vy * dt))
        if abs(self.vx) > 0.8:
            side = math.copysign(1, self.vx)
            self.face = max(-1, min(1, self.face + side * dt * 4))
        elif self.face:  # never left half turned
            self.face = max(-1, min(1, self.face + math.copysign(dt * 4, self.face)))
        self.beat += dt * (2 + abs(self.vx) * 0.45)


class Tank:
    """The tank itself: step(dt) moves everything on by dt seconds, frame() draws it, 64x64 RGB."""

    def __init__(self, seed=None):
        self.rng = r = random.Random(seed)
        self.t = 0.0
        self.fish = [Fish(ANGEL, 5, 20, r), Fish(TANG, 9, 33, r), Fish(CLOWN, 7, 44, r), Fish(CLOWN, 8, 26, r)]
        self.school = [Fish(TETRA, 13, 14, r) for _ in range(6)]
        self.spots = [(r.uniform(-7, 7), r.uniform(-5, 5)) for _ in self.school]
        self.crab_x, self.crab_goal, self.crab_wait = 40.0, 40.0, 2.0
        self.bubbles, self.food, self.next_bubble = [], [], 1.0
        self.weeds = [(5, 24, "G", "g"), (9, 16, "g", "G"), (13, 20, "G", "g"), (55, 17, "p", "P"), (59, 26, "P", "p")]
        self.back = self._scenery()

    def feed(self):
        self.food += [[self.rng.uniform(14, 50), 4 - self.rng.random() * 3, self.rng.uniform(0, 6)] for _ in range(10)]

    def step(self, dt):
        self.t += dt
        r = self.rng
        for f in self.food:
            f[1] += dt * 4
            f[0] += math.sin(self.t * 2 + f[2]) * dt * 2
        self.food = [f for f in self.food if f[1] < FLOOR_Y]
        for f in self.fish:
            f.step(dt, self.food)
        # The school follows a point that wanders on two slow waves.
        lx = 32 + 23 * math.sin(self.t * 0.33)
        ly = 21 + 10 * math.sin(self.t * 0.21 + 1)
        for f, (ox, oy) in zip(self.school, self.spots, strict=True):
            f.swim(dt, lx + ox + 2 * math.sin(self.t + oy), ly + oy + 1.5 * math.sin(self.t * 1.3 + ox), f.speed)
        # Bubbles: a string from the rocks, wobbling up.
        self.next_bubble -= dt
        if self.next_bubble <= 0:
            self.next_bubble = r.choice((0.25, 0.25, 0.3, 3.5, 5))
            self.bubbles.append([46.0, 48.0, r.uniform(0, 6), r.random() < 0.35])
        for b in self.bubbles:
            b[1] -= dt * (11 if b[3] else 8)
        self.bubbles = [b for b in self.bubbles if b[1] > 3]
        # The crab scuttles, then sits.
        if abs(self.crab_goal - self.crab_x) > 0.5:
            self.crab_x += math.copysign(dt * 6, self.crab_goal - self.crab_x)
        else:
            self.crab_wait -= dt
            if self.crab_wait <= 0:
                self.crab_wait, self.crab_goal = r.uniform(3, 9), r.uniform(16, 50)

    # Drawing

    def _scenery(self):
        a = np.zeros((N, N, 3), np.uint8)
        yy, xx = np.mgrid[0:N, 0:N]
        level = yy / FLOOR_Y * (len(WATER) - 1)
        step = np.clip(np.floor(level + BAYER[yy % 4, xx % 4]), 0, len(WATER) - 1).astype(int)
        a[:] = WATER[step]
        rng = random.Random(4)
        for x in range(N):
            top = FLOOR_Y + round(1.2 * math.sin(x / 9) + 0.6 * math.sin(x / 4))
            for y in range(top, N):
                a[y, x] = (
                    (235, 180, 90) if y == top else rng.choice([(200, 140, 60)] * 5 + [(160, 100, 40), (235, 180, 90)])
                )
        # Rocks, lit from above, a dark cave in the big one.
        for cx, cy, rx, ry in ((44, 57, 9, 9), (34, 58, 5, 5)):
            for y in range(N):
                for x in range(N):
                    d = ((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2
                    if d < 1 and y < cy + 2:
                        lit = (cy - y) / ry + (cx - x) / rx * 0.4 + BAYER[y % 4, x % 4] * 0.5
                        a[y, x] = (165, 150, 170) if lit > 0.95 else (110, 95, 125) if lit > 0.5 else (70, 58, 90)
        for y in range(52, 59):
            half = 3 if y > 53 else 2 if y == 53 else 1
            a[y, 44 - half : 44 + half + 1] = (0, 0, 0)
        # A little branching coral.
        for x, y in CORAL:
            a[y, x] = COLOURS["R"] if y > 52 else (255, 120, 80)
        return a

    def _put(self, a, x, y, colour):
        x, y = round(x), round(y)
        if 0 <= x < N and 0 <= y < N:
            a[y, x] = colour

    def _fish(self, a, f):
        art = f.art[int(f.beat) % 2]
        wide = max(0.25, abs(f.face)) * f.w  # narrower as it turns
        left, top, cols = round(f.x - wide / 2), round(f.y - f.h / 2), max(2, round(wide))
        for row, line in enumerate(art):
            for i in range(cols):
                c = line[min(f.w - 1, int((i + 0.5) / cols * f.w))]
                if c != ".":
                    self._put(a, left + (i if f.face > 0 else cols - 1 - i), top + row, COLOURS[c])

    def _weed(self, a, weed, i):
        x, tall, main, other = weed
        for k in range(tall):
            sway = math.sin(self.t * 1.1 + i * 1.7 - k * 0.22) * 2.6 * (k / tall) ** 1.2
            y = FLOOR_Y + 1 - k
            self._put(a, x + sway, y, COLOURS[main])
            if k % 4 in (1, 2) and k < tall - 2:
                self._put(a, x + sway + (1 if k % 8 < 4 else -1), y, COLOURS[other])

    def frame(self):
        a = self.back.copy()
        # Two slanted shafts of light drifting across the water, dithered.
        yy, xx = np.mgrid[0:N, 0:N]
        shaft = np.sin((xx + yy * 0.45) / 6.5 + self.t * 0.25) + 0.6 * np.sin((xx + yy * 0.45) / 11 - self.t * 0.17)
        glow = (shaft - 0.75 - yy / 75) > BAYER[yy % 4, xx % 4] * 0.8
        water = (self.back[..., 0] == 0) & (self.back[..., 2] > 0)
        lit = glow & water
        a[lit] = np.minimum(255, a[lit].astype(int) + (0, 34, 40))
        # The surface.
        for x in range(N):
            s = math.sin(x / 4 + self.t * 1.6) + math.sin(x / 7 - self.t * 1.1)
            a[0, x] = (150, 230, 255)
            a[1, x] = (150, 230, 255) if s > 0.3 else (0, 160, 230)
            if s > 1.2:
                a[2, x] = (0, 160, 230)
        for i, w in enumerate(self.weeds):
            if i % 2 == 0:
                self._weed(a, w, i)
        for f in self.school:
            self._fish(a, f)
        for f in self.fish:
            self._fish(a, f)
        for i, w in enumerate(self.weeds):
            if i % 2:
                self._weed(a, w, i)
        moving = abs(self.crab_goal - self.crab_x) > 0.5
        crab = CRAB[int(self.t * (6 if moving else 0.7)) % 2]
        for row, line in enumerate(crab):
            for col, c in enumerate(line):
                if c != ".":
                    self._put(a, self.crab_x - 4 + col, 57 + row, COLOURS[c])
        for x, y, phase, big in self.bubbles:
            bx = x + math.sin(y / 4 + phase) * 1.4
            self._put(a, bx, y, (200, 245, 255))
            if big:
                self._put(a, bx + 1, y, (90, 200, 255))
                self._put(a, bx, y + 1, (90, 200, 255))
        for x, y, _ in self.food:
            self._put(a, x, y, (255, 190, 60))
        return a


# Who turns it on and off


def _until(path: Path) -> float | None:
    """The time (time.time) a file says, or None without one."""
    try:
        return float(path.read_text())
    except FileNotFoundError, ValueError:
        return None


def _say(path: Path, seconds: float | None) -> None:
    """`seconds` from now (None: for good) in `path`, swapped in whole; not synced to disk, as a live drawing says it
    many times a second and none of it matters after a power cut."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    tmp.write_text(str(math.inf if seconds is None else time.time() + seconds))
    os.replace(tmp, path)


def _lock(root: Path):
    """The tank's lock, taken: an open file to keep, or None when a tank has it."""
    path = root / LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a")  # noqa: SIM115 - held open for as long as the lock is
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f


class FishTank:
    """The display's side: turns the tank on and off, feeds the fish, and has them make way. Any process's will do."""

    def __init__(self, root: Path, panel):
        self._root, self._panel = root, panel

    def on(self) -> bool:
        if _until(self._root / RUN_FILE) is None:
            return False
        if lock := _lock(self._root):
            lock.close()
            return False  # it was wanted, and whoever ran it is gone
        return True

    def start(self, seconds: float | None = None) -> None:
        """The tank on the panel, for `seconds` or until stopped; on already, just that long from now. Raises
        TankError when the panel doesn't show it."""
        if self.on():
            _say(self._root / RUN_FILE, seconds)
            return self.release()
        for _ in range(40):  # one just turned off may still be putting its last frame down
            if lock := _lock(self._root):
                lock.close()
                break
            time.sleep(0.05)
        self.release()
        _say(self._root / RUN_FILE, seconds)
        try:
            said = self._spawn()
        except OSError as e:
            said = str(e)
        if said != "shown":
            self.stop()
            raise TankError(said or "the fish tank didn't start")

    def _spawn(self) -> str:
        """The tank's own process started, and the first thing it says: "shown", or why not."""
        from .display import PANEL_KEY

        command = [sys.executable, "-m", __name__, self._panel.host, str(self._panel.port), str(self._root)]
        env = os.environ | {PANEL_KEY: self._panel.key, "PYTHONUNBUFFERED": "1"}
        tank = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        first, heard = [], threading.Event()

        def listen() -> None:
            for line in tank.stdout:
                if heard.is_set():
                    print(f"(display: the fish tank: {line.strip()})")
                else:
                    first.append(line.strip())
                    heard.set()
            tank.wait()
            heard.set()

        threading.Thread(target=listen, daemon=True, name="fishtank").start()
        if not heard.wait(START_S):
            tank.terminate()
        return first[0] if first else ""

    def stop(self) -> None:
        """No longer wanted: it lets go of the panel within a frame, leaving it for whoever stopped it to darken."""
        (self._root / RUN_FILE).unlink(missing_ok=True)
        self.release()

    def feed(self) -> None:
        _say(self._root / FED_FILE, 0)

    def hold(self, seconds: float | None) -> None:
        """Something else is about to be shown, for `seconds` or for good: the fish make way until then."""
        _say(self._root / HELD_FILE, seconds)

    def release(self) -> None:
        (self._root / HELD_FILE).unlink(missing_ok=True)


class TankError(RuntimeError):
    """Why the tank isn't on the panel, as said to the model."""


# The tank's own process


def swim(panel, root: Path, tank: Tank | None = None, alive=lambda: True, say=print) -> None:
    """The tank on `panel` until it's not wanted, its time is up or `alive` says TARS is gone. Says "shown" once the
    first frame is up; the panel not taking that one ends it, and one lost later is tried again."""
    from .home import HomeError

    tank = tank or Tank()
    shown, last, fed = False, time.monotonic(), _until(root / FED_FILE)

    def wanted() -> bool:
        until = _until(root / RUN_FILE)
        return until is not None and time.time() < until and alive()

    def held() -> bool:
        return time.time() < (_until(root / HELD_FILE) or 0)

    try:
        while wanted():
            if held():
                time.sleep(0.05)
                continue
            off = False
            try:
                with panel.talking() as ask:
                    turn = time.monotonic()
                    while time.monotonic() - turn < TURN_S and wanted() and not held():
                        # Off with its buttons, a frame would light it again: wait for it to be turned up. Not before
                        # the first, which was asked for to be seen.
                        if shown and ask(b"state\n") == "state 0":
                            off = True
                            break
                        now = time.monotonic()
                        if (feeding := _until(root / FED_FILE)) != fed:
                            fed = feeding
                            tank.feed()
                        tank.step(min(now - last, 0.2))  # by the clock: a slow frame doesn't slow the fish
                        last = now
                        said = ask(b"frame\n" + tank.frame().tobytes())
                        if said != "shown":
                            raise HomeError(f"the panel said {said or 'nothing'}")
                        if not shown:
                            shown = True
                            say("shown")
                        time.sleep(max(0.0, 1 / FPS - (time.monotonic() - now)))
            except HomeError as e:
                say(str(e))
                if not shown:
                    return
                time.sleep(RETRY_S)
            if off:
                time.sleep(1)
    finally:
        # Turned off, whoever did it darkens the panel; its time up, or TARS gone, nobody else will.
        if shown and (root / RUN_FILE).exists() and not held():
            try:
                panel.clear()
            except HomeError as e:
                say(str(e))


def main() -> None:
    from .display import PANEL_KEY, Panel

    host, port, root = sys.argv[1], int(sys.argv[2]), Path(sys.argv[3])
    lock = _lock(root)
    if lock is None:
        return print("a fish tank is on already")
    os.nice(10)  # the listening comes first
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # so the panel is darkened on the way out
    parent = os.getppid()
    with lock:
        swim(Panel(host, os.environ[PANEL_KEY], port), root, alive=lambda: os.getppid() == parent)


if __name__ == "__main__":
    main()
