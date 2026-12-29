"""The calls TARS makes (docs/phone.md#tars-calling-you): a reminder asked for as a call ("call me at seven") rings its
person's phone when it's due. Part of the phone's service: phone.py answers for the call once it's picked up.

Only the PIN's holder and the people in TARS_PHONE_OTHERS are called, each on one number from .env, one call at a time
and MAX_A_DAY a day. A call that doesn't reach them is tried once more (reminders.CALL_TRIES), and then what it was for
goes to their Telegram chat, or, with none, is said aloud at home. Whoever has someone else called is told how it went.
"""

import json
import re
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .events import person_key
from .files import atomic_write
from .reminders import CALL, Reminders, call_line, name

RING_S = 25  # how long the phone rings: past it, many go to voicemail
ANSWER_S = 45.0  # from asking Twilio to its telling us it was answered
TELL_S = 90.0  # from its being answered to knowing whether they heard it
MAX_CALL_S = 1900  # a little past phone.MAX_CALL_S
MAX_A_DAY = 20
TOO_LATE_S = 15 * 60.0  # due longer ago than this (the service was off), nobody expects the phone to ring
EVERY_S = 2.0
REST_S = 30.0  # after the table fails
DAY_S = 86400.0
HOW = "Say got it, or your PIN to talk."

# "Got it", "okay thanks", "yep, I'm up": nothing but these, one of them from SURELY, as what's heard may be a
# voicemail's greeting, or someone saying "yeah?" as they pick up.
SURELY = frozenset(["got", "ok", "okay", "alright", "awake", "up"])
ALSO = frozenset(["it", "all", "right", "thanks", "thank", "you", "yes", "yeah", "yep", "sure", "great", "cool", "good",
                  "i'm", "i", "am", "will", "do", "bye", "tars", "perfect", "that", "one", "hey"])  # fmt: skip


def got_it(text: str) -> bool:
    said = re.sub(r"[^\w\s']", " ", text.lower().replace("’", "'")).split()
    return bool(SURELY.intersection(said)) and all(w in SURELY or w in ALSO for w in said)


CALL_ID = re.compile(r"CA\w+")
NUMBER = re.compile(r"\+[1-9]\d{6,14}")


def others(env: Mapping[str, str | None]) -> dict[str, str]:
    """TARS_PHONE_OTHERS ("Sam=+15550122, Kim=+15550133"): who else may call and be called, and their number.
    ValueError for anything else, and for a name or a number that's there twice, or is the PIN holder's."""
    people: dict[str, str] = {}
    names = {person_key(env.get("TARS_PHONE_PERSON"))}
    numbers = {n.strip() for n in (env.get("TARS_PHONE_ALLOWED") or "").split(",")}
    for entry in filter(None, (e.strip() for e in (env.get("TARS_PHONE_OTHERS") or "").split(","))):
        who, _, number = (part.strip() for part in entry.partition("="))
        if not who or not NUMBER.fullmatch(number):
            raise ValueError("TARS_PHONE_OTHERS must be like Sam=+15550122, Kim=+15550133")
        if person_key(who) in names or number in numbers:
            raise ValueError(f"TARS_PHONE_OTHERS: {who}'s name or number is there already")
        names.add(person_key(who))
        numbers.add(number)
        people[who] = number
    return people


