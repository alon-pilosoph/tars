"""An Android TV box (a Fire TV Stick, a Chromecast with Google TV, a Shield) over ADB on the home network: TARS
presses its buttons, opens apps, reads what's on screen (the app in front, what's playing, the text the app shows)
and takes screenshots. With HDMI-CEC, waking the box wakes the TV, so "turn on the TV" can go through here.

Anything that takes several steps ("play Toy Story on Stremio") goes to TvAgent: a model that works the TV the way a
person would, looking after every step and checking the result, in the background. TARS answers "On it." at once and
says how it went when it's done, so the conversation never waits on a search screen.

ADB has to be on (on a Fire TV: Settings > My Fire TV > Developer Options > ADB debugging), and TARS's key allowed once
on the TV ("Allow USB debugging?", with "Always allow" ticked): ask TARS to pair the TV, or run
python -m voice_assistant.androidtv pair."""

import base64
import contextlib
import json
import re
import shlex
import threading
import time
from collections.abc import Callable
from pathlib import Path
from xml.etree import ElementTree

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring

from .found import FOUND_FILE, Seen, find_by_mac, mac_of, reachable
from .home import (
    DO,
    OFF,
    ON,
    OPEN,
    PAIR,
    PLAY,
    PRESS,
    STATUS,
    Check,
    Context,
    Device,
    HomeError,
    Request,
    button,
    cause,
    presses,
)

# The remote's buttons, as Android's key codes.
KEYS = {
    "up": "KEYCODE_DPAD_UP",
    "down": "KEYCODE_DPAD_DOWN",
    "left": "KEYCODE_DPAD_LEFT",
    "right": "KEYCODE_DPAD_RIGHT",
    "select": "KEYCODE_DPAD_CENTER",
    "enter": "KEYCODE_ENTER",  # not on the remote: what submits a search typed with type_text
    "back": "KEYCODE_BACK",
    "home": "KEYCODE_HOME",
    "menu": "KEYCODE_MENU",
    "play_pause": "KEYCODE_MEDIA_PLAY_PAUSE",
    "play": "KEYCODE_MEDIA_PLAY",
    "pause": "KEYCODE_MEDIA_PAUSE",
    "rewind": "KEYCODE_MEDIA_REWIND",
    "fast_forward": "KEYCODE_MEDIA_FAST_FORWARD",
    "next": "KEYCODE_MEDIA_NEXT",
    "previous": "KEYCODE_MEDIA_PREVIOUS",
}
# Apps by what people call them, as Fire TV and Google TV package them; anything else is found among the packages
# installed.
APPS = {
    "stremio": "com.stremio.one",
    "netflix": "com.netflix.ninja",
    "youtube": "com.amazon.firetv.youtube",
    "youtube on google tv": "com.google.android.youtube.tv",
    "prime video": "com.amazon.avod",
    "disney+": "com.disney.disneyplus",
    "disney plus": "com.disney.disneyplus",
    "spotify": "com.spotify.tv.android",
    "plex": "com.plexapp.android",
    "kodi": "org.xbmc.kodi",
    "apple tv": "com.apple.atve.amazon.appletv",
    "max": "com.wbd.stream",
    "hbo max": "com.hbo.hbonow",
}
# What an app is called, for a person (/home) and in the status the model reads: a small model doesn't reliably know an
# app by its package. Any other is its package.
LABELS = {
    "com.stremio.one": "Stremio",
    "com.netflix.ninja": "Netflix",
    "com.amazon.firetv.youtube": "YouTube",
    "com.google.android.youtube.tv": "YouTube",
    "com.amazon.avod": "Prime Video",
    "com.disney.disneyplus": "Disney+",
    "com.spotify.tv.android": "Spotify",
    "com.plexapp.android": "Plex",
    "org.xbmc.kodi": "Kodi",
    "com.apple.atve.amazon.appletv": "Apple TV",
    "com.wbd.stream": "Max",
    "com.hbo.hbonow": "HBO Max",
    "com.amazon.tv.launcher": "the home screen",
    "com.amazon.firebat": "the home screen",
}
PLAYBACK = {"0": "nothing", "1": "stopped", "2": "paused", "3": "playing", "6": "buffering", "7": "error"}
UNDER_WAY = ("playing", "paused", "buffering")
SETTLE_S = 4.0  # how long waking or sleeping gets to show on the box
# Opening an app: it gets OPEN_WAIT_S to come to the front, and must still be there STAY_S later, since some (Stremio)
# now and then crash a moment after starting, the first time after the box boots. Then it's opened again, at most
# OPEN_TRIES times.
OPEN_WAIT_S, STAY_S, OPEN_TRIES = 8.0, 3.0, 3
POLL_S = 0.5
AGENT_STEPS = 30
TASK_TIMEOUT_S = 150.0  # all of a task's steps together
SLOW_S = 40.0  # a task still going after this is said to be, once: silence sounds like it was never heard
STEP_TIMEOUT_S = 40.0  # one step: the model's answer, a screenshot to read
# How long a new task, or someone's own command, waits for the step the agent is on to end (a model's answer can't be
# cut short: it's thrown away when it comes).
STOP_WAIT_S = 5.0
# How hard the model thinks at each step: medium, as every everyday call to it does (the owner's choice, 2026-11-19;
# high only for the hardest work); "low" made each step quicker, the model's default thought for seconds a step.
AGENT_EFFORT = "medium"
UI_DUMP = "/sdcard/tars_ui.xml"
KEY_FILE = "voice_data/androidtv/adbkey"  # TARS's ADB key: the box asks once whether to trust it
CONNECT_TIMEOUT_S = 3.0  # also how long a command may go without a word from the box, unless it says otherwise
# Reading the screen, or an app starting, says nothing until it's done: while video plays a read takes 10 s or more,
# to say it couldn't; an app's first start on a Fire TV Stick, 17 s.
SLOW_READ_S = 20.0
# A connection unused this long may have gone (the box slept, or moved): it's checked before a press goes over it.
IDLE_S = 30.0


