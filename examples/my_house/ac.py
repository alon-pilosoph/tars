"""An Electra AC with no Wi-Fi of its own, through the IR blaster: codes made exactly as its own remote makes them,
from a profile learned from that remote (ac_onboard.py), and TARS's own idea of whether the AC is on.

An AC remote sends its whole display with every press: mode, temperature, fan, swing. Some, like Electra's, also
send power as a toggle, a bit that means "switch over": the same press turns the AC on when it's off and off when it's
on, and a press without it changes the settings and leaves the power alone. IR goes one way, so TARS can't ask the AC
which it is: it keeps track of what it sent (voice_data/ac/state.json), and is told when that's wrong ("the AC is on").
Asked to turn it on or off when TARS thinks it already is, it sends the toggle anyway: whoever asks can see the AC,
and TARS can't. Not within RESEND_S of sending that same toggle itself, though: that's the same ask twice (said
again, or retried), and a second toggle would switch the AC straight back. "Turn on the AC on heat" is a turn-on
even when the model calls it a set (the words heard say so): a set leaves the power alone, so with TARS wrong about
the AC being on, it would stay off while TARS said it was done.

With a sensor that sees the AC's own light ([[home.devices]] state), it reads that instead, toggles only when it has
to, and checks the light changed. A toggle the AC missed is sent again, once: only when the sensor has reported again
since what it said FRESH_S after the toggle went out, and still shows the old state. A report before then may be a
slow sensor's from before the AC answered, and a second toggle on it would turn the AC straight back. After a second
toggle, only a change since it counts."""

import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from voice_assistant.files import atomic_write
from voice_assistant.hass import HomeAssistant
from voice_assistant.home import OFF, ON, SET, STATUS, Check, Device, HomeError

# Someone saying the AC is really on or off ("someone turned it on from the wall"): noted, nothing sent.
IS_ON, IS_OFF = "is_on", "is_off"
# The words heard ask for the AC to come on ("turn on the AC", "switch it on", "turn the AC on on heat"): a set for
# them is taken as on.
TURN_ON = re.compile(
    r"\b(?:turn|switch|put)\s+(?:on\b|(?:the\s+)?(?:ac|a\.c\.?|air\s*con\w*|air\s+conditioner|it)\s+on\b)",
    re.IGNORECASE,
)

MODES = ("cool", "heat", "fan", "dry", "auto")
FANS = ("low", "medium", "high", "auto")
POWER, MODE, TEMPERATURE, FAN, SWING = "power", "mode", "temperature", "fan", "swing"
PRESS, NO_PRESS = "press", "none"  # the power field's values: the power button pressed, or not
MANCHESTER, DISTANCE = "manchester", "distance"
# The AC's learned profile, and whether TARS thinks it's on: in this folder, under the project's root.
FOLDER, PROFILE, STATE = Path("voice_data/ac"), "profile.json", "state.json"
# How long the light sensor gets to show the AC came on (or went off) before the toggle is sent again, once.
SENSOR_WAIT_S = 6.0
SENSOR_POLL_S = 0.5
FRESH_S = 2.0  # a report later than this after the toggle went out could have seen it
RESEND_S = 60.0  # how long after TARS toggles the AC another ask the same way is taken as the same ask
MAX_PULSE_US = 65535  # a Tuya code is 16-bit microseconds
AC_RULES = (
    "The AC can't tell TARS whether it's on: TARS keeps track of what it sent. When the tool says what it sent rather "
    "than what the AC did, say it's sent, not that it's on. on and off switch its power: call them when asked to "
    "turn it on or off, even if TARS thinks it already is. on takes the same mode, temperature and fan as set, so "
    '"turn on the AC on heat" is on with mode heat, never set; set is only for changing an AC that\'s on. When '
    'someone says the AC is really on or off ("it didn\'t turn on", "someone turned it on from the wall"), tell the '
    "tool with is_on or is_off, which sends nothing, then do what they asked."
)


@dataclass
class Settings:
    mode: str = "cool"
    temperature: int = 24
    fan: str = "auto"
    swing: bool = False

    def said(self) -> str:
        swing = ", swing on" if self.swing else ""
        return f"{self.mode} {self.temperature}, fan {self.fan}{swing}"


