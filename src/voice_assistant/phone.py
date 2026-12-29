"""A phone call as a body: `python -m voice_assistant.phone`, on the brain's own machine. calls.py holds its
conversation.

Twilio calls this small web server when the number rings, and it answers only a caller it's told to. The call's audio
comes over a WebSocket (Twilio's Media Streams: 8 kHz mu-law, both ways) at once: the PIN is asked for in TARS's own
voice and heard here, by Deepgram's Flux, or keyed, and only then does the audio go to TARS, over the body link, let in
by a one-time ticket as the Talk page is. So a call is
never "at home": nothing said on it unlocks a door, and nothing TARS says by itself goes to it.

TARS makes calls too, to the PIN's holder and TARS_PHONE_OTHERS (ringing.py): why it's calling is said as soon as they
pick up, "got it" ends it, and the PIN lets them talk to TARS, as on a call of theirs.

Settings are in .env: TWILIO_AUTH_TOKEN, TARS_PHONE_URL (this server's public https:// address), TARS_PHONE_ALLOWED
(the caller's number, +E.164; commas between several), TARS_PHONE_PIN (4 digits or more), TARS_PHONE_PERSON (who the
PIN's holder is; empty: told by voice). To make calls: TWILIO_ACCOUNT_SID and TARS_PHONE_NUMBER (TARS's own), and
TWILIO_API_HOST if the number isn't in Twilio's US region; the first of TARS_PHONE_ALLOWED is called.
TARS_PHONE_OTHERS ("Sam=+15550122"): others who may call, with the same PIN, and be called; the number says who it is.
Only /voice, /answered and /audio are served, on 127.0.0.1: a tunnel reaches it.
"""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import io
import json
import queue
import re
import secrets
import threading
import time
import wave
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Protocol
from urllib.parse import parse_qsl, urlsplit
from xml.sax.saxutils import escape, quoteattr

import numpy as np

from .audio import BLOCK_SAMPLES, Resampler
from .bodylink import PHONE, PROTOCOL
from .connecting import JOINED, MAX_TALK_S, Connector, Live, agreed, unreached
from .files import atomic_write
from .ringing import Dialer, Ring, Ringing, got_it, others
from .speakercall import ROOM_RATE, TALKING, Wire

PHONE_RATE = 8000
UNHEARD_BLOCKS = 125  # 10 s of the caller, kept until TARS is there
FRAME_BYTES = 160  # 20 ms of mu-law
TOKEN_S = 30.0  # how long the audio stream has to open once the call is answered
PIN_WAIT_S = 10.0  # how long the PIN is waited for after it's asked
MORE_S = 3.0  # how long more digits are waited for after fewer than the PIN has
PIN_TRIES = 5  # wrong PINs before every call is refused, until the PIN's holder unlocks calls
PIN_DIGITS = 4  # at least
ASKS = 3  # times one call is asked for its PIN
MAX_CALL_S = 1860.0  # a little past calls.MAX_CALL_S, which says goodbye first
TELLS = 2  # times one call TARS makes says why it's calling
REPLY_S = 8.0  # how long after saying it "got it" or the PIN is waited for
START_S = 5.0  # how long a new audio stream has to say which call it is
MAX_BODY = 16 * 1024
RINGBACK_S = 4.0  # a second of ringing this often, while someone waits to be put through
JOIN_S = 15.0  # Twilio takes a call it's told to join well within this


# Audio


def mulaw_decode(data: bytes) -> np.ndarray:
    u = ~np.frombuffer(data, np.uint8)
    size = (((u & 0x0F).astype(np.int32) << 3) + 0x84) << ((u & 0x70) >> 4).astype(np.int32)
    return np.where(u & 0x80, 0x84 - size, size - 0x84).astype(np.int16)


def mulaw_encode(pcm: np.ndarray) -> bytes:
    x = pcm.astype(np.int32)
    size = np.minimum(np.abs(x), 32635) + 0x84
    exponent = np.floor(np.log2(size)).astype(np.int32) - 7
    coded = np.where(x < 0, 0x80, 0) | (exponent << 4) | ((size >> (exponent + 3)) & 0x0F)
    return (~coded & 0xFF).astype(np.uint8).tobytes()


# Who may call

# What's asked, in TARS's voice (main makes it); without it, Twilio's voice asks first, and a tone asks again.
ASKING = {"pin": "What's the PIN?", "again": "Once more?", "bye": "Okay. Talk later."}
ONES = {"zero": 0, "oh": 0, "o": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
        "eight": 8, "nine": 9}  # fmt: skip
TEENS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
         "seventeen": 17, "eighteen": 18, "nineteen": 19}  # fmt: skip
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}


def heard_pin(said: str) -> str:
    """The digits in a PIN said aloud, as Twilio's speech recognition wrote them: "1 1 0 4", "11:04", "one one oh four"
    or "eleven oh four", as a time is said ("twenty one" is 21). Any other word is no digit."""
    out, tens = [], None
    for w in re.findall(r"[a-z]+|\d", said.lower().replace("-", " ")):
        if tens is not None and w in ONES and ONES[w] and w not in ("o", "oh"):
            out[-1] = str(tens + ONES[w])  # "twenty one"
            tens = None
            continue
        tens = TENS.get(w)
        if w.isdigit():
            out.append(w)
        elif w in ONES:
            out.append(str(ONES[w]))
        elif w in TEENS or w in TENS:
            out.append(str(TEENS.get(w) or TENS[w]))
    return "".join(out)