PAIR_AGAIN = (
    "The TV no longer accepts my key, so I can't work it: it may have been reset, or restarted and forgotten me. To "
    'let me in again, stand in front of it with it on, tell me "pair the TV", here or aloud, and when it asks, tick '
    '"Always allow" and choose OK.'
)
PAIR_WAIT_S = 60.0  # how long the box's question waits for someone to answer it


NOT_PAIRED = "the TV no longer accepts TARS's key: it has to be paired again"


class NotPaired(HomeError):
    """The box answers, but doesn't accept TARS's key."""


def _dont_ask(_adb) -> None:
    """Called by the ADB library just before it has the box ask "Allow USB debugging?". Only pairing asks: the box
    keeps every question it's sent and shows them one after another, so asking at each look would bury the TV."""
    raise NotPaired(NOT_PAIRED)


class AndroidTV:
    """One ADB connection, made when first needed and again after it drops. Every call is short, and a box that
    doesn't answer is a HomeError."""

    def __init__(
        self,
        address: str,
        key_path: Path,
        auth_timeout_s: float = 3.0,
        seen: Seen | None = None,
        clock: Callable[[], float] = time.monotonic,
        pairing: bool = False,
        tell: Callable[[str], None] | None = None,
    ):
        """`seen`: where the box was last found, and its hardware address, so that a box the router gave another
        address is found again (found.py); None: only ever at `address`. `pairing`: whether the box may ask the person
        in front of it to accept TARS's key. `tell`: tells the maintainers, once, that it has to be paired again."""
        host, _, port = address.partition(":")
        self._key = f"androidtv:{address}"  # the address in config.toml names the box, wherever it is now
        self._seen = seen
        self._host, self._port = (seen.get(self._key).get("address") if seen else None) or host, int(port or 5555)
        self._key_path, self._auth_timeout_s = key_path, auth_timeout_s
        self._pairing, self._tell, self._told = pairing, tell, False
        self._address, self._asked = address, False  # `_asked`: pairing, the box put its question on the screen
        self._adb = None
        self._lock = threading.RLock()
        self._clock, self._used = clock, 0.0

    def _locate(self) -> None:
        """If the box doesn't answer where it was, looks for its hardware address on the home network."""
        mac = self._seen.get(self._key).get("mac") if self._seen else None
        if not mac or reachable(self._host, self._port, CONNECT_TIMEOUT_S):
            return
        found = find_by_mac(mac, self._port, near=self._host)
        if found and found != self._host:
            print(f"(tv: the box moved from {self._host} to {found}: the router gave it a new address)", flush=True)
            self._host = found

    def _remember(self) -> None:
        if self._seen is not None:
            known = self._seen.get(self._key)
            mac = mac_of(self._host) or known.get("mac")
            if known != {**known, "address": self._host, "mac": mac}:
                self._seen.put(self._key, address=self._host, mac=mac or "")
            if known.get("refused") == "told":
                self._seen.put(self._key, refused="no")
        self._told = False

    def _refused(self) -> None:
        """Tells the maintainers it has to be paired again: once, over restarts too, until it accepts TARS again."""
        if self._tell is None or self._told or (self._seen and self._seen.get(self._key).get("refused") == "told"):
            return
        self._told = True
        try:
            self._tell(PAIR_AGAIN)
        except Exception as e:  # noqa: BLE001 - whatever was asked of the TV still gets its answer
            print(f"(tv: couldn't tell the maintainers to pair it again: {e!r})")
            return
        if self._seen is not None:
            self._seen.put(self._key, refused="told")

    def _device(self):
        if self._adb is not None:
            return self._adb
        from adb_shell.adb_device import AdbDeviceTcp
        from adb_shell.auth.keygen import keygen
        from adb_shell.auth.sign_pythonrsa import PythonRSASigner

        if not self._key_path.exists():
            self._key_path.parent.mkdir(parents=True, exist_ok=True)
            keygen(str(self._key_path))
        signer = PythonRSASigner(Path(f"{self._key_path}.pub").read_text(), self._key_path.read_text())
        self._locate()
        # Short: a box that's unplugged or off the Wi-Fi is said to be, rather than leaving a voice turn waiting.
        adb = AdbDeviceTcp(self._host, self._port, default_transport_timeout_s=CONNECT_TIMEOUT_S)
        try:
            asking = self._asks if self._pairing else _dont_ask
            adb.connect(rsa_keys=[signer], auth_timeout_s=self._auth_timeout_s, auth_callback=asking)
        except NotPaired:
            adb.close()
            self._refused()
            raise
        except Exception as e:
            adb.close()
            if self._asked:
                raise NotPaired("nobody accepted it on the TV in time") from e
            raise HomeError("the TV isn't answering") from e  # may be said aloud: the details are for the log (cause)
        self._adb = adb
        self._remember()
        return adb

    def _asks(self, _adb) -> None:
        self._asked = True

    def pair(self) -> bool:
        """Has the box ask, once, whoever's in front of it to accept TARS's key, and waits PAIR_WAIT_S for them: True
        once they have, False if it accepted the key already. A HomeError if nobody did, or it doesn't answer. Over a
        connection of its own, so nothing else asked of the box waits meanwhile."""
        box = AndroidTV(self._address, self._key_path, PAIR_WAIT_S, self._seen, pairing=True)
        try:
            box._device()
            return box._asked
        finally:
            box.close()

    def _run(
        self,
        command: str,
        decode: bool = True,
        timeout_s: float = 10.0,
        repeatable: bool = False,
        quiet_s: float = CONNECT_TIMEOUT_S,
    ):
        """`quiet_s`: how long the box may say nothing before the connection counts as gone. `repeatable`: running
        it twice does no harm (a read, waking the box), so it's tried again on a new connection whatever went wrong.
        Anything else (a press, typing) is tried again only after a connection error, which usually means it never
        went out: after a timeout the box may have done it, and twice would press twice. So a connection left idle is
        checked first, where trying again is safe. A connection that couldn't be made is always tried once more:
        nothing was sent on it."""
        with self._lock:
            if not repeatable and self._adb is not None and self._clock() - self._used > IDLE_S:
                self._run("echo", repeatable=True)
            for attempt in (1, 2):
                try:
                    device = self._device()
                except NotPaired:
                    raise  # a second try would be turned down too
                except HomeError:
                    if attempt == 2:
                        raise
                    continue  # nothing went out; a box just waking from sleep often answers the second time
                try:
                    out = device.shell(
                        command,
                        transport_timeout_s=quiet_s,
                        read_timeout_s=timeout_s,
                        timeout_s=timeout_s,
                        decode=decode,
                    )
                    self._used = self._clock()
                    return out
                except HomeError:
                    raise
                except Exception as e:
                    self.close()
                    if attempt == 2:
                        raise HomeError("the TV stopped answering") from e
                    if not (repeatable or isinstance(e, ConnectionError)):
                        why = "the TV didn't answer in time; it may have done it all the same"
                        raise HomeError(why) from e
        raise AssertionError("unreachable")

    def shell(
        self, command: str, timeout_s: float = 10.0, repeatable: bool = False, quiet_s: float = CONNECT_TIMEOUT_S
    ) -> str:
        return self._run(command, timeout_s=timeout_s, repeatable=repeatable, quiet_s=quiet_s) or ""

    def close(self) -> None:
        with self._lock:
            if self._adb is not None:
                with contextlib.suppress(Exception):  # closing one that's gone is as good as closing it
                    self._adb.close()
            self._adb = None

    # What it's doing.

    def awake(self) -> bool:
        return "mWakefulness=Awake" in self.shell("dumpsys power | grep mWakefulness=", repeatable=True)

    def app(self) -> str:
        """The package in front ("com.stremio.one"), or ""."""
        # Not "dumpsys window windows": on Fire OS 8 (Android 11) that prints nothing.
        out = self.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'", repeatable=True)
        found = re.search(r"\s([\w.]+)/[\w.$]+", out)
        return found.group(1) if found else ""

    def media(self) -> list[tuple[str, str, str]]:
        """What the media sessions say: (package, playing/paused/..., title), the active ones first."""
        out = self.shell("dumpsys media_session", repeatable=True)
        sessions = []
        for block in re.split(r"(?=^\s*package=)", out, flags=re.MULTILINE):  # each session's lines start there
            package = re.search(r"package=([\w.]+)", block)
            state = re.search(r"state=PlaybackState \{state=(\d+)", block)
            if not (package and state):
                continue
            title = re.search(r"description=([^,\n]+)", block)
            active = "active=true" in block
            words = title.group(1).strip() if title else ""
            entry = (package.group(1), PLAYBACK.get(state.group(1), "unknown"), "" if words == "null" else words)
            sessions.insert(0 if active else len(sessions), entry)
        return sessions

    def playing(self) -> str:
        """One line on what's playing, if anything is."""
        for package, state, title in self.media():
            if state in UNDER_WAY:
                return f"{state}: {title or 'something'} ({package})"
        return "nothing playing"

    def ui(self) -> str:
        """The text on screen, as the app describes it to accessibility tools: one line per element, the focused one
        marked. Empty if the app doesn't say (games, some video players): then only a screenshot shows it."""
        dump = f"uiautomator dump {UI_DUMP} >/dev/null 2>&1; cat {UI_DUMP}; rm -f {UI_DUMP}"
        out = self.shell(dump, timeout_s=SLOW_READ_S, repeatable=True, quiet_s=SLOW_READ_S)
        start = out.find("<?xml")
        if start < 0:
            return ""
        try:
            root = fromstring(out[start:])  # defused: whatever the app puts on screen ends up in it
        except ElementTree.ParseError, DefusedXmlException:
            return ""
        lines = []
        for node in root.iter("node"):
            words = (node.get("text") or "").strip() or (node.get("content-desc") or "").strip()
            focused = node.get("focused") == "true"
            if words or focused:
                lines.append(f"{'[focused] ' if focused else ''}{words or '(no text)'} @{node.get('bounds', '')}")
        return "\n".join(dict.fromkeys(lines))[:6000]

    def screenshot(self) -> bytes:
        png = self._run("screencap -p", decode=False, timeout_s=SLOW_READ_S, repeatable=True, quiet_s=SLOW_READ_S)
        if not png or not png.startswith(b"\x89PNG"):
            raise HomeError("the TV box didn't give a screenshot")
        return png

    def packages(self) -> list[str]:
        out = self.shell("pm list packages", repeatable=True)
        return sorted(line.removeprefix("package:").strip() for line in out.splitlines() if line.startswith("package:"))

    # Doing things.

    def wake(self) -> None:
        self.shell("input keyevent KEYCODE_WAKEUP", repeatable=True)

    def sleep(self) -> None:
        self.shell("input keyevent KEYCODE_SLEEP", repeatable=True)

    def press(self, key: str, times: int = 1) -> None:
        """One `input` for all the presses: each starts Android's input tool, about a second on a Fire TV."""
        self.shell("input keyevent " + " ".join([KEYS[key]] * times))

    def type(self, text: str) -> None:
        """Types into whatever has focus, in place of what's there. `input text` takes no spaces: they go as %s."""
        typed = shlex.quote(text.replace(" ", "%s"))
        self.shell(f"input keyevent KEYCODE_MOVE_END {' '.join(['KEYCODE_DEL'] * CLEAR_CHARS)}; input text {typed}")

    def open(self, package: str) -> None:
        """Brings it to the front: opening one already open does nothing more, so it's repeatable."""
        # --pct-syskeys 0: without it, monkey gives up on a box with no system keys, and opens nothing.
        launch = f"monkey --pct-syskeys 0 -p {shlex.quote(package)} -c android.intent.category.LAUNCHER 1"
        self.shell(launch, repeatable=True)

    def open_link(
        self, uri: str, package: str, component: str = "", flags: str = "", extras: dict | None = None
    ) -> None:
        """Opens `uri` in `package` (Android's VIEW intent), returning once the app is up. Each part is quoted for the
        box's shell, so a link can't run anything of its own there."""
        q = shlex.quote
        parts = ["am start -W -a android.intent.action.VIEW", f"-d {q(uri)}"]
        parts += [f"-f {q(flags)}"] * bool(flags) + [f"-e {q(k)} {q(str(v))}" for k, v in (extras or {}).items()]
        started = " ".join([*parts, f"-n {q(component)}" if component else q(package)])
        self.shell(started, timeout_s=SLOW_READ_S, repeatable=True, quiet_s=SLOW_READ_S)  # -W: quiet till it's up

    def force_stop(self, package: str) -> None:
        self.shell(f"am force-stop {shlex.quote(package)}", repeatable=True)

    def find_app(self, name: str) -> str | None:
        """The package for an app's name, among those installed: the known one, the package itself, or the shortest
        package that mentions it (an app may be packaged differently on each kind of box)."""
        wanted = name.strip().lower()
        installed = self.packages()
        if APPS.get(wanted) in installed:
            return APPS[wanted]
        if wanted in installed:
            return wanted
        squeezed = re.sub(r"[^a-z0-9]", "", wanted)
        matches = [p for p in installed if squeezed and squeezed in p.replace(".", "")]
        return min(matches, key=len) if matches else None


