"""The display: "draw" has an image model paint pixel art, puts it on the panel's 64x64 grid (Retro Diffusion's is
64x64 already; OpenAI's is read, the grid found, not assumed: a model's drifts), and sends a picture of the panel to
whoever asked. Against pretend image models; nothing here calls Retro Diffusion or OpenAI."""

import base64
import io
import json
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from PIL import Image

from voice_assistant import display, usage
from voice_assistant.config import HomeConfig, LLMConfig, _home_problems
from voice_assistant.conversations import FILE, SentItem
from voice_assistant.display import FRAME_FILE, SIZE, Display, OpenAIImages, Panel, RetroDiffusion, fit, preview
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
    d = Display("display", OpenAIImages(model), tmp_path)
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
        Display("display", OpenAIImages(Images(drawn(ART))), tmp_path).call("draw", {"goal": " "}, Collected().request)


def test_draw_needs_somewhere_to_send_it(tmp_path):
    with pytest.raises(HomeError, match="nowhere to send"):
        Display("display", OpenAIImages(Images(drawn(ART))), tmp_path).call("draw", {"goal": "a cat"}, Request())


def test_a_failed_image_call_is_said_as_an_error(tmp_path):
    from openai import APIConnectionError

    model = Images(error=APIConnectionError(request=None))
    with pytest.raises(HomeError, match="didn't draw it"):
        Display("display", OpenAIImages(model), tmp_path).call("draw", {"goal": "a cat"}, Collected().request)


def test_no_picture_once_the_months_cap_is_reached(tmp_path, monkeypatch):
    monkeypatch.setattr(usage, "capped", lambda: True)
    model = Images(drawn(ART))
    with pytest.raises(HomeError, match="spending cap"):
        Display("display", OpenAIImages(model), tmp_path).call("draw", {"goal": "a cat"}, Collected().request)
    assert model.asked == []


def test_the_image_call_is_counted(tmp_path, monkeypatch):
    counted = []
    monkeypatch.setattr(usage, "llm", lambda *a, **k: counted.append((a, k)))
    Display("display", OpenAIImages(Images(drawn(ART))), tmp_path).call("draw", {"goal": "a cat"}, Collected().request)
    ((args, kwargs),) = counted
    assert args == ("openai", display.MODEL) and kwargs["output"] == 1056 and kwargs["reported"]


def test_the_home_tool_offers_draw_with_a_goal(tmp_path):
    spec = home_tool({"display": Display("display", OpenAIImages(Images()), tmp_path)})
    assert "draw" in spec["parameters"]["properties"]["action"]["enum"]
    assert "draw" in spec["parameters"]["properties"]["goal"]["description"]


def problems(device: dict) -> list[str]:
    return _home_problems(HomeConfig(devices=[device]))


def test_a_good_display_passes():
    assert problems({"name": "display", "kind": "display", "quality": "high"}) == []


def test_a_display_has_only_its_settings():
    assert any("(display) has no setting colour" in p for p in problems({"name": "d", "kind": "display", "colour": 1}))
    assert any("quality is the image model's" in p for p in problems({"name": "d", "kind": "display", "quality": ""}))


def png_of(a: np.ndarray) -> bytes:
    buf = io.BytesIO()
    Image.fromarray(a).save(buf, "PNG")
    return buf.getvalue()


def test_art_already_64x64_is_taken_pixel_for_pixel():
    """Not read for a grid: a grid search on 64 pixels finds a coarser one and halves the art."""
    assert (fit(png_of(ART)) == ART).all()


def test_see_through_is_an_led_that_is_off():
    rgba = np.dstack([ART, np.full((64, 64), 255, np.uint8)])
    rgba[:8, :8, 3] = 0
    frame = fit(png_of(rgba))
    assert (frame[:8, :8] == 0).all() and (frame[8:, 8:] == ART[8:, 8:]).all()


def retro(statuses: list[dict], seen: list | None = None) -> RetroDiffusion:
    """Retro Diffusion that accepts the task, then answers each poll with the next of `statuses`."""
    polls = iter(statuses)

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"status": "accepted", "task_id": "t1"})
        return httpx.Response(200, json=next(polls))

    return RetroDiffusion(
        "rdpk-test", client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None
    )


DONE = {"status": "succeeded", "result": {"model": "rd_core", "balance_cost": 0.1,
                                          "base64_images": [base64.b64encode(png_of(ART)).decode()]}}  # fmt: skip


