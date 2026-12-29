"""Two people put through to each other on the phone (docs/phone.md#putting-two-people-through): "connect me to Sam".

The tool (Connect) is the brain's, in whichever process it runs in; it asks the phone's service (phone.py) over a socket
of its own in the event log's folder, as control.py's. There a Connector rings whoever asked, unless they're on a call
with TARS already, and once they've said okay, the other one, who is asked too: so nobody is put through to a voicemail,
and nobody by surprise. Then Twilio joins the two calls, and TARS is on neither: it hears nothing they say.
"""

import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import control
from .events import known_as, person_key
from .reminders import name
from .ringing import MAX_A_DAY, Dialer, Ring, Ringing, calls_today, count_call
from .toolbox import CHANGES, Toolset, one_tool

if TYPE_CHECKING:
    from .speakercall import Desk

SOCKET = "phone.sock"  # in the event log's folder
OP, ROOM = "connect", "room"  # its ops: two phones, or one and the speaker at home (speakercall.py)
MAX_TALK_S = 4 * 3600  # how long two people may talk: the most Twilio lets a call last by default
JOINED, UNREACHED, FAILED = "joined", "unreached", "failed"

# "Okay", "yes please", "sure, put them through": nothing but these, one of them from AGREES. A voicemail's greeting has
# more in it.
AGREES = frozenset(["ok", "okay", "yes", "yeah", "yep", "sure", "alright", "please"])
ALSO = frozenset(["it", "all", "right", "thanks", "thank", "you", "go", "ahead", "put", "them", "him", "her", "through",
                  "great", "cool", "good", "hi", "hey", "hello", "tars", "i'm", "here", "of", "course"])  # fmt: skip


def agreed(text: str) -> bool:
    said = re.sub(r"[^\w\s']", " ", text.lower().replace("’", "'")).split()
    return bool(AGREES.intersection(said)) and all(w in AGREES or w in ALSO for w in said)


@dataclass
class Live:
    """Someone talking to TARS on the phone now: `say(text)` says a line of TARS's own to them."""

    person: str
    call: str
    say: Callable[[str], None]