def open_app(
    box: AndroidTV,
    package: str,
    sleep: Callable[[float], None] = time.sleep,
    stopped: threading.Event | None = None,
) -> tuple[bool, int, str]:
    """Opens `package` and checks it stayed open: (it did, the tries it took, the package in front at the end). An app
    that never came up, or crashed a moment after, is stopped and opened again, up to OPEN_TRIES times. `stopped`:
    the agent was stopped, so this returns at once, touching nothing more: someone else is working the TV now."""
    front = ""
    for attempt in range(1, OPEN_TRIES + 1):
        if stopped and stopped.is_set():
            return False, attempt, front
        if not box.awake():
            box.wake()
            sleep(2.0)
        box.open(package)
        came = wait_for(lambda: box.app() == package, OPEN_WAIT_S, sleep, stopped)
        stayed = came and not wait_for(lambda: box.app() != package, STAY_S, sleep, stopped)
        front = box.app()
        if stayed:
            return True, attempt, front
        if stopped and stopped.is_set():
            return False, attempt, front
        print(f"(tv: {package} {'closed again' if came else 'never came up'}; try {attempt} of {OPEN_TRIES})")
        box.force_stop(package)
        sleep(1.0)
    return False, OPEN_TRIES, front


def wait_for(
    happened: Callable[[], bool],
    seconds: float,
    sleep: Callable[[float], None],
    stopped: threading.Event | None = None,
) -> bool:
    """Whether `happened` comes true within `seconds`, looked at every POLL_S; False at once if `stopped` is set."""
    for _ in range(int(seconds / POLL_S) + 1):
        if stopped and stopped.is_set():
            return False
        if happened():
            return True
        sleep(POLL_S)
    return False


