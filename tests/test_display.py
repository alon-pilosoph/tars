"""The display: what TARS does with its LED panel. How the panel shows it is the tars-panel package's, with tests of its
own; here it's that package's Panel, with a pretend LED matrix behind it. Against pretend image models: nothing here
calls Retro Diffusion or OpenAI."""

import base64
import io
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from PIL import Image
from tars_panel import HABITATS, Output, Panel, PanelError, fonts

from voice_assistant import display, usage
from voice_assistant.config import HomeConfig, LLMConfig, _home_problems
from voice_assistant.conversations import FILE, SentItem
from voice_assistant.display import FRAME_FILE, Display, OpenAIImages, RetroDiffusion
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


class SeenPanel(Panel):
    """The package's panel, on a pretend LED matrix that keeps what it's shown, and can be broken."""

    class Matrix(Output):
        def __init__(self, broken: str):
            self.broken, self.frames, self.cleared, self.level = broken, [], 0, 40

        def _works(self):
            if self.broken:
                raise PanelError(self.broken)

        def show(self, frame):
            self._works()
            self.frames.append(frame.copy())

        def clear(self):
            self._works()
            self.cleared += 1

        def brightness(self):
            self._works()
            return self.level

    def __init__(self, broken: str = ""):
        self.matrix = SeenPanel.Matrix(broken)
        super().__init__(self.matrix)

    @property
    def frames(self):
        return self.matrix.frames

    @property
    def cleared(self):
        return self.matrix.cleared


REFUSED = "the panel at panel.test didn't answer (refused)"
WRONG_KEY = "the panel didn't take the key: it must be the PANEL_KEY in its firmware's secrets.h"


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
    assert counted == [("retrodiffusion", "rd_core", 1)]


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


def test_draw_puts_the_frame_on_the_panel(tmp_path):
    panel, turn = SeenPanel(), Collected()
    d = Display("display", OpenAIImages(Images(drawn(ART))), tmp_path, panel, host="tars-panel.local")
    answer = d.call("draw", {"goal": "a red fox"}, turn.request)
    assert answer.startswith("done: the panel shows a red fox")
    assert (panel.frames[-1] == ART).all()
    assert len(turn.items) == 1  # and the picture still goes to the page and chat
    assert "tars-panel.local" in d.status()


@pytest.mark.parametrize(("broken", "said"), [(WRONG_KEY, "DISPLAY_PANEL_KEY"), (REFUSED, "didn't answer (refused)")])
def test_a_panel_that_doesnt_show_it_is_said_and_the_picture_still_sent(tmp_path, broken, said):
    d = Display("display", OpenAIImages(Images(drawn(ART))), tmp_path, SeenPanel(broken))
    turn = Collected()
    answer = d.call("draw", {"goal": "a cat"}, turn.request)
    assert answer.startswith("not confirmed: the panel didn't show it") and said in answer
    assert len(turn.items) == 1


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
    d.panel.matrix.broken = REFUSED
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

    on, off = SeenPanel(), SeenPanel(REFUSED)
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
    answer = d.call("write", {"goal": "News time", "font": "jersey", "colors": "#ff0000, cyan"}, Collected().request)
    assert answer.startswith("done: the panel shows 'News time' in Jersey, for 1 minute")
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
    with pytest.raises(HomeError, match="no font called 'comic'.*Jersey"):
        d.call("write", {"goal": "Hi", "font": "comic"}, Collected().request)
    with pytest.raises(HomeError, match="isn't a colour"):
        d.call("write", {"goal": "Hi", "colors": "sparkly"}, Collected().request)
    with pytest.raises(HomeError, match="too much to fit in Jacquard 12"):
        d.call("write", {"goal": "Welcome back to the house", "font": "jacquard 12"}, Collected().request)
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
    write("write", {"goal": "Hi", "font": "Jacquard 12", "colors": "red, #00ffff"}, Request())
    with pytest.raises(HomeError):
        write("write", {"goal": "Hi", "font": "comic"}, Request())  # never shown, so not a look
    assert "newest first: Jacquard 12 in red, #00ffff; Ark Pixel in #ffb84d." in llm._now()
    for _ in range(display.LOOKS):
        write("write", {"goal": "Hi", "font": "Jersey", "colors": "lime"}, Request())
    assert "Jacquard" not in llm._now()  # only the last few