@dataclass(frozen=True)
class Dialer:
    """Places a call with Twilio, from TARS's number; `answered` is asked what to do once it's answered. `host`: the
    API of the region the number's calls and the token are in."""

    account: str
    token: str = field(repr=False)
    number: str
    answered: str
    host: str = "api.twilio.com"

    def __call__(self, to: str, lasts_s: int = MAX_CALL_S) -> str:
        """The call's id. Raises RuntimeError, with Twilio's own reason, when it isn't placed."""
        fields = {"From": self.number, "To": to, "Url": self.answered, "Timeout": RING_S, "TimeLimit": lasts_s}
        return str(self._post("Calls.json", fields).get("sid", ""))

    def change(self, call: str, **fields) -> None:
        """Changes a call going on: what it does next (Twiml), or that it's over. Raises RuntimeError as well."""
        if not CALL_ID.fullmatch(call):
            raise RuntimeError("Twilio gave no id for the call")
        self._post(f"Calls/{call}.json", fields)

    def hang_up(self, call: str) -> None:
        """Ends it, ringing or answered; one that's over already is fine."""
        try:
            self.change(call, Status="completed")
        except RuntimeError as e:
            print(f"(phone: couldn't hang up: {e})", flush=True)

    def _post(self, what: str, fields: dict) -> dict:
        url = f"https://{self.host}/2010-04-01/Accounts/{self.account}/{what}"
        try:
            r = httpx.post(url, data=fields, auth=(self.account, self.token), timeout=15)
        except httpx.HTTPError as e:
            raise RuntimeError(f"Twilio couldn't be reached ({type(e).__name__})") from None
        try:
            said = r.json()
            if r.is_success:
                return said
            why = f"{said.get('code')}: {said.get('message')}"
        except ValueError, AttributeError:
            why = "no reason given"
        raise RuntimeError(f"Twilio refused the call: {r.status_code}, {why}")


class Ring:
    """One call being made, to the number `to`: what it says, in TARS's voice (`line`, a WAV file) or, without it, in
    Twilio's. `asks`: whether they'll be put through to someone (connecting.py), not told something; `then(call)`: what
    to do once they will, on a call held meanwhile, for `other`; `second`: it's the other one, rung while the first
    waits."""

    def __init__(self, to: str, text: str, line: bytes | None, asks: bool = False, lasts_s: int = MAX_CALL_S):
        self.to, self.text, self.line, self.asks, self.lasts_s = to, text, line, asks, lasts_s
        self.sid = ""  # the call's id, once it's placed
        self.then: Callable[[str], str] | None = None
        self.other, self.second = "", False
        self.room = None  # who they're put through to is on the speaker at home (speakercall.Wire)
        self.finished = threading.Event()  # nothing more to wait for: a call held may end
        self.answered, self.over = threading.Event(), threading.Event()
        self.reached = False

    def done(self, reached: bool) -> None:
        """What came of it. Said before it's answered (nobody waits for it any more), it isn't answered."""
        self.reached = reached
        self.over.set()
        self.answered.set()


class Ringing:
    """The call being made, between the thread making it and the server, which is told when it's answered."""

    def __init__(self, dialer: Dialer):
        self._dialer, self._lock, self._one = dialer, threading.Lock(), threading.Lock()
        self._now: Ring | None = None
        self.busy = False  # a call is going on, either way (phone.py says)

    def ring(self, to: str, text: str, line: bytes | None) -> bool:
        """Calls `to`, and whether they were reached: known as soon as they have been, though they may talk on."""
        return self.make(Ring(to, text, line))

    def make(self, ring: Ring) -> bool:
        """`ring`, one at a time: a second waits for the first to be over."""
        with self._one:
            return self._make(ring)

    def _make(self, ring: Ring) -> bool:
        with self._lock:
            self._now = ring
        try:
            ring.sid = self._dialer(ring.to, ring.lasts_s) or ""
            if not ring.answered.wait(ANSWER_S):
                print("(phone: nobody answered)", flush=True)
                return False
            ring.over.wait(TELL_S)
            if not ring.reached:
                print("(phone: answered, but nobody said they got it, gave the PIN or heard it all)", flush=True)
            return ring.reached
        finally:
            with self._lock:
                self._now = None

    def picked_up(self, to: str, beside: bool = False) -> Ring | None:
        """The call being made to `to`, once: None if there's none, or it was answered already. `beside`: a call is
        going on, so only the second of two being put through is."""
        with self._lock:
            ring = self._now
            if ring is None or to != ring.to or ring.answered.is_set() or (beside and not ring.second):
                return None
            ring.answered.set()
            return ring


def calls_today(kept: Path, now: float) -> list[float]:
    """When TARS called in the last day, as kept in the file `kept`."""
    if not kept.exists():
        return []
    try:
        return [t for t in json.loads(kept.read_text()) if now - DAY_S < t]
    except (OSError, ValueError, TypeError) as e:
        print(f"(phone: couldn't read {kept}: {e!r})", flush=True)
        return []


def count_call(kept: Path, calls: list[float], now: float) -> None:
    kept.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(kept, json.dumps([*calls, now]))