def pause(seconds: float, sleep: Callable[[float], None], stopped: threading.Event | None = None) -> None:
    """Waits `seconds`, a POLL_S at a time, ending early if `stopped` is set."""
    wait_for(lambda: False, seconds, sleep, stopped)


def screen(box: AndroidTV) -> str:
    """What's on screen, as text: the app in front, what's playing, and what the app shows."""
    if not box.awake():
        return "asleep: the screen is off"
    app, playing, ui = box.app(), box.playing(), box.ui()
    return f"app: {app or 'none'}\n{playing}\non screen:\n{ui or '(no text: take a screenshot)'}"


CLEAR_CHARS = 40  # what typing deletes first: longer than any search left in a box

AGENT_RULES = """You work an Android TV box for someone in the house, the way a person with its remote would, to do \
what they asked: {goal}

You have its remote's buttons, typing into whatever has focus, opening apps, and two ways to see the screen: look (the \
app in front, what's playing, and the text the app shows, the focused element marked) and screenshot. Pressing, typing \
and opening an app each answer with the screen as it is after: check it did what you meant before the next step; look \
again only after waiting, and when the screen shows no text, take a screenshot. If the app closes \
or you're back on the TV's home screen without meaning to be, open the app again. Move the focus with \
the arrows and choose with select; back goes back. TV apps often take a few seconds to load: wait, then look again.

To play something: open the app, find it, choose the right title (the best known one, unless they said which), and \
start it. If it's already on screen (in Continue Watching, say), choose it there. Otherwise search: type_text into the \
search box, then press enter to search (select on the on-screen keyboard types a letter), and look for the results. \
It's playing only when look says playing, or a screenshot shows the video itself.

Finish with done: success true only when what they asked for is on screen, and in say, one short spoken line for them \
("Toy Story is playing."); if it can't be done, success false and why, in one line ("Stremio found no streams for Toy \
Story."). If it's not clear which they meant (two films of that name), stop and ask in say."""