def test_retro_diffusion_paints_on_64_with_its_prompt_expansion_on(tmp_path, monkeypatch):
    seen, counted = [], []
    monkeypatch.setattr(usage, "image", lambda *a, **k: counted.append(a))
    painter = retro([{"status": "running"}, DONE], seen)
    turn = Collected()
    answer = Display("display", painter, tmp_path).call("draw", {"goal": "a fox in the snow"}, turn.request)
    assert answer.startswith("sent: a picture of a fox in the snow")
    assert (np.asarray(Image.open(tmp_path / FRAME_FILE)) == ART).all()
    body = json.loads(seen[0].content)
    assert body == {"prompt": "a fox in the snow", "prompt_style": "rd_core__default", "width": 64, "height": 64,
                    "num_images": 1}  # fmt: skip
    assert seen[0].headers["X-RD-Token"] == "rdpk-test" and seen[0].headers["Idempotency-Key"]
    assert [r.url.path for r in seen[1:]] == ["/v2/inferences/tasks/t1"] * 2
    assert counted == [("retrodiffusion", "rd_core")]


def test_a_failed_retro_diffusion_task_is_said_as_an_error(tmp_path):
    failed = {"status": "failed", "error": {"code": "provider_busy", "message": "busy, try again"}}
    with pytest.raises(HomeError, match="busy, try again"):
        Display("display", retro([failed]), tmp_path).call("draw", {"goal": "a cat"}, Collected().request)


def test_a_retro_diffusion_picture_is_priced_per_picture():
    prices = usage.load_prices()
    row = {"kind": usage.IMAGE, "model": "rd_core", "output": 2}
    assert prices.of(row) == pytest.approx(0.20)
    assert prices.of(row | {"model": "rd_someday"}) is None


def test_who_paints_is_one_of_the_two():
    assert problems({"name": "d", "kind": "display", "service": "retrodiffusion", "style": "rd_core__painterly"}) == []
    assert any("service is" in p for p in problems({"name": "d", "kind": "display", "service": "midjourney"}))


class FakePanel:
    """The firmware's side of the talk, on a socket pair: hello, key check, one frame."""

    def __init__(self, key: str = "panel-key", answer: bytes = b"shown", command: bytes = b"frame"):
        import socket
        import threading

        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.key, self.answer, self.got, self.command = key.encode(), answer, None, command
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        import hashlib
        import hmac

        conn, _ = self.server.accept()
        with conn, conn.makefile("rwb") as f:
            f.write(b"tars-panel 1 abc123\n")
            f.flush()
            said = f.readline().strip()
            if said != b"auth " + hmac.new(self.key, b"abc123", hashlib.sha256).hexdigest().encode():
                f.write(b"failed auth\n")
                f.flush()
                return
            f.write(b"ok\n")
            f.flush()
            assert f.readline().strip() == self.command
            if self.command == b"frame":
                self.got = f.read(64 * 64 * 3)
            f.write(self.answer + b"\n")
            f.flush()


def test_draw_puts_the_frame_on_the_panel(tmp_path):
    fake = FakePanel()
    d = Display("display", OpenAIImages(Images(drawn(ART))), tmp_path, Panel("127.0.0.1", "panel-key", fake.port))
    turn = Collected()
    answer = d.call("draw", {"goal": "a red fox"}, turn.request)
    assert answer.startswith("done: the panel shows a red fox")
    assert np.frombuffer(fake.got, np.uint8).reshape(64, 64, 3).tolist() == ART.tolist()
    assert len(turn.items) == 1  # and the picture still goes to the page and chat
    assert "127.0.0.1" in d.status()


def test_a_wrong_key_is_said_and_the_picture_still_sent(tmp_path):
    fake = FakePanel(key="the-panels-own")
    d = Display("display", OpenAIImages(Images(drawn(ART))), tmp_path, Panel("127.0.0.1", "another", fake.port))
    turn = Collected()
    answer = d.call("draw", {"goal": "a cat"}, turn.request)
    assert answer.startswith("not confirmed: the panel didn't show it") and "DISPLAY_PANEL_KEY" in answer
    assert len(turn.items) == 1


def test_a_panel_that_is_off_is_said(tmp_path):
    import socket

    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]  # closed again before the call: nothing listens there
    d = Display("display", OpenAIImages(Images(drawn(ART))), tmp_path, Panel("127.0.0.1", "k", port, timeout=1))
    answer = d.call("draw", {"goal": "a cat"}, Collected().request)
    assert answer.startswith("not confirmed: the panel didn't show it (the panel at 127.0.0.1 didn't answer")


def test_a_display_host_is_an_address():
    assert problems({"name": "d", "kind": "display", "host": "tars-panel.local"}) == []
    assert any("host is the panel's address" in p for p in problems({"name": "d", "kind": "display", "host": ""}))


class SeenPanel:
    """A panel that keeps what it's shown, and can be off."""

    def __init__(self, off: bool = False):
        self.host, self.off, self.frames, self.cleared = "panel.test", off, [], 0

    def show(self, frame):
        if self.off:
            raise HomeError("the panel at panel.test didn't answer (refused)")
        self.frames.append(np.asarray(frame).copy())

    def clear(self):
        if self.off:
            raise HomeError("the panel at panel.test didn't answer (refused)")
        self.cleared += 1

    def keep(self):
        self.kept = getattr(self, "kept", 0) + 1


