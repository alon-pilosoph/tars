"""Words on the 64x64 LED panel: a few words in one of the pixel fonts (display_fonts.json, built by
tools/display_fonts.py), in colour on black. The words are wrapped to the panel, the font's biggest size that fits is
taken, and the block is centred; each line takes the next colour given.

Text only, on purpose: TARS writing a few words when a moment calls for it ("Welcome back", "You're welcome", "News
time"), not pictures."""

import json
import random
from functools import cache
from pathlib import Path

import numpy as np

SIZE = 64
MARGIN = 1  # pixels kept clear round the edge
MAX_CHARS = 60
DEFAULT_COLOURS = ("#ffb84d",)
FALLBACK = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "...", "°": "o"}
# For a line TARS hasn't chosen a look for (the goodbye): legible families and warm, bright colours.
GOODBYE_FAMILIES = ("clean", "round", "bold", "game", "compact", "arcade", "caps", "stitched")
GOODBYE_COLOURS = ("#ffb84d", "#ff7a9c", "#7ad7ff", "#9dff8a", "#c9a2ff", "#ffe066", "#ff9966")

# Colours a model asks for by name that CSS has no name for.
MORE_COLOURS = {
    "amber": "#ffbf00",
    "apricot": "#ffb07c",
    "cream": "#fff1c9",
    "lilac": "#c8a2ff",
    "mint": "#98ffc8",
    "peach": "#ffb48a",
    "rose": "#ff6f91",
    "warm white": "#ffd9a8",
}


class TextError(ValueError):
    """Why the words can't be written: said back to the model."""


@cache
def families() -> dict:
    return json.loads((Path(__file__).parent / "display_fonts.json").read_text())["families"]


def catalog() -> str:
    """The fonts, for the model: "name (what it's like)", one after another."""
    return "; ".join(f"{name} ({f['what']})" for name, f in families().items())


def _glyph(variant: dict, ch: str):
    g = variant["glyphs"]
    return g.get(ch) or g.get(FALLBACK.get(ch, "?")) or g.get("?")


def _width(variant: dict, text: str) -> int:
    """Pixels from the first column to the last lit one, at the variant's scale."""
    x, right = 0, 0
    for ch in text:
        advance, x0, w, _ = _glyph(variant, ch)
        if w:
            right = max(right, x + x0 + w)
        x += advance
    return right * variant["scale"]


def _wrap(variant: dict, text: str, width: int) -> list[str] | None:
    """Greedy, word by word, within `width`; a line break in the text is kept. None if a word alone is too wide."""
    lines: list[str] = []
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.split():
            if _width(variant, word) > width:
                return None
            trial = f"{line} {word}" if line else word
            if line and _width(variant, trial) > width:
                lines.append(line)
                line = word
            else:
                line = trial
        lines.append(line)
    return lines


def _colour(c: str) -> tuple[int, int, int]:
    """A colour by name or #rrggbb, or the one a loose name ends in: "sky blue" is CSS's skyblue, and "warm amber"
    is amber."""
    from PIL import ImageColor

    words = c.lower().split()
    for first in range(len(words)):
        rest = words[first:]
        for name in (MORE_COLOURS.get(" ".join(rest)), "".join(rest)):
            try:
                if name:
                    r, g, b = ImageColor.getrgb(name)[:3]
                    return r, g, b
            except ValueError:
                continue
    raise TextError(f"{c.strip()!r} isn't a colour: a name or #rrggbb")


def layout(text: str, family: str) -> tuple[dict, list[str]]:
    """The family's biggest size the text fits in, and its lines."""
    fams = families()
    if family not in fams:
        raise TextError(f"no font called {family!r}; the fonts are: {', '.join(fams)}")
    inner = SIZE - 2 * MARGIN
    for variant in reversed(fams[family]["variants"]):
        lines = _wrap(variant, text, inner)
        if lines is None:
            continue
        scale = variant["scale"]
        height = len(lines) * variant["height"] * scale + (len(lines) - 1) * scale
        if height <= inner:
            return variant, lines
    raise TextError(f"too much to fit in {family}: fewer words, or a smaller font (compact, round, clean)")


def render(text: str, family: str, colours: list[str] | tuple[str, ...] = DEFAULT_COLOURS) -> np.ndarray:
    """The words as a 64x64 RGB frame, centred, each line in the next colour."""
    text = " ".join(text.split(" ")).strip()
    if not text:
        raise TextError("nothing to write")
    if len(text) > MAX_CHARS:
        raise TextError(f"too long for the panel: at most {MAX_CHARS} characters, a few words is best")
    variant, lines = layout(text, family)
    rgb = [_colour(c) for c in (colours or DEFAULT_COLOURS)]
    scale, h = variant["scale"], variant["height"]
    canvas = np.zeros((SIZE * 2, SIZE * 2, 3), np.uint8)  # drawn big, then the lit block is centred
    lit = np.zeros(canvas.shape[:2], bool)
    for i, line in enumerate(lines):
        y = i * (h + 1) * scale
        x = (SIZE * 2 - _width(variant, line)) // 2
        pen = 0
        for ch in line:
            advance, x0, w, rows = _glyph(variant, ch)
            for r, bits in enumerate(rows):
                for c in range(w):
                    if bits >> (w - 1 - c) & 1:
                        px, py = x + (pen + x0 + c) * scale, y + r * scale
                        canvas[py : py + scale, px : px + scale] = rgb[i % len(rgb)]
                        lit[py : py + scale, px : px + scale] = True
            pen += advance
    rows, cols = np.nonzero(lit.any(1))[0], np.nonzero(lit.any(0))[0]
    block = canvas[rows[0] : rows[-1] + 1, cols[0] : cols[-1] + 1]
    frame = np.zeros((SIZE, SIZE, 3), np.uint8)
    top, left = (SIZE - block.shape[0]) // 2, (SIZE - block.shape[1]) // 2
    frame[top : top + block.shape[0], left : left + block.shape[1]] = block
    return frame


def goodbye_look(line: str, choose=random.choice) -> tuple[str, str]:
    """A legible font the goodbye's line fits in, and a bright colour, at random."""
    fits = []
    for family in GOODBYE_FAMILIES:
        try:
            layout(line, family)
            fits.append(family)
        except TextError:
            continue
    return (choose(fits) if fits else "compact"), choose(GOODBYE_COLOURS)
