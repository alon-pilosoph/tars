"""A 64x64 LED panel by the house's TARS ([[home.devices]] kind = "display", docs/home.md#a-display): asked to draw
something, TARS has an image model paint it as pixel art, puts that art on the panel's 64x64 grid, and sends a picture
of how the panel shows it to the asker's TARS page and chat. With the panel's address (host), the frame also goes to
the panel itself: an Adafruit MatrixPortal S3 on our own firmware (firmware/led-panel), over the house's Wi-Fi.

A picture is kept only when they ask for that ("save it"), with what was asked for and the prompt sent for it
(display/history): "show me the fox again" puts it back on the panel without painting it again. One that isn't saved
is there until the next is drawn. "Off" darkens the panel.

It writes too: a few words in a pixel font, in colour (display_text.py), free and instant: TARS's own way to mark a
moment, or when asked. They go dark after a minute, and so does the goodbye's line, written for a few seconds when
a conversation ends ("thanks", "that's all": lights_out).

It can be a fish tank too (fishtank.py): a live simulation, on until turned off. Words, pictures and drawings go up over
it, and the fish are back once their time is up.

Retro Diffusion paints by default: a pixel-art model that draws on a true 64x64 grid, and writes a fuller prompt from
the few words asked for (its own prompt expansion, left on). OpenAI's image model is the fallback, without a Retro
Diffusion key. It paints a 1024x1024 picture, and saying "64x64" doesn't make it draw 64 cells, nor keep its grid
straight, so the grid is found rather than assumed: the cell counts whose lines sit on the most colour edges are
tried, each line moved to the strongest edge near it, and the grid that rebuilds the image best is read, a colour per
cell. A picture that isn't on a grid at all is shrunk instead.

The preview follows the panel's colour path (ESP32-HUB75-MatrixPanel-DMA: RGB565, the CIE 1931 curve, a linear
brightness window), where drawing values below about 8 light nothing: dark colours are lifted so they still show."""

import base64
import hashlib
import hmac
import io
import json
import re
import socket
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import numpy as np

from . import usage
from .conversations import FILE, SentItem
from .files import atomic_write
from .fishtank import FishTank, TankError
from .home import DELETE, DRAW, FEED_FISH, FISH_TANK, OFF, SAVE, SHOW, STATUS, WRITE, Device, HomeError, Request

SIZE = 64
RETRO, OPENAI = "retrodiffusion", "openai"  # who paints ([[home.devices]] service)
RETRO_KEY = "RETRO_DIFFUSION_API_KEY"
RETRO_URL = "https://api.retrodiffusion.ai/v2/inferences"
RETRO_STYLE = "rd_core__default"  # RD Core, $0.10 a picture at any size: the one that drew a fox in the snow best
RETRO_POLL_S = 1.5  # about 8 s a picture
MODEL = "gpt-image-2.6-sunburst"  # it kept to the asked grid where chatgpt-image-latest only roughly did
QUALITY = "medium"
TIMEOUT_S = 120  # about 20 s an image, but the image endpoint has its slow moments
PHOTO = "photo"  # who made a picture that's someone's photo, framed on the TARS page
PHOTO_GOAL = "a photo from the TARS page"  # what it's called when it's saved or asked for again
DRAWN = "drawn"  # who made a picture that's someone's drawing, from the TARS page's Draw
DRAWING_GOAL = "a drawing from the TARS page"
FRAME_FILE = Path("display") / "last.png"
LAST_FILE = Path("display") / "last.json"  # what was asked for it, the prompt, who painted it, when
HISTORY_DIR = Path("display") / "history"  # a PNG per picture, and history.jsonl: what was asked, the prompt, when
LISTED = 15  # pictures drawn before, newest first, in the status the model reads
WORDS_MINUTES = 1.0  # words written stay this long unless told otherwise: they're for the moment
PICTURE_MINUTES = 15.0  # a picture (drawn, shown again, a page's photo) stays this long unless told otherwise
# The panel's firmware darkens itself an hour after TARS last gave it anything (a TARS restart loses TARS's timers), so
# whatever is asked to stay longer is kept up by telling the panel it's still wanted, this often.
KEEP_S = 20 * 60
# What someone says when they want them up longer ("for ten minutes", "leave it up", "all night").
ASKS_HOW_LONG = re.compile(
    r"\b(seconds?|minutes?|mins?|hours?|until|till|stays?|keep|leave|longer|forever|all (day|night|evening|morning))\b",
    re.IGNORECASE,
)
GOODBYE_S = 6.0  # the goodbye's line stays this long, then the panel goes dark
PANEL_KEY = "DISPLAY_PANEL_KEY"  # the panel's firmware has the same, as TARS_KEY
PANEL_PORT = 8790
PANEL_TIMEOUT_S = 5
FLOOR = 34  # the dimmest a coloured cell is drawn: below about 8 the panel lights nothing, and the curve eats more
LOOKS = 3  # how many of the last words' looks the model is told, the goodbyes' among them
PHOTO_COLOUR = 1.15  # a photo's colours, lifted this much: more turned skin orange on the panel
PHOTO_CONTRAST = 1.15
PHOTO_SHARPEN = 1.6  # after shrinking to 64x64: eyes and glasses stay lines, not smudges
MIN_GRID = 0.7  # how well a grid must rebuild the image for it to count as pixel art
# How much worse than the best grid the asked-for 64x64 may rebuild the image and still be read. A model paints a few
# details (an eye's glint) on half cells, so a finer grid always explains a little more; but shrinking that finer
# grid back to 64 averages those details away, where reading on 64 keeps them.
PREFER_64 = 0.03
# Only what the panel needs (an exact grid, flat cells, features thick enough to show) and one style: retro pixel art
# in a limited palette. Colours and mood are left to what was asked for: asking for vibrant, saturated colours and no
# dark areas made every picture loud, and a dark background is fine on LEDs (dim colours are lifted anyway).
PROMPT = (
    "Retro pixel art for a 64x64 LED matrix, in a limited palette of about 8 to 12 colors. Draw on an exact 64x64 "
    "grid: the 1024x1024 image is 64 columns and 64 rows of solid 16x16-pixel squares, every square one flat color, "
    "no anti-aliasing, no border, no text unless asked for. Every feature at least 2 squares thick. Subject: {goal}."
)


