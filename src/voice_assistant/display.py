"""An LED panel TARS draws on: a [[home.devices]] entry with kind = "display".

What the panel shows, and how, is the tars-panel package's (github.com/alon-pilosoph/tars-panel): the fish tank, words,
reading a picture onto 64x64, live drawing, and sharing the one panel between the assistant, Telegram and the TARS page.
Here is what's TARS's own: what the model is told it can do and when, how long things stay, what's paid for, the
pictures kept, and the goodbye."""

import io
import json
import random
import re
import threading
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import numpy as np
from tars_panel import HABITATS, PaintError, Panel, PanelError, PictureError, Tank, TextError, pictures, text
from tars_panel.painters import OpenAIImages, Painting, RetroDiffusion
from tars_panel.player import Status

from . import usage
from .conversations import FILE, SentItem
from .files import atomic_write
from .home import DELETE, DRAW, FEED_FISH, FISH_TANK, OFF, SAVE, SHOW, STATUS, WRITE, Device, HomeError, Request

SIZE = 64
RETRO, OPENAI = "retrodiffusion", "openai"  # who paints ([[home.devices]] service)
RETRO_KEY = "RETRO_DIFFUSION_API_KEY"
RETRO_STYLE = "rd_core__default"  # RD Core, $0.10 a picture at any size: the one that drew a fox in the snow best
MODEL = "gpt-image-2.6-sunburst"  # it kept to the asked grid where chatgpt-image-latest only roughly did
QUALITY = "medium"
TIMEOUT_S = 120  # about 20 s an image, but the image endpoint has its slow moments
PHOTO = "photo"  # who made a picture that's someone's photo, framed on the TARS page
PHOTO_GOAL = "a photo from the TARS page"  # what it's called when it's saved or asked for again
DRAWN = "drawn"  # who made a picture that's someone's drawing, from the TARS page's Draw
DRAWING_GOAL = "a drawing from the TARS page"
FOLDER = "display"  # under the household's folder: its pictures, and where its processes meet to share the panel
FRAME_FILE = Path(FOLDER) / "last.png"
LAST_FILE = Path(FOLDER) / "last.json"  # what was asked for it, the prompt, who painted it, when
HISTORY_DIR = Path(FOLDER) / "history"  # a PNG per picture, and history.jsonl: what was asked, the prompt, when
LISTED = 15  # pictures drawn before, newest first, in the status the model reads
WORDS_MINUTES = 1.0  # words written stay this long unless told otherwise: they're for the moment
PICTURE_MINUTES = 15.0  # a picture (drawn, shown again, a page's photo) stays this long unless told otherwise
# What someone says when they want them up longer ("for ten minutes", "leave it up", "all night").
ASKS_HOW_LONG = re.compile(
    r"\b(seconds?|minutes?|mins?|hours?|until|till|stays?|keep|leave|longer|forever|all (day|night|evening|morning))\b",
    re.IGNORECASE,
)
GOODBYE_S = 6.0  # the goodbye's line stays this long, then the panel goes dark
PANEL_KEY = "DISPLAY_PANEL_KEY"  # the panel's firmware has the same, as PANEL_KEY
LOOKS = 3  # how many of the last words' looks the model is told, the goodbyes' among them
# The fonts the model picks from, unless [[home.devices]] fonts says others: the package has more than are worth
# telling it about on every request. One asked for by name is used whether it's here or not.
FONTS = (
    *("Press Start 2P", "Silkscreen", "Tiny5", "Micro 5", "Jersey", "Jacquard 12", "Jacquarda Bastarda 9"),
    *("Monocraft", "Ark Pixel"),
)
# For a line TARS hasn't chosen a look for (the goodbye): legible fonts and warm, bright colours.
GOODBYE_FONTS = tuple(f for f in FONTS if f != "Jacquard 12")
GOODBYE_COLOURS = ("#ffb84d", "#ff7a9c", "#7ad7ff", "#9dff8a", "#c9a2ff", "#ffe066", "#ff9966")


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


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower())) - {
        "a", "an", "the", "of", "in", "on", "and", "with", "again", "picture", "drawing",
    }  # fmt: skip