def test_the_model_is_told_to_choose_a_look_every_time_and_offered_no_default(tmp_path):
    d = Display("display", OpenAIImages(Images()), tmp_path, SeenPanel())
    assert "asked to or not, choose the font and the colours" in d.rules()
    told = home_tool({"display": d})["parameters"]["properties"]
    for setting in ("font", "colors"):
        assert "always given" in told[setting]["description"]
        assert "plain" not in told[setting]["description"] and "amber" not in told[setting]["description"]


def test_the_model_is_told_the_fonts_and_that_the_panel_is_its_own(tmp_path):
    with_panel = Display("display", OpenAIImages(Images()), tmp_path, SeenPanel())
    assert "Jersey (" in with_panel.what() and "Jacquard 12 (" in with_panel.what()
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


def test_a_photo_shown_is_the_last_picture_and_can_be_saved_and_shown_again(tmp_path):
    panel = SeenPanel()
    d = Display("display", OpenAIImages(Images()), tmp_path, panel)
    frame = display.pictures.photo(jpeg(Image.new("RGB", (64, 64), (120, 200, 90))))
    d.show_photo(frame)
    assert (panel.frames[-1] == frame).all()
    assert d.last()["goal"] == display.PHOTO_GOAL and d.last()["painter"] == display.PHOTO
    assert d.call("save", {}, Request()).startswith("done")
    assert d.call("show", {"goal": "the photo"}, Request()).startswith("done: the panel shows a photo")


def test_a_photo_the_panel_refused_is_not_the_last_picture(tmp_path):
    d = Display("display", OpenAIImages(Images()), tmp_path, SeenPanel(WRONG_KEY))
    with pytest.raises(HomeError, match="DISPLAY_PANEL_KEY"):
        d.show_photo(np.zeros((64, 64, 3), np.uint8))
    assert d.last() is None


def test_the_page_finds_the_display_with_a_panel(tmp_path):
    devices = [{"name": "TV", "kind": "androidtv"}, {"name": "Panel", "kind": "display", "host": "10.0.0.9"}]
    keys = {"DISPLAY_PANEL_KEY": "k", "OPENAI_API_KEY": "o"}
    # A short path: its processes meet at a socket in there, and those have a limit.
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        found = display.for_page(devices, Path(root), keys.get)
        assert found.name == "Panel" and found.host == "10.0.0.9" and found.panel
        assert display.for_page(devices, Path(root), {}.get) is None  # no panel key: no Panel page
        assert display.for_page(devices[:1], Path(root), keys.get) is None


# How bright the panel is


def test_how_bright_the_panel_is(tmp_path):
    panel = SeenPanel()
    d = Display("display", OpenAIImages(Images()), tmp_path, panel)
    assert d.state() == {"brightness": 40, "reachable": True, "tank": None, "cast": []}
    d.call("fish_tank", {"goal": "koi pond"}, Request())
    now = d.state()
    assert now["tank"] == "koi pond" and "koi" in now["cast"]
    panel.matrix.broken = REFUSED
    assert d.state() == {"brightness": None, "reachable": False, "tank": None, "cast": []}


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
    return Display("display", RetroDiffusion("retro-key"), tmp_path, panel, OpenAIImages(model))


def test_draw_from_a_photo_redraws_the_photo_and_puts_it_on_the_panel(tmp_path):
    panel, model, turn = SeenPanel(), Edits(drawn(ART)), Collected()
    d = from_photo(tmp_path, model, panel)
    request = Request(emit=turn.items.append, photo=a_photo())
    answer = d.call("draw", {"goal": "a caricature of them", "from_photo": True}, request)
    assert answer.startswith("done: the panel shows a caricature of them")
    assert (panel.frames[-1] == ART).all()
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