# From a photo they sent: the same pixel art, with the photo's people and things kept recognizable. Square, as the
# panel is, whatever shape the photo was.
FROM_PHOTO = (
    "Redraw the given photo as retro pixel art for a 64x64 LED matrix, in a limited palette of about 8 to 12 colors. "
    "Draw on an exact 64x64 grid: the 1024x1024 square image is 64 columns and 64 rows of solid 16x16-pixel squares, "
    "every square one flat color, no anti-aliasing, no border, no text unless asked for. Every feature at least 2 "
    "squares thick. Keep who and what is in the photo recognizable: the same people (faces, hair, glasses, beards, "
    "skin tones, clothes and their colors), animals and things, in the same poses; crop to what matters, so faces "
    "fill the square. What to make of it: {goal}."
)


# Reading the art's grid


def _trim_border(a: np.ndarray, tol: int = 24, share: float = 0.97) -> np.ndarray:
    """Without a thin frame of (nearly) the corners' colour the model drew around its art, if there is one."""
    corner = np.median(np.stack([a[0, 0], a[0, -1], a[-1, 0], a[-1, -1]]), axis=0)
    flat = np.abs(a.astype(int) - corner).sum(axis=2) <= tol
    rows, cols = flat.mean(axis=1) >= share, flat.mean(axis=0) >= share
    if rows.all() or cols.all():
        return a
    top, bottom = int(np.argmin(rows)), len(rows) - int(np.argmin(rows[::-1]))
    left, right = int(np.argmin(cols)), len(cols) - int(np.argmin(cols[::-1]))
    # Only a thin frame: a dark background filling half the picture is part of the art.
    if min(top, len(rows) - bottom, left, len(cols) - right) == 0 or max(top, left) > a.shape[0] * 0.08:
        return a
    return a[top:bottom, left:right]


def _edges(g: np.ndarray, axis: int) -> np.ndarray:
    """How much the colour changes across each boundary along an axis: e[i] is between i and i + 1."""
    return np.abs(np.diff(g, axis=axis)).sum(axis=1 - axis)