AGENT_TOOLS = [
    {"type": "function", "name": "look", "description": "What's on screen, as text.", "strict": True,
     "parameters": {"type": "object", "additionalProperties": False, "required": [], "properties": {}}},
    {"type": "function", "name": "screenshot", "description": "A picture of the screen.", "strict": True,
     "parameters": {"type": "object", "additionalProperties": False, "required": [], "properties": {}}},
    {"type": "function", "name": "press", "description": "Press a button on the remote, once or more.", "strict": True,
     "parameters": {"type": "object", "additionalProperties": False, "required": ["button", "times"],
                    "properties": {"button": {"type": "string", "enum": list(KEYS)}, "times": {"type": "integer"}}}},
    {"type": "function", "name": "type_text", "description": "Type into the focused search box; then enter searches.",
     "strict": True,
     "parameters": {"type": "object", "additionalProperties": False, "required": ["text"],
                    "properties": {"text": {"type": "string"}}}},
    {"type": "function", "name": "open_app", "description": "Open an app by its name.", "strict": True,
     "parameters": {"type": "object", "additionalProperties": False, "required": ["app"],
                    "properties": {"app": {"type": "string"}}}},
    {"type": "function", "name": "wait", "description": "Wait for the screen to load.", "strict": True,
     "parameters": {"type": "object", "additionalProperties": False, "required": ["seconds"],
                    "properties": {"seconds": {"type": "number"}}}},
    {"type": "function", "name": "done", "description": "Finish, saying how it went.", "strict": True,
     "parameters": {"type": "object", "additionalProperties": False, "required": ["success", "say"],
                    "properties": {"success": {"type": "boolean"}, "say": {"type": "string"}}}},
]  # fmt: skip


# What two ways of asking for the same thing differ in: "play Toy Story", "find and play a new episode of Toy Story".
# Anything else they differ in ("S2E1", "close", "from the start") is something else asked for.
FILLER = frozenset(
    re.findall(
        r"\w+",
        "a an and again can could for find get it me my new now episode of on open please play put search show some "
        "start that the this to try tv up us watch you",
    )
)
ON_APP = re.compile(r"\s+on\s+([\w+]+(?: [\w+]+)?)\s*$", re.IGNORECASE)  # its last words: "on HBO Max"


def same_goal(one: str, other: str) -> bool:
    """Whether two goals ask for the same thing in other words; an app only one of them names doesn't count."""
    words, apps = [], []
    for goal in (one, other):
        app = ON_APP.search(goal)
        apps.append(app[1].lower() if app else "")
        body = goal[: app.start()] if app else goal
        words.append(set(re.findall(r"[^\W_]+", body.lower())) - FILLER)
    return bool(words[0]) and words[0] == words[1] and (not all(apps) or apps[0] == apps[1])


def still_on_it(seconds: float) -> str:
    """What the model is told when what's asked for is being worked on already."""
    return (
        f"started: it was already being worked on ({seconds:.0f} s so far) and goes on, nothing started over; say only "
        "that it's still coming, and that you'll say when it's done"
    )


def _without_pictures(items: list) -> list:
    """Earlier screenshots as a line each: the whole list is sent again every step, and every picture kept in it
    would make each step dearer and slower than the one before."""
    return [
        {"role": "user", "content": "(an earlier screenshot)"} if isinstance(i.get("content"), list) else i
        for i in items
    ]


