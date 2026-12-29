"""Reminders, timers and messages: set by voice or on the web UI, said aloud when they're due, and said again until
someone acknowledges them, if they wait for that.

The assistant says them, the brain's tools set them, and the web UI does both, all through Reminders, over one table
in the event database (store.REMINDERS). The web UI is another process, so the assistant reads the table again
rather than keeping it in memory. See docs/reminders.md.
"""

import dataclasses
import math
import re
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as clock_time

from .config import RemindersConfig, is_quiet
from .events import DAY_S, known_as, person_key
from .store import Store

TIMER, REMINDER, MESSAGE = "timer", "reminder", "message"
KINDS = (TIMER, REMINDER, MESSAGE)
SCHEDULED, WAITING, ACKNOWLEDGED, SAID, MISSED, CANCELLED = (
    "scheduled",  # not said yet
    "waiting",  # said, waiting for an acknowledgement, and said again until then
    "acknowledged",
    "said",  # said once; it didn't wait for an acknowledgement
    "missed",  # said max_tries times and never acknowledged
    "cancelled",
)
ACTIVE = (SCHEDULED, WAITING)
CANCELLABLE = ACTIVE
SNOOZABLE = (*ACTIVE, MISSED)  # a missed one can be put off and tried again
VOICE, WEB, TELEGRAM = "voice", "web", "telegram"  # how one was set or acknowledged; VOICE and TELEGRAM are also
# where it's said: aloud at home, or in its person's Telegram chat
CALL = "phone"  # where one is said too: on a call TARS makes to its person (ringing.py), who can say "got it" there
ADD, CANCEL, SNOOZE = "add", "cancel", "snooze"  # a Change

# Reminders and messages are said again every 5 minutes, 4 times at most. A timer rings like a kitchen timer until
# someone turns it off: a chime every 10 s (TARS listens in between, since it can't hear while it makes a sound), its
# line on the first ring and about once a minute after, for at most 15 minutes.
REPEAT_EVERY_S = 300.0
MAX_TRIES = 4
TIMER_EVERY_S = 10.0
TIMER_RING_S = 15 * 60.0
SAY_TIMER_EVERY = 6  # rings
MIN_REPEAT_S = 30.0
MIN_TIMER_EVERY_S = 5.0
MAX_TRIES_LIMIT = 30
MAX_RINGS = 360
MAX_AHEAD_S = 366 * 24 * 3600
# A reminder posted to a chat stays in the list the model sees for this long, so "remind me again in ten minutes" in
# the chat can snooze it.
POSTED_WITHIN_S = 60 * 60.0
# Said later than this after its time (TARS was off, or busy in a long conversation), a reminder says when it was due.
LATE_S = 90.0
MAX_TEXT = 300
# One said on a call rings this many times, this far apart, and then goes to its person's chat.
CALL_TRIES = 2
CALL_AGAIN_S = 120.0
ASKED_TO_CALL = "you asked me to call"  # why TARS calls, when they gave no reason
# What line() says around a reminder's text ("Alon, a reminder from Stacey: "). A model setting one like a reminder in
# the list it's shown copies it now and then, and TARS would then say it twice.
SPOKEN_FRAME = re.compile(
    r"^\s*(?:[\w'-]+(?:\s[\w'-]+)?,\s+)?(?:a\s+)?(?:reminder|message)(?:\s+from\s+[\w'-]+(?:\s[\w'-]+)?)?\s*:\s*",
    re.IGNORECASE,
)
# Two reminders this close together, of the same kind, for the same person and about the same thing, are one.
SAME_TIME_S = 60.0
# A phone joins the Wi-Fi a little before its person is through the door ([presence]): a message waiting for them is
# said this long after their phone comes home, unless they speak to TARS first.
ARRIVAL_GRACE_S = 60.0
CAME_IN_GAP_S = 8.0  # after someone comes in, their waiting messages: a "welcome home" skill speaks first


@dataclass
class NewReminder:
    """What someone asked for, before it's checked. `due` is a Unix time; None = when `for_name` is next heard."""

    kind: str
    text: str | None = None
    for_name: str | None = None
    from_name: str | None = None
    due: float | None = None
    needs_ack: bool = True
    repeat_every_s: float | None = None  # None: the configured default
    max_tries: int | None = None