def other_art() -> np.ndarray:
    return ART[::-1].copy()


def test_a_saved_picture_is_kept_with_what_was_asked_and_the_prompt(tmp_path):
    painted = iter([drawn(ART), drawn(other_art())])
    model = Images()
    model.generate = lambda **kw: SimpleNamespace(
        data=[SimpleNamespace(b64_json=base64.b64encode(next(painted)).decode())], usage=None
    )
    d = Display("display", OpenAIImages(model), tmp_path, SeenPanel())
    d.call("draw", {"goal": "a red fox"}, Collected().request)
    d.call("save", {}, Collected().request)
    d.call("draw", {"goal": "a blue whale"}, Collected().request)
    d.call("save", {}, Collected().request)
    first, _ = d.history()[::-1]
    assert first["goal"] == "a red fox" and "a red fox" in first["prompt"] and "64x64" in first["prompt"]
    assert first["painter"] == f"OpenAI, {display.MODEL}" and first["when"]
    kept = np.asarray(Image.open(tmp_path / display.HISTORY_DIR / first["file"]))
    assert (kept == ART).all()
    assert "saved, newest first: a blue whale" in d.status() and "a red fox" in d.status()


def test_a_picture_drawn_before_comes_back_without_painting(tmp_path):
    model, panel = Images(drawn(ART)), SeenPanel()
    d = Display("display", OpenAIImages(model), tmp_path, panel)
    d.call("draw", {"goal": "a red fox in the snow"}, Collected().request)
    turn = Collected()
    answer = d.call("show", {"goal": "the fox"}, turn.request)
    assert answer.startswith("done: the panel shows a red fox in the snow again")
    assert len(model.asked) == 1  # painted once
    assert len(panel.frames) == 2 and (panel.frames[1] == ART).all()
    assert turn.items == []  # on the panel: nothing more to the chat


def test_show_again_without_the_panel_sends_it_to_the_chat(tmp_path):
    d = Display("display", OpenAIImages(Images(drawn(ART))), tmp_path, SeenPanel())
    d.call("draw", {"goal": "a red fox"}, Collected().request)
    d.panel.off = True
    turn = Collected()
    answer = d.call("show", {"goal": "a red fox"}, turn.request)
    assert answer.startswith("not confirmed: the panel didn't show it") and len(turn.items) == 1


def test_show_again_says_what_there_is_when_nothing_matches(tmp_path):
    d = Display("display", OpenAIImages(Images(drawn(ART))), tmp_path, SeenPanel())
    with pytest.raises(HomeError, match="nothing's been drawn since"):
        d.call("show", {"goal": "the fox"}, Collected().request)
    d.call("draw", {"goal": "a red fox"}, Collected().request)
    with pytest.raises(HomeError, match="there are: a red fox"):
        d.call("show", {"goal": "a castle"}, Collected().request)


def test_off_darkens_the_panel(tmp_path):
    panel = SeenPanel()
    d = Display("display", OpenAIImages(Images()), tmp_path, panel)
    assert d.call("off", {}, Collected().request) == "done: the display is dark"
    assert panel.cleared == 1


def test_lights_out_without_a_line_darkens_every_panel_quietly(tmp_path):
    import time

    on, off = SeenPanel(), SeenPanel(off=True)
    home = SimpleNamespace(devices={"a": Display("a", OpenAIImages(Images()), tmp_path, on),
                                    "b": Display("b", OpenAIImages(Images()), tmp_path, off),
                                    "c": Display("c", OpenAIImages(Images()), tmp_path)})  # fmt: skip
    display.lights_out(home)()
    deadline = time.monotonic() + 2
    while on.cleared == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert on.cleared == 1  # and the one that's off didn't raise
    assert display.lights_out(None) is None


def with_pictures(tmp_path, *goals) -> Display:
    d = Display("display", OpenAIImages(Images(drawn(ART))), tmp_path, SeenPanel())
    for goal in goals:
        d.call("draw", {"goal": goal}, Collected().request)
        d.call("save", {}, Collected().request)
    return d


def kept(d: Display) -> list[str]:
    return [e["goal"] for e in d.history()]


def test_a_picture_is_deleted_for_good_and_the_others_stay(tmp_path):
    d = with_pictures(tmp_path, "a red fox", "a castle", "a blue whale")
    file = tmp_path / display.HISTORY_DIR / d.history()[1]["file"]
    assert file.exists()
    assert d.call("delete", {"goal": "the castle"}, Collected().request).startswith("done: the picture of a castle")
    assert kept(d) == ["a blue whale", "a red fox"] and not file.exists()
    assert d.call("show", {"goal": "a red fox"}, Collected().request).startswith("done")
    assert d.panel.cleared == 0