class TvAgent:
    """Works the TV toward a goal in the background, a model choosing each step from what it sees, and says how it
    went through `announce(line)`. One goal at a time: a new one, or a person pressing a button, stops the
    one before."""

    def __init__(
        self,
        box: AndroidTV,
        client,
        model: str,
        announce: Callable[[str], None],
        steps: int = AGENT_STEPS,
        timeout_s: float = TASK_TIMEOUT_S,
        sleep: Callable[[float], None] = time.sleep,
        service_tier: str = "",
        extra_rules: str = "",
    ):
        """`service_tier`: OpenAI's, as [llm] has it ("fast"); "" = the default. `extra_rules`: what the household's
        own apps need besides AGENT_RULES, from a plugin (examples/my_house: how Stremio lists streams)."""
        self.box, self._client, self.model, self._announce = box, client, model, announce
        self._extra_rules = extra_rules
        self._extra = {"reasoning": {"effort": AGENT_EFFORT}} | ({"service_tier": service_tier} if service_tier else {})
        self._steps, self._timeout_s, self._sleep = steps, timeout_s, sleep
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._goal, self._began, self._told_slow = "", 0.0, False
        self.log: list[str] = []  # the last goal's steps, for --check and the logs

    def working(self) -> tuple[str, float] | None:
        """The goal being worked on and for how many seconds; None when there's none."""
        thread = self._thread
        if thread is None or not thread.is_alive() or self._stopped.is_set():
            return None
        return self._goal, time.monotonic() - self._began

    def asked_again(self) -> None:
        """They were just told it's still being worked on: it isn't said again by itself."""
        self._told_slow = True

    def start(self, goal: str, wait: bool = False) -> None:
        self.stop()
        self._stopped = stopped = threading.Event()
        self._goal, self._began, self._told_slow = goal, time.monotonic(), False
        self._thread = threading.Thread(target=self._run, args=(goal, stopped), daemon=True, name="tv-agent")
        self._thread.start()
        if wait:
            self._thread.join()

    def stop(self) -> None:
        """Stops the goal being worked on, and returns once the step it's on has ended (a wait, or an app being
        opened, ends early), or after STOP_WAIT_S: whatever comes next can't be fought over by both."""
        self._stopped.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(STOP_WAIT_S)

    def _run(self, goal: str, stopped: threading.Event) -> None:
        try:
            success, say = self.work(goal, stopped)
        except Exception as e:  # noqa: BLE001 - said, never raised: nobody is waiting on this thread
            success, say = False, "I couldn't work the TV just now."
            print(f"(tv: {goal!r} failed: {e!r})")
        if stopped.is_set():
            print(f"(tv: {goal!r} stopped)")
            return
        print(f"(tv: {goal!r} {'done' if success else 'not done'}: {say})")
        self._announce(say)

    def work(self, goal: str, stopped: threading.Event | None = None) -> tuple[bool, str]:
        """(success, what to say): the goal worked toward step by step, until done, stopped, or out of steps or time."""
        stopped = stopped or threading.Event()
        self.log, began = [f"goal: {goal}"], time.monotonic()
        if not self.box.awake():
            self.box.wake()
            self._sleep(3.0)
        items: list = [{"role": "user", "content": f"The screen now:\n{self._look()}"}]
        deadline = time.monotonic() + self._timeout_s
        for _ in range(self._steps):
            if stopped.is_set():
                return False, ""
            if time.monotonic() > deadline:
                break
            if not self._told_slow and time.monotonic() - began > SLOW_S:
                self._told_slow = True
                self._announce(f"Still trying to {goal[0].lower()}{goal[1:]}.")
            response = self._client.responses.create(
                model=self.model,
                instructions="\n\n".join(r for r in (AGENT_RULES.format(goal=goal), self._extra_rules) if r),
                input=items,
                tools=AGENT_TOOLS,
                tool_choice="required",
                store=False,
                **self._extra,
            )
            calls = [i for i in response.output if getattr(i, "type", "") == "function_call"]
            if not calls:
                said = getattr(response, "output_text", "") or ""
                return False, said.strip() or "I couldn't finish that on the TV."
            for call in calls:
                if stopped.is_set():
                    return False, ""
                args = json.loads(call.arguments or "{}")
                if call.name == "done":
                    self.log.append(f"done: {args}")
                    return bool(args.get("success")), str(args.get("say") or "").strip() or "Done."
                output, image = self._step(call.name, args, stopped)
                self.log.append(f"{call.name} {args}: {output[:200]}")
                said = "" if call.name == "type_text" else f" {args}" if args else ""
                first = output.splitlines()[0] if output else ""
                print(f"(tv: {time.monotonic() - began:.0f} s in, {call.name}{said}: {first[:120]})")
                items += [
                    {"type": "function_call", "call_id": call.call_id, "name": call.name, "arguments": call.arguments},
                    {"type": "function_call_output", "call_id": call.call_id, "output": output},
                ]
                if image:
                    picture = f"data:image/png;base64,{base64.b64encode(image).decode()}"
                    items = _without_pictures(items)
                    items.append(
                        {"role": "user", "content": [{"type": "input_image", "image_url": picture, "detail": "high"}]}
                    )
        return False, f"I ran out of time trying to {goal[0].lower()}{goal[1:]}."

    def _look(self) -> str:
        return screen(self.box)

    def _step(self, name: str, args: dict, stopped: threading.Event) -> tuple[str, bytes | None]:
        try:
            if name == "look":
                return self._look(), None
            if name == "screenshot":
                return "the screenshot is below", self.box.screenshot()
            if name == "press":
                if args.get("button") not in KEYS:
                    return f"error: buttons are {', '.join(KEYS)}", None
                self.box.press(args["button"], presses(args))
                self._sleep(0.6)
                return f"pressed; the screen now:\n{self._look()}", None
            if name == "type_text":
                self.box.type(str(args.get("text", "")))
                self._sleep(0.8)
                return f"typed; the screen now:\n{self._look()}", None
            if name == "open_app":
                package = self.box.find_app(str(args.get("app", "")))
                if not package:
                    return (
                        f"error: no app called {args.get('app')!r}; installed: {', '.join(self.box.packages())}",
                        None,
                    )
                opened, tries, front = open_app(self.box, package, self._sleep, stopped)
                if not opened:
                    return (
                        f"error: opened it {tries} times and it didn't stay open; {front or 'nothing'} is in front",
                        None,
                    )
                again = f" on try {tries} (it closed before)" if tries > 1 else ""
                return f"opened {package}{again}, and it stayed open; the screen now:\n{self._look()}", None
            if name == "wait":
                pause(max(0.5, min(10.0, float(args.get("seconds") or 1))), self._sleep, stopped)
                return "waited", None
        except HomeError as e:
            return f"error: {e}", None
        return f"error: no tool called {name}", None


TV_RULES = (
    "An Android TV box wakes and sleeps the TV with it (HDMI-CEC). To play a film or an episode, use play with the "
    'app and the title ("Ratatouille (2007)", "Wednesday S1E3"; the best known one unless they said which). For '
    'anything else on screen that takes more than one button ("find the news on YouTube"), use do with the goal in '
    "their words. Both work it out on screen in the background, checking each step, and TARS says when it's done: "
    "say only that you're on it, in a few words. If its status says something is still being worked on, that's what "
    "they're waiting for (\"it's still not playing\"): say it's still coming, and start nothing unless they ask for "
    "something else. For one button (pause, back) use press; to open an app, open. If it no longer accepts TARS's key, "
    'say so, and that they can say "pair the TV" once they\'re in front of it; use pair only when they ask for it.'
)


ACCEPT_IT = 'Tell them to tick "Always allow" and choose OK on the TV, within a minute.'


def _goal(action: str, args: dict) -> str:
    """What play or do asks the agent for, in words."""
    if action == DO:
        return str(args.get("goal") or "").strip()
    title, app = (str(args.get(k) or "").strip() for k in ("title", "app"))
    return f"play {title}" + (f" on {app}" if app else "")