class Reminders:
    def __init__(
        self,
        store: Store,
        repeat_every_s: float = REPEAT_EVERY_S,
        max_tries: int = MAX_TRIES,
        timer_ring_s: float = TIMER_RING_S,
    ):
        self.store = store
        self.repeat_every_s, self.max_tries = repeat_every_s, max_tries
        self.timer_ring_s = timer_ring_s

    @classmethod
    def from_config(cls, store: Store, cfg: RemindersConfig) -> Reminders:
        return cls(store, cfg.repeat_every_min * 60, cfg.max_tries, cfg.timer_ring_min * 60)

    def add(
        self,
        new: NewReminder,
        set_via: str,
        voices: Collection[str] = (),
        conversation_id: int | None = None,
        now: float | None = None,
        channel: str = VOICE,
        phones: Collection[str] = (),
    ) -> int:
        """Raises ValueError, saying what's wrong, for anything that can't be done. `voices` and `phones`: the names
        TARS knows by voice and by phone, one of which waiting until someone's back needs. `channel`: where it's said,
        VOICE, TELEGRAM or CALL."""
        now = time.time() if now is None else now
        r = self.check(new, voices, now, phones)
        if channel not in (VOICE, TELEGRAM, CALL):
            raise ValueError(f"it can be said aloud, on Telegram or on a call, not {channel!r}")
        if channel != VOICE and r.due is None:
            raise ValueError("waiting until someone's back needs their voice, so it's said aloud")
        if channel == CALL:  # a timer doesn't ring a phone every 10 s, and a call nobody took is tried again
            r = dataclasses.replace(r, needs_ack=True, repeat_every_s=CALL_AGAIN_S, max_tries=CALL_TRIES)
        return self.store.write(
            "INSERT INTO reminders (created, kind, text, for_name, from_name, set_via, conversation_id, due, "
            "needs_ack, repeat_every_s, max_tries, status, next_at, channel) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                now,
                r.kind,
                r.text,
                r.for_name,
                r.from_name,
                set_via,
                conversation_id,
                r.due,
                int(r.needs_ack),
                r.repeat_every_s,
                r.max_tries,
                SCHEDULED,
                r.due,
                channel,
            ),
        )

    def check(
        self, new: NewReminder, voices: Collection[str] = (), now: float | None = None, phones: Collection[str] = ()
    ) -> NewReminder:
        """The reminder tidied up and with its defaults, or ValueError saying what's wrong."""
        now = time.time() if now is None else now
        if new.kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        text = " ".join((new.text or "").split())[:MAX_TEXT] or None
        for_name = " ".join((new.for_name or "").split()) or None
        # As TARS knows them, when it's someone it does: "Stacy", as a model spelled what it heard, is Stacey.
        for_name = known_as(for_name, [*voices, *phones]) or for_name
        from_name = " ".join((new.from_name or "").split()) or None
        if new.kind != TIMER and not text:
            raise ValueError(f"a {new.kind} needs something to say")
        if new.kind == MESSAGE and not for_name:
            raise ValueError("a message needs someone it's for")
        if not all(math.isfinite(x) for x in (new.due, new.repeat_every_s, new.max_tries) if x is not None):
            raise ValueError("the numbers must be real numbers")
        if new.due is None:
            if not for_name:
                raise ValueError("it needs a time, or someone to wait for")
            if person_key(for_name) not in {person_key(v) for v in [*voices, *phones]}:
                known = "voice or phone" if phones else "voice"
                raise ValueError(
                    f"TARS doesn't know {for_name}'s {known} yet, so it can't wait until they're back; give a time"
                )
        elif new.due < now - LATE_S:
            raise ValueError("that time has already passed")
        elif new.due > now + MAX_AHEAD_S:
            raise ValueError("that's more than a year away")
        if new.kind == TIMER:  # rings until someone turns it off, whatever was asked
            repeat = TIMER_EVERY_S if new.repeat_every_s is None else new.repeat_every_s
            tries = math.ceil(self.timer_ring_s / repeat) if new.max_tries is None else new.max_tries
            if repeat < MIN_TIMER_EVERY_S:
                raise ValueError(f"a timer can ring at most every {MIN_TIMER_EVERY_S:.0f} seconds")
            if not 1 <= tries <= MAX_RINGS:
                raise ValueError(f"a timer can ring 1 to {MAX_RINGS} times")
            return NewReminder(new.kind, text, for_name, from_name, new.due, True, repeat, tries)
        repeat = self.repeat_every_s if new.repeat_every_s is None else new.repeat_every_s
        tries = self.max_tries if new.max_tries is None else new.max_tries
        if repeat < MIN_REPEAT_S:
            raise ValueError(f"it can be said again at most every {MIN_REPEAT_S:.0f} seconds")
        if not 1 <= tries <= MAX_TRIES_LIMIT:
            raise ValueError(f"it can be said 1 to {MAX_TRIES_LIMIT} times")
        return NewReminder(new.kind, text, for_name, from_name, new.due, bool(new.needs_ack), repeat, tries)

    def get(self, reminder_id: int) -> dict | None:
        return self.store.row("SELECT * FROM reminders WHERE id=?", (reminder_id,))

    def all(self, limit: int = 200) -> list[dict]:
        """The active ones first, soonest first; then the rest, newest first."""
        marks = _marks(ACTIVE)
        return self.store.rows(
            f"SELECT * FROM reminders ORDER BY status IN ({marks}) DESC, "
            f"CASE WHEN status IN ({marks}) THEN coalesce(next_at, 1e18) ELSE -created END LIMIT ?",
            (*ACTIVE, *ACTIVE, limit),
        )

    def active(self, channel: str | None = None) -> list[dict]:
        """`channel`: only those said there (VOICE, TELEGRAM or CALL); None for all."""
        only = " AND channel=?" if channel else ""
        return self.store.rows(
            f"SELECT * FROM reminders WHERE status IN ({_marks(ACTIVE)}){only} ORDER BY coalesce(next_at, 1e18), id",
            (*ACTIVE, *([channel] if channel else [])),
        )

    def posted(self, since: float) -> list[dict]:
        """Posted to their Telegram chat, or said on a call they took, since `since`, and not changed since: the most
        recent last."""
        return self.store.rows(
            "SELECT * FROM reminders WHERE ((status=? AND channel=?) OR (status=? AND channel=?)) AND last_said > ? "
            "ORDER BY last_said, id",
            (SAID, TELEGRAM, ACKNOWLEDGED, CALL, since),
        )

    def waiting(self) -> list[dict]:
        """Said aloud, and waiting for someone to acknowledge them: the most recently said first."""
        return self.store.rows(
            "SELECT * FROM reminders WHERE status=? AND channel=? ORDER BY last_said DESC, id DESC", (WAITING, VOICE)
        )

    def next_at(self) -> float | None:
        rows = self.store.rows(f"SELECT min(next_at) AS t FROM reminders WHERE status IN ({_marks(ACTIVE)})", ACTIVE)
        return rows[0]["t"]

    def due(self, now: float | None = None, channel: str = VOICE) -> list[dict]:
        """What to say now, aloud or (`channel` TELEGRAM) on Telegram. One said max_tries times and still not
        acknowledged is Missed instead."""
        now = time.time() if now is None else now
        marks = _marks(ACTIVE)
        with self.store.transaction() as db:
            db.execute(
                f"UPDATE reminders SET status=?, next_at=NULL WHERE status IN ({marks}) AND next_at <= ? "  # nosec B608  # only placeholders
                "AND tries >= max_tries AND channel=?",
                (MISSED, *ACTIVE, now, channel),
            )
            rows = db.execute(
                f"SELECT * FROM reminders WHERE status IN ({marks}) AND next_at <= ? AND channel=? "  # nosec B608  # only placeholders
                "ORDER BY next_at, id",
                (*ACTIVE, now, channel),
            ).fetchall()
        return [dict(r) for r in rows]

    def overdue(self, before: float, channel: str = TELEGRAM) -> list[dict]:
        """Active ones that were due there before `before`: on Telegram, those waiting while nothing posts them."""
        return self.store.rows(
            f"SELECT * FROM reminders WHERE status IN ({_marks(ACTIVE)}) AND channel=? AND next_at < ? "
            "ORDER BY next_at",
            (*ACTIVE, channel, before),
        )

    def held_for(self, name: str | None) -> list[dict]:
        """Messages waiting until `name`'s voice is heard."""
        if not person_key(name):
            return []
        rows = self.store.rows(
            "SELECT * FROM reminders WHERE status=? AND due IS NULL AND tries=0 AND channel=? ORDER BY id",
            (SCHEDULED, VOICE),
        )
        return [r for r in rows if person_key(r["for_name"]) == person_key(name)]

    def said(self, reminder_id: int, now: float | None = None) -> None:
        """It was just said: once and done, or again in repeat_every_s unless someone acknowledges it."""
        now = time.time() if now is None else now
        self.store.write(
            "UPDATE reminders SET tries=tries+1, last_said=?, "
            "status=CASE WHEN needs_ack THEN ? ELSE ? END, "
            "next_at=CASE WHEN needs_ack THEN ? + repeat_every_s ELSE NULL END "
            f"WHERE id=? AND status IN ({_marks(ACTIVE)})",
            (now, WAITING, SAID, now, reminder_id, *ACTIVE),
        )

    def delivered(self, reminder_id: int, now: float | None = None) -> None:
        """It was just posted to its person's Telegram chat: said, once. A phone keeps the message until it's read,
        so it isn't sent again, and nothing there says when it's been read."""
        now = time.time() if now is None else now
        self.store.write(
            f"UPDATE reminders SET tries=tries+1, last_said=?, status=?, next_at=NULL WHERE id=? "
            f"AND status IN ({_marks(ACTIVE)})",
            (now, SAID, reminder_id, *ACTIVE),
        )

    def to_report(self, now: float | None = None) -> list[dict]:
        """Set in a chat and said aloud at home, with news for that chat: said, acknowledged or missed since it was
        last told. Only ones said in the last day, so an old one changed on the web UI doesn't turn up."""
        now = time.time() if now is None else now
        return self.store.rows(
            "SELECT * FROM reminders WHERE set_via=? AND channel=? AND status IN (?, ?, ?, ?) "
            "AND (reported IS NULL OR reported != status) AND last_said > ? ORDER BY id",
            (TELEGRAM, VOICE, WAITING, SAID, ACKNOWLEDGED, MISSED, now - DAY_S),
        )

    def reported(self, reminder_id: int, status: str) -> None:
        self.store.write("UPDATE reminders SET reported=? WHERE id=?", (status, reminder_id))

    def say_aloud(self, reminder_id: int) -> bool:
        """One due on Telegram that can't be posted (its person has no chat there any more, or the chat turned the bot
        down for good): said aloud at home instead, like any reminder there, waiting for "got it" if it was set to.
        It stays aloud, so one moved to the chat because its person was out (to_chat) can't bounce back."""
        return self._change(
            f"UPDATE reminders SET channel=?, kept_aloud=1 WHERE id=? AND status IN ({_marks(ACTIVE)})",
            (VOICE, reminder_id, *ACTIVE),
        )

    def to_chat(self, reminder_id: int) -> bool:
        """One due aloud whose person is out ([presence]): posted to their Telegram chat instead, once, like one set
        there. The Telegram service posts it, and says it aloud after all if it can't."""
        return self._change(
            "UPDATE reminders SET channel=? WHERE id=? AND channel=? AND kept_aloud=0 "
            f"AND status IN ({_marks(ACTIVE)})",
            (TELEGRAM, reminder_id, VOICE, *ACTIVE),
        )

    def not_reached(self, reminder_id: int, chat: bool, now: float | None = None) -> bool:
        """One to be said on a call that couldn't be: due now in its person's Telegram chat (`chat`), or aloud at home,
        with its tries to come."""
        now = time.time() if now is None else now
        return self._change(
            "UPDATE reminders SET channel=?, kept_aloud=?, status=?, tries=0, next_at=? WHERE id=? AND channel=? "
            f"AND status IN ({_marks(ACTIVE)})",
            (TELEGRAM if chat else VOICE, int(not chat), SCHEDULED, now, reminder_id, CALL, *ACTIVE),
        )

    def arrived(self, name: str, at: float, sooner: bool = False) -> list[int]:
        """`name` just came home ([presence]): their messages waiting until they're back are due at `at`, said aloud
        like any reminder, unless they're heard first. `sooner`: ones already due later (their phone came home a
        moment ago) are brought forward to `at` too. The ids scheduled now."""
        scheduled = []
        with self.store.transaction() as db:
            for r in self.held_for(name):
                changed = db.execute(
                    "UPDATE reminders SET next_at=? WHERE id=? AND status=? AND due IS NULL "
                    "AND (next_at IS NULL OR (? AND next_at > ?))",
                    (at, r["id"], SCHEDULED, int(sooner), at),
                ).rowcount
                scheduled += [r["id"]] * changed
        return scheduled

    def ack(self, reminder_id: int, by: str | None, via: str, now: float | None = None) -> bool:
        """One that was said and is waiting for it; False otherwise (not said yet, acknowledged already, cancelled,
        missed). A reply's <ack N> comes here, so a number the model gets wrong can't end one still to come."""
        return self._ack(reminder_id, by, via, (WAITING,), now)

    def dismiss(self, reminder_id: int, by: str | None, via: str, now: float | None = None) -> bool:
        """Acknowledged while it's active, said or not: the web UI's Got it, or one just said aloud whose saying the
        table didn't take (it's still scheduled)."""
        return self._ack(reminder_id, by, via, ACTIVE, now)

    def _ack(self, reminder_id: int, by: str | None, via: str, statuses: tuple, now: float | None) -> bool:
        now = time.time() if now is None else now
        return self._change(
            "UPDATE reminders SET status=?, next_at=NULL, acked_at=?, acked_by=?, acked_via=? "
            f"WHERE id=? AND status IN ({_marks(statuses)})",
            (ACKNOWLEDGED, now, by, via, reminder_id, *statuses),
        )

    def snooze(self, reminder_id: int, minutes: float, now: float | None = None) -> bool:
        """Said again in `minutes`, as if new: it gets its full number of tries again. One posted to a chat can be
        too, posted again then, and one said on a call: they're called again."""
        now = time.time() if now is None else now
        if not (math.isfinite(minutes) and 0 < minutes <= MAX_AHEAD_S / 60):
            raise ValueError("snooze for a positive number of minutes")
        return self._change(
            "UPDATE reminders SET status=?, tries=0, next_at=? WHERE id=? "
            f"AND (status IN ({_marks(SNOOZABLE)}) OR (status=? AND channel=?) OR (status=? AND channel=?))",
            (SCHEDULED, now + minutes * 60, reminder_id, *SNOOZABLE, SAID, TELEGRAM, ACKNOWLEDGED, CALL),
        )

    def cancel(self, reminder_id: int) -> bool:
        return self._change(
            f"UPDATE reminders SET status=?, next_at=NULL WHERE id=? AND status IN ({_marks(CANCELLABLE)})",
            (CANCELLED, reminder_id, *CANCELLABLE),
        )

    def _change(self, sql: str, args: tuple) -> bool:
        with self.store.transaction() as db:
            return db.execute(sql, args).rowcount > 0