def test_deleting_one_drawn_twice_deletes_both(tmp_path):
    d = with_pictures(tmp_path, "a castle", "a red fox", "A castle")
    assert "all 2 pictures" in d.call("delete", {"goal": "a castle"}, Collected().request)
    assert kept(d) == ["a red fox"]


def test_a_delete_that_could_mean_several_asks_and_deletes_nothing(tmp_path):
    d = with_pictures(tmp_path, "a red fox", "a fox in the snow")
    with pytest.raises(HomeError, match="ask which: a fox in the snow; a red fox"):
        d.call("delete", {"goal": "the fox"}, Collected().request)
    assert len(kept(d)) == 2
    d.call("delete", {"goal": "a red fox"}, Collected().request)  # its own words exactly: that one
    assert kept(d) == ["a fox in the snow"]


@pytest.mark.parametrize("asked", ["", "a castle", "the fox and the castle", "the picture"])
def test_a_delete_that_matches_nothing_deletes_nothing(tmp_path, asked):
    d = with_pictures(tmp_path, "a red fox")
    with pytest.raises(HomeError):
        d.call("delete", {"goal": asked}, Collected().request)
    assert kept(d) == ["a red fox"]


def test_a_picture_named_as_a_title_is_shown_too(tmp_path):
    d = with_pictures(tmp_path, "a red fox")
    assert d.call("show", {"goal": None, "title": "the fox"}, Collected().request).startswith("done")


def test_lights_out_reaches_a_panel_behind_the_hub(tmp_path, capsys):
    """As a real house has it (wiring.make_home): the brain's side holds a HubDevice, never the Display itself."""
    import time

    from voice_assistant.hub import behind_hub

    panel = SeenPanel()
    devices = {"display": Display("display", OpenAIImages(Images()), tmp_path, panel),
               "bare": Display("bare", OpenAIImages(Images()), tmp_path)}  # fmt: skip
    home = SimpleNamespace(devices=devices, ha=None)
    behind_hub(home)
    assert not any(isinstance(d, Display) for d in home.devices.values())
    display.lights_out(home)()
    said, deadline = "", time.monotonic() + 2
    while "over" not in said and time.monotonic() < deadline:
        time.sleep(0.01)
        said += capsys.readouterr().out
    assert panel.cleared == 1 and said == "(home: display, the conversation's over: done: the display is dark)\n"


def two_painted(tmp_path) -> Display:
    model, painted = Images(), iter([drawn(ART), drawn(other_art())])
    model.generate = lambda **kw: SimpleNamespace(
        data=[SimpleNamespace(b64_json=base64.b64encode(next(painted)).decode())], usage=None
    )
    return Display("display", OpenAIImages(model), tmp_path, SeenPanel())


def test_a_picture_nobody_asked_to_save_is_gone_with_the_next(tmp_path):
    d = two_painted(tmp_path)
    d.call("draw", {"goal": "a red fox"}, Collected().request)
    assert d.history() == [] and not (tmp_path / display.HISTORY_DIR).exists()
    assert "not saved: a red fox" in d.status() and "none saved" in d.status()
    assert d.call("show", {"goal": "the fox"}, Collected().request).startswith("done")  # until then it's there
    d.call("draw", {"goal": "a castle"}, Collected().request)
    with pytest.raises(HomeError, match="no picture like 'the fox'"):
        d.call("show", {"goal": "the fox"}, Collected().request)


def test_save_keeps_the_last_picture_once(tmp_path):
    d = two_painted(tmp_path)
    d.call("draw", {"goal": "a red fox"}, Collected().request)
    assert d.call("save", {"goal": "the fox"}, Collected().request) == "done: a red fox is saved"
    assert "saved already" in d.call("save", {}, Collected().request)
    d.call("draw", {"goal": "a castle"}, Collected().request)
    assert kept(d) == ["a red fox"]
    d.call("show", {"goal": "the fox"}, Collected().request)
    assert (d.panel.frames[-1] == ART).all()  # the fox as it was drawn, not the castle drawn since


def test_saving_one_thats_gone_says_so_and_saves_nothing(tmp_path):
    d = with_pictures(tmp_path)
    with pytest.raises(HomeError, match="no picture to save"):
        d.call("save", {}, Collected().request)
    d.call("draw", {"goal": "a castle"}, Collected().request)
    with pytest.raises(HomeError, match="that's a castle, not the fox"):
        d.call("save", {"goal": "the fox"}, Collected().request)
    assert kept(d) == []


def wait_for(cond, seconds=2.0):
    import time

    deadline = time.monotonic() + seconds
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.01)
    return cond()


