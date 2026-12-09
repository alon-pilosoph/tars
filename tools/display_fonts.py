"""Builds src/voice_assistant/display_fonts.json: the pixel fonts TARS writes with on the LED panel (display_text.py),
as exact bitmaps of the letters, digits and punctuation it uses, so the fonts themselves (Ark Pixel is megabytes of
CJK glyphs) never ship. Each is credited, with its licence, in ATTRIBUTION.md.

    uv run python tools/display_fonts.py [download folder]

Fonts are fetched into the folder (by default ~/.cache/tars-display-fonts) from where their authors publish them.
Each family is named for its look, not its original name: some licences reserve the name for the unmodified font, and
the model chooses by look anyway. A family's sizes are its variants: the panel writer takes the biggest that fits."""

import io
import json
import sys
import zipfile
from pathlib import Path

import httpx
import numpy as np
from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).parents[1] / "src" / "voice_assistant" / "display_fonts.json"
CHARS = "".join(chr(c) for c in range(32, 127)) + "‘’“”–—…°"
GF = "https://raw.githubusercontent.com/google/fonts/main/ofl/"
GH = "https://github.com/"

# Where each font comes from: a direct file, or (an archive, the member inside it).
SOURCES = {
    "pressstart2p.ttf": GF + "pressstart2p/PressStart2P-Regular.ttf",
    "silkscreen.ttf": GF + "silkscreen/Silkscreen-Regular.ttf",
    "jersey10.ttf": GF + "jersey10/Jersey10-Regular.ttf",
    "jersey15.ttf": GF + "jersey15/Jersey15-Regular.ttf",
    "jersey20.ttf": GF + "jersey20/Jersey20-Regular.ttf",
    "tiny5.ttf": GF + "tiny5/Tiny5%5BBLED,JITT,ROND,wdth,wght%5D.ttf",
    "jacquard12.ttf": GF + "jacquard12/Jacquard12-Regular.ttf",
    "micro5.ttf": GF + "micro5/Micro5-Regular.ttf",
    "bastarda.ttf": GF + "jacquardabastarda9/JacquardaBastarda9-Regular.ttf",
    "monocraft.ttf": (GH + "IdreesInc/Monocraft/releases/latest/download/Monocraft-ttf.zip", "Monocraft.ttf"),
    "ark10.ttf": (
        GH + "TakWolf/ark-pixel-font/releases/download/2026.11.10/ark-pixel-font-10px-proportional-ttf-v2026.11.10.zip",
        "ark-pixel-10px-proportional-latin.ttf",
    ),
    "ark12.ttf": (
        GH + "TakWolf/ark-pixel-font/releases/download/2026.11.10/ark-pixel-font-12px-proportional-ttf-v2026.11.10.zip",
        "ark-pixel-12px-proportional-latin.ttf",
    ),
}

# family: (its letters' shape and about how many fit a line at its smallest, for the model, and nothing on when to use
# it: that's the model's to judge; [(file, size in pixels, scale), ...] smallest first)
FAMILIES = {
    "arcade": (
        "wide, heavy 8-bit video game letters; about 8 a line",
        [("pressstart2p.ttf", 8, 1), ("pressstart2p.ttf", 8, 2)],
    ),
    "caps": (
        "thin, widely spaced capitals, no lowercase; about 11 a line",
        [("silkscreen.ttf", 8, 1), ("silkscreen.ttf", 8, 2)],
    ),
    "round": ("small, plain, rounded letters; about 16 a line", [("tiny5.ttf", 8, 1), ("tiny5.ttf", 8, 2)]),
    "compact": ("small, angular letters; about 16 a line", [("micro5.ttf", 11, 1), ("micro5.ttf", 11, 2)]),
    "bold": (
        "thick letters, the heaviest here; about 8 a line",
        [("jersey10.ttf", 20, 1), ("jersey15.ttf", 27, 1), ("jersey20.ttf", 34, 1)],
    ),
    "blackletter": (
        "large, heavy, ornate blackletter, as in cross-stitch; about 7 a line",
        [("jacquard12.ttf", 21, 1)],
    ),
    "gothic script": ("thin, ornate blackletter with curls; about 9 a line", [("bastarda.ttf", 13, 1)]),
    "game": (
        "thin, evenly spaced letters, as in Minecraft; about 10 a line",
        [("monocraft.ttf", 9, 1), ("monocraft.ttf", 9, 2)],
    ),
    "clean": (
        "thin, simple sans-serif letters; about 12 a line",
        [("ark10.ttf", 10, 1), ("ark12.ttf", 12, 1), ("ark12.ttf", 12, 2)],
    ),
}


def fetch(name: str, folder: Path) -> Path:
    path = folder / name
    if path.exists():
        return path
    src = SOURCES[name]
    url, member = (src, None) if isinstance(src, str) else src
    data = httpx.get(url, timeout=120, follow_redirects=True).raise_for_status().content
    if member:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            data = z.read(next(n for n in z.namelist() if n.endswith(member)))
    path.write_bytes(data)
    return path


def glyphs(font) -> dict:
    """Each character as [advance, x of its first column, rows as bit-ints], all on one baseline box."""
    pad = 40
    inked = {}
    for ch in CHARS:
        im = Image.new("1", (pad * 3, pad * 3))
        d = ImageDraw.Draw(im)
        d.fontmode = "1"
        d.text((pad, pad), ch, font=font, fill=1)
        inked[ch] = (np.asarray(im), round(font.getlength(ch)))
    rows = [np.nonzero(a.any(1))[0] for a, _ in inked.values() if a.any()]
    top, bottom = min(r[0] for r in rows), max(r[-1] for r in rows)
    out = {}
    for ch, (a, advance) in inked.items():
        if ch != " " and not a.any():
            continue  # not in this font
        cols = np.nonzero(a.any(0))[0]
        x0 = int(cols[0]) - pad if len(cols) else 0
        x1 = int(cols[-1]) - pad + 1 if len(cols) else 0
        cell = a[top : bottom + 1, pad + x0 : pad + x1]
        bits = [int("".join("1" if v else "0" for v in row) or "0", 2) for row in cell]
        out[ch] = [advance, x0, max(0, x1 - x0), bits]
    return {"height": int(bottom - top + 1), "baseline": int(pad - top), "glyphs": out}


def main(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    families = {}
    for family, (what, variants) in FAMILIES.items():
        made = []
        for file, size, scale in variants:
            made.append({"scale": scale, **glyphs(ImageFont.truetype(str(fetch(file, folder)), size))})
        families[family] = {"what": what, "variants": made}
        print(f"{family}: {len(made)} size(s)")
    OUT.write_text(json.dumps({"families": families}, separators=(",", ":")))
    print(f"-> {OUT} ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path.home() / ".cache" / "tars-display-fonts")