class Clock:
    """When the next reminder is due, read from the table every `every_s` on a thread of its own, so the wake loop's
    question, asked every 80 ms, costs a comparison. `on_read` gets the active reminders each time (to make their
    audio ahead).

    The table can fail (a full disk, a broken file), and then what it says is due stays due. So the clock also keeps
    its own holds: a reminder held isn't due again until the hold ends, whatever the table says, and nothing is due
    while the clock is paused. Without them TARS would say the same line over and over, or never hear "hey TARS"
    again (the wake loop stops the moment something is due)."""

    def __init__(self, reminders: Reminders, every_s: float = 2.0, on_read: Callable[[list[dict]], None] | None = None):
        self._reminders, self._every_s, self._on_read = reminders, every_s, on_read
        self._next: float | None = None
        self._active: list[dict] = []  # what the last read found active, for which room says each (rooms.py)
        self._holds: dict[int, float] = {}
        self._holding = threading.Lock()  # guards _holds: hold() runs on the wake loop, read() on the clock's thread
        self._paused_until = 0.0

    def start(self) -> None:
        """Reads what's due on a thread of its own, from now on. Once: called again (a network body that came back
        runs the wake loop again), it changes nothing."""
        if getattr(self, "_started", False):
            return
        self._started = True

        def loop():
            while True:
                self.read()
                time.sleep(self._every_s)

        threading.Thread(target=loop, daemon=True, name="reminders").start()

    def read(self) -> None:
        """Never raises: a failed read leaves nothing due until the next good one."""
        try:
            active = self._reminders.active(VOICE)
            now = time.time()
            ids = {r["id"] for r in active}
            with self._holding:
                self._holds = {i: until for i, until in self._holds.items() if i in ids and until > now}
                holds = dict(self._holds)
            self._next = min(
                (max(r["next_at"], holds.get(r["id"], 0.0)) for r in active if r["next_at"] is not None),
                default=None,
            )
            self._active = active
            if self._on_read:
                self._on_read(active)
        except Exception as e:  # noqa: BLE001 - a locked or broken table, or the audio made ahead failing
            self._next = None
            print(f"(couldn't read the reminders: {e!r})")

    def hold(self, reminder_id: int, until: float) -> None:
        with self._holding:
            self._holds[reminder_id] = until
        self.read()

    def held(self, reminder_id: int, now: float | None = None) -> bool:
        with self._holding:
            until = self._holds.get(reminder_id, 0.0)
        return until > (time.time() if now is None else now)

    def pause(self, seconds: float) -> None:
        self._paused_until = time.time() + seconds

    def is_due(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        at = self._next
        return now >= self._paused_until and at is not None and at <= now

    def due(self, now: float | None = None) -> list[dict]:
        """The reminders due now by the last read, holds kept: which room says each is the desk's (rooms.py)."""
        now = time.time() if now is None else now
        if now < self._paused_until:
            return []
        with self._holding:
            holds = dict(self._holds)
        return [
            r for r in self._active if r["next_at"] is not None and max(r["next_at"], holds.get(r["id"], 0.0)) <= now
        ]


def snoozable(r: dict) -> bool:
    return r["status"] in SNOOZABLE or (r["status"], r["channel"]) in ((SAID, TELEGRAM), (ACKNOWLEDGED, CALL))


def _marks(values: tuple) -> str:
    return ",".join("?" * len(values))


def name(n: str) -> str:
    """How a name is said: "stacey" → "Stacey", "mary ann" → "Mary Ann"."""
    return " ".join(w[:1].upper() + w[1:] for w in n.split())


def twelve_hour(t: datetime) -> str:
    """ "7:30 PM": a time as TARS says it."""
    return f"{t:%I:%M %p}".lstrip("0")


def _sentence(text: str) -> str:
    return text if text[-1:] in ".!?" else f"{text}."


def line(r: dict) -> str:
    """What TARS says for it, the same every time, so its audio is made once."""
    who = f"{name(r['for_name'])}, " if r["for_name"] else ""
    sender = r["from_name"] if person_key(r["from_name"]) != person_key(r["for_name"]) else None
    if r["kind"] == TIMER:
        label = f"{r['text']} timer" if r["text"] else "timer"
        return f"{who}your {label} is done." if who else f"Your {label} is done."
    what = "a message" if r["kind"] == MESSAGE else "a reminder"
    head = f"{who}{what}" if who else what.capitalize()
    if sender:
        head += f" from {name(sender)}"
    return f"{head}: {_sentence(r['text'])}"


def call_line(r: dict) -> str:
    """What TARS says for it on a call, as soon as they pick up: who it is, and why it's calling."""
    who = name(r["for_name"])
    if r["kind"] == TIMER:
        said = line({**r, "for_name": None})
    else:
        sender = r["from_name"] if person_key(r["from_name"]) != person_key(r["for_name"]) else None
        text = _sentence(r["text"])
        if sender and r["text"] == ASKED_TO_CALL:
            said = f"{name(sender)} asked me to call you."
        else:
            said = f"{name(sender)} asked me to tell you: {text}" if sender else text[:1].upper() + text[1:]
    return f"Hi {who}, it's TARS. {said}"


def says_line(r: dict) -> bool:
    """Whether this time it's said, or (a timer still ringing) only chimes."""
    return r["kind"] != TIMER or r["tries"] % SAY_TIMER_EVERY == 0


def held_line(r: dict) -> str:
    """A message that waited until its person was heard, said in the middle of a conversation with them."""
    return f"By the way, {line(r)}"


def late(r: dict, now: float | None = None) -> str | None:
    """ "This was due at 8:00." when it's said for the first time well after it was meant to be (TARS was off, or in
    a long conversation), else None. Meant to be is next_at, not due: a snoozed one is on time at its new time."""
    now = time.time() if now is None else now
    if r["tries"] or r["next_at"] is None or now - r["next_at"] < LATE_S:
        return None
    due = datetime.fromtimestamp(r["next_at"]).astimezone()
    today = datetime.fromtimestamp(now).astimezone().date() == due.date()
    clock = twelve_hour(due)
    return f"This was due at {clock}." if today else f"This was due {due:%A} at {clock}."


def when(at: float, now: float | None = None) -> str:
    """ "7:30 PM", "tomorrow at 7:30 AM", "Tuesday at 9:00 AM", "October 20 at 9:00 AM", in local time."""
    now = time.time() if now is None else now
    t, today = datetime.fromtimestamp(at).astimezone(), datetime.fromtimestamp(now).astimezone().date()
    clock = twelve_hour(t)
    days = (t.date() - today).days
    if days == 0:
        return clock
    if days == 1:
        return f"tomorrow at {clock}"
    if 1 < days < 7:
        return f"{t:%A} at {clock}"
    if t.year != today.year and days > 180:
        return f"{t:%B} {t.day}, {t.year} at {clock}"
    return f"{t:%B} {t.day} at {clock}"


@dataclass
class Change:
    """A change asked for by voice. Made only once the turn is kept, so a draft thrown away changes nothing."""

    action: str  # ADD, CANCEL or SNOOZE
    reminder: NewReminder | None = None
    id: int | None = None
    minutes: float | None = None
    asked_at: float = 0.0  # when the model asked: an ADD due "now" mustn't count as passed by the time it's kept
    aloud: bool = False  # asked for in a chat, to be said aloud at home rather than posted there
    call: bool = False  # to be said on a call TARS makes to its person


WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
CLOCK = re.compile(r"(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*([ap])?\.?\s*m?\.?", re.IGNORECASE)
SMALL_HOURS_END = 4


MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
          "december")  # fmt: skip