def test_words_go_on_the_panel_in_the_font_and_colours_asked(tmp_path):
    panel = SeenPanel()
    d = Display("display", OpenAIImages(Images()), tmp_path, panel)
    answer = d.call("write", {"goal": "News time", "font": "bold", "colors": "#ff0000, cyan"}, Collected().request)
    assert answer.startswith("done: the panel shows 'News time' in bold, for 1 minute")
    (frame,) = panel.frames
    lit = {tuple(c) for c in frame.reshape(-1, 3) if c.any()}
    assert lit == {(255, 0, 0), (0, 255, 255)}  # a line each


def test_words_go_dark_after_their_minutes_unless_something_came_since(tmp_path):
    panel = SeenPanel()
    d = Display("display", OpenAIImages(Images()), tmp_path, panel)
    d.call("write", {"goal": "Hi", "minutes": 0.002}, Collected().request)  # about a tenth of a second
    assert wait_for(lambda: panel.cleared == 1)
    d.call("write", {"goal": "Hi", "minutes": 0.002}, Collected().request)
    d.call("write", {"goal": "Still here", "minutes": 0}, Collected().request)  # until turned off
    import time

    time.sleep(0.3)
    assert panel.cleared == 1  # the first words' timer didn't darken the later ones


@pytest.mark.parametrize(
    ("asked", "rgb"),
    [
        ("warm amber", (255, 191, 0)),  # a word CSS doesn't know, before a colour it has no name for
        ("soft blue", (0, 0, 255)),
        ("Sky Blue", (135, 206, 235)),  # two words that are one CSS name
        ("warm white", (255, 217, 168)),
        (" #FFcc66 ", (255, 204, 102)),
    ],
)
def test_a_loose_colour_name_is_the_colour_it_ends_in(asked, rgb):
    from voice_assistant import display_text

    assert display_text._colour(asked) == rgb


@pytest.mark.parametrize(
    ("heard", "minutes", "stays"),
    [
        ("Good night.", 10, "for 1 minute"),  # the model's own idea
        ("Good night.", 0, "for 1 minute"),
        ("Good night.", 0.5, "for 0.5 minutes"),
        ("write Dinner's ready for ten minutes", 10, "for 10 minutes"),
        ("write Welcome and leave it up", 0, "until turned off"),
        ("", 10, "for 10 minutes"),  # a skill's own turn: its instructions say, nobody spoke
    ],
)
def test_words_stay_longer_than_a_minute_only_when_asked(tmp_path, heard, minutes, stays):
    from voice_assistant.home import Request

    d = Display("display", OpenAIImages(Images()), tmp_path, SeenPanel())
    assert d.call("write", {"goal": "Hi", "minutes": minutes}, Request(heard=heard)).endswith(stays)


def test_bad_words_are_said_back(tmp_path):
    d = Display("display", OpenAIImages(Images()), tmp_path, SeenPanel())
    with pytest.raises(HomeError, match="no font called 'comic'.*bold"):
        d.call("write", {"goal": "Hi", "font": "comic"}, Collected().request)
    with pytest.raises(HomeError, match="isn't a colour"):
        d.call("write", {"goal": "Hi", "colors": "sparkly"}, Collected().request)
    with pytest.raises(HomeError, match="too much to fit in gothic"):
        d.call("write", {"goal": "Welcome back to the house", "font": "gothic"}, Collected().request)
    with pytest.raises(HomeError, match="nothing to write on"):
        Display("display", OpenAIImages(Images()), tmp_path).call("write", {"goal": "Hi"}, Collected().request)


def test_the_goodbye_is_written_then_dark_behind_the_hub_too(tmp_path, monkeypatch, capsys):
    from voice_assistant.hub import behind_hub

    monkeypatch.setattr(display, "GOODBYE_S", 0.05)
    panel = SeenPanel()
    home = SimpleNamespace(devices={"display": Display("display", OpenAIImages(Images()), tmp_path, panel)}, ha=None)
    behind_hub(home)
    display.lights_out(home)("You're welcome.")
    assert wait_for(lambda: panel.cleared == 1)
    (frame,) = panel.frames
    assert frame.any()
    said = capsys.readouterr().out
    assert "the conversation's over: done: the panel shows \"You're welcome.\"" in said


def test_the_model_is_told_the_last_looks_on_every_request_behind_the_hub_too(tmp_path):
    """So the next words can look different; the instructions are built once, so it isn't in the rules."""
    from voice_assistant.home import HomeTools
    from voice_assistant.hub import behind_hub
    from voice_assistant.llm import OpenAIChat

    home = HomeTools(HomeConfig(), {"display": Display("display", OpenAIImages(Images()), tmp_path, SeenPanel())})
    behind_hub(home)
    llm = OpenAIChat(SimpleNamespace(), LLMConfig(), home=home)
    assert "last looked like" not in llm._now()
    write = home.devices["display"].call
    write("write", {"goal": "Ada"}, Request())
    write("write", {"goal": "Hi", "font": "gothic", "colors": "red, #00ffff"}, Request())
    with pytest.raises(HomeError):
        write("write", {"goal": "Hi", "font": "comic"}, Request())  # never shown, so not a look
    assert "newest first: gothic in red, #00ffff; clean in #ffb84d." in llm._now()
    for _ in range(display.LOOKS):
        write("write", {"goal": "Hi", "font": "bold", "colors": "lime"}, Request())
    assert "gothic" not in llm._now()  # only the last few