def _best_counts(e: np.ndarray, top: int, lo: int = 16, hi: int = 128) -> list[int]:
    """The `top` cell counts whose evenly spaced lines sit on the most edge, against the edge everywhere."""
    n_px, base = len(e) + 1, e.mean() + 1e-9
    scores = {}
    for n in range(lo, min(hi, n_px // 2) + 1):
        lines = np.rint(np.arange(1, n) * n_px / n).astype(int) - 1
        at = np.maximum.reduce([e[np.clip(lines + d, 0, len(e) - 1)] for d in (-1, 0, 1)])
        scores[n] = float(at.mean() / base)
    return sorted(scores, key=lambda n: -scores[n])[:top]


def _snapped(e: np.ndarray, n: int) -> np.ndarray:
    """n cells' boundaries, 0 and the end included, each inner line moved to the strongest edge within a third of a
    cell: a model's grid drifts."""
    n_px = len(e) + 1
    p = n_px / n
    lines = [0]
    for k in range(1, n):
        guess, r = round(k * p), max(1, int(p * 0.3))
        lo, hi = max(lines[-1] + 2, guess - r), min(n_px - 2, guess + r)
        lines.append(lo + int(np.argmax(e[lo - 1 : hi])) if hi > lo else guess)
    lines.append(n_px)
    return np.array(lines)


def _rebuild(af: np.ndarray, spread: float, xl: np.ndarray, yl: np.ndarray) -> float:
    """How well one flat colour per cell rebuilds the image (`af`, as floats; `spread`, its mean distance from its
    mean colour): 1 is exactly (true pixel art)."""
    dy, dx = np.diff(yl), np.diff(xl)
    sums = np.add.reduceat(np.add.reduceat(af, yl[:-1], axis=0), xl[:-1], axis=1)
    means = sums / (dy[:, None] * dx[None, :])[:, :, None]
    err = np.abs(af - np.repeat(np.repeat(means, dy, axis=0), dx, axis=1)).mean()
    return float(1 - err / spread)


def _cells(a: np.ndarray, xl: np.ndarray, yl: np.ndarray) -> np.ndarray:
    """Each cell's colour: the median of its middle half, away from the boundaries' blur."""
    out = np.zeros((len(yl) - 1, len(xl) - 1, 3), np.uint8)
    for j in range(len(yl) - 1):
        for i in range(len(xl) - 1):
            x0, x1, y0, y1 = xl[i], xl[i + 1], yl[j], yl[j + 1]
            qx, qy = max(1, (x1 - x0) // 4), max(1, (y1 - y0) // 4)
            patch = a[y0 + qy : max(y0 + qy + 1, y1 - qy), x0 + qx : max(x0 + qx + 1, x1 - qx)]
            out[j, i] = np.median(patch.reshape(-1, 3), axis=0)
    return out


def _grid(a: np.ndarray, top: int = 6) -> tuple[np.ndarray, float]:
    """The art's cells: on 64x64, as asked, when that rebuilds it within PREFER_64 of the best grid; else on the grid
    that rebuilds it best, of those within 0.01 of the best the one with the fewest cells (more cells always rebuild a
    little better)."""
    af = a.astype(np.float32)
    spread = float(np.abs(af - af.mean(axis=(0, 1))).mean()) + 1e-9
    g = af.mean(axis=2)
    ex, ey = _edges(g, 1), _edges(g, 0)
    found = []
    for nx in _best_counts(ex, top):
        xl = _snapped(ex, nx)
        for ny in _best_counts(ey, top):
            yl = _snapped(ey, ny)
            found.append((_rebuild(af, spread, xl, yl), nx * ny, xl, yl))
    best = max(f[0] for f in found)
    if a.shape[0] >= 2 * SIZE and a.shape[1] >= 2 * SIZE:
        xl, yl = _snapped(ex, SIZE), _snapped(ey, SIZE)
        if (score := _rebuild(af, spread, xl, yl)) >= best - PREFER_64:
            return _cells(a, xl, yl), score
    score, _, xl, yl = min((f for f in found if f[0] >= best - 0.01), key=lambda f: f[1])
    return _cells(a, xl, yl), score


def _onto_panel(cells: np.ndarray) -> np.ndarray:
    """The art's cells onto 64x64: as they are at 64, nearest when coarser, and when finer shrunk and snapped back to
    the art's own colours (shrinking mustn't invent muddy in-between shades)."""
    from PIL import Image

    ny, nx = cells.shape[:2]
    if (nx, ny) == (SIZE, SIZE):
        return cells
    im = Image.fromarray(cells)
    if nx <= SIZE and ny <= SIZE:
        return np.asarray(im.resize((SIZE, SIZE), Image.Resampling.NEAREST))
    small = np.asarray(im.resize((SIZE, SIZE), Image.Resampling.BOX)).astype(int)
    colours = np.unique(cells.reshape(-1, 3), axis=0).astype(int)
    nearest = ((small[:, :, None, :] - colours[None, None]) ** 2).sum(axis=3).argmin(axis=2)
    return colours[nearest].astype(np.uint8)


def _lift(a: np.ndarray) -> np.ndarray:
    """Dark colours up to FLOOR, so the panel still lights them; near-black stays off."""
    m = a.max(axis=2, keepdims=True).astype(float)
    k = np.where((m > 9) & (m < FLOOR), FLOOR / np.maximum(m, 1), 1.0)
    out = np.clip(np.rint(a * k), 0, 255)
    out[m[:, :, 0] <= 9] = 0
    return out.astype(np.uint8)


def _upright(im):
    """A phone's photo as it was taken: many are stored sideways, with a tag that says which way to turn them."""
    from PIL import ImageOps

    return ImageOps.exif_transpose(im)


def photo(image: bytes) -> np.ndarray:
    """A photo (PNG, JPEG...) as a 64x64 frame, squeezed to fit: frame it square first (the TARS page does). Its
    brightness is stretched and its colours lifted a little, so a face still reads on 64x64 LEDs; brightness only,
    channels together, or skin turns orange."""
    from PIL import Image, ImageEnhance, ImageOps

    try:
        im = _upright(Image.open(io.BytesIO(image)))
        im.load()
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        raise ValueError("that isn't a picture TARS can open") from e
    black = Image.new("RGBA", im.size, (0, 0, 0, 255))
    black.alpha_composite(im.convert("RGBA"))  # what's see-through is an LED that's off
    im = ImageOps.autocontrast(black.convert("RGB"), cutoff=1, preserve_tone=True)
    im = ImageEnhance.Contrast(ImageEnhance.Color(im).enhance(PHOTO_COLOUR)).enhance(PHOTO_CONTRAST)
    small = ImageEnhance.Sharpness(im.resize((SIZE, SIZE), Image.Resampling.LANCZOS)).enhance(PHOTO_SHARPEN)
    return _lift(np.asarray(small))


def fit(image: bytes) -> np.ndarray:
    """Any image (PNG, JPEG...) as a 64x64 RGB frame for the panel: art of 64x64 or less as it is, bigger pixel art
    read on its own grid, anything else shrunk."""
    from PIL import Image

    im = _upright(Image.open(io.BytesIO(image))).convert("RGBA")
    black = Image.new("RGBA", im.size, (0, 0, 0, 255))
    black.alpha_composite(im)  # what's see-through is an LED that's off
    whole = np.asarray(black.convert("RGB"))
    if whole.shape[0] <= SIZE and whole.shape[1] <= SIZE:  # already pixel for pixel, or coarser: as it is
        return _lift(np.asarray(black.convert("RGB").resize((SIZE, SIZE), Image.Resampling.NEAREST)))
    trimmed = _trim_border(whole)
    tries = [whole] if trimmed.shape == whole.shape else [whole, trimmed]
    # A dark edge may be a frame or the art's own (a night sky): read both ways, keep what explains the image better.
    a, (cells, score) = max(((t, _grid(t)) for t in tries), key=lambda r: r[1][1])
    if score < MIN_GRID:
        frame = np.asarray(Image.fromarray(a).resize((SIZE, SIZE), Image.Resampling.LANCZOS))
    else:
        frame = _onto_panel(cells)
    return _lift(frame)


# How the panel shows a frame


def _cie(v: int) -> int:
    """The library's lumConvTab_8bit: the CIE 1931 lightness curve, on by default."""
    lightness = v / 255 * 100
    y = lightness / 902.3 if lightness <= 8 else ((lightness + 16) / 116) ** 3
    return round(y * 255)


def _srgb(y: float) -> int:
    c = 12.92 * y if y <= 0.0031308 else 1.055 * y ** (1 / 2.4) - 0.055
    return round(255 * min(1.0, c))


def _lut(brightness: int) -> list[int]:
    """A drawing value to what a screen shows of the LED, per channel: RGB565 (5, 6 and 5 bits, refilled from the top
    bits), the curve, then the brightness window (64 clocks wide, 4 blanked at each latch)."""
    active_max = 64 - 2 * 4
    share = max(active_max * brightness // 255, 1 if brightness else 0) / active_max
    out = []
    for bits in (5, 6, 5):
        for v in range(256):
            top = v & (0xFF << (8 - bits)) & 0xFF
            out.append(_srgb(_cie(top | (top >> bits)) / 255 * share))
    return out


def preview(frame: np.ndarray, cell: int = 10, brightness: int = 255) -> bytes:
    """A PNG of the frame as the panel shows it: round LEDs on black plastic, light bleeding only into the gaps."""
    from PIL import Image, ImageDraw, ImageFilter

    im = Image.fromarray(frame).point(_lut(brightness))
    w = SIZE * cell
    dots = Image.new("RGB", (w, w), (8, 8, 9))
    mask = Image.new("L", (w, w), 0)
    d, md = ImageDraw.Draw(dots), ImageDraw.Draw(mask)
    r = cell * 0.38
    px = im.load()
    for y in range(SIZE):
        for x in range(SIZE):
            c = px[x, y]
            cx, cy = x * cell + cell / 2, y * cell + cell / 2
            d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=c if sum(c) else (22, 22, 24))
            md.ellipse((cx - r, cy - r, cx + r, cy + r), fill=255)
    glow = dots.filter(ImageFilter.GaussianBlur(cell * 0.9))
    gaps = Image.blend(dots, Image.eval(glow, lambda v: min(255, v * 2)), 0.35)
    out = io.BytesIO()
    Image.composite(dots, gaps, mask).save(out, "PNG")
    return out.getvalue()


def png(frame: np.ndarray) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.fromarray(frame).save(out, "PNG")
    return out.getvalue()


# Who paints


class RetroDiffusion:
    """Retro Diffusion's API: a picture is a task, asked for and then waited on."""

    what = "about 10 seconds, 10 cents"

    def __init__(self, key: str, style: str = RETRO_STYLE, client=None, sleep=None):
        import time

        import httpx

        self._key, self.style = key, style
        self.name = f"Retro Diffusion, {style}"
        self._http = client or httpx.Client(timeout=30)
        self._sleep = sleep or time.sleep
        self._clock = time.monotonic

    def prompt(self, goal: str) -> str:
        """What's sent: their words as they are, for Retro Diffusion's own prompt writer to fill in."""
        return goal

    def paint(self, goal: str) -> bytes:
        import uuid

        import httpx

        body = {"prompt": self.prompt(goal), "prompt_style": self.style, "width": SIZE, "height": SIZE, "num_images": 1}
        # The same key on a retry gets the same task, never a second charge.
        headers = {"X-RD-Token": self._key, "Idempotency-Key": str(uuid.uuid4())}
        try:
            r = self._http.post(RETRO_URL, headers=headers, json=body)
            r.raise_for_status()
            task = r.json()["task_id"]
            deadline = self._clock() + TIMEOUT_S
            while True:
                found = self._http.get(f"{RETRO_URL}/tasks/{task}", headers={"X-RD-Token": self._key})
                found.raise_for_status()
                state = found.json()
                if state.get("status") not in ("accepted", "pending", "running"):
                    break
                if self._clock() > deadline:
                    raise HomeError("the image model took too long, so no picture this time")
                self._sleep(RETRO_POLL_S)
        except (httpx.HTTPError, KeyError, ValueError) as e:
            raise HomeError(f"the image model didn't draw it: {e}") from e
        if state.get("status") != "succeeded":
            error = state.get("error") or {}
            raise HomeError(f"the image model didn't draw it: {error.get('message') or state.get('status')}")
        result = state.get("result") or {}
        usage.image(RETRO, str(result.get("model") or self.style.partition("__")[0]))
        images = result.get("base64_images") or []
        if not images:
            raise HomeError("the image model answered with no picture")
        return base64.b64decode(images[0])


class OpenAIImages:
    """OpenAI's image model, asked for pixel art on a 64x64 grid it doesn't keep to exactly (fit reads it)."""

    what = "about 20 seconds, a few cents"

    def __init__(self, client, model: str = MODEL, quality: str = QUALITY):
        self._client, self.model, self.quality = client, model, quality
        self.name = f"OpenAI, {model}"

    def prompt(self, goal: str) -> str:
        return PROMPT.format(goal=goal)

    def paint(self, goal: str) -> bytes:
        from openai import OpenAIError

        try:
            r = self._client.images.generate(
                model=self.model, prompt=self.prompt(goal), size="1024x1024", quality=self.quality, n=1
            )
        except OpenAIError as e:
            raise HomeError(f"the image model didn't draw it: {e}") from e
        used = getattr(r, "usage", None)
        usage.llm(
            OPENAI,
            self.model,
            input=int(getattr(used, "input_tokens", 0) or 0),
            output=int(getattr(used, "output_tokens", 0) or 0),
            reported=used is not None,
        )
        data = r.data[0].b64_json if r.data else None
        if not data:
            raise HomeError("the image model answered with no picture")
        return base64.b64decode(data)


class PhotoEditor:
    """OpenAI's image model, given a photo they sent and asked to redraw it as the panel's pixel art (FROM_PHOTO): a
    caricature, a cartoon, them as astronauts. Whoever paints from words alone (Retro Diffusion takes no photo)."""

    what = "about 30 seconds, a few cents"

    def __init__(self, client, model: str = MODEL, quality: str = QUALITY):
        self._client, self.model, self.quality = client, model, quality
        self.name = f"OpenAI, {model}, from a photo"

    def prompt(self, goal: str) -> str:
        return FROM_PHOTO.format(goal=goal)

    def paint(self, goal: str, image: bytes) -> bytes:
        from openai import OpenAIError

        try:
            r = self._client.images.edit(
                model=self.model,
                image=("photo.png", _as_png(image), "image/png"),
                prompt=self.prompt(goal),
                size="1024x1024",
                quality=self.quality,
                n=1,
            )
        except OpenAIError as e:
            raise HomeError(f"the image model didn't draw it: {e}") from e
        used = getattr(r, "usage", None)
        usage.llm(
            OPENAI,
            self.model,
            input=int(getattr(used, "input_tokens", 0) or 0),
            output=int(getattr(used, "output_tokens", 0) or 0),
            reported=used is not None,
        )
        data = r.data[0].b64_json if r.data else None
        if not data:
            raise HomeError("the image model answered with no picture")
        return base64.b64decode(data)


def _as_png(image: bytes) -> bytes:
    """A photo (JPEG, PNG, WebP...) upright, as a PNG no bigger than the model works at: a phone's photo is often
    stored sideways, and a big one only costs upload time. Raises HomeError when it isn't a picture."""
    from PIL import Image

    try:
        im = _upright(Image.open(io.BytesIO(image)))
        im.load()
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        raise HomeError("the photo isn't a picture TARS can open") from e
    im = im.convert("RGB")
    im.thumbnail((1536, 1536))
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


# The panel itself


def _yes(value) -> bool:
    """A model's true, however it wrote it."""
    return value is True or str(value).strip().lower() in ("true", "yes", "1")


def _minutes(args: dict, request: Request, usual: float) -> float:
    """How long to show it: `usual`, or what they asked for (0, until turned off). Longer than usual only when they
    said how long: a model's own idea of "longer" isn't theirs."""
    minutes = args.get("minutes")
    minutes = usual if minutes is None else float(minutes)
    longer = minutes > usual or minutes <= 0
    if longer and request.heard and not ASKS_HOW_LONG.search(request.heard):
        return usual
    return minutes


def _stays(minutes: float) -> str:
    return f"for {minutes:g} minute{'s' * (minutes != 1)}" if minutes > 0 else "until turned off"


class Panel:
    """The MatrixPortal's firmware: it says "tars-panel 1 <nonce>", is answered with an HMAC of the nonce under the
    shared key, then takes "frame" and 64x64 RGB bytes and says "shown"."""

    def __init__(self, host: str, key: str, port: int = PANEL_PORT, timeout: float = PANEL_TIMEOUT_S):
        self.host, self.key, self.port, self.timeout = host, key, port, timeout

    def show(self, frame: np.ndarray) -> None:
        """Raises HomeError, saying why, when the panel doesn't show it."""
        self._ask(b"frame\n" + np.ascontiguousarray(frame, dtype=np.uint8).tobytes(), "shown")

    def clear(self) -> None:
        """All dark. Raises HomeError when the panel doesn't answer."""
        self._ask(b"clear\n", "cleared")

    def keep(self) -> None:
        """What it shows is still wanted: its hour before it darkens itself starts again. Firmware older than that
        never darkens itself, so its "unknown" is fine. Raises HomeError when it doesn't answer."""
        said = self._talk(b"keep\n")
        if said != "kept" and not said.startswith("failed unknown"):
            raise HomeError(f"the panel said {said or 'nothing'}")

    def brightness(self) -> int | None:
        """How bright it is now, 0-255 (0: turned off with its buttons); None from firmware too old to say.
        Raises HomeError when it doesn't answer."""
        said = self._talk(b"state\n")
        if said.startswith("state "):
            try:
                return max(0, min(255, int(said.split()[1])))
            except ValueError:
                pass
        if said.startswith("failed unknown"):
            return None
        raise HomeError(f"the panel said {said or 'nothing'}")

    def _ask(self, command: bytes, done: str) -> None:
        said = self._talk(command)
        if said != done:
            raise HomeError(f"the panel said {said or 'nothing'}")

    def _talk(self, command: bytes) -> str:
        """The panel's one-line answer to `command`."""
        with self.talking() as ask:
            return ask(command)

    @contextmanager
    def talking(self) -> Iterator[Callable[[bytes], str]]:
        """A connection to the panel, once TARS has proved it has the key: a call with a command gives its one-line
        answer. The panel takes one at a time, so it's not to be kept long. Raises HomeError when it doesn't answer."""
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as s, s.makefile("rwb") as f:
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

                def ask(command: bytes) -> str:
                    f.write(command)
                    f.flush()
                    return f.readline().decode(errors="replace").strip()

                hello = f.readline().split()
                if len(hello) != 3 or hello[0] != b"tars-panel":
                    raise HomeError(f"{self.host} isn't the panel")
                if (
                    ask(b"auth " + hmac.new(self.key.encode(), hello[2], hashlib.sha256).hexdigest().encode() + b"\n")
                    != "ok"
                ):
                    raise HomeError("the panel didn't take TARS's key: check DISPLAY_PANEL_KEY")
                yield ask
        except OSError as e:
            raise HomeError(f"the panel at {self.host} didn't answer ({e.strerror or e})") from None


# The device


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower())) - {
        "a", "an", "the", "of", "in", "on", "and", "with", "again", "picture", "drawing",
    }  # fmt: skip


class Display(Device):
    actions = (STATUS, WRITE, DRAW, SHOW, SAVE, DELETE, FISH_TANK, FEED_FISH, OFF)

    def __init__(self, name: str, painter, root: Path, panel: Panel | None = None, editor: PhotoEditor | None = None):
        super().__init__(name)
        self.painter, self._root, self.panel, self.editor = painter, root, panel, editor
        if not panel:  # nothing to write on, nor to darken
            self.actions = tuple(x for x in self.actions if x not in (WRITE, FISH_TANK, FEED_FISH, OFF))
        self.tank = FishTank(root, panel) if panel else None
        self._history_lock = threading.Lock()
        self._shown = 0  # counts what the panel's been given: a timer darkens it only if nothing came since
        self._shown_lock = threading.Lock()
        self._looks: deque[str] = deque(maxlen=LOOKS)  # what the last words looked like, newest first (note)

    def what(self) -> str:
        from . import display_text

        writes = (
            "write (goal: a few words; font: one of these; colors: one per line; both always given; minutes: only if "
            "they say how long, else one) puts words on the panel in colour on black, free and instant. "
            f"Fonts: {display_text.catalog()}. "
            if self.panel
            else ""
        )
        fish = (
            "fish_tank (minutes: only if they say how long, else until turned off) turns on a live fish tank, free, "
            "which words and pictures go up over for their time; feed_fish drops food in for its fish; "
            if self.panel
            else ""
        )
        return (
            f"the {self.name}, a 64x64 LED panel: {writes}draw (goal: what to draw, in their own few words; the "
            f"image model fills in the details; minutes: only if they say how long, else {PICTURE_MINUTES:g}) "
            "paints it as pixel art, "
            + ("shows it on the panel, " if self.panel else "")
            + f"and sends a picture of the panel to the TARS page and chat, {self.painter.what} each; "
            + (
                "from_photo: true draws it from the photo they sent (this message's or one still in front of you), "
                "keeping the people and things in it recognizable, with goal what to make of it (a caricature, a "
                f"cartoon, them as astronauts; just the photo: 'the photo as it is'), {self.editor.what}; whenever "
                "they ask for a photo they sent on the panel, in any form, use from_photo, never describe it in "
                "goal instead; "
                if self.editor
                else "it can't draw from a photo they send (that needs an OpenAI key): say so before drawing; "
            )
            + "show (goal: "
            "which picture, the last drawn or one saved, as its status lists them; minutes: as for draw) puts it "
            "back without painting it "
            "again, free; save keeps the last picture drawn, only when they ask to save or keep it: no other is kept, "
            "and you never offer; delete (goal: which, as its status lists them, one a call) drops a saved picture "
            "for good, only when they ask for that; "
            + fish
            + "off darkens the panel, the fish tank too. Asked to show something again, "
            "show it rather than draw it anew"
        )

    def status(self) -> str:
        frame = self._root / FRAME_FILE
        last = "has a picture ready" if frame.exists() else "hasn't drawn anything yet"
        where = (
            f"pictures go to the panel at {self.panel.host}, and to the TARS page and chat"
            if self.panel
            else "no panel set (host), so pictures go to the TARS page and chat only"
        )
        unsaved, saved = self._unsaved(), self.history()[:LISTED]
        listed = "; ".join(f"{e['goal']} ({e['when'][:10]})" for e in saved)
        return (
            f"{self.name}: {last}; {where}"
            + ("; its fish tank is on" if self.tank and self.tank.on() else "")
            + (f"; the last one drawn, not saved: {unsaved['goal']}" if unsaved else "")
            + (f"; saved, newest first: {listed}" if saved else "; none saved")
        )

    def glance(self) -> None:
        return None  # what it can show is for the model: nothing about it belongs in the house at a glance

    # The history

    def history(self) -> list[dict]:
        """Every picture saved, newest first: goal, prompt, painter, when, file (under display/history)."""
        path = self._root / HISTORY_DIR / "history.jsonl"
        try:
            lines = path.read_text().splitlines()
        except FileNotFoundError:
            return []
        entries = []
        for line in lines:
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue  # a line cut short by a crash: the rest still count
        return entries[::-1]

    def _drew(self, goal: str, frame: np.ndarray, painter: str = "", prompt: str = "") -> None:
        """The last picture and what it is, in place of the one before: gone with the next, unless it's saved.
        `painter`: who made it, when not the painter (PHOTO: someone's photo, from the TARS page; the photo editor),
        with `prompt`, what it was asked, if anything."""
        prompt = prompt if painter else self.painter.prompt(goal)
        entry = {"when": datetime.now().astimezone().isoformat(timespec="milliseconds"), "goal": goal,
                 "prompt": prompt, "painter": painter or self.painter.name}  # fmt: skip
        with self._history_lock:
            atomic_write(self._root / FRAME_FILE, png(frame))
            atomic_write(self._root / LAST_FILE, json.dumps(entry))

    def last(self) -> dict | None:
        """The last picture drawn, saved or not; None if there's none, or nothing says what it is."""
        try:
            entry = json.loads((self._root / LAST_FILE).read_text())
        except FileNotFoundError, ValueError:
            return None
        return entry if (self._root / FRAME_FILE).exists() else None

    def _unsaved(self) -> dict | None:
        last = self.last()
        return last if last and all(e["when"] != last["when"] for e in self.history()) else None

    def _save(self, asked: str) -> str:
        """The last picture drawn, kept with those saved. `asked`: which they said, if they did: another one is gone."""
        with self._history_lock:
            last = self.last()
            if last is None:
                raise HomeError("there's no picture to save: nothing's been drawn")
            goal = last["goal"]
            if _words(asked) and not _words(asked) & _words(goal):
                raise HomeError(f"only the last picture drawn can be saved, and that's {goal}, not {asked}")
            if self._unsaved() is None:
                return f"done: {goal} was saved already"
            slug = "-".join(re.findall(r"[a-z0-9]+", goal.lower())[:6]) or "picture"
            folder = self._root / HISTORY_DIR
            name = f"{datetime.fromisoformat(last['when']):%Y%m%d-%H%M%S}-{slug}.png"
            atomic_write(folder / name, (self._root / FRAME_FILE).read_bytes())
            with open(folder / "history.jsonl", "a") as f:
                f.write(json.dumps(last | {"file": name}) + "\n")
        return f"done: {goal} is saved"

    def _find(self, asked: str) -> dict:
        """The picture `asked` means, the last drawn or one saved: its goal exactly, else the most words in common,
        newest on a tie."""
        unsaved = self._unsaved()
        drawn = ([unsaved] if unsaved else []) + self.history()
        if not drawn:
            raise HomeError("no picture is saved, and nothing's been drawn since")
        said = asked.strip().lower()
        for e in drawn:
            if e["goal"].strip().lower() == said:
                return e
        words = _words(said)
        best = max(drawn, key=lambda e: len(words & set(re.findall(r"[a-z0-9]+", e["goal"].lower()))))
        if not words & set(re.findall(r"[a-z0-9]+", best["goal"].lower())):
            listed = "; ".join(e["goal"] for e in drawn[:LISTED])
            raise HomeError(f"no picture like {asked!r} is kept; there are: {listed}")
        return best

    def _delete(self, asked: str) -> str:
        """The pictures saved as `asked`, gone for good: by what was asked for them exactly, else by its words when
        only one picture has them all. Never a best guess, as showing one is: nothing brings a picture back."""
        if not asked:
            raise HomeError("say which picture, as goal")
        with self._history_lock:
            drawn = self.history()
            goals = list(dict.fromkeys(e["goal"].strip().lower() for e in drawn))
            said = asked.strip().lower()
            found = [g for g in goals if g == said] or [g for g in goals if _words(said) and _words(said) <= _words(g)]
            if not found:
                raise HomeError(f"none saved like {asked!r}; saved: {'; '.join(goals[:LISTED]) or 'none'}")
            if len(found) > 1:
                raise HomeError(f"{asked!r} could be any of these, so ask which: {'; '.join(found[:LISTED])}")
            gone = [e for e in drawn if e["goal"].strip().lower() == found[0]]
            kept = [e for e in drawn if e not in gone]
            folder, last = self._root / HISTORY_DIR, self._root / FRAME_FILE
            # The list first: a picture listed with no file couldn't be shown, a file nothing lists is only litter.
            lines = "".join(json.dumps(e) + "\n" for e in reversed(kept))
            atomic_write(folder / "history.jsonl", lines.encode())
            for e in gone:
                path = folder / Path(e["file"]).name
                if last.exists() and path.exists() and last.read_bytes() == path.read_bytes():
                    last.unlink()
                    (self._root / LAST_FILE).unlink(missing_ok=True)
                path.unlink(missing_ok=True)
        many = f"all {len(gone)} pictures" if len(gone) > 1 else "the picture"
        return f"done: {many} of {gone[0]['goal']} deleted from those saved; what the panel shows is as it was"

    def rules(self) -> str:
        if not self.panel:
            return ""
        return (
            "An LED panel is yours to write on: when a moment calls for it (someone home again, offering the news, a "
            "goodnight, a joke that landed, a good morning), you may write a few words on it with write, unasked, "
            "alongside what you say: two or three words. Sparingly, so it stays special: not every turn, and only "
            "words, never a drawing unless one's asked for. Whenever you write, asked to or not, choose the font and "
            "the colours yourself, every time, to suit the words, even when it's only a name: what they ask for wins, "
            "and otherwise make it look different from the last ones."
        )

    def note(self) -> str:
        """The looks the panel's words had last, so the next one can differ."""
        looks = list(self._looks)
        if not looks:
            return ""
        return f"Words on the {self.name} last looked like this, newest first: {'; '.join(looks)}."

    def slow(self, action: str, args: dict) -> bool:
        return action == DRAW

    # What the panel shows

    def _put(self, frame: np.ndarray, seconds: float | None = None) -> None:
        """The frame on the panel; with `seconds`, dark again after (or back to the fish tank, if that's on), unless
        something else is shown by then; without, until something else is or it's turned off. Raises HomeError when the
        panel doesn't take it."""
        with self._shown_lock:
            self._shown += 1
            mine = self._shown
        self._show_over_fish(frame, seconds)
        self._tick_later(mine, time.monotonic() + seconds if seconds else None)

    def _show_over_fish(self, frame: np.ndarray, seconds: float | None) -> None:
        """The frame on the panel, the fish tank held off it for `seconds` (None: for good) if it's on."""
        if not self.tank.on():
            return self.panel.show(frame)
        self.tank.hold(seconds)
        try:
            self.panel.show(frame)
        except HomeError:
            self.tank.release()
            raise

    def _tick_later(self, mine: int, end: float | None) -> None:
        wait = KEEP_S if end is None else min(KEEP_S, end - time.monotonic())
        timer = threading.Timer(max(0.0, wait), self._tick, args=(mine, end))
        timer.daemon = True
        timer.start()

    def _tick(self, mine: int, end: float | None) -> None:
        """Its time up, dark; still to stay, the panel told it's still wanted. Only while nothing else came since."""
        with self._shown_lock:
            if self._shown != mine:
                return
        if end is not None and time.monotonic() >= end - 0.5:
            return self._darken_if(mine)
        try:
            self.panel.keep()
        except HomeError as e:
            print(f"(display: couldn't tell the panel to keep it up: {e})")
        self._tick_later(mine, end)

    def _darken(self) -> None:
        with self._shown_lock:
            self._shown += 1
        self.tank.stop()
        self.panel.clear()

    def _darken_if(self, mine: int) -> None:
        """Once its time is up, quietly: nobody's waiting to hear about it."""
        with self._shown_lock:
            if self._shown != mine:
                return
        if self.tank.on():
            return  # its time held off the panel is up too: the fish are back
        try:
            self._darken()
            print(f"(display: {self.name} dark, its time is up)")
        except HomeError as e:
            print(f"(display: couldn't darken the panel: {e})")

    def _write(self, args: dict, request: Request) -> str:
        from . import display_text

        if not self.panel:
            raise HomeError(f"the {self.name} has no panel set (host), so there's nothing to write on")
        words = str(args.get("goal") or args.get("title") or "").strip()
        font = str(args.get("font") or "clean").strip().lower()
        colours = [c.strip() for c in str(args.get("colors") or "").split(",") if c.strip()]
        colours = colours or list(display_text.DEFAULT_COLOURS)
        minutes = _minutes(args, request, WORDS_MINUTES)
        try:
            frame = display_text.render(words, font, colours)
        except display_text.TextError as e:
            raise HomeError(str(e)) from None
        self._put(frame, minutes * 60 if minutes > 0 else None)
        self._looks.appendleft(f"{font} in {', '.join(colours)}")
        return f"done: the panel shows {words!r} in {font}, {_stays(minutes)}"

    def _fish_tank(self, args: dict, request: Request) -> str:
        minutes = _minutes(args, request, 0)
        with self._shown_lock:
            self._shown += 1  # what was up is over: its timer has nothing to darken
        try:
            self.tank.start(minutes * 60 if minutes > 0 else None)
        except TankError as e:
            raise HomeError(str(e)) from None
        return f"done: the fish tank is on the panel {_stays(minutes)}"

    def _feed_fish(self) -> str:
        if not self.tank.on():
            raise HomeError("the fish tank isn't on, so there are no fish to feed: offer to turn it on")
        self.tank.feed()
        return "done: the fish are fed"

    def call(self, action: str, args: dict, request: Request) -> str:
        if action == WRITE:
            return self._write(args, request)
        if action in (FISH_TANK, FEED_FISH):
            if not self.panel:
                raise HomeError(f"the {self.name} has no panel set (host), so there's nowhere for a fish tank")
            return self._fish_tank(args, request) if action == FISH_TANK else self._feed_fish()
        if action in (SHOW, DELETE):
            which = str(args.get("goal") or args.get("title") or "").strip()  # a model may take it for a title
            return self._again(which, args, request) if action == SHOW else self._delete(which)
        if action == SAVE:
            return self._save(str(args.get("goal") or args.get("title") or "").strip())
        if action == OFF:
            if not self.panel:
                raise HomeError(f"the {self.name} has no panel set (host)")
            if args.get("goodbye") and self.tank.on():
                return "done: the fish tank stays on"  # "thanks" for feeding them isn't asking for it off
            self._darken()
            return f"done: the {self.name} is dark"
        if action != DRAW:
            raise HomeError(f"the {self.name} can't {action}")
        goal = str(args.get("goal") or "").strip()
        if not goal:
            raise HomeError("say what to draw, as goal")
        if request.emit is None:
            raise HomeError(f"there's nowhere to send the {self.name}'s picture to from here")
        if usage.capped():
            raise HomeError("this month's spending cap is reached, so no picture: each one costs money")
        minutes = _minutes(args, request, PICTURE_MINUTES)
        if _yes(args.get("from_photo")):
            if self.editor is None:
                raise HomeError("drawing from a photo needs OpenAI's image model, and there's no OpenAI key in .env")
            if not getattr(request, "photo", None):
                raise HomeError("no photo is at hand in this conversation: ask them to send it again")
            frame = fit(self.editor.paint(goal, request.photo))
            self._drew(goal, frame, self.editor.name, self.editor.prompt(goal))
        else:
            frame = fit(self.painter.paint(goal))
            self._drew(goal, frame)
        name = "panel-" + "-".join(goal.lower().split()[:4]) + ".png"
        request.emit(SentItem(FILE, goal[:80], file_name=name, file_bytes=preview(frame), mime="image/png"))
        sent = f"a picture of {goal} as the panel shows it is on the TARS page and in the chat"
        if not self.panel:
            return "sent: " + sent
        try:
            self._put(frame, minutes * 60 if minutes > 0 else None)
        except HomeError as e:
            return f"not confirmed: the panel didn't show it ({e}); {sent}"
        return f"done: the panel shows {goal} {_stays(minutes)}, and {sent}"

    # From the TARS page

    def show_photo(self, frame: np.ndarray, goal: str = PHOTO_GOAL) -> None:
        """A photo framed on the TARS page, on the panel for PICTURE_MINUTES unless something else is shown or it's
        turned off first; the last picture now, so it can be saved, or shown again, by voice. Raises HomeError when the
        panel doesn't take it."""
        if not self.panel:
            raise HomeError(f"the {self.name} has no panel set (host)")
        self._put(frame, PICTURE_MINUTES * 60)
        self._drew(goal, frame, PHOTO)

    def draw_live(self, frame: np.ndarray, done: bool = False) -> None:
        """A drawing being drawn on the TARS page, on the panel as it goes: each stroke a frame, put up at once with
        no timers of its own (a timer from before finds it's no longer the latest and does nothing). `done`: they've
        stopped for a moment, so it stays PICTURE_MINUTES like any picture and is the last picture, to save or show
        again by voice. Raises HomeError when the panel doesn't take it."""
        if not self.panel:
            raise HomeError(f"the {self.name} has no panel set (host)")
        frame = _lift(frame)
        if done:
            self._put(frame, PICTURE_MINUTES * 60)
            self._drew(DRAWING_GOAL, frame, DRAWN)
            return
        with self._shown_lock:
            self._shown += 1
        self._show_over_fish(frame, PICTURE_MINUTES * 60)

    def state(self) -> dict:
        """The panel as the TARS page shows it: its brightness (0-255, 0 when its buttons turned it off; None from
        firmware too old to say, or when it doesn't answer) and whether it answered."""
        if not self.panel:
            return {"brightness": None, "reachable": False}
        try:
            return {"brightness": self.panel.brightness(), "reachable": True}
        except HomeError:
            return {"brightness": None, "reachable": False}

    def turn_off(self) -> None:
        """The panel dark. Raises HomeError when it doesn't answer."""
        if not self.panel:
            raise HomeError(f"the {self.name} has no panel set (host)")
        self._darken()

    def _again(self, asked: str, args: dict, request: Request) -> str:
        """The last picture or a saved one, back on the panel (or, with none, in the chat): nothing painted or paid."""
        if not asked:
            raise HomeError("say which picture, as goal")
        from PIL import Image

        entry = self._find(asked)
        path = self._root / HISTORY_DIR / entry["file"] if "file" in entry else self._root / FRAME_FILE
        frame = np.asarray(Image.open(path).convert("RGB"))
        goal = entry["goal"]
        if self.panel:
            try:
                minutes = _minutes(args, request, PICTURE_MINUTES)
                self._put(frame, minutes * 60 if minutes > 0 else None)
                return f"done: the panel shows {goal} again, drawn {entry['when'][:10]}, {_stays(minutes)}"
            except HomeError as e:
                if request.emit is None:
                    raise
                why = f"the panel didn't show it ({e}); "
        else:
            why = ""
        if request.emit is None:
            raise HomeError(f"there's nowhere to send the {self.name}'s picture to from here")
        name = "panel-" + "-".join(goal.lower().split()[:4]) + ".png"
        request.emit(SentItem(FILE, goal[:80], file_name=name, file_bytes=preview(frame), mime="image/png"))
        said = f"{goal} again, drawn {entry['when'][:10]}, is on the TARS page and in the chat"
        return f"not confirmed: {why}{said}" if why else f"sent: {said}"


def lights_out(home) -> Callable[[str], None] | None:
    """What ending a conversation does: every display's panel says the goodbye's line ("You're welcome.") for a few
    seconds, then goes dark (or back to its fish tank, if that's on), in the background, as `home` (a HomeTools) has
    them when it's said (devices can come up after the start). None without a house. By what each device says it is and
    can do, and through its own write and off: behind the hub (hub.py), none of them is a Display itself."""
    if home is None:
        return None

    def part(device, line: str) -> None:
        from . import display_text

        try:
            said = ""
            if line and WRITE in device.actions:
                font, colour = display_text.goodbye_look(line)
                args = {"goal": line, "font": font, "colors": colour, "minutes": GOODBYE_S / 60}
                said = device.call(WRITE, args, Request())
            if not said.startswith("done"):  # nothing to write, or it wasn't: just dark
                dark = device.call(OFF, {"goodbye": True}, Request())
                said = f"{said}; {dark}" if said else dark
        except Exception as e:  # noqa: BLE001 - nobody's waiting to hear about it
            said = f"error: {e}"
        print(f"(home: {device.name}, the conversation's over: {said})")

    def goodbye(line: str = "") -> None:
        for d in list(home.devices.values()):
            if getattr(d, "kind", type(d).__name__) == Display.__name__ and OFF in d.actions:
                args = (d, line.strip())
                threading.Thread(target=part, args=args, daemon=True, name=f"goodbye-{d.name}").start()

    return goodbye


def make(name: str, spec: dict, context) -> Display:
    """A [[home.devices]] entry with kind = "display". Retro Diffusion paints when .env has its key (or service says
    so), else OpenAI's image model. With host, the panel there shows each picture."""
    from .config import OPENAI_KEY

    try:
        import PIL  # noqa: F401 - only whether it's there
    except ImportError:
        raise ValueError("it needs Pillow: uv sync") from None
    panel = None
    if spec.get("host"):
        key = context.secret(PANEL_KEY)
        if not key:
            raise ValueError(f"it has a panel at {spec['host']}, and there's no {PANEL_KEY} in .env")
        panel = Panel(spec["host"], key)
    service = spec.get("service") or (RETRO if context.secret(RETRO_KEY) else OPENAI)
    if service == RETRO:
        key = context.secret(RETRO_KEY)
        if not key:
            raise ValueError(f"it draws with Retro Diffusion, and there's no {RETRO_KEY} in .env")
        painter = RetroDiffusion(key, spec.get("style") or RETRO_STYLE)
        return Display(name, painter, context.root, panel, _editor(spec, context))
    from openai import OpenAI

    key = context.secret(OPENAI_KEY)
    if not key:
        raise ValueError(f"it draws with an image model: put {RETRO_KEY} (or {OPENAI_KEY}) in .env")
    client = OpenAI(api_key=key, timeout=TIMEOUT_S, max_retries=1)
    painter = OpenAIImages(client, spec.get("model") or MODEL, spec.get("quality") or QUALITY)
    return Display(name, painter, context.root, panel, _editor(spec, context))


def _editor(spec: dict, context) -> PhotoEditor | None:
    """What draws from a photo they sent: OpenAI's image model, whoever paints from words; None without its key."""
    from .config import OPENAI_KEY

    if not (key := context.secret(OPENAI_KEY)):
        return None
    from openai import OpenAI

    client = OpenAI(api_key=key, timeout=TIMEOUT_S, max_retries=1)
    return PhotoEditor(client, spec.get("model") or MODEL, spec.get("quality") or QUALITY)


def for_page(devices: list[dict], root: Path, secret: Callable[[str], str | None]) -> Display | None:
    """The first display [home] lists with a panel (host), made for the TARS page's Panel page; None with none, or
    when it can't be made (the page has no Panel page then, and says nothing of why: --check does)."""
    from .config import DISPLAY
    from .home import Context

    for d in devices:
        if d.get("kind") == DISPLAY and d.get("host"):
            spec = {k: v for k, v in d.items() if k != "label"}
            try:
                return make(d["name"].strip(), spec, Context(root, secret))
            except (ValueError, ImportError) as e:
                print(f"(the TARS page has no Panel page: {d['name']}: {e})")
                return None
    return None