# The fish tank's places as people see them, where the package's name says too little by itself.
_TITLES = {"tank": "Home aquarium", "reef": "Coral reef", "deep": "Deep sea"}
PLACES = {place: _TITLES.get(place) or place.capitalize() for place in HABITATS}


@lru_cache(maxsize=2 * len(PLACES))
def place_picture(place: str, moving: bool) -> bytes:
    """What `place` looks like, 64x64, for whoever's choosing one: two seconds of it as a GIF, or a PNG."""
    tank = Tank(place, seed=1, sunset=True)
    tank.step(6)
    if not moving:
        return pictures.png(tank.frame())
    from PIL import Image

    frames = []
    for _ in range(18):
        tank.step(1 / 9)
        frames.append(Image.fromarray(tank.frame()))
    palette = frames[0].quantize(256)  # one for all, or the colours flicker
    first, *rest = (f.quantize(palette=palette, dither=Image.Dither.NONE) for f in frames)
    out = io.BytesIO()
    first.save(out, "GIF", save_all=True, append_images=rest, duration=110, loop=0)
    return out.getvalue()


def _place(asked: str) -> str | None:
    """The fish tank's place they mean: "the deep sea" is deep, "a coral reef" is reef. None when they said none."""
    exactly = asked.strip().lower()
    for place, title in PLACES.items():
        if exactly in (place, title.lower()):
            return place
    said = _words(asked) - {"fish", "tank", "aquarium", "panel", "surprise", "any", "me", "sea", "place"}
    if not said:
        return "deep" if "sea" in asked.lower() else None
    best = max(HABITATS, key=lambda place: len(said & _words(place)) / len(_words(place) or {place}))
    if not said & _words(best):
        raise HomeError(f"the fish tank has no place like {asked!r}; it can be: {', '.join(HABITATS)}")
    return best


@contextmanager
def _said() -> Iterator[None]:
    """What the package raises, as the home tool says it."""
    try:
        yield
    except (PanelError, TextError, PaintError, PictureError) as e:
        why = str(e)
        if "take the key" in why:
            why += f" (here, {PANEL_KEY} in .env)"
        raise HomeError(why) from e


def _count(painting: Painting) -> None:
    """What it used, in the month's usage: Retro Diffusion is priced a picture, OpenAI by its tokens."""
    used = painting.usage
    if used["service"] == RETRO:
        usage.image(RETRO, used["model"], used["images"])
    else:
        usage.llm(OPENAI, used["model"], input=used["input"], output=used["output"], reported=used["reported"])


# The device