def signature(token: str, url: str, params: list[tuple[str, str]]) -> str:
    """Twilio's X-Twilio-Signature for a form posted to `url`."""
    said = url + "".join(k + v for k, v in sorted(set(params)))
    return base64.b64encode(hmac.new(token.encode(), said.encode(), hashlib.sha1).digest()).decode()


class Gate:
    """Who's let through: the PIN, and a token for the audio stream that's good once, shortly, and for its own call
    only. PIN_TRIES wrong PINs in a row lock every call out until unlock(): a short PIN gets that many guesses, not that
    many an hour. With `kept` (a file), the wrong ones so far and the lock outlast a restart."""

    def __init__(self, pin: str, clock: Callable[[], float] = time.monotonic, kept: Path | None = None):
        self._pin, self._clock, self._kept = pin, clock, kept
        self.wrong, self.locked = 0, False
        self._tokens: dict[str, tuple[str, float]] = {}
        if kept and kept.exists():
            try:
                state = json.loads(kept.read_text())
                self.wrong, self.locked = int(state["wrong"]), bool(state["locked"])
            except (OSError, ValueError, KeyError, TypeError) as e:
                self.locked = True  # unreadable: locked, rather than open
                print(f"(phone: couldn't read {kept} ({e!r}): calls are locked until unlocked)", flush=True)

    def unlock(self) -> None:
        self.wrong, self.locked = 0, False
        self._keep()

    def _keep(self) -> None:
        if self._kept:
            self._kept.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(self._kept, json.dumps({"wrong": self.wrong, "locked": self.locked}))

    def check(self, pin: str) -> bool:
        """Whether `pin` is the PIN; never while locked. A wrong one is counted towards the lock."""
        if self.locked:
            return False
        if not hmac.compare_digest(pin.encode(), self._pin.encode()):
            self.wrong += 1
            self.locked = self.wrong >= PIN_TRIES
            self._keep()
            return False
        if self.wrong:
            self.wrong = 0
            self._keep()
        return True

    def token(self, pin: str, call: str) -> str | None:
        """A token for `call`'s audio, for the right PIN; None for a wrong one, or while locked."""
        return self.ticket(call) if self.check(pin) else None

    def ticket(self, call: str) -> str:
        """A token for `call`'s audio: good once, for TOKEN_S."""
        token = secrets.token_urlsafe(24)
        self._tokens[token] = (call, self._clock() + TOKEN_S)
        return token

    def redeem(self, token: str, call: str) -> bool:
        whose, until = self._tokens.pop(token, ("", 0.0))
        return bool(whose) and whose == call and self._clock() < until


def wrong(why: str) -> SystemExit:
    """A mistake in the settings: said, and the exit code that keeps systemd from trying again (EX_CONFIG)."""
    print(f"(phone: {why})", flush=True)
    return SystemExit(78)


@dataclass
class Settings:
    auth_token: str
    url: str
    allowed: frozenset[str]
    pin: str
    person: str | None = None
    dialer: Dialer | None = None  # to make calls
    others: dict[str, str] = field(default_factory=dict)  # who else may call, and their number
    called: dict[str, str] = field(default_factory=dict)  # whom TARS can call, and the number it calls

    def who(self, number: str) -> str | None:
        """Whose number it is, once the PIN is right; None: told by voice."""
        return next((who for who, theirs in self.others.items() if theirs == number), self.person)

    @classmethod
    def read(cls, env: dict) -> Settings:
        def need(name: str) -> str:
            if not (value := (env.get(name) or "").strip()):
                raise wrong(f"{name} is missing from .env")
            return value

        url = need("TARS_PHONE_URL").rstrip("/")
        pin = need("TARS_PHONE_PIN")
        if urlsplit(url).scheme != "https":
            raise wrong("TARS_PHONE_URL must be https://")
        if not (pin.isascii() and pin.isdigit() and len(pin) >= PIN_DIGITS):
            raise wrong(f"TARS_PHONE_PIN must be {PIN_DIGITS} digits or more")
        allowed = [n.strip() for n in need("TARS_PHONE_ALLOWED").split(",") if n.strip()]
        person = (env.get("TARS_PHONE_PERSON") or "").strip() or None
        token = need("TWILIO_AUTH_TOKEN")
        account, number = ((env.get(n) or "").strip() for n in ("TWILIO_ACCOUNT_SID", "TARS_PHONE_NUMBER"))
        host = (env.get("TWILIO_API_HOST") or "").strip() or "api.twilio.com"
        try:
            more = others(env)
        except ValueError as e:
            raise wrong(str(e)) from None
        if more and not person:
            raise wrong("TARS_PHONE_OTHERS needs TARS_PHONE_PERSON, to tell them apart")
        dialer, called = None, {}
        if account and number and person:
            if not re.fullmatch(r"api(\.[a-z0-9-]+)*\.twilio\.com", host):  # it's sent the token
                raise wrong("TWILIO_API_HOST must be one of Twilio's, like api.dublin.ie1.twilio.com")
            dialer = Dialer(account, token, number, f"{url}/answered", host)
            called = {person: allowed[0], **more}
        return cls(token, url, frozenset([*allowed, *more.values()]), pin, person, dialer, more, called)