class Caller:
    """Calls with each reminder due on a call. `people`: whom it can call, and their numbers. `voice(text)`: it said in
    TARS's voice, as a WAV file. `chats`: who has a Telegram chat, for what a call couldn't tell them. `tell(person,
    text)`: tells whoever had someone else called how it went. `kept`: when it called, for MAX_A_DAY."""

    def __init__(
        self,
        reminders: Reminders,
        ringing: Ringing,
        people: Mapping[str, str],
        voice: Callable[[str], bytes],
        chats: Collection[str],
        tell: Callable[[str, str], None],
        kept: Path,
        clock: Callable[[], float] = time.time,
    ):
        self._reminders, self._ringing, self._voice, self._tell = reminders, ringing, voice, tell
        self._numbers = {person_key(who): number for who, number in people.items()}
        self._chats = {person_key(who) for who in chats}
        self._kept, self._clock = kept, clock

    def start(self) -> None:
        def loop() -> None:
            while True:
                rest = EVERY_S
                try:
                    self.step()
                except Exception as e:  # noqa: BLE001 - the table, or the disk: tried again after a rest
                    print(f"(phone: couldn't see to the calls to make: {e!r})", flush=True)
                    rest = REST_S
                time.sleep(rest)

        threading.Thread(target=loop, daemon=True, name="caller").start()

    def step(self) -> None:
        """Makes the first call that's due, if any, and sees it through."""
        now = self._clock()
        due = [r for r in self._reminders.active(CALL) if r["next_at"] is not None and r["next_at"] <= now]
        for r in due:
            if r["tries"] >= r["max_tries"]:
                self._give_up(r, "they weren't reached")
            elif now - r["next_at"] > TOO_LATE_S:
                self._give_up(r, "it was due too long ago")
            elif person_key(r["for_name"]) not in self._numbers:
                self._give_up(r, "it's for nobody TARS can call")
            elif self._ringing.busy:
                return
            elif len(calls := calls_today(self._kept, now)) >= MAX_A_DAY:
                self._give_up(r, f"that's {MAX_A_DAY} calls in a day")
            else:
                self._call(r, calls, now)
                return

    def _call(self, r: dict, calls: list[float], now: float) -> None:
        text = f"{call_line(r)} {HOW}"
        try:
            said = self._voice(text)
        except Exception as e:  # noqa: BLE001 - Twilio's voice says it
            print(f"(phone: couldn't say why it's calling in TARS's voice: {e!r})", flush=True)
            said = None
        count_call(self._kept, calls, now)  # before it rings: stopped halfway, it doesn't ring over and over
        self._reminders.said(r["id"], now)
        who = r["for_name"]
        print(f"(phone: calling {who} with reminder {r['id']})", flush=True)
        try:
            reached = self._ringing.ring(self._numbers[person_key(who)], text, said)
        except RuntimeError as e:
            print(f"(phone: {e})", flush=True)
            reached = False
        if reached:
            self._reminders.ack(r["id"], who, CALL)
            print(f"(phone: reminder {r['id']} said on the call)", flush=True)
            self._told(r, f"{name(who)} got your message on the phone")
        elif r["tries"] + 1 >= r["max_tries"]:
            self._give_up(r, "they weren't reached")

    def _give_up(self, r: dict, why: str) -> None:
        chat = person_key(r["for_name"]) in self._chats
        if self._reminders.not_reached(r["id"], chat, self._clock()):
            where = "goes to their Telegram chat" if chat else "is said aloud at home"
            print(f"(phone: reminder {r['id']} {where}: {why})", flush=True)
            instead = "I'm sending it to their Telegram chat" if chat else "I'm saying it aloud at home"
            self._told(r, f"I couldn't reach {name(r['for_name'] or 'them')} on the phone, so {instead}")

    def _told(self, r: dict, how: str) -> None:
        """Tells whoever had someone else called how it went, if it's known who that was."""
        if person_key(r["from_name"]) in (None, person_key(r["for_name"])):
            return
        try:
            self._tell(r["from_name"], f'{how}: "{r["text"]}"')
        except Exception as e:  # noqa: BLE001 - only the news of it
            print(f"(phone: couldn't say how the call went: {e!r})", flush=True)