class TvDevice(Device):
    """The home tool's Android TV: one button, an app, on and off, each checked on the box itself; and play and do,
    for the agent, which works the screen in the background."""

    actions = (STATUS, ON, OFF, PRESS, OPEN, PLAY, DO, PAIR)
    labels = LABELS  # what each app's package is called; a plugin adds its own

    def __init__(
        self,
        name: str,
        box: AndroidTV,
        agent: TvAgent | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        announce: Callable[[str], None] | None = None,
    ):
        """`announce`: how TARS says later whether the box let it in; None: pair waits, and answers with it."""
        super().__init__(name)
        self.box, self.agent, self._announce = box, agent, announce
        self._pairing: threading.Thread | None = None
        self._clock, self._sleep = clock, sleep
        self._hushed: set[tuple[str, str]] = set()  # what hush paused: (package, title)

    def what(self) -> str:
        how = "play a film or episode, do (anything that takes several steps on screen)" if self.agent else ""
        can = f"status, on, off, press ({', '.join(KEYS)}), open an app, pair (it asks on its screen to let TARS in)"
        return f"an Android TV box, and the TV through it: {can}" + (
            f", {how}" if how else "; no several-step tasks (they need OPENAI_API_KEY)"
        )

    def rules(self) -> str:
        return TV_RULES

    def slow(self, action: str, args: dict) -> bool:
        return action in (ON, OFF, OPEN)

    def under_way(self) -> tuple[str, float] | None:
        """What's being worked on in the background, and for how many seconds."""
        return self.agent.working() if self.agent else None

    def status(self) -> str:
        busy = self.under_way()
        now = f"; TARS is still working on it: {busy[0]}, {busy[1]:.0f} s so far" if busy else ""
        return f"{self._shown()}{now}"

    def _shown(self) -> str:
        if not self.box.awake():
            return f"{self.name}: asleep (the TV is off, or showing something else)"
        status = f"{self.name}: on, in {self._label(self.box.app()) or 'nothing'}"
        for package, state, title in self.box.media():
            if state in UNDER_WAY:
                return f"{status}; {state}: {title or 'something'} ({self._label(package)})"
        return status  # not "nothing playing": an app with no media session (some live TV) plays without saying so

    def _label(self, package: str) -> str:
        return self.labels.get(package, package)

    def glance(self) -> str:
        """ "on · HBO Max · playing Toy Story": the app in front, and what it plays when it says."""
        if not self.box.awake():
            return "asleep"
        app = self.box.app()
        parts = ["on", self._label(app)]
        for package, state, title in self.box.media():
            if package == app and title and state in ("playing", "paused"):
                parts.append(f"{state} {title}")
                break
        return " · ".join(p for p in parts if p)

    def sounding(self) -> bool | None:
        """It sleeps and wakes with the TV (HDMI-CEC), whichever remote turned the TV on."""
        return self.box.awake()

    def hush(self) -> bool:
        """Pauses whatever plays on it (a show, music), for unhush."""
        self._hushed = {(package, title) for package, state, title in self.box.media() if state == "playing"}
        if self._hushed:
            self.box.press("pause")
        return bool(self._hushed)

    def unhush(self) -> None:
        """Plays it again, only if it's still awake and the same thing is still paused (tvwatch.TvWatch also leaves
        it paused if the home tool was asked to change it meanwhile)."""
        hushed, self._hushed = self._hushed, set()
        if hushed and self.box.awake() and any((p, t) in hushed and s == "paused" for p, s, t in self.box.media()):
            self.box.press("play")

    def check(self) -> list[Check]:
        try:
            state = "awake" if self.box.awake() else "asleep"
        except NotPaired as e:  # someone at the TV mends it, and nothing else is wrong: no reason to undo an update
            return [Check("warn", str(e), 'in front of the TV, with it on, tell TARS "pair the TV"')]
        except HomeError as e:
            return [Check("fail", str(e), "is ADB debugging on, and the address right? Then pair it again")]
        finally:
            self.box.close()
        if self.agent is None:
            return [Check("warn", f"answers ({state})", 'tasks like "play Toy Story" need OPENAI_API_KEY')]
        return [Check("ok", f"answers ({state}); it does tasks with {self.agent.model}")]

    def stop(self) -> None:
        if self.agent:
            self.agent.stop()

    def still(self, action: str, args: dict) -> str | None:
        """What to answer when what's asked for is what's being worked on already: it goes on, since starting over
        (an app closed and opened, a search typed again) only makes them wait longer. None for anything else."""
        busy = self.agent.working() if self.agent else None
        if busy is None or action not in (PLAY, DO):
            return None
        if not same_goal(_goal(action, args), busy[0]):
            return None
        self.agent.asked_again()
        return still_on_it(busy[1])

    def call(self, action: str, args: dict, request: Request) -> str:
        if still := self.still(action, args):
            return still
        if action == PAIR:
            return self._pair()
        self.stop()  # a person asking for something else takes over from the agent
        if action in (ON, OFF):
            want = action == ON
            (self.box.wake if want else self.box.sleep)()
            if self._until(lambda: self.box.awake() == want):
                tv = "the TV should come on with it" if want else "the TV should go off with it"
                return f"done: the {self.name} is {'awake' if want else 'asleep'} (it says so itself); {tv}"
            return f"not confirmed: asked the {self.name} to {'wake' if want else 'sleep'}, but it says otherwise"
        if action == PRESS:
            key = button(args)
            if key not in KEYS:
                return f"error: the {self.name}'s buttons are {', '.join(KEYS)}"
            times = presses(args)
            self.box.press(key, times)
            return f"done: pressed {key}{f' {times} times' if times > 1 else ''}; {self.box.playing()}"
        if action == OPEN:
            name = str(args.get("app") or "").strip()
            package = self.box.find_app(name) if name else None
            if not package:
                return f"error: there's no app called {name!r} on the {self.name}"
            opened, tries, front = open_app(self.box, package, self._sleep)
            if opened:
                again = f", on try {tries}: it closed or never came up before" if tries > 1 else ""
                return f"done: {name} is open and stayed open (the {self.name} says so){again}"
            return f"not confirmed: opened {name} {tries} times, and {front or 'nothing'} is in front; it may be broken"
        if action == PLAY:
            return self.play(str(args.get("title") or "").strip(), str(args.get("app") or "").strip())
        return self._start(_goal(action, args))

    def _pair(self) -> str:
        """Has the box ask to let TARS in. Whoever's in front of it has a minute to answer, so it's waited for in the
        background, and never asked twice at once: the box would show every question, one after another."""
        if self._pairing is not None and self._pairing.is_alive():
            return f"already: the question is on the {self.name}'s screen, waiting for them. {ACCEPT_IT}"
        if self._announce is None:
            return self._paired()[0]

        def wait() -> None:
            self._announce(self._paired()[1])

        self._pairing = threading.Thread(target=wait, daemon=True, name="tv-pair")
        self._pairing.start()
        return f"started: the {self.name} is asking on its screen now. {ACCEPT_IT} TARS says when it's let in"

    def _paired(self) -> tuple[str, str]:
        """How pairing went: for the model, and to say."""
        name = self.display
        try:
            asked = self.box.pair()
        except NotPaired as e:
            said = f'{name} didn\'t let me in: {e}. Say "pair the TV" to try again.'
            result = f"not confirmed: {e}"
        except HomeError as e:
            said = f"I couldn't pair with {name}: {e}. Is it on?"
            result = f"error: {e}"
            print(f"(tv: pairing with the {self.name} failed{cause(e)})")
        except Exception as e:  # noqa: BLE001 - said, never raised: nobody is waiting on this thread
            said, result = f"I couldn't pair with {name}.", f"error: {e!r}"
        else:
            said = f"{name} let me in." if asked else f"{name} already lets me in."
            result = f"done: {said}"
        print(f"(tv: pairing with the {self.name}: {result})")
        return result, said

    def play(self, title: str, app: str) -> str:
        """A film or episode, by the agent; a plugin may go straight to it instead (examples/my_house)."""
        if not title:
            return 'error: play needs the title, as "Ratatouille (2007)" or "Wednesday S1E3"'
        return self._start(_goal(PLAY, {"title": title, "app": app}))

    def _start(self, goal: str) -> str:
        if not goal:
            return "error: do needs the goal, in their words"
        if self.agent is None:
            return "error: working the TV step by step needs OPENAI_API_KEY; press buttons or open an app instead"
        self.agent.start(goal)
        return "started: working on it on screen; TARS will say when it's done, so say only that you're on it"

    def _until(self, done: Callable[[], bool]) -> bool:
        deadline = self._clock() + SETTLE_S
        while True:
            if done():
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(POLL_S)