# One call


class Call:
    """The call's audio between Twilio and TARS. `to_twilio(message)`, and `to_brain(message)` once there's a link
    (joined). TARS puts marks in what it says: what's before one has played once Twilio gives it back. `stop` clears
    what Twilio still holds, and Twilio then gives back the marks it dropped.

    It starts with the right PIN: what TARS says before the stream is attached waits for it, and what the caller says
    before TARS is there waits for TARS, so neither's first words are lost."""

    def __init__(self, stream: str = "", to_twilio: Callable[[dict], None] | None = None):
        self.stream, self._to_twilio = stream, to_twilio
        self._unsent: list[dict] = []  # before there's a stream
        self._unheard: deque[bytes] = deque(maxlen=UNHEARD_BLOCKS)  # before TARS is there
        self._there = False  # TARS said welcome: audio goes to it
        self.hung_up = threading.Event()
        self._to_brain: Callable[[dict | bytes], None] | None = None
        self._lock = threading.RLock()
        self._up = Resampler(PHONE_RATE, 16000)
        self._pending = np.zeros(0, np.int16)
        self._rate = 24000
        self._down: Resampler | None = None
        self._odd = self._frame = b""
        self._waiting: set[int] = set()  # marks Twilio hasn't given back
        self._cut: set[int] = set()

    def _send(self, event: str, **fields) -> None:
        with self._lock:
            message = {"event": event, "streamSid": self.stream, **fields}
            if self._to_twilio is None:
                self._unsent.append(message)
            else:
                self._to_twilio(message)

    def attach(self, stream: str, to_twilio: Callable[[dict], None]) -> None:
        """Twilio's stream is here."""
        with self._lock:
            self.stream, self._to_twilio = stream, to_twilio
            for message in self._unsent:
                to_twilio({**message, "streamSid": stream})
            self._unsent.clear()

    # From Twilio

    def media(self, payload: str) -> None:
        pcm = self._up(mulaw_decode(base64.b64decode(payload, validate=True)))
        self._pending = np.concatenate([self._pending, pcm])
        while len(self._pending) >= BLOCK_SAMPLES:
            block, self._pending = self._pending[:BLOCK_SAMPLES], self._pending[BLOCK_SAMPLES:]
            with self._lock:
                if self._there:
                    self._to_brain(block.tobytes())
                else:
                    self._unheard.append(block.tobytes())

    def mark(self, name: str) -> None:
        if not name.isdigit():
            return
        play_id = int(name)
        with self._lock:
            cut = play_id in self._cut
            self._cut.discard(play_id)
            self._waiting.discard(play_id)
        if self._to_brain:
            self._to_brain({"type": "played", "id": play_id, "cut": cut})

    def key(self, digit: str) -> None:
        """Star cuts TARS short."""
        if digit == "*":
            self.stop()
            if self._to_brain:
                self._to_brain({"type": "button", "name": "stop"})

    # From TARS

    def joined(self, to_brain: Callable[[dict | bytes], None]) -> None:
        self._to_brain = to_brain

    def lost(self) -> None:
        with self._lock:
            self._to_brain, self._there = None, False
        self.stop()

    def brain(self, message: str | bytes) -> None:
        if isinstance(message, bytes):
            self.audio(message)
            return
        said = json.loads(message)
        kind = said.get("type")
        if kind == "welcome":
            self._rate = int(said["play_rate"])
            if self._to_brain:  # the PIN is the caller asking to talk; from here the call's audio goes to TARS
                with self._lock:
                    self._to_brain({"type": "wake", "how": "button", "score": 0, "preroll_ms": 0})
                    for block in self._unheard:
                        self._to_brain(block)
                    self._unheard.clear()
                    self._there = True
        elif kind == "play":
            self.start()
        elif kind == "mark":
            self.put_mark(int(said["id"]))
        elif kind == "stop":
            self.stop()
        elif kind == "hangup":
            self.hung_up.set()

    def start(self) -> None:
        with self._lock:
            self._down = Resampler(self._rate, PHONE_RATE)
            self._odd = self._frame = b""

    def audio(self, data: bytes) -> None:
        with self._lock:
            if self._down is None:  # nothing's playing, or it was stopped
                return
            data = self._odd + data
            whole = len(data) // 2 * 2
            self._odd = data[whole:]
            self._frame += mulaw_encode(self._down(np.frombuffer(data[:whole], np.int16)))
            self._flush(FRAME_BYTES)

    def _flush(self, at_least: int) -> None:
        while self._frame and len(self._frame) >= at_least:
            frame, self._frame = self._frame[:FRAME_BYTES], self._frame[FRAME_BYTES:]
            self._send("media", media={"payload": base64.b64encode(frame).decode()})

    def put_mark(self, mark: int) -> None:
        with self._lock:
            if self._down is None:  # stopped meanwhile
                return
            self._flush(1)
            self._waiting.add(mark)
            self._send("mark", mark={"name": str(mark)})

    def interject(self, line: list[str]) -> None:
        """A line that isn't the brain's (frames), after whatever is being said."""
        with self._lock:
            for payload in line:
                self._send("media", media={"payload": payload})

    def stop(self) -> None:
        with self._lock:
            self._cut |= self._waiting
            self._down, self._frame = None, b""
            self._send("clear")


