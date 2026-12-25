"""The Telegram bot's menu: the commands done by code at once, with no model in between, and their cards.

A card is a message with buttons: /ac is the AC with Cool, Heat and Off, /on and /off a button a device, /reminders
what's coming up, each with its Cancel, /fish the LED panel's fish tank with On, Feed, Off and its places, /mic the
microphone with Mute and Unmute. A tap does what its button says, and a plain message says what happened: the card
stays, and its buttons still work. Every change goes through the home tool (home.HomeTools.call), as from the chat's
person, with the same checks as one asked for in words. Nothing here unlocks anything, and a lock has no button.

A button names its device by a hash of its name, so one on an old card never works another device after the house's
list changes. telegram.py posts the cards and hands over the taps. /draw is the one that costs money: an image model
paints it. See docs/telegram.md#the-menu.
"""

import re
import time
import zlib
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import NamedTuple

from .events import person_key
from .home import DRAW, FEED_FISH, FISH_TANK, OFF, ON, PRESS, SET, WRITE, Device, HomeError, Request, spoken_name
from .mic_mute import DEVICE as MIC
from .reminders import CANCELLABLE, MESSAGE, TIMER, when
from .reminders import name as called

TAP = "menu:"  # what every button of the menu's sends back starts with
MODES = ("cool", "heat")  # the modes with a button of their own, where the device has them
# What a device may take to be told it's really on or off, with nothing sent (examples/my_house/ac.py).
IS_ON, IS_OFF = "is_on", "is_off"
TWICE_S = 3.0  # the same button of such a device's card this soon after is the same tap twice
LISTED = 12  # the most reminders a card lists

# The menu in Telegram's app, in its order. A home sees the ones it has something for (Menu.commands).
COMMANDS = {
    "ac": "The AC: cool, heat or off",
    "on": "Turn something on",
    "off": "Turn something off",
    "home": "Who's home, and how everything is",
    "reminders": "What's coming up, and cancel it",
    "say": "Say something aloud at home: /say dinner's ready",
    "panel": "Write on the panel: /panel dinner's ready, or /panel off",
    "fish": "The fish tank on the panel: on, feed or off",
    "draw": "Draw a picture: /draw a fox in the snow",
    "volume": "TARS's volume at home: /volume 40, up, down",
    "mic": "Mute or unmute TARS's microphone at home",
    "new": "Start a new conversation",
    "status": "How TARS is running, and what it's spent",
}
CARDS = ("/ac", "/on", "/off", "/reminders", "/panel", "/fish", "/mic", "/status")  # the ones answered here

NO_AC = "There's no AC here that I can work."
NOTHING_TO_SWITCH = "There's nothing here I can turn on or off."
NO_PANEL = "There's no panel here to write on."
PANEL_HOW = "Send /panel and a few words, like: /panel dinner's ready\n/panel off darkens it."
FISH_OFF = "fish_off"  # the fish tank card's Off
FISH = {"on": FISH_TANK, "feed": FEED_FISH, "off": FISH_OFF}  # its buttons, or a word after /fish
PLACES_CARD, PLACE = "places", "place="  # its button for the list of places, and what each of those sends
WHERE_TO = "Where should the fish tank be?"
TENDED = {FISH_TANK: "The fish tank's on.", FEED_FISH: "The fish are fed.", FISH_OFF: "The panel's dark."}
THE_TANK = "The fish tank"
NO_TANK = "There's no panel here for a fish tank."
NO_FISH = "The fish tank isn't on, so there's no one to feed. Turn it on first."
NO_DRAWING = "There's nothing here for me to draw on."
DRAW_HOW = "Send /draw and what to draw, like: /draw a fox in the snow"
NO_MIC = "I can't reach my microphone from here."
MUTED = "I'm muted: not listening at home."
LISTENING = "I'm listening at home."
NO_REMINDERS = "Reminders are off here."
NOTHING_SET = "Nothing's coming up."
NOT_YOURS = "That one's for whoever looks after me."
JUST_DID = "I only just did that, so I sent nothing."
GONE = "That's not here any more. Send the command again."