def test_the_model_is_told_to_draw_from_the_photo_not_describe_it(tmp_path):
    d = from_photo(tmp_path, Edits(drawn(ART)))
    assert "from_photo" in d.what() and "never describe it in goal" in d.what()
    spec = home_tool({"display": d})
    assert spec["parameters"]["properties"]["from_photo"]["type"] == ["boolean", "null"]


def test_a_turn_with_a_photo_may_still_draw_on_the_panel(tmp_path):
    from voice_assistant.home import SETTINGS, HomeTools

    turn = Collected()
    d = from_photo(tmp_path, Edits(drawn(ART)), SeenPanel())
    tools = HomeTools(HomeConfig(), {"display": d})
    call = {"device": "display", "action": "draw", **dict.fromkeys(SETTINGS), "goal": "a cartoon", "from_photo": True}
    photo_turn = Request(emit=turn.items.append, photo=a_photo(), read_the_web=True, by_photo=True)
    assert tools.call(call, photo_turn).startswith("done: the panel shows a cartoon")
    web_turn = Request(emit=turn.items.append, photo=a_photo(), read_the_web=True)
    assert tools.call(call, web_turn).startswith("refused")


def test_a_drawing_goes_up_live_and_is_a_picture_once_they_pause(tmp_path):
    panel = SeenPanel()
    d = Display("display", OpenAIImages(Images()), tmp_path, panel)
    art = np.zeros((64, 64, 3), np.uint8)
    art[0, 0] = (20, 0, 0)  # dim: lifted so the panel lights it
    d.draw_live(art)
    d.draw_live(art)
    assert len(panel.frames) == 2 and panel.frames[0][0, 0, 0] == display.pictures.DIMMEST
    assert not (tmp_path / FRAME_FILE).exists()  # not a picture yet: they're still drawing
    d.draw_live(art, done=True)
    assert panel.status().until  # for its PICTURE_MINUTES
    assert json.loads((tmp_path / display.LAST_FILE).read_text())["goal"] == display.DRAWING_GOAL


def test_a_drawing_needs_a_panel(tmp_path):
    with pytest.raises(HomeError, match="no panel"):
        Display("display", OpenAIImages(Images()), tmp_path).draw_live(np.zeros((64, 64, 3), np.uint8))


# The fish tank


def fish(tmp_path, **more) -> Display:
    return Display("display", OpenAIImages(Images()), tmp_path, SeenPanel(), **more)


def test_the_fish_tank_goes_on_is_fed_and_goes_off(tmp_path):
    d = fish(tmp_path)
    with pytest.raises(HomeError, match="isn't on, so there are no fish to feed: offer to turn it on"):
        d.call("feed_fish", {}, Request())
    said = d.call("fish_tank", {}, Request())
    assert said.startswith("done: the fish tank is on the panel (") and said.endswith("until turned off")
    assert "its fish tank is on" in d.status()
    assert d.call("feed_fish", {}, Request()) == "done: the fish are fed"
    assert d.call("off", {}, Request()) == "done: the display is dark"
    assert d.panel.status().tank is None and "fish tank" not in d.status()


@pytest.mark.parametrize(
    ("asked", "place"),
    [
        *((place, place) for place in HABITATS),
        ("the deep sea", "deep"),
        ("home aquarium", "tank"),
        ("Coral reef", "reef"),
        ("a coral reef", "reef"),
        ("Koi pond", "koi pond"),
        ("the pond with the koi", "koi pond"),
        ("the ocean", "open ocean"),
        ("shipwreck fish tank", "shipwreck"),
    ],
)
def test_where_they_said(tmp_path, asked, place):
    assert display._place(asked) == place


@pytest.mark.parametrize("asked", ["", "the fish tank", "a surprise"])
def test_nowhere_in_particular(asked):
    assert display._place(asked) is None