def make_tv_agent(cfg, env: Path, announce: Callable[[str], None], box: AndroidTV, **settings) -> TvAgent | None:
    """The agent that works `box` step by step, if .env has an OpenAI key; None otherwise. `settings`: TvAgent's own,
    as a plugin's box needs them (extra_rules)."""
    from dotenv import dotenv_values

    from .config import OPENAI_KEY

    key = dotenv_values(env).get(OPENAI_KEY) if env.exists() else None
    if not key:
        return None
    from openai import OpenAI

    # Each step reads a screenshot, so a step can take longer than a spoken reply may.
    client = OpenAI(api_key=key, timeout=STEP_TIMEOUT_S, max_retries=1)
    model, tier = cfg.home.tv_model or cfg.llm.model, cfg.llm.service_tier
    return TvAgent(box, client, model, announce, service_tier=tier, **settings)


def make(name: str, spec: dict, context: Context) -> TvDevice:
    """A [[home.devices]] entry with kind = "androidtv": its box at `address`, and the agent if there's one to make."""
    try:
        import adb_shell  # noqa: F401 - only whether it's there
    except ImportError:
        raise ValueError('it needs the optional extra "tv": uv sync --all-extras') from None
    tell = context.tell if context.background else None  # one process tells, or it would be told twice
    box = AndroidTV(spec["address"], context.root / KEY_FILE, seen=Seen(context.root / FOUND_FILE), tell=tell)
    agent = context.tv_agent(box) if context.tv_agent else None
    return TvDevice(name, box, agent, announce=context.announce)


def main() -> None:
    """python -m voice_assistant.androidtv pair | look | screenshot FILE | do "GOAL" [--device NAME]: setting up and
    trying an Android TV box. do runs the core agent, without any plugin's rules."""
    import argparse

    from .config import OPENAI_KEY, load_config
    from .devices import with_devices

    parser = argparse.ArgumentParser(prog="python -m voice_assistant.androidtv", description=main.__doc__)
    parser.add_argument("command", choices=["pair", "look", "screenshot", "do"])
    parser.add_argument("argument", nargs="?", help="screenshot: the file to save it in; do: the goal")
    parser.add_argument("--device", help="its name in config.toml, if there's more than one with an address")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    args = parser.parse_args()
    root = args.config.resolve().parent
    cfg, _ = with_devices(load_config(args.config), root)
    boxes = [d for d in cfg.home.devices if "address" in d and (not args.device or d["name"] == args.device)]
    if len(boxes) != 1:
        found = ", ".join(d["name"] for d in boxes) or "none"
        raise SystemExit(f"TARS needs one TV box with an address (found: {found}); pick one with --device")
    if args.command == "pair":
        print('Connecting; if the TV asks "Allow USB debugging?", tick Always allow and choose OK.', flush=True)
    seen = Seen(root / FOUND_FILE)
    box = AndroidTV(boxes[0]["address"], root / KEY_FILE, seen=seen)
    try:
        if args.command == "pair":
            box.pair()
            print(f"Connected: the box is {'awake' if box.awake() else 'asleep'}; in front: {box.app() or '-'}")
        elif args.command == "look":
            print(screen(box))
        elif args.command == "screenshot":
            path = Path(args.argument or "screen.png")
            path.write_bytes(box.screenshot())
            print(f"Saved {path}")
        else:
            agent = make_tv_agent(cfg, root / ".env", lambda line: print(f"TARS: {line}"), box)
            if agent is None:
                raise SystemExit(f"do needs {OPENAI_KEY} in .env")
            success, say = agent.work(args.argument or "")
            print("\n".join(agent.log))
            print(f"TARS: {say}  ({'done' if success else 'not done'})")
    except HomeError as e:
        raise SystemExit(str(e)) from None
    finally:
        box.close()


if __name__ == "__main__":
    main()