class Card(NamedTuple):
    text: str
    rows: list[list[tuple[str, str]]] = []  # noqa: RUF012 - never changed; rows of buttons, (label, what it sends back)


@dataclass
class Menu:
    """`home`: the chat's house (home.HomeTools), or None. `reminders`: reminders.Reminders; `skills`: skills.Skills,
    for the one-offs ("the AC on at 5:30"); None without. `status`: health.Health.report, for /status; only the
    people in `maintainers` get it. `clock` is for the tests."""

    home: object = None
    reminders: object = None
    skills: object = None
    status: Callable[[], dict] | None = None
    maintainers: Collection[str] = ()
    clock: Callable[[], float] = time.time
    _tapped: dict[str, tuple[str, float]] = field(default_factory=dict)  # a device's last button on its card, and when

    # What's here

    def commands(self, person: str, aloud: bool = True) -> list[dict]:
        """`person`'s menu, as Telegram takes it. `aloud`: this home has TARS's speaker and microphone."""
        shown = {
            "ac": bool(self._acs()),
            "on": bool(self._switches()),
            "off": bool(self._switches()),
            "home": self.home is not None,
            "reminders": self.reminders is not None,
            "say": aloud,
            "panel": self._panel() is not None,
            "fish": self._tank() is not None,
            "draw": self._easel() is not None,
            "volume": aloud,
            "mic": aloud,
            "new": True,
            "status": self._looks_after(person),
        }
        return [{"command": c, "description": text} for c, text in COMMANDS.items() if shown[c]]

    def _devices(self) -> list[Device]:
        return [d for d in self.home.devices.values() if d is not None] if self.home else []

    def _powered(self) -> list[Device]:
        """What turns on and off, but TARS's microphone (/mic) and a door's auto-lock, which is no appliance."""
        return [
            d
            for d in self._devices()
            if ({ON, OFF} <= set(d.actions) or (PRESS in d.actions and d.power_button()))
            and d.name != MIC
            and not d.name.endswith(" auto-lock")
        ]

    def _acs(self) -> list[Device]:
        return [d for d in self._powered() if d.takes_temperature and SET in d.actions]

    def _switches(self) -> list[Device]:
        return [d for d in self._powered() if d not in self._acs()]

    def _panel(self) -> Device | None:
        return next((d for d in self._devices() if WRITE in d.actions and OFF in d.actions), None)

    def _tank(self) -> Device | None:
        return next((d for d in self._devices() if FISH_TANK in d.actions), None)

    def _easel(self) -> Device | None:
        return next((d for d in self._devices() if DRAW in d.actions), None)

    def _looks_after(self, person: str) -> bool:
        return self.status is not None and person_key(person) in {person_key(m) for m in self.maintainers}

    # A command, and a tap

    def run(self, person: str, command: str, rest: str = "") -> list[Card]:
        """What to post for one of CARDS."""
        if command == "/ac":
            return [self._ac(d) for d in self._acs()] or [Card(NO_AC)]
        if command in ("/on", "/off"):
            return [self._switch(person, command[1:], rest)]
        if command == "/reminders":
            return [self._coming_up(person)]
        if command == "/panel":
            return [Card(self._write(person, rest))]
        if command == "/fish":
            return [self._fish(person, rest)]
        if command == "/mic":
            return [self._mic()]
        return [Card(self._how_it_runs() if self._looks_after(person) else NOT_YOURS)]

    def tap(self, person: str, data: str) -> str | Card:
        """Does what the button that sent `data` back says: what happened, for the chat, or another card."""
        what, _, about = data.removeprefix(TAP).partition(":")
        if what in ("reminder", "once"):
            return self._cancel(person, what, about)
        device = next((d for d in self._devices() if _key(d) == about), None)
        if device is None:
            return GONE
        if what in FISH.values() or what == PLACES_CARD or what.startswith(PLACE):
            if FISH_TANK not in device.actions:
                return GONE
            if what == PLACES_CARD:
                return self._places(device)
            if what.startswith(PLACE):
                return self._visit(person, device, what.removeprefix(PLACE))
            return self._tend(person, device, what)
        if device.name == MIC:
            if what not in (ON, OFF):
                return GONE
            said = self._call(person, device, what)
            return (MUTED if what == OFF else LISTENING) if said.startswith("done") else outcome(said)
        if device in self._acs():
            return self._tap_ac(person, device, what)
        if what not in (ON, OFF) or device not in self._switches():
            return GONE
        return f"{device.display}: {self._turn(person, device, what)}"

    def _call(self, person: str, device: Device, action: str, emit: Callable | None = None, **args) -> str:
        request = Request(speaker=person, by_chat=True, heard=str(args.get("goal") or ""), emit=emit)
        return self.home.call({"device": device.name, "action": action, **args}, request)

    def _turn(self, person: str, device: Device, action: str) -> str:
        """`device` turned on or off: what happened, for a person."""
        if action in device.actions:
            return outcome(self._call(person, device, action), action)
        said = self._call(person, device, PRESS, button=device.power_button())
        return "I pressed its power button, which turns it on or off." if said.startswith("sent") else outcome(said)

    # /ac

    def _ac(self, device: Device) -> Card:
        """The same buttons whatever TARS thinks the device is doing, or whether it can tell: it may have it wrong."""
        try:
            glance = device.glance() or ""
        except HomeError as e:
            glance = f"can't tell ({e})"
        try:
            modes = device.modes()
        except HomeError:
            modes = ()
        key = _key(device)
        row = [(m.title(), f"{TAP}{m}:{key}") for m in MODES if m in modes] or [("On", f"{TAP}on:{key}")]
        rows = [[*row, ("Off", f"{TAP}off:{key}")]]
        lines = [device.display, *(p[:1].upper() + p[1:] for p in glance.split(" · ") if p)]
        return Card("\n".join(lines), rows)

    def _tap_ac(self, person: str, device: Device, what: str) -> str:
        """Cool, Heat or Off. Whoever taps can see the AC, and TARS may not: asked for what TARS thinks it's doing
        already, it isn't, so that's put right (is_on, is_off) and its power sent. In another mode, an AC that's on
        only has its mode changed: "on" would send its power, a toggle, and turn it off."""
        if what not in (*MODES, ON, OFF):
            return GONE
        blind = {IS_ON, IS_OFF} <= set(device.actions)
        last, at = self._tapped.get(device.name, ("", 0.0))
        if blind and what == last and self.clock() - at < TWICE_S:
            return f"{device.display}: {JUST_DID}"
        try:
            on, mode = device.power(), device.mode()
        except HomeError:
            on, mode = None, ""
        if blind and (on is False if what == OFF else on and what in (mode, ON)):
            self._call(person, device, IS_ON if what == OFF else IS_OFF)
            on = not on
        if what in MODES:
            said = self._call(person, device, SET if on else ON, mode=what)
        else:
            said = self._call(person, device, what)
        self._tapped[device.name] = (what, self.clock())
        if said.startswith("done"):
            return f"{device.display}: it's {what if what in (ON, OFF) else f'on {what}'}."
        if said.startswith("sent"):  # which button, as the card doesn't show it
            return f"{device.display}: {what.title()} sent. I can't see whether it worked."
        return f"{device.display}: {outcome(said)}"

    # /on and /off

    def _switch(self, person: str, action: str, rest: str) -> Card:
        """/on and /off: the devices to pick from, or the one named after it turned on or off."""
        wanted = rest.casefold().strip(" .!").removeprefix("the ").strip()
        if not wanted:
            return self._pick(action)
        names = {d.name: {d.name.casefold(), spoken_name(d).casefold()} for d in self._powered()}
        exact = [d for d in self._powered() if wanted in names[d.name]]
        found = exact or [d for d in self._powered() if any(wanted in n for n in names[d.name])]
        if len(found) != 1:
            why = f"Which {rest}?" if found else f"I don't have {rest!r} to turn {action}."
            return self._pick(action, why)
        device = found[0]
        if action == ON and device in self._acs():
            return self._ac(device)  # in which mode?
        return Card(f"{device.display}: {self._turn(person, device, action)}")

    def _pick(self, action: str, happened: str = "") -> Card:
        buttons = [(d.display, f"{TAP}{action}:{_key(d)}") for d in self._switches()]
        if not buttons:
            return Card(happened or NOTHING_TO_SWITCH)
        ask = f"Turn {action} what?"
        return Card(f"{happened}\n\n{ask}" if happened else ask, _rows(buttons, 2))

    # /reminders

    def _coming_up(self, person: str) -> Card:
        if self.reminders is None:
            return Card(NO_REMINDERS)
        now = self.clock()
        found = [
            (r["next_at"] if r["next_at"] is not None else float("inf"), _what(r), f"reminder:{r['id']}")
            for r in self.reminders.active()
        ]
        found += [(s.once, s.name, f"once:{s.id}") for s in self._one_offs(person)]
        found.sort(key=lambda f: f[0])
        shown, more = found[:LISTED], len(found) - LISTED
        blocks = [
            f"{n}. {text}\n{when(at, now) if at != float('inf') else 'When they are back'}"
            for n, (at, text, _) in enumerate(shown, 1)
        ]
        blocks = (blocks or [NOTHING_SET]) + [f"And {more} more."] * (more > 0)
        buttons = [(f"Cancel {n}", f"{TAP}{data}") for n, (_, _, data) in enumerate(shown, 1)]
        return Card("\n\n".join(blocks), _rows(buttons, 3))

    def _one_offs(self, person: str) -> list:
        return [s for s in self.skills.visible(person) if s.once is not None] if self.skills else []

    def _cancel(self, person: str, what: str, about: str) -> str:
        """Cancels a reminder or a one-off by its number, if it's still coming up and theirs to see."""
        number, gone = int(about) if about.isdigit() else -1, "That one's not coming up any more."
        if what == "reminder":
            r = self.reminders.get(number) if self.reminders else None
            done = bool(r) and r["status"] in CANCELLABLE and self.reminders.cancel(number)
            return f"Cancelled: {_what(r)}" if done else gone
        skill = next((s for s in self._one_offs(person) if s.id == number), None)
        done = skill is not None and self.skills.delete(number)
        return f"Cancelled: {skill.name}" if done else gone

    # /panel, /fish, /draw and /mic

    def _write(self, person: str, rest: str) -> str:
        if (panel := self._panel()) is None:
            return NO_PANEL
        if not rest:
            return PANEL_HOW
        if rest.lower() == OFF:
            said = self._call(person, panel, OFF)
            return "The panel's dark." if said.startswith("done") else outcome(said)
        said = self._call(person, panel, WRITE, goal=rest)
        return "It's on the panel." if said.startswith("done") else outcome(said)

    def _fish(self, person: str, rest: str) -> Card:
        """The same buttons whether it's on or not: the card stays in the chat, and the tank comes and goes."""
        if (tank := self._tank()) is None:
            return Card(NO_TANK)
        said = rest.casefold().strip(" .!")
        if what := FISH.get(said):
            return Card(self._tend(person, tank, what))
        if said == PLACES_CARD:
            return self._places(tank)
        if said:
            return Card(self._visit(person, tank, said))
        key = _key(tank)
        tend = [(label.title(), f"{TAP}{what}:{key}") for label, what in FISH.items()]
        return Card(THE_TANK, [tend, [("Places", f"{TAP}{PLACES_CARD}:{key}")]])

    def _places(self, tank: Device) -> Card:
        from .display import PLACES

        key = _key(tank)
        return Card(WHERE_TO, _rows([(title, f"{TAP}{PLACE}{name}:{key}") for name, title in PLACES.items()], 2))

    def _visit(self, person: str, tank: Device, place: str) -> str:
        """The fish tank in one of its places, as a button has it or in someone's own words."""
        from .display import PLACES

        said = self._call(person, tank, FISH_TANK, goal=place)
        if not said.startswith("done"):
            return outcome(said)
        found = re.search(r"\((.+?), with ", said)  # where it understood, when it was in their words
        return f"{PLACES.get(found[1] if found else place, 'The fish tank')}: it's on the panel."

    def _tend(self, person: str, tank: Device, what: str) -> str:
        said = self._call(person, tank, OFF if what == FISH_OFF else what)
        if said.startswith("done"):
            return {FISH_TANK: "The fish tank's on.", FEED_FISH: "The fish are fed.", FISH_OFF: "The panel's dark."}[
                what
            ]
        return NO_FISH if what == FEED_FISH and "isn't on" in said else outcome(said)

    def draw(self, person: str, rest: str, emit: Callable[[object], None]) -> tuple[str, bool]:
        """/draw, which takes the image model some seconds, and money: what to say, and whether there's a picture.
        `emit` is handed it (a conversations.SentItem), to post."""
        if (easel := self._easel()) is None:
            return NO_DRAWING, False
        if not rest:
            return DRAW_HOW, False
        drawn: list = []
        said = self._call(person, easel, DRAW, emit=lambda item: (drawn.append(item), emit(item)), goal=rest)
        if not drawn:
            return outcome(said), False
        if said.startswith("not confirmed"):
            return "Here it is, but the panel didn't show it.", True
        return ("It's on the panel." if said.startswith("done") else "Here it is."), True

    def _mic(self) -> Card:
        """Both buttons, whichever it is now: the card stays in the chat, to turn it back over from."""
        device = next((d for d in self._devices() if d.name == MIC), None)
        if device is None:
            return Card(NO_MIC)
        try:
            muted = device.glance() == "muted"
        except HomeError as e:
            return Card(f"Couldn't: {e}")
        key = _key(device)
        return Card(MUTED if muted else LISTENING, [[("Mute", f"{TAP}off:{key}"), ("Unmute", f"{TAP}on:{key}")]])

    # /status

    def _how_it_runs(self) -> str:
        """health.py's report in a few lines: what isn't right, or that everything is, and the month's spend."""
        report = self.status()
        wrong = [f"{p['label']} isn't running." for p in report["processes"] if not p["running"]]
        wrong += [f"{s['name']}: {s['detail']}" for s in report["services"] if s["status"] != "ok"]
        wrong += [f"{b['name']}: {b['detail']}" for b in report["backup"] or [] if b["status"] != "ok"]
        wrong += [f"{b['room']}: TARS's speaker there isn't connected." for b in report["bodies"] if not b["connected"]]
        machine = report["machine"]
        wrong += ["The machine is hot."] * bool(machine["hot"]) + ["The disk is nearly full."] * machine["disk_low"]
        wrong += [f"The machine: {t}." for t in machine["throttled"] or []]
        blocks = ["\n".join(["Not right:", *wrong]) if wrong else "Everything's running."]
        if usage := report["usage"]:
            cap = f" of ${usage['cap']:,.2f}" if usage["cap"] else ""
            blocks.append(f"Spent this month: ${usage['cost']:,.2f}{cap}")
        return "\n\n".join(blocks)