# A month and day as said: "november 3", "nov 3rd", "3rd of november", "3 nov".
MONTH_DAY = re.compile(r"(?:([a-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?|(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([a-z]+)\.?)")


def _month_day(name: str, today: date) -> date | None:
    """The next `name` (a month and day, as said) from `today` on, this year's or next; None if it isn't one."""
    match = MONTH_DAY.fullmatch(name)
    if not match:
        return None
    word, number = (match[1], match[2]) if match[1] else (match[4], match[3])
    months = [i for i, m in enumerate(MONTHS, 1) if len(word) >= 3 and m.startswith(word)]
    if len(months) != 1:
        return None
    for year in range(today.year, today.year + 5):  # February 29 needs a leap year
        try:
            d = date(year, months[0], int(number))
        except ValueError:
            continue
        if d >= today:
            return d
    return None


def due_at(day: str | None, clock: str, now: float | None = None) -> float:
    """When `clock` (HH:MM, 24-hour) on `day` is, in local time. `day` is today, tomorrow, a weekday (the next one:
    today's only if the time is still to come), a month and day as said ("november 3": the next one) or YYYY-MM-DD;
    none is the next time the clock shows it. The model only copies what was said, and the date arithmetic, where a
    model gets things wrong, is done here."""
    now = time.time() if now is None else now
    match = CLOCK.fullmatch(str(clock or "").strip())
    try:
        hour, minute = int(match[1]), int(match[2] or 0)
        if match[3]:  # "6:30 pm", though HH:MM was asked for
            hour = hour % 12 + (12 if match[3].lower() == "p" else 0)
        at = clock_time(hour, minute)
    except TypeError, ValueError:
        raise ValueError('time must be HH:MM, 24-hour, like "18:30"') from None
    today = datetime.fromtimestamp(now).astimezone().date()
    name = str(day or "").strip().lower()

    def on(d: date) -> float:
        return datetime.combine(d, at).astimezone().timestamp()  # a time without a zone is local

    if not name or name in WEEKDAYS:
        ahead = (WEEKDAYS.index(name) - today.weekday()) % 7 if name else 0
        due = on(today + timedelta(days=ahead))
        return due if due > now else on(today + timedelta(days=ahead + (7 if name else 1)))
    if name in ("today", "tonight"):
        return on(today)
    if name == "tomorrow":
        small_hours = datetime.fromtimestamp(now).astimezone().hour < SMALL_HOURS_END and on(today) > now
        return on(today if small_hours else today + timedelta(days=1))
    if (said := _month_day(name, today)) is not None:
        return on(said)
    try:
        d = date.fromisoformat(name)
    except ValueError:
        raise ValueError(
            "day must be today, tomorrow, a weekday, a month and day like november 3, YYYY-MM-DD, or null"
        ) from None
    if d < today:
        later = _month_day(f"{MONTHS[d.month - 1]} {d.day}", today)
        hint = f"; for the next one, give {later.isoformat()}" if later else ""
        raise ValueError(f"{d.isoformat()} has already passed{hint}")
    return on(d)