class Profile:
    """How this AC's remote writes a code, as ac_onboard.py learned it: a frame of bits, where each setting is, the
    bits each value is written as, and the timing the bits are sent with."""

    def __init__(self, raw: dict):
        try:
            self.scheme: str = raw["scheme"]
            self.timing: dict = raw["timing"]
            self.repeats: int = int(raw.get("repeats", 1))
            self.template: str = raw["bits"]
            self.fields: dict[str, dict] = raw["fields"]
            self.checksum: dict | None = raw.get("checksum")
            self.checked: bool = bool(raw.get("checked", False))
            broken = [n for n, f in self.fields.items() if any(len(v) != len(f["at"]) for v in f["values"].values())]
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            raise ValueError(f"not an AC profile ({e!r}); run ac_onboard fit again") from None
        if self.scheme not in (MANCHESTER, DISTANCE) or set(self.template) - {"0", "1"}:
            raise ValueError("not an AC profile: unknown scheme or bits; run ac_onboard fit again")
        if broken:
            raise ValueError(f"the profile's {broken[0]} field is broken; run ac_onboard fit again")
        if POWER not in self.fields:
            raise ValueError("the profile has no power bit; the AC can be set, but not turned on or off")

    @classmethod
    def load(cls, path: Path) -> Profile:
        if not path.exists():
            raise ValueError(f"there's no AC profile at {path} yet: run python -m examples.my_house.ac_onboard")
        return cls(json.loads(path.read_text()))

    def values(self, field_name: str) -> list[str]:
        return list(self.fields.get(field_name, {}).get("values", {}))

    def temperatures(self) -> tuple[int, int] | None:
        temps = [int(t) for t in self.values(TEMPERATURE)]
        return (min(temps), max(temps)) if temps else None

    def bits(self, s: Settings, toggle: bool) -> str:
        """The frame for these settings: KeyError if the profile has no code for one of them."""
        bits = list(self.template)
        wanted = {
            POWER: PRESS if toggle else NO_PRESS,
            MODE: s.mode,
            TEMPERATURE: str(s.temperature),
            FAN: s.fan,
            SWING: "on" if s.swing else "off",
        }
        for name, f in self.fields.items():
            code = f["values"][wanted[name]]
            for at, bit in zip(f["at"], code, strict=True):
                bits[at] = bit
        frame = "".join(bits)
        return with_checksum(frame, self.checksum) if self.checksum else frame

    def pulses(self, s: Settings, toggle: bool) -> list[int]:
        return frame_pulses(self.bits(s, toggle), self.scheme, self.timing, self.repeats)


def with_checksum(frame: str, checksum: dict) -> str:
    """The frame with its last byte replaced by the sum of the others, as some remotes check them (kind "sum8"),
    each byte read in `order` ("lsb": first bit sent is the lowest)."""
    body = frame[:-8]
    lsb = checksum.get("order") == "lsb"
    total = sum(_byte(body[i : i + 8], lsb) for i in range(0, len(body), 8)) & 0xFF
    last = format(total, "08b")
    return body + (last[::-1] if lsb else last)


def _byte(bits: str, lsb: bool) -> int:
    return int(bits[::-1] if lsb else bits, 2)


def frame_pulses(bits: str, scheme: str, timing: dict, repeats: int) -> list[int]:
    """The marks and spaces, in microseconds, that send `bits` `repeats` times, starting and ending with a mark."""
    if scheme == MANCHESTER:
        return _manchester(bits, timing, repeats)
    out: list[int] = []
    for i in range(repeats):
        out += [timing["header"][0], timing["header"][1]]
        for bit in bits:
            out += [timing["mark"], timing["one" if bit == "1" else "zero"]]
        out.append(timing["trailer"])
        if i < repeats - 1:
            out.append(timing["gap"])
    return _checked(out)