def test_the_model_is_told_to_choose_a_look_every_time_and_offered_no_default(tmp_path):
    d = Display("display", OpenAIImages(Images()), tmp_path, SeenPanel())
    assert "asked to or not, choose the font and the colours" in d.rules()
    told = home_tool({"display": d})["parameters"]["properties"]
    for setting in ("font", "colors"):
        assert "always given" in told[setting]["description"]
        assert "plain" not in told[setting]["description"] and "amber" not in told[setting]["description"]


def test_the_model_is_told_the_fonts_and_that_the_panel_is_its_own(tmp_path):
    with_panel = Display("display", OpenAIImages(Images()), tmp_path, SeenPanel())
    assert "bold (" in with_panel.what() and "gothic (" in with_panel.what()
    assert "yours to write on" in with_panel.rules()
    without = Display("display", OpenAIImages(Images()), tmp_path)
    assert "write (" not in without.what() and without.rules() == ""
    spec = home_tool({"display": with_panel})
    assert {"font", "colors"} <= set(spec["parameters"]["properties"])
    assert "write" in spec["parameters"]["properties"]["action"]["enum"]


# A photo framed on the TARS page's Panel page


def jpeg(img: Image.Image, **save) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", **save)
    return buf.getvalue()


def test_a_photo_is_squeezed_to_the_panel_and_stays_dark_where_it_is_black():
    tall = Image.new("RGB", (300, 300), (200, 120, 90))
    tall.paste((0, 0, 0), (0, 0, 300, 100))  # the top third black
    frame = display.photo(jpeg(tall))
    assert frame.shape == (64, 64, 3) and frame.dtype == np.uint8
    assert frame[:15].max() <= 12 and frame[40:].min() > 34  # dark stays off, the rest is lit


def test_a_photo_stored_sideways_comes_out_upright():
    """Phones store many photos sideways, with a tag that says to turn them: the panel shows them as taken."""
    img = Image.new("RGB", (200, 100), (220, 220, 220))
    img.paste((20, 20, 200), (0, 0, 100, 100))  # blue on the left, as stored
    exif = Image.Exif()
    exif[0x0112] = 6  # turn it 90 degrees clockwise to view it
    frame = display.photo(jpeg(img, exif=exif))
    top, bottom = frame[:20].mean(axis=(0, 1)), frame[-20:].mean(axis=(0, 1))
    assert top[2] > top[0] + 60 and abs(int(bottom[2]) - int(bottom[0])) < 30  # the blue is on top now


def test_skin_stays_skin_coloured():
    """Brightness is stretched channels together: a face doesn't turn orange."""
    face = Image.new("RGB", (64, 64), (190, 150, 130))
    face.paste((60, 40, 30), (0, 0, 64, 20))
    r, g, b = display.photo(jpeg(face))[40:].mean(axis=(0, 1))
    assert r > g > b and (r - b) < 1.6 * (190 - 130)


def test_what_is_not_a_picture_is_said():
    with pytest.raises(ValueError, match="isn't a picture"):
        display.photo(b"not an image")


def test_a_photo_shown_is_the_last_picture_and_can_be_saved_and_shown_again(tmp_path):
    fake = FakePanel()
    d = Display("display", OpenAIImages(Images()), tmp_path, Panel("127.0.0.1", "panel-key", fake.port))
    frame = display.photo(jpeg(Image.new("RGB", (64, 64), (120, 200, 90))))
    d.show_photo(frame)
    assert np.frombuffer(fake.got, np.uint8).reshape(64, 64, 3).tolist() == frame.tolist()
    assert d.last()["goal"] == display.PHOTO_GOAL and d.last()["painter"] == display.PHOTO
    assert d.call("save", {}, Request()).startswith("done")
    again = FakePanel()
    d.panel = Panel("127.0.0.1", "panel-key", again.port)
    assert d.call("show", {"goal": "the photo"}, Request()).startswith("done: the panel shows a photo")


def test_a_photo_the_panel_refused_is_not_the_last_picture(tmp_path):
    fake = FakePanel(key="the-panels-own")
    d = Display("display", OpenAIImages(Images()), tmp_path, Panel("127.0.0.1", "another", fake.port))
    with pytest.raises(HomeError, match="DISPLAY_PANEL_KEY"):
        d.show_photo(np.zeros((64, 64, 3), np.uint8))
    assert d.last() is None