def test_somewhere_it_cant_be():
    with pytest.raises(HomeError, match="no place like 'the moon'; it can be: tank, reef"):
        display._place("the moon")


def test_words_go_up_over_the_fish_who_are_back_after(tmp_path):
    d = fish(tmp_path)
    d.call("fish_tank", {"goal": "reef"}, Request())
    d.call("write", {"goal": "Hi", "minutes": 0.003}, Request())
    assert d.panel.status().showing == "still"
    assert wait_for(lambda: d.panel.status().showing == "tank")
    assert d.panel.cleared == 0


def test_how_long_the_fish_stay_is_theirs_to_say(tmp_path):
    d = fish(tmp_path)
    assert d.call("fish_tank", {"minutes": 60}, Request(heard="turn on the fish tank")).endswith("until turned off")
    said = d.call("fish_tank", {"minutes": 60}, Request(heard="the fish tank for an hour"))
    assert said.endswith("for 60 minutes") and d.panel.status().until


def test_thanks_leaves_the_fish_on(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(display, "GOODBYE_S", 0.05)
    d = fish(tmp_path)
    d.call("fish_tank", {}, Request())
    assert d.call("off", {"goodbye": True}, Request()) == "done: the fish tank stays on"
    display.lights_out(SimpleNamespace(devices={"display": d}))("You're welcome.")
    assert wait_for(lambda: d.panel.status().showing == "still")
    assert wait_for(lambda: d.panel.status().showing == "tank")


def test_a_panel_that_doesnt_answer_has_no_fish(tmp_path):
    d = Display("display", OpenAIImages(Images()), tmp_path, SeenPanel(REFUSED))
    with pytest.raises(HomeError, match="didn't answer"):
        d.call("fish_tank", {}, Request())
    assert d.panel.status().tank is None


def test_the_page_picks_a_place_feeds_and_sees_the_panel(tmp_path):
    d = fish(tmp_path)
    with pytest.raises(HomeError, match="no fish to feed"):
        d.feed()
    assert d.tank_on("lava")["tank"] == "lava"
    assert d.tank_on(None)["tank"] in HABITATS
    d.feed()
    assert d.now_shown().shape == (64, 64, 3) and d.now_shown().any()
    assert set(display.PLACES) == set(HABITATS) and display.PLACES["sunken temple"] == "Sunken temple"


def test_a_places_picture_moves_or_doesnt():
    moving = Image.open(io.BytesIO(display.place_picture("koi pond", True)))
    assert moving.format == "GIF" and moving.size == (64, 64) and moving.n_frames == 18
    still = Image.open(io.BytesIO(display.place_picture("koi pond", False)))
    assert still.format == "PNG" and still.size == (64, 64)


# Its fonts


def test_the_household_picks_the_fonts_and_any_other_is_there_for_the_asking(tmp_path):
    secrets = {"OPENAI_API_KEY": "o"}
    context = SimpleNamespace(root=tmp_path, secret=secrets.get)
    assert display.make("d", {"fonts": ["tiny5", "Jersey 10"]}, context).fonts == ("Tiny5", "Jersey")
    assert display.make("d", {"fonts": "all"}, context).fonts == tuple(fonts())
    assert display.make("d", {}, context).fonts == display.FONTS
    with pytest.raises(ValueError, match="no font called 'comic sans'"):
        display.make("d", {"fonts": ["comic sans"]}, context)
    d = fish(tmp_path, fonts=("Tiny5",))
    assert "Tiny5 (" in d.what() and "Galmuri" not in d.what()
    assert "in Galmuri" in d.call("write", {"goal": "Hi", "font": "galmuri"}, Request())


def test_the_fonts_setting():
    assert problems({"name": "d", "kind": "display", "fonts": ["Tiny5"]}) == []
    assert problems({"name": "d", "kind": "display", "fonts": "all"}) == []
    assert any("fonts is a list" in p for p in problems({"name": "d", "kind": "display", "fonts": "Tiny5"}))