def link_to_brain(call: Call, url: str, ticket: Callable[[], str], over: threading.Event) -> None:
    """The call's link to TARS, made again if it drops, until the call is over."""
    from websockets.sync.client import connect

    failed = 0
    while not over.is_set() and failed < 3:
        try:
            with connect(url, max_size=None, compression=None, open_timeout=5) as ws:
                json.loads(ws.recv(timeout=5))  # the challenge, which a ticket doesn't answer
                hello = {"type": "hello", "protocol": PROTOCOL, "ticket": ticket(), "kind": PHONE, "echo_cancel": True}
                ws.send(json.dumps(hello))
                outbox: queue.Queue[dict | bytes | None] = queue.Queue()

                def sending(ws=ws, outbox=outbox) -> None:  # its own thread: Twilio's audio never waits on TARS
                    with contextlib.suppress(Exception):  # gone: the reader below finds out
                        while (message := outbox.get()) is not None:
                            ws.send(message if isinstance(message, bytes) else json.dumps(message))

                threading.Thread(target=sending, daemon=True, name="call-up").start()
                call.joined(outbox.put)
                try:
                    while not over.is_set() and not call.hung_up.is_set():
                        try:
                            call.brain(ws.recv(timeout=0.5))
                            failed = 0
                        except TimeoutError:
                            continue
                finally:
                    outbox.put(None)
        except Exception as e:  # noqa: BLE001 - whatever it was, the link is made again
            print(f"(phone: the link to TARS ended: {type(e).__name__})", flush=True)
        call.lost()
        if call.hung_up.is_set():
            break
        failed += 1
        over.wait(1.0)
    over.set()


# The server


def frames(wav_file: bytes) -> list[str]:
    """A WAV file (16-bit mono) as Twilio's media payloads: 20 ms of 8 kHz mu-law each, base64."""
    with wave.open(io.BytesIO(wav_file)) as w:
        rate, pcm = w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), np.int16)
    coded = mulaw_encode(Resampler(rate, PHONE_RATE)(pcm) if rate != PHONE_RATE else pcm)
    return [base64.b64encode(coded[i : i + FRAME_BYTES]).decode() for i in range(0, len(coded), FRAME_BYTES)]


def tone(hz: float = 660, seconds: float = 0.25, loud: int = 6000) -> bytes:
    """A tone, as a WAV file; by default a short one, for asking again without TARS's voice."""
    t = np.arange(int(seconds * PHONE_RATE)) / PHONE_RATE
    return wav((np.sin(2 * np.pi * hz * t) * loud).astype(np.int16).tobytes(), PHONE_RATE)


class Ears(Protocol):
    def feed(self, pcm: bytes) -> None: ...

    def close(self) -> None: ...