def test_the_page_finds_the_display_with_a_panel(tmp_path):
    devices = [{"name": "TV", "kind": "androidtv"}, {"name": "Panel", "kind": "display", "host": "10.0.0.9"}]
    keys = {"DISPLAY_PANEL_KEY": "k", "OPENAI_API_KEY": "o"}
    found = display.for_page(devices, tmp_path, keys.get)
    assert found.name == "Panel" and found.panel.host == "10.0.0.9"
    assert display.for_page(devices, tmp_path, {}.get) is None  # no panel key: no Panel page
    assert display.for_page(devices[:1], tmp_path, keys.get) is None


# How bright the panel is


class StatePanel:
    """The firmware's side for one command other than frame: hello, key check, the command, one answer line."""

    def __init__(self, answer: bytes, key: str = "panel-key"):
        import socket
        import threading

        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.key, self.answer, self.asked = key.encode(), answer, None
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        import hashlib
        import hmac

        conn, _ = self.server.accept()
        with conn, conn.makefile("rwb") as f:
            f.write(b"tars-panel 1 abc123\n")
            f.flush()
            if f.readline().strip() != b"auth " + hmac.new(self.key, b"abc123", hashlib.sha256).hexdigest().encode():
                return
            f.write(b"ok\n")
            f.flush()
            self.asked = f.readline().strip()
            f.write(self.answer + b"\n")
            f.flush()


def test_the_panel_says_how_bright_it_is():
    fake = StatePanel(b"state 40")
    assert Panel("127.0.0.1", "panel-key", fake.port).brightness() == 40
    assert fake.asked == b"state"


def test_older_firmware_that_cant_say_how_bright_is_none():
    assert Panel("127.0.0.1", "panel-key", StatePanel(b"failed unknown state").port).brightness() is None


def test_a_panel_that_does_not_answer_is_not_reachable(tmp_path):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # nothing listens here once it's closed
    d = Display("display", OpenAIImages(Images()), tmp_path, Panel("127.0.0.1", "panel-key", port, timeout=0.5))
    assert d.state() == {"brightness": None, "reachable": False}


def test_a_picture_stays_fifteen_minutes_unless_asked_for_longer(tmp_path):
    from voice_assistant.home import Request

    d = Display("display", OpenAIImages(Images(drawn(ART))), tmp_path, SeenPanel())
    assert "the panel shows a red fox for 15 minutes" in d.call("draw", {"goal": "a red fox"}, Collected().request)
    turn = Collected()
    asked = Request(heard="draw a fox and leave it up all night", emit=turn.request.emit)
    assert "until turned off" in d.call("draw", {"goal": "a fox", "minutes": 0}, asked)
    assert d.call("show", {"goal": "a fox"}, Collected().request).endswith("for 15 minutes")


def test_a_photo_from_the_page_goes_dark_when_its_time_is_up(tmp_path, monkeypatch):
    monkeypatch.setattr(display, "PICTURE_MINUTES", 0.002)
    panel = SeenPanel()
    Display("display", OpenAIImages(Images()), tmp_path, panel).show_photo(ART)
    assert wait_for(lambda: panel.cleared == 1)


def test_what_stays_up_longer_is_kept_up_on_the_panel_until_something_else_comes(tmp_path, monkeypatch):
    from voice_assistant.home import Request

    monkeypatch.setattr(display, "KEEP_S", 0.05)
    panel = SeenPanel()
    d = Display("display", OpenAIImages(Images()), tmp_path, panel)
    d.call("write", {"goal": "Hi", "minutes": 0}, Request(heard="write hi and leave it up"))
    assert wait_for(lambda: getattr(panel, "kept", 0) >= 2)
    d.call("off", {}, Collected().request)
    import time

    time.sleep(0.15)
    kept = panel.kept
    time.sleep(0.2)
    assert panel.kept == kept and panel.cleared == 1  # off: no more keeps, and nothing darkened it twice


@pytest.mark.parametrize("answer", [b"kept", b"failed unknown keep"])  # firmware older than keep doesn't watch
def test_keep_takes_the_panel_saying_kept_or_not_knowing_it(answer):
    fake = FakePanel(answer=answer, command=b"keep")
    Panel("127.0.0.1", "panel-key", fake.port).keep()


# Drawing from a photo they sent


class Edits(Images):
    """A pretend image model that redraws a photo: keeps what it was asked, the photo with it."""

    def edit(self, **kwargs):
        return self.generate(**kwargs)