class Connector:
    """The phone service's side. `numbers`: whom TARS can call. `voice(text)`: it said in TARS's voice, as a WAV file.
    `kept`: when TARS called (ringing.calls_today), as every call it makes counts towards MAX_A_DAY."""

    def __init__(
        self,
        dialer: Dialer,
        ringing: Ringing,
        numbers: Mapping[str, str],
        voice: Callable[[str], bytes],
        kept: Path,
        clock: Callable[[], float] = time.time,
    ):
        self._dialer, self._ringing, self._voice, self._kept, self._clock = dialer, ringing, voice, kept, clock
        self._numbers = {person_key(who): (who, number) for who, number in numbers.items()}
        self._lock, self._going = threading.Lock(), False
        self._second: Ring | None = None  # the other one's phone, ringing
        self._first = ""  # the call they'd be joined to
        self._over: deque[str] = deque(maxlen=20)  # calls that ended: nobody is rung for one any more
        self.live: Live | None = None  # phone.py says

    def ops(self) -> dict[str, control.Op]:
        return {OP: self.connect, ROOM: self.from_room}

    def connect(self, asked: dict) -> dict:
        """Starts it, and answers at once: {"ok": True, "on_this_call": ...}, or control.Refused."""
        one, other = (self._numbers.get(person_key(str(asked.get(k) or ""))) for k in ("caller", "to"))
        if one is None or other is None or one == other:
            raise control.Refused("unknown")
        if len(calls_today(self._kept, self._clock())) + 2 > MAX_A_DAY:
            raise control.Refused("too many")
        live = self.live
        here = live is not None and person_key(live.person) == person_key(one[0])
        with self._lock:
            if self._going or (self._ringing.busy and not here):
                raise control.Refused("busy")
            self._going = True
        work = (lambda: self._from_call(live, other[0])) if here else (lambda: self._ring_first(one[0], other[0]))
        threading.Thread(target=self._do, args=(work,), daemon=True, name="connect").start()
        return {"ok": True, "on_this_call": here}

    def from_room(self, asked: dict) -> dict:
        """Rings someone for the speaker at home. The connection carries the call from then on."""
        other = self._numbers.get(person_key(str(asked.get("to") or "")))
        if other is None:
            raise control.Refused("unknown")
        if len(calls_today(self._kept, self._clock())) + 1 > MAX_A_DAY:
            raise control.Refused("too many")
        if self._going or self._ringing.busy:
            raise control.Refused("busy")

        def keep(sock) -> None:  # only once the answer has gone, so one who's left holds nothing up
            with self._lock:
                if self._going:
                    return
                self._going = True
            self._do(lambda: self._room_call(sock, asked.get("caller"), other[0]))

        return {"ok": True, "keep": keep}

    def _room_call(self, sock, caller: str | None, other: str) -> None:
        from .speakercall import OVER, Wire

        wire = Wire(sock)
        try:
            who = f"I have {name(caller)} for you, on the speaker" if caller else "I have someone at home for you"
            ring = self._ring(other, f"Hi {name(other)}, it's TARS. {who}. Say okay, and I'll put them through.")
            ring.room = wire
            wire.start(lambda: ring.done(False))  # hung up at home as it rang
            if wire.gone.is_set() or not self._ringing.make(ring):
                if ring.sid:
                    self._dialer.hang_up(ring.sid)
                wire.state(UNREACHED)
                return
            print("(phone: on the speaker at home)", flush=True)
            ring.finished.wait(MAX_TALK_S)
            self._dialer.hang_up(ring.sid)  # over already, if they were the one to hang up
            wire.state(OVER)
        except Exception:
            wire.state(FAILED)
            raise
        finally:
            wire.close()
            wire.gone.wait(5)  # the socket is this connection's until what was said has gone

    def _do(self, work: Callable[[], None]) -> None:
        try:
            work()
        except Exception as e:  # noqa: BLE001 - Twilio, mostly: they aren't put through
            print(f"(phone: couldn't put them through: {e!r})", flush=True)
        finally:
            with self._lock:
                self._going = False

    def _from_call(self, live: Live, other: str) -> None:
        if self.reach(live.call, live.person, other) != JOINED:
            live.say(unreached(other))

    def _ring_first(self, one: str, other: str) -> None:
        text = f"Hi {name(one)}, it's TARS. Say okay, and I'll get {name(other)} on the line."
        ring = self._ring(one, text)
        ring.then = lambda call: self.reach(call, one, other)
        ring.other = other
        if not self._ringing.make(ring):
            print(f"(phone: {one} didn't take the call to be put through)", flush=True)
            return
        ring.finished.wait(MAX_TALK_S)  # phone.py holds them while the other's rung

    def _ring(self, who: str, text: str) -> Ring:
        person, number = self._numbers[person_key(who)]
        line = self.said(text)
        now = self._clock()
        count_call(self._kept, calls_today(self._kept, now), now)
        print(f"(phone: calling {person} to put someone through)", flush=True)
        return Ring(number, text, line, asks=True, lasts_s=MAX_TALK_S)

    def said(self, text: str) -> bytes | None:
        try:
            return self._voice(text)
        except Exception as e:  # noqa: BLE001 - Twilio's voice says it, or nobody
            print(f"(phone: couldn't say {text!r} in TARS's voice: {e!r})", flush=True)
            return None

    def reach(self, call: str, one: str, other: str) -> str:
        """Rings `other` and, if they'll talk, joins them to `one`'s `call`: JOINED, UNREACHED or FAILED."""
        text = f"Hi {name(other)}, it's TARS. I have {name(one)} for you. Say okay, and I'll put them through."
        ring = self._ring(other, text)
        ring.second = True
        with self._lock:
            if call in self._over:  # they hung up as the line was being made
                return UNREACHED
            self._second, self._first = ring, call
        try:
            if not self._ringing.make(ring):
                self._dialer.hang_up(ring.sid)
                return UNREACHED
            return self._join(call, ring.sid)
        except RuntimeError as e:
            print(f"(phone: {e})", flush=True)
            self._dialer.hang_up(ring.sid)
            return FAILED
        finally:
            with self._lock:
                self._second, self._first = None, ""
            ring.finished.set()

    def _join(self, call: str, other: str) -> str:
        """Both calls into one conference, which ends when either hangs up. The one who was rung goes first: if the
        other has gone meanwhile, they're hung up rather than left in it alone."""
        room = f"tars-{secrets.token_hex(12)}"
        conference = f'<Conference beep="false" waitUrl="" endConferenceOnExit="true" maxParticipants="2">{room}'
        twiml = f"<Response><Dial>{conference}</Conference></Dial></Response>"
        self._dialer.change(other, Twiml=twiml)
        self._dialer.change(call, Twiml=twiml)
        print("(phone: put through)", flush=True)
        return JOINED

    def left(self, call: str) -> None:
        """`call` is over: if someone was being rung for it, they aren't any more."""
        with self._lock:
            self._over.append(call)
            ring = self._second if call == self._first else None
        if ring:
            ring.done(False)