def _manchester(bits: str, timing: dict, repeats: int) -> list[int]:
    """Each bit is two half-bits (`timing["one"]` for a 1, e.g. "01": a space, then a mark), each `unit` long; a run
    of the same level is one mark or space. Frames start with a header (`header` units of mark, then of space); with
    no gap they follow each other directly and only the last ends with the trailer mark, else each ends with it and
    the gap (microseconds) comes before the next."""
    one, unit, trailer, gap = timing["one"], timing["unit"], timing["trailer"], timing.get("gap", 0)
    head_mark, head_space = timing["header"]
    frame = "1" * head_mark + "0" * head_space + "".join(one if b == "1" else one[::-1] for b in bits)
    if not gap:
        return _checked([round(n * unit) for _, n in _runs(frame * repeats + "1" * trailer)])
    out: list[int] = []
    for i in range(repeats):
        out += [round(n * unit) for _, n in _runs(frame + "1" * trailer)]
        if i < repeats - 1:
            out.append(int(gap))
    return _checked(out)


def _runs(levels: str) -> list[tuple[str, int]]:
    runs: list[tuple[str, int]] = []
    for level in levels:
        if runs and runs[-1][0] == level:
            runs[-1] = (level, runs[-1][1] + 1)
        else:
            runs.append((level, 1))
    return runs


def _checked(pulses: list[int]) -> list[int]:
    if any(not 0 < p <= MAX_PULSE_US for p in pulses):
        raise ValueError("a mark or space is out of what the blaster can send")
    return pulses


@dataclass
class State:
    on: bool = False
    settings: Settings | None = None
    how: str = "sent"  # sent (TARS's own record), told (someone said), sensor (its light)
    at: float = 0.0  # when `on` was last sent or told (0: never)

    @classmethod
    def load(cls, path: Path) -> State:
        try:
            raw = json.loads(path.read_text())
            settings = Settings(**raw["settings"]) if raw.get("settings") else None
            return cls(bool(raw["on"]), settings, raw.get("how", "sent"), float(raw.get("at", 0)))
        except FileNotFoundError, KeyError, TypeError, ValueError:
            return cls()

    def save(self, path: Path) -> None:
        atomic_write(path, json.dumps({**asdict(self), "settings": asdict(self.settings) if self.settings else None}))