def _key(device: Device) -> str:
    """A device in a button: short (Telegram takes 64 bytes), and its own whatever else the house has."""
    return f"{zlib.crc32(device.name.strip().lower().encode()):08x}"


def _rows(buttons: list[tuple[str, str]], wide: int) -> list[list[tuple[str, str]]]:
    return [buttons[i : i + wide] for i in range(0, len(buttons), wide)]


def _what(r: dict) -> str:
    """A reminder, for a person reading the list."""
    if r["kind"] == TIMER:
        text = f"{r['text']} timer" if r["text"] else "Timer"
    else:
        text = f"Message: {r['text']}" if r["kind"] == MESSAGE else r["text"]
    whose = f" (for {called(r['for_name'])})" if r["for_name"] else ""
    return text[:1].upper() + text[1:] + whose


def outcome(said: str, action: str = "") -> str:
    """What the home tool answered, for a person: it writes for the model."""
    kind, _, rest = said.partition(": ")
    if kind == "done":
        return f"it's {action}." if action in (ON, OFF) else "Done."
    if kind == "sent":
        return "Sent. I can't see whether it worked."
    if kind == "started":
        return "On its way."
    if kind == "nothing sent":
        return JUST_DID
    if kind == "not confirmed":
        return f"Not confirmed: {rest}."
    if kind in ("error", "refused"):
        return f"Couldn't: {rest}."
    return said[:1].upper() + said[1:]