def unreached(other: str) -> str:
    return f"I couldn't get {name(other)}. I can pass on a message."


# The brain's side

SPEAKER, PHONE = "speaker", "phone"  # where whoever asked talks

RULES = (
    "Phone calls between people: connect puts whoever is speaking through to someone else on the phone, to talk to "
    'them themselves ("connect me to Sam", "get Sam on the phone", "call Sam"). To have someone told something '
    "(\"call Sam and say dinner's ready\"), that's the remind tool's call instead. Once it's started, say so in a "
    "few words, and never that they've been reached."
)
WHY_NOT = {
    "busy": "a call is going on already, so nobody was rung; they can try again in a minute",
    "too many": f"TARS has made as many calls as it may in a day ({MAX_A_DAY}), so nobody was rung",
    "unknown": "TARS can't put those two through",
}


class Connect:
    """The brain's tool. `ask(op, **args)`: the phone service's answer (control.ask). `people`: whom TARS can call."""

    rules = RULES
    can = "put people through to each other on the phone, with the connect tool"
    needs = "talking to someone on the phone"

    def __init__(self, people: Sequence[str], ask: Callable[..., dict], desk: Desk | None = None):
        """`desk`: where a call for the speaker at home is left (speakercall.py); None: there's no speaker here."""
        self._people, self._ask, self._desk = list(people), ask, desk
        self.tool = {
            "type": "function",
            "name": "connect",
            "description": "Put whoever is speaking through to someone on the phone, to talk to them themselves. TARS "
            "rings them both and joins the calls.",
            "strict": True,
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["to", "caller"],
                "properties": {
                    "to": {"type": "string", "enum": self._people, "description": "Who they want to talk to."},
                    "caller": {
                        "type": ["string", "null"],
                        "enum": [*self._people, None],
                        "description": "Whose phone to ring first, only if they said; null: whoever is speaking.",
                    },
                },
            },
        }

        if desk:
            parameters = self.tool["parameters"]
            parameters["required"].append("on")
            parameters["properties"]["on"] = {
                "type": "string",
                "enum": [SPEAKER, PHONE],
                "description": "speaker: hands-free, on TARS's own speaker at home, as when someone at home says 'call "
                "Sam'. phone: on their own phone, when they say so ('connect me', 'put me through', 'on my phone').",
            }

    def toolset(self) -> Toolset:
        return one_tool(self, CHANGES, "error: couldn't start the call ({e!r}); nobody was rung")

    def call(self, args, request) -> str:
        args = args if isinstance(args, dict) else {}
        to, caller = self._who(args.get("to")), self._who(args.get("caller") or getattr(request, "speaker", None))
        if to is None:
            return f"error: TARS can only call {' or '.join(self._people)}"
        if args.get("on") == SPEAKER and self._at_speaker(request) and to != caller:
            from .speakercall import Asked

            self._desk.ask(Asked(to, caller))
            return f"started: {to}'s phone rings once you've said so, and they talk on the speaker here. Say only that"
        if caller is None:
            return "error: it isn't known who's speaking; ask whose phone to ring"
        if caller == to:
            return "error: they can't be put through to themselves; ask who they want to talk to"
        try:
            answer = self._ask(OP, caller=caller, to=to)
        except control.Refused as e:
            return f"refused: {WHY_NOT.get(e.why, WHY_NOT['unknown'])}"
        except control.Unavailable:
            return "error: the phone's service isn't running, so nobody was rung"
        if answer.get("on_this_call"):
            return (
                f"started: ringing {to} now, and they're joined to this call if they take it, when you leave it; if "
                "they don't, they're told. Say only that you're ringing them"
            )
        return f"started: {caller}'s own phone rings first, and once they've picked up, {to}'s. Say that in a few words"

    def _at_speaker(self, request) -> bool:
        """Whether it was said aloud to the microphone whose speaker can hold a call."""
        room = getattr(request, "room", "")
        return bool(self._desk and getattr(request, "by_voice", False) and room in ("", self._desk.room))

    def _who(self, given: str | None) -> str | None:
        whom = person_key(known_as(given, self._people))
        return next((p for p in self._people if whom and person_key(p) == whom), None)