class AC(Device):
    """The home tool's AC: on, off and set send codes; is_on and is_off correct what TARS thinks, sending nothing."""

    actions = (STATUS, ON, OFF, SET, IS_ON, IS_OFF)
    takes_temperature = True

    def __init__(
        self,
        name: str,
        profile: Profile,
        send: Callable[[list[int]], None],
        state_path: Path,
        hass: HomeAssistant | None = None,
        sensor: str = "",
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        reachable: Callable[[], Check] | None = None,
    ):
        """`send(pulses)`: the blaster's. `hass` and `sensor`: Home Assistant, and a binary_sensor on the AC's own
        light, if there's one. `reachable()`: whether the blaster answers, for --check."""
        super().__init__(name)
        self._reachable = reachable
        self.profile, self._send, self._path = profile, send, state_path
        self._hass, self._sensor = hass, sensor if hass else ""
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()

    def status(self) -> str:
        state, seen = State.load(self._path), self._seen()
        settings = (state.settings or self._default()).said()
        if seen is not None:
            return f"{self.name}: {'on' if seen else 'off'} (its light says so), last set to {settings}"
        how = "someone said so" if state.how == "told" else "as far as TARS knows: it can't see the AC"
        return f"{self.name}: {'on' if state.on else 'off'} ({how}), last set to {settings}"

    def glance(self) -> str:
        """ "on · cool 24, fan auto", with "(as TARS last set it)" when nothing sees the AC."""
        state, seen = State.load(self._path), self._seen()
        on = state.on if seen is None else seen
        how = "" if seen is not None else " (as someone said)" if state.how == "told" else " (as TARS last set it)"
        if not on:
            return f"off{how}"
        return f"on · {(state.settings or self._default()).said()}{how}"

    def power(self) -> bool:
        """What its light says, else what TARS last sent or was told."""
        seen = self._seen()
        return State.load(self._path).on if seen is None else seen

    def modes(self) -> tuple[str, ...]:
        return tuple(self.profile.values(MODE))

    def mode(self) -> str:
        return (State.load(self._path).settings or self._default()).mode

    def what(self) -> str:
        temps = self.profile.temperatures()
        degrees = f", {temps[0]} to {temps[1]} degrees" if temps else ""
        modes = "/".join(self.profile.values(MODE))
        return f"the air conditioner: status, on, off, set (mode {modes}{degrees}, fan), is_on, is_off"

    def rules(self) -> str:
        return AC_RULES

    def check(self) -> list[Check]:
        temps = self.profile.temperatures()
        degrees = f", {temps[0]} to {temps[1]} degrees" if temps else ", no temperatures"
        found = f"profile: {', '.join(self.profile.values(MODE)) or 'one mode'}{degrees}"
        checks = [self._reachable()] if self._reachable else []
        if not self.profile.checked:
            try_it = "uv run python -m examples.my_house.ac_onboard try"
            return [*checks, Check("warn", f"{found}, never tried on the AC", try_it)]
        return [*checks, Check("ok", found)]

    def call(self, action: str, args: dict, request=None) -> str:
        with self._lock:
            state = State.load(self._path)
            if action in (IS_ON, IS_OFF):
                state.on, state.how, state.at = action == IS_ON, "told", self._clock()
                state.save(self._path)
                return f"noted: the AC is {'on' if state.on else 'off'}; nothing was sent"
            if action == SET and request is not None and TURN_ON.search(request.heard or ""):
                action = ON
            settings, problem = self._settings(state, args)
            if problem:
                return f"error: {problem}"
            seen = self._seen()
            on_now = state.on if seen is None else seen
            if action == SET and not on_now:
                return "error: the AC is off as far as TARS knows; to turn it on with these settings, use on"
            word, other = ("on", "off") if action == ON else ("off", "on")
            toggle = action in (ON, OFF) and (action == ON) != on_now
            overruled = action in (ON, OFF) and not toggle and seen is None  # asked anyway: they can see it, TARS can't
            ago = self._clock() - state.at
            same_ask = overruled and state.how == "sent" and state.at > 0 and ago < RESEND_S
            toggle = toggle or (overruled and not same_ask)
            again = (
                f"TARS turned the AC {word} {ago:.0f} seconds ago, and another press of its power would turn it "
                f"{other}; if it isn't {word}, tell the tool with is_{other}, then {word}"
            )
            if action == OFF and not toggle:
                return f"nothing sent: {again}" if same_ask else "already off, its light says so, so nothing was sent"
            try:
                pulses = self.profile.pulses(settings, toggle)
            except KeyError as e:
                return f"error: the remote was never recorded sending {e.args[0]!r}, so there's no code for it"
            self._send(pulses)
            state.settings = settings
            if toggle:
                state.on, state.how, state.at = action == ON, "sent", self._clock()
            state.save(self._path)
            if not toggle:
                if same_ask:
                    return f"sent: {settings.said()}, without touching its power: {again}"
                seen = "its light says" if self._sensor else "TARS thinks"
                return f"sent: {settings.said()}; {seen} the AC was already on, so its power wasn't touched"
            if self._sensor:
                return self._confirm(state, settings, action == ON)
            set_to = f", set to {settings.said()}" if action == ON else ""
            if overruled:
                return (
                    f"sent: turn {word}{set_to}, though TARS had the AC as {word} already; its power switches either "
                    f"way, so if it came {other} instead, someone should say so"
                )
            return f"sent: turn {word}{set_to}; TARS can't see the AC, so if it didn't, someone should say so"

    def _confirm(self, state: State, settings: Settings, want_on: bool) -> str:
        """With a light sensor: waits for the light to show the toggle, and sends it again once if the AC missed it
        (the module's docstring says when)."""
        word, old = ("on", "off") if want_on else ("off", "on")
        found, early = self._watch(want_on)
        if _light(found) is want_on:
            return self._noted(state, want_on, f"done: the AC is {word}, its light says so")
        if _light(found) is None:
            return "not confirmed: sent it, but the AC's light sensor didn't answer"
        self._noted(state, not want_on)
        if not _after(_reported(found), _reported(early)):
            return (
                f"not confirmed: sent it, but the AC's light sensor hasn't reported since, so TARS can't tell if it's "
                f"{word}; if it isn't, someone should say so"
            )
        try:
            self._send(self.profile.pulses(settings, True))
        except HomeError as e:
            return f"not confirmed: sent it, and the AC's light still says {old}; sending it again failed ({e})"
        found, _ = self._watch(want_on, changed_after=_reported(found))
        if _light(found) is want_on:
            return self._noted(state, want_on, f"done: the AC is {word} (on the second try), its light says so")
        return f"not confirmed: sent it twice, and the AC's light still says {old}"

    def _watch(self, want_on: bool, changed_after: datetime | None = None) -> tuple[dict | None, dict | None]:
        """Reads the light sensor until it shows `want_on` (changed after `changed_after`, if that's given), for
        SENSOR_WAIT_S: (the last reading, the last before FRESH_S had passed), each None if it didn't answer."""
        start = self._clock()
        early = None
        while True:
            found = self._reading()
            if self._clock() - start < FRESH_S:
                early = found
            if _light(found) is want_on and (changed_after is None or _after(_changed(found), changed_after)):
                return found, early
            if self._clock() - start >= SENSOR_WAIT_S:
                return found, early
            self._sleep(SENSOR_POLL_S)

    def _noted(self, state: State, on: bool, said: str = "") -> str:
        """What the light says, kept as what TARS knows of the AC."""
        state.on, state.how = on, "sensor"
        state.save(self._path)
        return said

    def _seen(self) -> bool | None:
        """What the AC's light says (on or off), or None without a sensor, or one that doesn't answer."""
        return _light(self._reading())

    def _reading(self) -> dict | None:
        """The light sensor's state, as Home Assistant has it, or None without a sensor, or one that doesn't answer."""
        if not self._sensor:
            return None
        try:
            return self._hass.state(self._sensor)
        except HomeError:
            return None

    def _default(self) -> Settings:
        p = self.profile
        mode = "cool" if "cool" in p.values(MODE) else (p.values(MODE) or ["cool"])[0]
        fan = "auto" if "auto" in p.values(FAN) else (p.values(FAN) or ["auto"])[0]
        temps = p.temperatures()
        temperature = 24 if not temps or temps[0] <= 24 <= temps[1] else temps[0]
        return Settings(mode, temperature, fan)

    def _settings(self, state: State, args: dict) -> tuple[Settings, str]:
        """The settings to send: the last ones, with what was asked changed; or (_, what's wrong)."""
        s = Settings(**asdict(state.settings or self._default()))
        p = self.profile
        mode, fan, temperature = args.get("mode"), args.get("fan"), args.get("temperature")
        if mode is not None:
            mode = str(mode).strip().lower()
            if mode not in p.values(MODE):
                return s, f"this AC's codes have modes {', '.join(p.values(MODE))}, not {mode!r}"
            s.mode = mode
        if fan is not None:
            fan = {"med": "medium", "mid": "medium"}.get(str(fan).strip().lower(), str(fan).strip().lower())
            if fan not in p.values(FAN):
                return s, f"this AC's codes have fan speeds {', '.join(p.values(FAN))}, not {fan!r}"
            s.fan = fan
        if temperature is not None:
            temps = p.temperatures()
            try:
                t = round(float(temperature))
            except TypeError, ValueError:
                return s, "temperature must be a number of degrees"
            if not temps or not temps[0] <= t <= temps[1]:
                low, high = temps or (0, 0)
                return s, f"this AC goes from {low} to {high} degrees"
            s.temperature = t
        if SWING not in p.fields:
            s.swing = False
        return s, ""


def _light(found: dict | None) -> bool | None:
    """On or off, as the light sensor's reading says; None when it says neither."""
    return {"on": True, "off": False}.get((found or {}).get("state"))


def _time(found: dict | None, *keys: str) -> datetime | None:
    """The first of `keys` the reading has, as a time; None if it has none of them."""
    for key in keys:
        try:
            return datetime.fromisoformat((found or {})[key])
        except KeyError, TypeError, ValueError:
            continue
    return None


def _reported(found: dict | None) -> datetime | None:
    """When the sensor last reported, changed or not: Home Assistant's last_reported, or last_updated before 2024.3."""
    return _time(found, "last_reported", "last_updated")


def _changed(found: dict | None) -> datetime | None:
    """When what the sensor says last changed."""
    return _time(found, "last_changed")


def _after(at: datetime | None, mark: datetime | None) -> bool:
    return at is not None and mark is not None and at > mark
