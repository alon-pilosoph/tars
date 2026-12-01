"""The display: "draw" has the image model paint pixel art, reads it onto the panel's 64x64 grid (found, not assumed:
a model's grid drifts), and sends a picture of the panel to whoever asked. Against a pretend image model; nothing
here calls OpenAI."""

import base64
import io
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from voice_assistant import display, usage
from voice_assistant.config import HomeConfig, _home_problems
from voice_assistant.conversations import FILE, SentItem
from voice_assistant.display import FRAME_FILE, SIZE, Display, fit, preview
from voice_assistant.home import HomeError, Request, home_tool

RNG = np.random.default_rng(7)
ART = RNG.choice(np.array([[230, 40, 40], [40, 200, 90], [30, 60, 220], [250, 220, 60], [0, 0, 0]], np.uint8), (64, 64))


def drawn(art: np.ndarray, px: int = 1024, drift: int = 0) -> bytes:
    """`art` painted as a model paints it: one flat square per cell on a `px` image, each line off by up to `drift`."""
    n = art.shape[0]
    lines = np.rint(np.arange(n + 1) * px / n).astype(int)
    if drift:
        lines[1:-1] += RNG.integers(-drift, drift + 1, n - 1)
    out = np.zeros((px, px, 3), np.uint8)
    for j in range(n):
        for i in range(n):
            out[lines[j] : lines[j + 1], lines[i] : lines[i + 1]] = art[j, i]
    buf = io.BytesIO()
    Image.fromarray(out).save(buf, "PNG")
    return buf.getvalue()


def test_pixel_art_on_an_exact_grid_comes_back_cell_for_cell():
    assert (fit(drawn(ART)) == ART).all()


def test_a_drifting_grid_is_still_read_cell_for_cell():
    assert (fit(drawn(ART, drift=3)) == ART).all()


def test_art_on_64_with_a_few_half_cell_details_is_read_on_64():
    """A model paints a few details (an eye's glint) on half cells: a finer grid explains those a little better, but
    shrunk back to 64 it averages them into muddy cells, so the asked-for 64 is read when it's nearly as good."""
    art = np.kron(ART, np.ones((2, 2, 1), np.uint8))
    rng = np.random.default_rng(3)
    art[rng.integers(0, 128, 100), rng.integers(0, 128, 100)] = (255, 255, 255)
    picture = np.asarray(Image.open(io.BytesIO(drawn(art))).convert("RGB"))
    cells, score = display._grid(picture)
    assert cells.shape[:2] == (SIZE, SIZE) and score > 0.95


def test_coarser_art_is_scaled_up_whole():
    small = ART[:32, :32]
    frame = fit(drawn(small))
    assert frame.shape == (SIZE, SIZE, 3)
    assert (frame[::2, ::2] == small).all() and (frame[1::2, 1::2] == small).all()


def test_dark_colours_are_lifted_so_the_panel_lights_them():
    art = ART.copy()
    art[0, 0] = (20, 5, 5)  # dim red: below what the panel shows
    art[0, 1] = (3, 3, 3)  # near-black: off
    frame = fit(drawn(art))
    assert frame[0, 0].max() >= display.FLOOR and frame[0, 0, 0] > frame[0, 0, 1]
    assert (frame[0, 1] == 0).all()


def test_a_picture_with_no_grid_is_shrunk_to_the_panel():
    x = np.linspace(0, 255, 900)
    smooth = np.stack(np.broadcast_arrays(x[None, :], x[:, None], 128 + 0 * x[None, :]), axis=2).astype(np.uint8)
    buf = io.BytesIO()
    Image.fromarray(smooth).save(buf, "PNG")
    assert fit(buf.getvalue()).shape == (SIZE, SIZE, 3)


def test_the_preview_is_a_png_of_round_leds():
    im = Image.open(io.BytesIO(preview(ART)))
    assert im.format == "PNG" and im.size == (SIZE * 10, SIZE * 10)


