"""Draws the web page's demo fish tanks (webui/src/demo-places.png: every place, six a row, 64x64 each) and prints who's
in each, for DEMO_PLACES in webui/src/demo.ts. Run it after the tars-panel package's art changes.

    uv run python tools/demo_places.py"""

from pathlib import Path

from PIL import Image
from tars_panel import Tank

from voice_assistant.display import PLACES

OUT = Path(__file__).parents[1] / "webui" / "src" / "demo-places.png"


def main() -> None:
    sheet = Image.new("RGB", (6 * 64, -(-len(PLACES) // 6) * 64))
    for i, (place, title) in enumerate(PLACES.items()):
        tank = Tank(place, seed=1, sunset=True)
        tank.step(6)
        sheet.paste(Image.fromarray(tank.frame()), (i % 6 * 64, i // 6 * 64))
        cast = ", ".join(f'"{name}"' for name in tank.cast)
        print(f'  ["{place}", "{title}", [{cast}]],')
    sheet.quantize(256).save(OUT, optimize=True)


if __name__ == "__main__":
    main()