class ReminderTools:
    """The brain's side of reminders: what's set now, for its instructions, and its tools, which check what the model
    asks for and say what's wrong so it can try again."""

    def __init__(
        self,
        reminders: Reminders,
        voices: Callable[[], Collection[str]] = lambda: (),
        phones: Callable[[], Collection[str]] = lambda: (),
        is_home: Callable[[str], bool] = lambda who: False,
        calls: Collection[str] = (),
    ):
        """`voices`: the names TARS knows by voice; `phones`: those it knows by their phone ([presence] people, when
        the routers can be asked). A message can wait until either one is back. `is_home(name)`: whether their phone
        says they're home now, when a message for when they're back is left: then it's said in a minute. `calls`: whom
        TARS can call on the phone (wiring.callable_people)."""
        self.reminders, self._voices, self._phones, self._is_home = reminders, voices, phones, is_home
        self.calls = calls

    def _back(self, who: str) -> str:
        """When a message waiting for `who` is said."""
        phone = person_key(who) in {person_key(p) for p in self._phones()}
        return f"when {name(who)} is next heard{' or comes home' * phone}"

    def note(self, now: float | None = None) -> str:
        """The active reminders, and those just posted to a chat or said on a call, by number, for the instructions;
        "" if there are none."""
        now = time.time() if now is None else now
        active = self.reminders.active()
        posted = self.reminders.posted(now - POSTED_WITHIN_S)
        if not active and not posted:
            return ""
        rows = []
        for r in posted:
            if r["channel"] == CALL:
                rows.append(f'[{r["id"]}] you called {name(r["for_name"])} on the phone and said: "{call_line(r)}"')
                continue
            rows.append(f'[{r["id"]}] posted to {name(r["for_name"] or r["from_name"])}\'s Telegram chat: "{line(r)}"')
        for r in active:
            at = when(r["next_at"], now) if r["next_at"] is not None else self._back(r["for_name"])
            state = (
                f"said {r['tries']} time{'s' * (r['tries'] != 1)}, waiting for someone to acknowledge it"
                if r["status"] == WAITING
                else "not said yet"
            )
            if r["channel"] == CALL:
                state = "you'll call them on the phone with it"
            rows.append(f'[{r["id"]}] {at}: "{line(r)}" ({state})')
        note = "Timers, reminders and messages set now (answer questions about them from this list):\n" + "\n".join(
            rows
        )
        if any(r["status"] == WAITING for r in active):
            note += (
                '\nWhen someone says they got one that\'s waiting, heard it or did it ("I got the message", "I took '
                "the pills\"), or asks to turn off a timer that's ringing, start your reply with <ack N>, N being its "
                "number (the most recent one if it isn't clear which), then say one short line."
            )
        return note

    def call(
        self, tool: str, args: dict, now: float | None = None, pending: Collection[Change] = ()
    ) -> tuple[Change | None, str]:
        """(the change to make once the turn is kept, what to tell the model), or (None, "error: ..."), or (None,
        "already ...") when it's done already: set, or asked for earlier in the same reply (`pending`, the changes not
        made yet). Models ask twice now and then (two calls in one go, or OpenAI after Qwen's hand-off), and a
        reminder set twice is said twice."""
        now = time.time() if now is None else now
        try:
            if tool == "remind":
                return self._remind(args, now, pending)
            if tool in ("cancel_reminder", "snooze_reminder"):
                r = self.reminders.get(int(args.get("id")))
                if r and any(c.id == r["id"] for c in pending):
                    return None, f"already changed in this reply, nothing more done: {line(r)}"
                if tool == "cancel_reminder":
                    if not r or r["status"] not in CANCELLABLE:
                        return None, "error: there's no active reminder with that number, so nothing to cancel"
                    return Change(CANCEL, id=r["id"]), f"cancelled: {line(r)}"
                if not r or not snoozable(r):
                    return None, "error: there's no active or missed reminder with that number"
                minutes = float(args.get("minutes"))
                if not (math.isfinite(minutes) and 0 < minutes <= MAX_AHEAD_S / 60):
                    return None, "error: minutes must be more than 0"
                return Change(SNOOZE, id=r["id"], minutes=minutes), f"snoozed until {when(now + minutes * 60, now)}"
        except (TypeError, ValueError) as e:
            return None, f"error: {e}"
        return None, f"error: no tool called {tool}"

    def _remind(self, args: dict, now: float, pending: Collection[Change]) -> tuple[Change | None, str]:
        if args.get("when_back"):
            due = None
        elif args.get("in_minutes") is not None:
            due = now + float(args["in_minutes"]) * 60
        elif args.get("time"):
            due = due_at(args.get("day"), args["time"], now)
        else:
            raise ValueError("give in_minutes, a time (and day), or when_back")
        new = NewReminder(
            kind=args.get("kind"),
            text=SPOKEN_FRAME.sub("", args["text"]) if isinstance(args.get("text"), str) else args.get("text"),
            for_name=args.get("for"),
            due=due,
            needs_ack=bool(args.get("wait_for_ack", True)),
        )
        call = bool(args.get("call"))
        if call:
            if not self.calls:
                raise ValueError("TARS can't call anyone on the phone here")
            whom = person_key(known_as(new.for_name, self.calls))
            who = next((c for c in self.calls if person_key(c) == whom), None)
            if who is None:
                can = " or ".join(name(c) for c in self.calls)
                raise ValueError(f"TARS can only call {can}: give their name in for, if it's for them")
            if new.due is None:
                raise ValueError("a call needs a time")
            # A message with nothing in it is still refused: they asked to have someone else told something.
            text = new.text or (ASKED_TO_CALL if new.kind == REMINDER else None)
            new = dataclasses.replace(new, for_name=who, text=text)
        new = self.reminders.check(new, self._voices(), now, self._phones())
        aloud = bool(args.get("aloud"))
        # They're home already: it's said in a minute, rather than once they've gone out and come back.
        if new.due is None and self._is_home(new.for_name):
            new = dataclasses.replace(new, due=now + ARRIVAL_GRACE_S)
            aloud = True
            due = new.due
        said = line({**new.__dict__, "from_name": None})
        at = when(due, now) if due is not None else self._back(new.for_name)
        where = " aloud at home" if aloud else ""
        later = f'now, only confirm it in a few words; later, when it\'s due, TARS will say{where}: "{said}"'
        if call:
            later = "now, only confirm it in a few words; when it's due, TARS calls their phone and says why"
        if self._already_set(new, pending, call):
            return None, f"already set for {at}, nothing new set; {later}"
        return Change(ADD, reminder=new, asked_at=now, aloud=aloud, call=call), f"set for {at}; {later}"

    def _already_set(self, new: NewReminder, pending: Collection[Change], call: bool = False) -> bool:
        """Whether `new` is one that's active, or asked for earlier in the reply: the same kind, for the same person,
        about the same thing (any case or punctuation), due within SAME_TIME_S of it (or both when they're back), and
        both on a call or neither."""
        others = [(r.kind, r.text, r.for_name, r.due) for c in pending if (r := c.reminder) and c.call == call]
        gone = {c.id for c in pending if c.action == CANCEL}  # "do it again": cancelled, and set again, in one reply
        active = [r for r in self.reminders.active() if (r["channel"] == CALL) == call and r["id"] not in gone]
        others += [(r["kind"], r["text"], r["for_name"], r["due"]) for r in active]
        return any(
            kind == new.kind
            and _words(text) == _words(new.text)
            and person_key(for_name) == person_key(new.for_name)
            and (due is None) == (new.due is None)
            and (due is None or abs(due - new.due) <= SAME_TIME_S)
            for kind, text, for_name, due in others
        )

    def apply(
        self,
        change: Change,
        from_name: str | None,
        conversation_id: int | None = None,
        via: str = VOICE,
        channel: str = VOICE,
    ) -> None:
        """Makes a change once its turn is kept. A reminder set by voice (or `via` Telegram) is from whoever set it;
        `channel`: where a new one is said, if not on a call."""
        if change.action == ADD:
            new = dataclasses.replace(change.reminder, from_name=from_name)
            self.reminders.add(
                new,
                via,
                voices=self._voices(),
                phones=self._phones(),
                conversation_id=conversation_id,
                now=change.asked_at or None,
                channel=CALL if change.call else channel,
            )
        elif change.action == CANCEL:
            self.reminders.cancel(change.id)
        elif change.action == SNOOZE:
            self.reminders.snooze(change.id, change.minutes)