class Images:
    """A pretend image model: gives `picture`, or raises `error`; keeps what it was asked."""

    def __init__(self, picture: bytes | None = None, error: Exception | None = None):
        self.picture, self.error, self.asked = picture, error, []
        self.images = self

    def generate(self, **kwargs):
        self.asked.append(kwargs)
        if self.error:
            raise self.error
        data = [SimpleNamespace(b64_json=base64.b64encode(self.picture).decode())] if self.picture else []
        return SimpleNamespace(data=data, usage=SimpleNamespace(input_tokens=60, output_tokens=1056))


class Collected:
    def __init__(self):
        self.items: list[SentItem] = []
        self.request = Request(emit=self.items.append)


def test_draw_sends_the_panel_picture_and_keeps_the_frame(tmp_path):
    model, turn = Images(drawn(ART)), Collected()
    d = Display("display", model, tmp_path)
    answer = d.call("draw", {"goal": "a red fox"}, turn.request)
    assert answer.startswith("sent: a picture of a red fox")
    (item,) = turn.items
    assert item.kind == FILE and item.mime == "image/png" and item.file_name == "panel-a-red-fox.png"
    assert Image.open(io.BytesIO(item.file_bytes)).size == (640, 640)
    kept = np.asarray(Image.open(tmp_path / FRAME_FILE))
    assert (kept == ART).all()
    (asked,) = model.asked
    assert "a red fox" in asked["prompt"] and asked["model"] == display.MODEL and asked["size"] == "1024x1024"
    assert "has a picture ready" in d.status()


def test_draw_needs_something_to_draw(tmp_path):
    with pytest.raises(HomeError, match="say what to draw"):
        Display("display", Images(drawn(ART)), tmp_path).call("draw", {"goal": " "}, Collected().request)


def test_draw_needs_somewhere_to_send_it(tmp_path):
    with pytest.raises(HomeError, match="nowhere to send"):
        Display("display", Images(drawn(ART)), tmp_path).call("draw", {"goal": "a cat"}, Request())


def test_a_failed_image_call_is_said_as_an_error(tmp_path):
    from openai import APIConnectionError

    model = Images(error=APIConnectionError(request=None))
    with pytest.raises(HomeError, match="didn't draw it"):
        Display("display", model, tmp_path).call("draw", {"goal": "a cat"}, Collected().request)


def test_no_picture_once_the_months_cap_is_reached(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "capped", lambda: True)
    model = Images(drawn(ART))
    with pytest.raises(HomeError, match="spending cap"):
        Display("display", model, tmp_path).call("draw", {"goal": "a cat"}, Collected().request)
    assert model.asked == []


def test_the_image_call_is_counted(tmp_path, monkeypatch):
    counted = []
    monkeypatch.setattr(usage, "llm", lambda *a, **k: counted.append((a, k)))
    Display("display", Images(drawn(ART)), tmp_path).call("draw", {"goal": "a cat"}, Collected().request)
    ((args, kwargs),) = counted
    assert args == ("openai", display.MODEL) and kwargs["output"] == 1056 and kwargs["reported"]


def test_the_home_tool_offers_draw_with_a_goal(tmp_path):
    spec = home_tool({"display": Display("display", Images(), tmp_path)})
    assert "draw" in spec["parameters"]["properties"]["action"]["enum"]
    assert "draw" in spec["parameters"]["properties"]["goal"]["description"]


def problems(device: dict) -> list[str]:
    return _home_problems(HomeConfig(devices=[device]))


def test_a_good_display_passes():
    assert problems({"name": "display", "kind": "display", "quality": "high"}) == []


def test_a_display_has_only_its_settings():
    assert any("(display) has no setting colour" in p for p in problems({"name": "d", "kind": "display", "colour": 1}))
    assert any("quality is the image model's" in p for p in problems({"name": "d", "kind": "display", "quality": ""}))