def make_app(
    settings: Settings,
    brain_url: str,
    ticket: Callable[[str | None], str],
    gate: Gate | None = None,
    asking: dict[str, bytes] | None = None,
    tell: Callable[[str], None] | None = None,
    ask_to_unlock: Callable[[], None] | None = None,
    listen: Callable[[Callable[[str, str, float], None]], Ears] | None = None,
    ringing: Ringing | None = None,
    connector: Connector | None = None,
):
    """`ticket(person)`: lets their call in to TARS, as theirs. `asking`: ASKING's lines in TARS's voice, as WAV files,
    by name. `tell(text)`: tells the PIN's holder of each wrong PIN; `ask_to_unlock()`: asks them to unlock calls, once
    they're locked. `listen(event)`: hears the caller (16 kHz 16-bit audio fed to it) and tells each turn as
    `event(kind, transcript, sure)`, as stt.FluxCall does; without it, the PIN is keyed. `ringing`: the calls TARS
    makes; None: it makes none. `connector`: puts two people through to each other."""
    from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    gate = gate or Gate(settings.pin)
    busy = asyncio.Lock()
    answered: dict[str, tuple[str, Ring | None]] = {}  # by call, answered and its audio not here yet: the number, and
    # what it's for if TARS made it
    said_in_tars_voice = {what: frames(line) for what, line in (asking or {}).items()}
    lines = {"again": frames(tone()), **said_in_tars_voice}
    ringback = frames(tone(425, 1.0, 1500))

    def xml(inside: str) -> Response:
        return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response>{inside}</Response>', media_type="text/xml")

    async def form(request: Request, path: str) -> dict[str, str] | None:
        """What Twilio posted; None if it isn't Twilio's."""
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                return None
        try:
            params = parse_qsl(body.decode(), keep_blank_values=True)
        except UnicodeDecodeError:
            return None
        given = request.headers.get("x-twilio-signature", "")
        right = signature(settings.auth_token, settings.url + path, params)
        if not hmac.compare_digest(right.encode(), given.encode()):
            return None
        return dict(params)

    def to_audio(sid: str, number: str, ring: Ring | None = None) -> str:
        """The TwiML that brings a call's audio here, let in by a token of its own."""
        answered[sid] = (number, ring)
        asyncio.get_running_loop().call_later(TOKEN_S, answered.pop, sid, None)
        audio = quoteattr("wss" + settings.url.removeprefix("https") + "/audio")
        parameter = f'<Parameter name="token" value={quoteattr(gate.ticket(sid))}/>'
        return f"<Connect><Stream url={audio}>{parameter}</Stream></Connect>"

    @app.post("/voice")
    async def voice(request: Request):
        """An allowed caller's audio comes here at once, for the PIN (ask_pin): TARS isn't there until it's right."""
        said = await form(request, "/voice")
        if said is None or said.get("From") not in settings.allowed or gate.locked or busy.locked():
            return xml('<Reject reason="rejected"/>')
        first = "" if "pin" in lines else f"<Say>{ASKING['pin']}</Say>"
        return xml(first + to_audio(said.get("CallSid", ""), said["From"]))

    @app.post("/answered")
    async def picked_up(request: Request):
        """A call TARS is making was answered: only one it's making now, to the number it called."""
        said = await form(request, "/answered")
        ring = ringing.picked_up(said.get("To", ""), beside=busy.locked()) if said and ringing else None
        if ring is None:
            return xml("<Hangup/>")
        first = "" if ring.line else f"<Say>{escape(ring.text)}</Say>"
        return xml(first + to_audio(said.get("CallSid", ""), said["To"], ring))

    def told_of_wrong(number: str) -> None:
        """A wrong PIN, told to its holder; the last before the lock, with a way to unlock."""
        try:
            if gate.locked:
                if tell:
                    tell(f"A wrong PIN on a call from {number}: that's {PIN_TRIES} in a row, so calls are locked.")
                if ask_to_unlock:
                    ask_to_unlock()
            elif tell:
                left = PIN_TRIES - gate.wrong
                tell(f"A wrong PIN on a call from {number}. {left} more and calls are locked until you unlock them.")
        except Exception as e:  # noqa: BLE001 - only the news of it
            print(f"(phone: couldn't tell of a wrong PIN: {e!r})", flush=True)

    @contextlib.asynccontextmanager
    async def hearing(ws: WebSocket, words: bool = True):
        """What comes on the call's audio before TARS is there, as a queue: ("said", a turn's words) with `listen`,
        ("key", digit), ("mark", its name), and ("gone", "") once they've hung up."""
        loop, heard = asyncio.get_running_loop(), asyncio.Queue()

        def event(kind: str, text: str, sure: float) -> None:
            if kind == "EndOfTurn":
                with contextlib.suppress(RuntimeError):  # the server is stopping
                    loop.call_soon_threadsafe(heard.put_nowait, ("said", text))

        ears = listen(event) if listen and words else None
        up = Resampler(PHONE_RATE, 16000)

        async def reading() -> None:
            try:
                while True:
                    said = json.loads(await ws.receive_text())
                    kind = said.get("event")
                    if kind == "media" and ears:
                        ears.feed(up(mulaw_decode(base64.b64decode(said["media"]["payload"], validate=True))).tobytes())
                    elif kind == "dtmf":
                        heard.put_nowait(("key", str(said["dtmf"]["digit"])))
                    elif kind == "mark":
                        heard.put_nowait(("mark", str(said["mark"]["name"])))
                    elif kind == "stop":
                        return
            except WebSocketDisconnect, ValueError, KeyError, TypeError:
                pass
            finally:
                heard.put_nowait(("gone", ""))

        reader = asyncio.create_task(reading())
        try:
            yield heard
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            if ears:
                ears.close()

    async def say(ws: WebSocket, stream: str, line: list[str]) -> float:
        """Says it, in place of anything still being said, and how long it lasts."""
        await ws.send_text(json.dumps({"event": "clear", "streamSid": stream}))
        for payload in line:
            await ws.send_text(json.dumps({"event": "media", "streamSid": stream, "media": {"payload": payload}}))
        return len(line) * FRAME_BYTES / PHONE_RATE

    async def ask_pin(ws: WebSocket, stream: str, number: str) -> bool:
        """Asks for the PIN on the call's own audio, and hears it said (`listen`) or keyed. Digits come from a turn or
        from keys, and a turn without any (the asking, back from a car's speakers) is nothing. Fewer than the PIN has
        wait MORE_S for the rest; more, or none in time, are asked again and not counted, as a misheard PIN says nothing
        of the PIN. A wrong one is counted, and asked again. ASKS asks a call."""
        clock = asyncio.get_running_loop().time
        try:
            async with hearing(ws) as heard:
                for ask in range(ASKS):
                    asked = await say(ws, stream, lines.get("pin" if ask == 0 else "again", []))
                    until, digits = clock() + asked + PIN_WAIT_S, ""
                    while len(digits) < len(settings.pin):
                        try:
                            kind, what = await asyncio.wait_for(heard.get(), until - clock())
                        except TimeoutError:
                            break
                        if kind == "gone":
                            return False
                        more = heard_pin(what) if kind == "said" else what if kind == "key" and what.isdigit() else ""
                        if more:
                            digits += more
                            until = clock() + MORE_S
                    if len(digits) != len(settings.pin):
                        continue
                    if await asyncio.to_thread(gate.check, digits):
                        await say(ws, stream, [])
                        return True
                    await asyncio.to_thread(told_of_wrong, number)
                    if gate.locked:
                        return False
        except WebSocketDisconnect, RuntimeError:  # gone as it was being said
            pass
        return False

    async def tell_why(ws: WebSocket, stream: str, number: str, ring: Ring) -> bool:
        """A call TARS made: says why, TELLS times at most, until they say "got it" (or press # or *), hang up having
        heard it, or give the PIN: True then, and TARS joins. Anyone may have picked up, or a voicemail, so nothing else
        is said, and one that's neither is a call that didn't reach them. A turn with more in it than a PIN isn't one: a
        voicemail reading out its number doesn't count towards the lock."""
        clock, said_whole, reached = asyncio.get_running_loop().time, False, False
        line = frames(ring.line) if ring.line else []
        try:
            async with hearing(ws) as heard:
                for _ in range(TELLS):
                    until, digits, whole = clock() + await say(ws, stream, line) + REPLY_S, "", True
                    await ws.send_text(json.dumps({"event": "mark", "streamSid": stream, "mark": {"name": "why"}}))
                    while True:
                        try:
                            kind, what = await asyncio.wait_for(heard.get(), until - clock())
                        except TimeoutError:
                            break
                        if kind == "gone":
                            reached = said_whole
                            return False
                        if kind == "mark":  # Twilio gives it back for a line that was cut, too
                            said_whole = said_whole or whole
                        elif (kind == "said" and got_it(what)) or (kind == "key" and what in "#*"):
                            reached = True
                            await asyncio.sleep(await say(ws, stream, lines.get("bye", [])) + 0.3)
                            return False
                        elif kind == "key":
                            digits += what
                        elif kind == "said" and len(what.split()) <= len(settings.pin) + 2:
                            digits += heard_pin(what)
                        if digits:
                            until = max(until, clock() + MORE_S)
                        if len(digits) > len(settings.pin):
                            digits = ""
                        elif len(digits) == len(settings.pin) and not gate.locked:
                            if await asyncio.to_thread(gate.check, digits):
                                reached = True
                                await say(ws, stream, [])
                                return True
                            await asyncio.to_thread(told_of_wrong, number)
                            digits, whole = "", False
                            until = clock() + await say(ws, stream, lines["again"]) + REPLY_S
        except WebSocketDisconnect, RuntimeError:  # gone as it was being said
            reached = reached or said_whole
        finally:
            ring.done(reached)
        return False

    async def ask_to_talk(ws: WebSocket, stream: str, ring: Ring) -> bool:
        """Asks someone TARS rang whether they'll be put through (connecting.py), TELLS times at most: "okay", or any
        key. Whatever else is said, or a voicemail, is no."""
        clock, line, yes = asyncio.get_running_loop().time, frames(ring.line) if ring.line else [], False
        try:
            async with hearing(ws) as heard:
                for _ in range(TELLS):
                    until = clock() + await say(ws, stream, line) + REPLY_S
                    while not yes:
                        try:
                            kind, what = await asyncio.wait_for(heard.get(), until - clock())
                        except TimeoutError:
                            break
                        if kind == "gone":
                            return False
                        yes = kind == "key" or (kind == "said" and agreed(what))
                    if yes:
                        await say(ws, stream, [])
                        break
        except WebSocketDisconnect, RuntimeError:  # gone as it was being said
            yes = False
        finally:
            ring.done(yes)
        return yes

    async def hold(ws: WebSocket, stream: str, sid: str, ring: Ring) -> Ring | None:
        """Whoever asked, waiting with a phone's ringing in their ear while the other's is rung (`ring.then`). None once
        they're put through, or gone; else what to tell them."""
        reaching = asyncio.create_task(asyncio.to_thread(ring.then, sid))
        try:
            async with hearing(ws, words=False) as heard:
                gone = asyncio.create_task(until_gone(heard))
                try:
                    while not reaching.done() and not gone.done():
                        await say(ws, stream, ringback)
                        await asyncio.wait([reaching, gone], timeout=RINGBACK_S, return_when=asyncio.FIRST_COMPLETED)
                    if gone.done():
                        return None  # `finally` stops the other's phone
                    if reaching.result() == JOINED:  # Twilio takes the call from here
                        await asyncio.wait([gone], timeout=JOIN_S)
                        return None
                    await say(ws, stream, [])
                finally:
                    gone.cancel()
        except WebSocketDisconnect, RuntimeError:
            return None
        finally:
            await asyncio.to_thread(connector.left, sid)
            await asyncio.gather(reaching, return_exceptions=True)
        text = f"{unreached(ring.other)} Say your PIN, and tell me what to say."
        return Ring(ring.to, text, await asyncio.to_thread(connector.said, text))

    async def until_gone(heard: asyncio.Queue) -> None:
        while (await heard.get())[0] != "gone":
            pass

    async def with_room(ws: WebSocket, stream: str, room: Wire) -> None:
        """The call, with the speaker at home, until either hangs up."""
        down = Resampler(ROOM_RATE, PHONE_RATE)
        room.state(TALKING)

        async def to_room() -> None:
            while True:
                said = json.loads(await ws.receive_text())
                if said.get("event") == "media":
                    room.audio(mulaw_decode(base64.b64decode(said["media"]["payload"], validate=True)).tobytes())
                elif said.get("event") == "stop":
                    return

        async def to_phone() -> None:
            while not room.gone.is_set():
                try:
                    pcm = await asyncio.to_thread(room.heard.get, True, 0.5)
                except queue.Empty:
                    continue
                payload = base64.b64encode(mulaw_encode(down(np.frombuffer(pcm, np.int16)))).decode()
                await ws.send_text(json.dumps({"event": "media", "streamSid": stream, "media": {"payload": payload}}))

        tasks = [asyncio.create_task(t()) for t in (to_room, to_phone)]
        await asyncio.wait(tasks, timeout=MAX_TALK_S, return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def put_through(ws: WebSocket, stream: str, sid: str, number: str, ring: Ring) -> bool:
        """A call TARS made to put someone through. True if it comes to them talking to TARS instead: the other one
        wasn't reached, and they gave the PIN to leave a message."""
        try:
            if not await ask_to_talk(ws, stream, ring):
                return False
            if ring.room:
                await with_room(ws, stream, ring.room)
                return False
            if ring.then is None:  # the other one: Twilio takes the call once `finished`, or it's hung up
                await asyncio.to_thread(ring.finished.wait, JOIN_S)
                return False
            sorry = await hold(ws, stream, sid, ring)
            return sorry is not None and await tell_why(ws, stream, number, sorry)
        finally:
            ring.finished.set()

    async def leave(ws: WebSocket) -> None:
        with contextlib.suppress(RuntimeError):
            await ws.close()

    @app.websocket("/audio")
    async def audio(ws: WebSocket):
        await ws.accept()
        try:
            async with asyncio.timeout(START_S):
                while (first := json.loads(await ws.receive_text())).get("event") != "start":
                    pass
            begun = first["start"]
            sid, stream = str(begun["callSid"]), str(begun["streamSid"])
            good = gate.redeem(str(begun.get("customParameters", {}).get("token", "")), sid)
            number, ring = answered.pop(sid, (None, None))
            good = good and number is not None
        except TimeoutError, ValueError, KeyError, TypeError, AttributeError, WebSocketDisconnect:
            good = False
        if good and ring and ring.second:  # beside the call of whoever is waiting for them
            await put_through(ws, stream, sid, number, ring)
            await leave(ws)
            return
        if not good or busy.locked():
            await leave(ws)
            return
        async with busy, on_a_call():
            if ring and ring.asks:
                joins = await put_through(ws, stream, sid, number, ring)
            else:
                joins = await (tell_why(ws, stream, number, ring) if ring else ask_pin(ws, stream, number))
            if joins:
                call, over = Call(stream), threading.Event()
                theirs = partial(ticket, settings.who(number))
                threading.Thread(target=link_to_brain, args=(call, brain_url, theirs, over), daemon=True,
                                 name="call").start()  # fmt: skip
                with talking(settings.who(number), sid, call):
                    await carry(ws, stream, call, over)
            else:
                await leave(ws)

    @contextlib.contextmanager
    def talking(person: str | None, sid: str, call: Call):
        """While someone talks to TARS, they can be put through on this call."""

        def interject(text: str) -> None:
            if line := connector.said(text):
                call.interject(frames(line))

        if connector and person:
            connector.live = Live(person, sid, interject)
        try:
            yield
        finally:
            if connector:
                connector.live = None
                threading.Thread(target=connector.left, args=(sid,), daemon=True, name="call-left").start()

    @contextlib.asynccontextmanager
    async def on_a_call():
        """While a call goes on, TARS makes none."""
        if ringing:
            ringing.busy = True
        try:
            yield
        finally:
            if ringing:
                ringing.busy = False

    async def carry(ws: WebSocket, stream: str, call: Call, over: threading.Event) -> None:
        loop, out = asyncio.get_running_loop(), asyncio.Queue()

        def to_twilio(message: dict) -> None:
            with contextlib.suppress(RuntimeError):  # the server is stopping
                loop.call_soon_threadsafe(out.put_nowait, message)

        call.attach(stream, to_twilio)

        async def sending() -> None:
            while True:
                await ws.send_text(json.dumps(await out.get()))

        async def receiving() -> None:
            while True:
                said = json.loads(await ws.receive_text())
                event = said.get("event")
                if event == "media":
                    call.media(said["media"]["payload"])
                elif event == "mark":
                    call.mark(str(said["mark"]["name"]))
                elif event == "dtmf":
                    call.key(str(said["dtmf"]["digit"]))
                elif event == "stop":
                    return

        async def ended() -> None:
            while not over.is_set():
                await asyncio.sleep(0.5)

        tasks = [asyncio.create_task(t()) for t in (sending, receiving, ended)]
        try:
            await asyncio.wait(tasks, timeout=MAX_CALL_S, return_when=asyncio.FIRST_COMPLETED)
        finally:
            over.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(RuntimeError):
                await ws.close()

    return app


def wav(pcm: bytes, rate: int) -> bytes:
    """16-bit mono PCM as a WAV file."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return out.getvalue()


def in_tars_voice(make_voice: Callable[[], object], folder: Path, kind: str) -> dict[str, bytes]:
    """ASKING's lines in TARS's voice, as WAV files: made once for each voice (`kind` names it) and kept in `folder`.
    A line that can't be made now is left to Twilio's voice, and tried again at the next start."""
    made: dict[str, bytes] = {}
    voice = None
    for what, line in ASKING.items():
        path = folder / f"{what}-{hashlib.sha256(f'{kind}|{line}'.encode()).hexdigest()[:16]}.wav"
        try:
            if not path.exists():
                voice = voice or make_voice()
                folder.mkdir(parents=True, exist_ok=True)
                path.write_bytes(wav(b"".join(voice.stream(line)), voice.sample_rate))
            made[what] = path.read_bytes()
        except Exception as e:  # noqa: BLE001 - said; Twilio's voice asks instead
            print(f"(phone: couldn't say {line!r} in TARS's voice: {e!r})", flush=True)
    return made


def main() -> None:
    import argparse

    import scipy.signal  # noqa: F401 - over two seconds on a Pi, the first time: not in someone's first call
    import uvicorn
    import websockets.sync.client  # noqa: F401 - the same
    from dotenv import dotenv_values

    from .bodykeys import Tickets
    from .config import DEEPGRAM_KEY, load_config, with_keys
    from .stt import FluxCall
    from .wiring import api_key, env_keys, make_event_log, make_voice, phone_telegram

    parser = argparse.ArgumentParser(prog="python -m voice_assistant.phone")
    parser.add_argument("--port", type=int, default=8790)
    args = parser.parse_args()
    root = Path(__file__).parents[2]
    settings = Settings.read(dotenv_values(root / ".env"))
    cfg = load_config(root / "config.toml")
    if not cfg.bodies.enabled:
        raise wrong("a phone call is a body: it needs [bodies] enabled")
    events = make_event_log(cfg, root)
    tickets = Tickets(events.store)
    gate = Gate(settings.pin, kept=root / "voice_data" / "phone" / "lock.json")
    tell, ask = phone_telegram(cfg, root, events.store.folder, settings.person)
    if not tell:
        print("(phone: no Telegram chat for TARS_PHONE_PERSON: wrong PINs aren't told, and a lock stays until "
              "voice_data/phone/lock.json is deleted)", flush=True)  # fmt: skip

    def ask_to_unlock() -> None:
        def unlock() -> str:
            gate.unlock()
            return "Calls are unlocked."

        if ask:
            ask("Calls to TARS are locked after wrong PINs. Unlock them?", unlock)

    if gate.locked:
        ask_to_unlock()  # again: what was waiting went with the last run
    env, t = root / ".env", cfg.tts
    kind = f"{t.provider}|{t.model}|{t.voice}|{t.cartesia_voice}|{t.instructions}|{t.effect}"
    kind += f"|{t.piper_voice}" * (t.provider == "piper")  # and only then: the other voices' lines stay as they are
    kind += f"|{t.local_url}" * (t.provider == "local")

    def voice():
        return make_voice(with_keys(cfg, env_keys(env))[0], env)

    asking = in_tars_voice(voice, root / "voice_data" / "phone", kind)
    brain = f"ws://127.0.0.1:{cfg.bodies.port}"
    deepgram = api_key(env, DEEPGRAM_KEY) if DEEPGRAM_KEY in env_keys(env) else None
    if not deepgram:
        print("(phone: no Deepgram key: the PIN can only be keyed)", flush=True)

    def listen(event):
        return FluxCall(deepgram, cfg.stt, event)

    ringing = connector = None
    if settings.dialer and cfg.reminders.enabled:
        from .connecting import SOCKET
        from .control import Server
        from .events import person_key
        from .reminders import MESSAGE, VOICE, NewReminder, Reminders
        from .ringing import Caller

        ringing = Ringing(settings.dialer)

        def in_voice(text: str) -> bytes:
            speaks = voice()
            return wav(b"".join(speaks.stream(text)), speaks.sample_rate)

        reminders = Reminders.from_config(events.store, cfg.reminders)
        kept = root / "voice_data" / "phone" / "calls.json"
        chats = {who: t for who in settings.called if (t := phone_telegram(cfg, root, events.store.folder, who)[0])}

        def how_it_went(person: str, text: str) -> None:
            if post := next((t for who, t in chats.items() if person_key(who) == person_key(person)), None):
                post(text)
            else:  # no chat of theirs: said once at home
                news = NewReminder(MESSAGE, text, person, due=time.time(), needs_ack=False)
                reminders.add(news, VOICE)

        Caller(reminders, ringing, settings.called, in_voice, chats, how_it_went, kept).start()
        if settings.others:
            connector = Connector(settings.dialer, ringing, settings.called, in_voice, kept)
            Server(events.store.folder, connector.ops(), SOCKET)
        print(f"(phone: TARS can call {', '.join(settings.called)})", flush=True)
    ears = listen if deepgram else None
    app = make_app(settings, brain, tickets.issue, gate, asking, tell, ask_to_unlock, ears, ringing, connector)
    uvicorn.run(app, host="127.0.0.1", port=args.port, ws_max_size=64 * 1024, access_log=False)


if __name__ == "__main__":
    main()