def _words(text: str | None) -> str:
    return " ".join(re.sub(r"[^\w\s]", "", (text or "").lower()).split())


class ChatWhenOut:
    """A reminder or message due aloud for someone who's out ([presence]), and on Telegram, goes to their chat instead,
    once. A timer, or one for whoever's there, rings at home as ever, and so does one Telegram handed back."""

    def __init__(self, reminders: Reminders, is_out: Callable[[str], bool], chats: Collection[str]):
        """`is_out(name)`: whether they're known to be out now; not known is not out."""
        self.reminders, self._is_out = reminders, is_out
        self._chats = {person_key(c) for c in chats}

    def __call__(self, r: dict) -> bool:
        """True if `r` went to its person's chat, and isn't to be said aloud."""
        who = r["for_name"]
        if r["kind"] not in (REMINDER, MESSAGE) or r["due"] is None or person_key(who) not in self._chats:
            return False
        try:
            if not (self._is_out(who) and self.reminders.to_chat(r["id"])):
                return False
        except Exception as e:  # noqa: BLE001 - said aloud, as it would have been
            print(f"(reminders: couldn't send reminder {r['id']} to {who}'s chat: {e!r})")
            return False
        print(f"(reminders: {name(who)} is out: reminder {r['id']} goes to their Telegram chat)")
        return True