class Display(Device):
    actions = (STATUS, WRITE, DRAW, SHOW, SAVE, DELETE, FISH_TANK, FEED_FISH, OFF)

    def __init__(
        self,
        name: str,
        painter: RetroDiffusion | OpenAIImages,
        root: Path,
        panel: Panel | None = None,
        editor: OpenAIImages | None = None,
        host: str = "",
        fonts: Sequence[str] = FONTS,
    ):
        """`editor` draws from a photo they sent, whoever paints from words (Retro Diffusion takes no photo)."""
        super().__init__(name)
        self.painter, self._root, self.panel, self.editor, self.host = painter, root, panel, editor, host
        self.fonts = tuple(fonts)
        if not panel:  # nothing to write on, nor to darken
            self.actions = tuple(x for x in self.actions if x not in (WRITE, FISH_TANK, FEED_FISH, OFF))
        self._history_lock = threading.Lock()
        self._looks: deque[str] = deque(maxlen=LOOKS)  # what the last words looked like, newest first (note)

    def what(self) -> str:
        known = text.fonts()
        catalog = "; ".join(f"{font} ({known[font]})" for font in self.fonts)
        writes = (
            "write (goal: a few words; font: one of these; colors: one per line; both always given; minutes: only if "
            "they say how long, else one) puts words on the panel in colour on black, free and instant. "
            f"Fonts: {catalog}. "
            if self.panel
            else ""
        )
        fish = (
            f"fish_tank (goal: where, only if they say: {', '.join(HABITATS)}; else null, for a surprise; minutes: "
            "only if they say how long, else until turned off) turns on a live fish tank, free, "
            "which words and pictures go up over for their time; feed_fish drops food in for its fish; "
            if self.panel
            else ""
        )
        takes = (
            "about 10 seconds, 10 cents"
            if isinstance(self.painter, RetroDiffusion)
            else "about 20 seconds, a few cents"
        )
        return (
            f"the {self.name}, a 64x64 LED panel: {writes}draw (goal: what to draw, in their own few words; the "
            f"image model fills in the details; minutes: only if they say how long, else {PICTURE_MINUTES:g}) "
            "paints it as pixel art, "
            + ("shows it on the panel, " if self.panel else "")
            + f"and sends a picture of the panel to the TARS page and chat, {takes} each; "
            + (
                "from_photo: true draws it from the photo they sent (this message's or one still in front of you), "
                "keeping the people and things in it recognizable, with goal what to make of it (a caricature, a "
                "cartoon, them as astronauts; just the photo: 'the photo as it is'), about 30 seconds, a few cents; "
                "whenever "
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
            f"pictures go to the panel at {self.host}, and to the TARS page and chat"
            if self.panel
            else "no panel set (host), so pictures go to the TARS page and chat only"
        )
        unsaved, saved = self._unsaved(), self.history()[:LISTED]
        listed = "; ".join(f"{e['goal']} ({e['when'][:10]})" for e in saved)
        return (
            f"{self.name}: {last}; {where}"
            + self._swimming()
            + (f"; the last one drawn, not saved: {unsaved['goal']}" if unsaved else "")
            + (f"; saved, newest first: {listed}" if saved else "; none saved")
        )

    def _swimming(self) -> str:
        """Who's in the fish tank, when it's on."""
        with _said():
            now = self.panel.status() if self.panel else None
        return f"; its fish tank is on: {now.tank}, with {', '.join(now.cast)}" if now and now.tank else ""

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

    def _drew(self, goal: str, frame: np.ndarray, painter: str, prompt: str = "") -> None:
        """The last picture and what it is, in place of the one before: gone with the next, unless it's saved.
        `painter`: who made it (PHOTO: it's someone's photo, from the TARS page), with `prompt`, what it was asked, if
        anything."""
        entry = {"when": datetime.now().astimezone().isoformat(timespec="milliseconds"), "goal": goal,
                 "prompt": prompt, "painter": painter}  # fmt: skip
        with self._history_lock:
            atomic_write(self._root / FRAME_FILE, pictures.png(frame))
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

    def _put(self, frame: np.ndarray, minutes: float, goal: str) -> None:
        """The frame on the panel for `minutes` (0: until something else is, or it's turned off), then dark again, or
        back to the fish tank if that's on. Raises HomeError when the panel doesn't take it."""
        with _said():
            self.panel.picture(frame, minutes if minutes > 0 else None, name=goal)

    def _write(self, args: dict, request: Request) -> str:
        if not self.panel:
            raise HomeError(f"the {self.name} has no panel set (host), so there's nothing to write on")
        words = str(args.get("goal") or args.get("title") or "").strip()
        colours = [c.strip() for c in str(args.get("colors") or "").split(",") if c.strip()]
        colours = colours or list(text.DEFAULT_COLOURS)
        minutes = _minutes(args, request, WORDS_MINUTES)
        with _said():
            font = text.font_named(str(args.get("font") or text.DEFAULT_FONT))
            self.panel.words(words, font, colours, minutes if minutes > 0 else None)
        self._looks.appendleft(f"{font} in {', '.join(colours)}")
        return f"done: the panel shows {words!r} in {font}, {_stays(minutes)}"

    def _fish_tank(self, args: dict, request: Request) -> str:
        minutes = _minutes(args, request, 0)
        place = _place(str(args.get("goal") or args.get("title") or ""))
        with _said():
            tank = self.panel.tank(place, minutes if minutes > 0 else None)
        return f"done: the fish tank is on the panel ({tank.tank}, with {', '.join(tank.cast)}), {_stays(minutes)}"

    def _feed_fish(self) -> str:
        try:
            self.panel.feed()
        except PanelError as e:
            raise HomeError(f"{e}: offer to turn it on" if "isn't on" in str(e) else str(e)) from None
        return "done: the fish are fed"

    def _paint(self, goal: str, photo: bytes | None = None) -> np.ndarray:
        """Has it painted (from `photo`, by the editor), counted, fitted to the panel, and kept as the last picture."""
        with _said():
            painting = self.editor.redraw(goal, photo) if photo is not None else self.painter.paint(goal)
        _count(painting)
        with _said():
            frame = pictures.pixel_art(painting.image)
        self._drew(goal, frame, painting.painter + (", from a photo" if photo is not None else ""), painting.prompt)
        return frame

    def _post(self, goal: str, frame: np.ndarray, request: Request) -> None:
        """A picture of the panel showing it, to the TARS page and chat."""
        name = "panel-" + "-".join(goal.lower().split()[:4]) + ".png"
        request.emit(SentItem(FILE, goal[:80], file_name=name, file_bytes=pictures.preview(frame), mime="image/png"))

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
            if args.get("goodbye") and self._swimming():
                return "done: the fish tank stays on"  # "thanks" for feeding them isn't asking for it off
            self.turn_off()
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
            frame = self._paint(goal, request.photo)
        else:
            frame = self._paint(goal)
        self._post(goal, frame, request)
        sent = f"a picture of {goal} as the panel shows it is on the TARS page and in the chat"
        if not self.panel:
            return "sent: " + sent
        try:
            self._put(frame, minutes, goal)
        except HomeError as e:
            return f"not confirmed: the panel didn't show it ({e}); {sent}"
        return f"done: the panel shows {goal} {_stays(minutes)}, and {sent}"

    # From the TARS page

    def show_photo(self, frame: np.ndarray, goal: str = PHOTO_GOAL) -> None:
        """A photo framed on the TARS page, on the panel for PICTURE_MINUTES unless something else is shown or it's
        turned off first; the last picture now, so it can be saved, or shown again, by voice. Raises HomeError when the
        panel doesn't take it."""
        self._needs_panel()
        self._put(frame, PICTURE_MINUTES, goal)
        self._drew(goal, frame, PHOTO)

    def draw_live(self, frame: np.ndarray, done: bool = False) -> None:
        """A drawing being drawn on the TARS page, on the panel as it goes: each stroke a frame, put up at once. `done`:
        they've stopped for a moment, so it's the last picture, to save or show again by voice. Raises HomeError when
        the panel doesn't take it."""
        self._needs_panel()
        frame = pictures.lift(frame)
        self._put(frame, PICTURE_MINUTES, DRAWING_GOAL)
        if done:
            self._drew(DRAWING_GOAL, frame, DRAWN)

    def state(self) -> dict:
        """The panel as the TARS page shows it: its brightness (0-255, 0 when its buttons turned it off; None from
        firmware too old to say, or when it doesn't answer), whether it answered, and its fish tank."""
        now = {"brightness": None, "reachable": False, "tank": None, "cast": []}
        if self.panel:
            try:
                now |= {"brightness": self.panel.brightness(), "reachable": True}
                now |= self._in_the_tank(self.panel.status())
            except PanelError:
                pass
        return now

    @staticmethod
    def _in_the_tank(status: Status) -> dict:
        """The fish tank's place, None when it's off, and who's in it."""
        return {"tank": status.tank, "cast": list(status.cast)}

    def tank_on(self, place: str | None) -> dict:
        """The fish tank in `place`, or a surprise: where it is and who's in it. Raises HomeError when the panel
        doesn't take it, ValueError for a place there isn't."""
        self._needs_panel()
        with _said():
            return self._in_the_tank(self.panel.tank(place))

    def feed(self) -> None:
        """Food for the fish. Raises HomeError when there are none."""
        self._needs_panel()
        with _said():
            self.panel.feed()

    def now_shown(self) -> np.ndarray:
        """What the panel shows now, 64x64 RGB. Raises HomeError when it can't be asked."""
        self._needs_panel()
        with _said():
            return self.panel.frame()

    def turn_off(self) -> None:
        """The panel dark, the fish tank off too. Raises HomeError when it doesn't answer."""
        self._needs_panel()
        with _said():
            self.panel.off()

    def _needs_panel(self) -> None:
        if not self.panel:
            raise HomeError(f"the {self.name} has no panel set (host)")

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
                self._put(frame, minutes, goal)
                return f"done: the panel shows {goal} again, drawn {entry['when'][:10]}, {_stays(minutes)}"
            except HomeError as e:
                if request.emit is None:
                    raise
                why = f"the panel didn't show it ({e}); "
        else:
            why = ""
        if request.emit is None:
            raise HomeError(f"there's nowhere to send the {self.name}'s picture to from here")
        self._post(goal, frame, request)
        said = f"{goal} again, drawn {entry['when'][:10]}, is on the TARS page and in the chat"
        return f"not confirmed: {why}{said}" if why else f"sent: {said}"


def goodbye_look(line: str, choose: Callable[[Sequence[str]], str] = random.choice) -> tuple[str, str]:
    """A legible font the goodbye's line fits in, and a bright colour, at random."""
    return choose([f for f in GOODBYE_FONTS if text.fits(line, f)] or ["Micro 5"]), choose(GOODBYE_COLOURS)


def lights_out(home) -> Callable[[str], None] | None:
    """What ending a conversation does: every display's panel says the goodbye's line ("You're welcome.") for a few
    seconds, then goes dark (or back to its fish tank, if that's on), in the background, as `home` (a HomeTools) has
    them when it's said (devices can come up after the start). None without a house. By what each device says it is and
    can do, and through its own write and off: behind the hub (hub.py), none of them is a Display itself."""
    if home is None:
        return None

    def part(device, line: str) -> None:
        try:
            said = ""
            if line and WRITE in device.actions:
                font, colour = goodbye_look(line)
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

    panel, host = None, spec.get("host") or ""
    if host:
        key = context.secret(PANEL_KEY)
        if not key:
            raise ValueError(f"it has a panel at {host}, and there's no {PANEL_KEY} in .env")
        # The assistant, Telegram and the TARS page are services with no temporary folder in common.
        panel = Panel(f"tcp://{host}", key, folder=context.root / FOLDER)
    service = spec.get("service") or (RETRO if context.secret(RETRO_KEY) else OPENAI)
    openai_key = context.secret(OPENAI_KEY)
    # It draws from a photo they sent, whoever paints from words.
    editor = (
        OpenAIImages(openai_key, spec.get("model") or MODEL, spec.get("quality") or QUALITY) if openai_key else None
    )
    if service == RETRO:
        key = context.secret(RETRO_KEY)
        if not key:
            raise ValueError(f"it draws with Retro Diffusion, and there's no {RETRO_KEY} in .env")
        painter: RetroDiffusion | OpenAIImages = RetroDiffusion(key, spec.get("style") or RETRO_STYLE, TIMEOUT_S)
    elif editor:
        painter = editor
    else:
        raise ValueError(f"it draws with an image model: put {RETRO_KEY} (or {OPENAI_KEY}) in .env")
    fonts = tuple(text.fonts()) if spec.get("fonts") == "all" else spec.get("fonts") or FONTS
    fonts = [text.font_named(f) for f in fonts]  # a TextError is a ValueError, and says which there are
    return Display(name, painter, context.root, panel, editor, host, fonts)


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