def a_photo(size=(300, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (200, 150, 120)).save(buf, "JPEG")
    return buf.getvalue()


def from_photo(tmp_path, model, panel=None) -> Display:
    return Display("display", RetroDiffusion("retro-key"), tmp_path, panel, display.PhotoEditor(model))


def test_draw_from_a_photo_redraws_the_photo_and_puts_it_on_the_panel(tmp_path):
    fake, model, turn = FakePanel(), Edits(drawn(ART)), Collected()
    d = from_photo(tmp_path, model, Panel("127.0.0.1", "panel-key", fake.port))
    request = Request(emit=turn.items.append, photo=a_photo())
    answer = d.call("draw", {"goal": "a caricature of them", "from_photo": True}, request)
    assert answer.startswith("done: the panel shows a caricature of them")
    assert np.frombuffer(fake.got, np.uint8).reshape(64, 64, 3).tolist() == ART.tolist()
    (asked,) = model.asked
    _, sent, mime = asked["image"]
    assert mime == "image/png" and Image.open(io.BytesIO(sent)).size == (300, 200)
    assert "a caricature of them" in asked["prompt"] and "recognizable" in asked["prompt"]
    assert asked["size"] == "1024x1024"  # square, as the panel is
    assert len(turn.items) == 1
    last = json.loads((tmp_path / display.LAST_FILE).read_text())
    assert last["painter"].endswith("from a photo") and "a caricature of them" in last["prompt"]


def test_draw_from_a_photo_with_none_at_hand_asks_for_it(tmp_path):
    model = Edits(drawn(ART))
    with pytest.raises(HomeError, match="no photo is at hand"):
        from_photo(tmp_path, model).call("draw", {"goal": "a cartoon", "from_photo": True}, Collected().request)
    assert model.asked == []


def test_draw_from_a_photo_without_an_openai_key_says_so(tmp_path):
    d = Display("display", RetroDiffusion("retro-key"), tmp_path)
    request = Request(emit=Collected().items.append, photo=a_photo())
    with pytest.raises(HomeError, match="OpenAI key"):
        d.call("draw", {"goal": "a cartoon", "from_photo": True}, request)
    assert "can't draw from a photo" in d.what()


def test_a_photo_that_isnt_one_is_said(tmp_path):
    request = Request(emit=Collected().items.append, photo=b"not a picture")
    with pytest.raises(HomeError, match="isn't a picture"):
        from_photo(tmp_path, Edits(drawn(ART))).call("draw", {"goal": "a cartoon", "from_photo": True}, request)


def test_the_model_is_told_to_draw_from_the_photo_not_describe_it(tmp_path):
    d = from_photo(tmp_path, Edits(drawn(ART)))
    assert "from_photo" in d.what() and "never describe it in goal" in d.what()
    spec = home_tool({"display": d})
    assert spec["parameters"]["properties"]["from_photo"]["type"] == ["boolean", "null"]


def test_a_turn_with_a_photo_may_still_draw_on_the_panel(tmp_path):
    from voice_assistant.home import SETTINGS, HomeTools

    fake, turn = FakePanel(), Collected()
    d = from_photo(tmp_path, Edits(drawn(ART)), Panel("127.0.0.1", "panel-key", fake.port))
    tools = HomeTools(HomeConfig(), {"display": d})
    call = {"device": "display", "action": "draw", **dict.fromkeys(SETTINGS), "goal": "a cartoon", "from_photo": True}
    photo_turn = Request(emit=turn.items.append, photo=a_photo(), read_the_web=True, by_photo=True)
    assert tools.call(call, photo_turn).startswith("done: the panel shows a cartoon")
    web_turn = Request(emit=turn.items.append, photo=a_photo(), read_the_web=True)
    assert tools.call(call, web_turn).startswith("refused")


def test_a_drawing_goes_up_live_and_stays_once_they_pause(tmp_path, monkeypatch):
    shown = []

    class Quick:
        host = "panel"

        def show(self, frame):
            shown.append(frame.copy())

    d = Display("display", OpenAIImages(Images()), tmp_path, Quick())
    timers = []
    monkeypatch.setattr(d, "_tick_later", lambda *a: timers.append(a))
    art = np.zeros((64, 64, 3), np.uint8)
    art[0, 0] = (20, 0, 0)  # dim: lifted so the panel lights it
    d.draw_live(art)
    d.draw_live(art)
    assert len(shown) == 2 and timers == [] and shown[0][0, 0, 0] == display.FLOOR
    assert not (tmp_path / FRAME_FILE).exists()  # not a picture yet: they're still drawing
    d.draw_live(art, done=True)
    assert len(shown) == 3 and len(timers) == 1  # stays its PICTURE_MINUTES
    assert json.loads((tmp_path / display.LAST_FILE).read_text())["goal"] == display.DRAWING_GOAL


def test_a_drawing_needs_a_panel(tmp_path):
    with pytest.raises(HomeError, match="no panel"):
        Display("display", OpenAIImages(Images()), tmp_path).draw_live(np.zeros((64, 64, 3), np.uint8))