def on_arrival(
    reminders: Reminders, grace_s: float = ARRIVAL_GRACE_S, quiet: str = "", clock: Callable[[], float] = time.time
) -> Callable[[str, bool], None]:
    """What to do when someone comes home or goes out ([presence]): their messages waiting until they're back are said
    `grace_s` after they come home; in [presence] quiet's hours, not aloud: they wait to be said when they speak."""

    def changed(person: str, home: bool) -> None:
        if not home:
            return
        now = clock()
        if is_quiet(quiet, now):
            if reminders.held_for(person):
                print(f"(reminders: {person} is home in the quiet hours: their waiting messages wait for them)")
            return
        if ids := reminders.arrived(person, now + grace_s):
            print(f"(reminders: {person} is home: their waiting messages {ids} are said in {grace_s:.0f} s)")

    return changed


def came_in(
    reminders: Reminders, quiet: str = "", clock: Callable[[], float] = time.time
) -> Callable[[list[str], str], None]:
    """doors.Doors' came_in: each one's messages waiting until they're back are said now that they're through the
    door, brought forward if their phone had set them for later, a moment after anything set off by them coming in
    (a "welcome home"). Not in [presence] quiet's hours: they wait for them to speak."""

    def told(names: list[str], door: str) -> None:
        now = clock()
        if is_quiet(quiet, now):
            return
        for name in names:
            if ids := reminders.arrived(name, now + CAME_IN_GAP_S, sooner=True):
                print(f"(reminders: {name} came in: their waiting messages {ids} are said next)")

    return told
