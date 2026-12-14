"""Self-repair, phase 1 (docs/self-repair.md): TARS going back over each conversation once it's over, to find what
went wrong in it, and telling the maintainers each morning, so nobody has to notice it, remember it and describe it.

A conversation is checked once it has been quiet for QUIET_S. First for signs, which cost nothing:

- someone asked again (much the same words as before in it) or pushed back ("no", "that's not what I said");
- an answer failed, someone rated it bad in the web UI, or it was slow;
- the log, while it went on, has an error or a warning in it.

Most conversations have none, and are done. One with a sign goes to [llm] model once (structured output), with the
log lines around it: did something really go wrong, what did they want, what happened instead, and the likely cause.
What it finds is kept as a mistake. Every morning, after [repair] morning_hour, the maintainers get the morning report:
what went wrong since the last one, a message a cause (the same cause seen twice is one), how many wakes were
probably missed, and two buttons a message: Worth fixing and Not a problem. Their answers are kept: what was not a
problem is shown to the model next time, so it stops finding that, and phase 2 will build what's worth fixing.

Held in code:
- What was only overheard is never read, and a conversation about music is left out whole: Spotify's terms forbid
  feeding what it gives TARS to a model.
- Only conversations since it was turned on: it never goes back over months at once.
- A day with nothing wrong sends nothing. It only tells: nothing here changes TARS.
"""

import json
import re
import shutil
import subprocess
import threading
import time
import traceback
from collections.abc import Callable, Iterable
from datetime import datetime

from . import usage
from .events import MISSED_WINDOW_S, NEAR_MISS, WAKE
from .ideas import MUSIC
from .memory import same_note
from .verify import ANSWER

TAP = "repair:"  # what a button sends back: repair:fix:N or repair:fine:N, N a mistake's id
FIX, FINE = "fix", "fine"
TICK_S = 60.0
MORNING_HOURS = 4  # the morning report goes within this many hours of morning_hour, or waits for the next morning
QUIET_S = 10 * 60.0  # a conversation is checked once it's been quiet this long
MOST_A_TICK = 5
MOST_TRIES = 3  # a conversation the model keeps failing on is left
MOST_TURNS = 60  # of one conversation, the newest
MOST_LOG = 120  # log lines shown with one conversation, the newest
LOG_BEFORE_S, LOG_AFTER_S = 15.0, 45.0  # the log read around a conversation
SLOW_S = 4.0  # from the end of a request to TARS's first sound (ideas.SLOW_S)
AGAIN_S = 5 * 60.0  # the same thing asked again within this, in one conversation
MOST_FINE = 30  # of what maintainers said was not a problem, the newest, shown to the model
MOST_LINES = 8  # causes in one morning report
SINCE, DAY = "repair_since", "repair_day"  # in the meta table: when it was turned on; the last morning it told
TEXT_MAX, ERROR_CHARS = 300, 160

# Pushing back: what someone says when TARS got it wrong.
PUSHBACK = re.compile(
    r"^\s*(no\b|nope\b|stop\b|wrong\b|that'?s not|that is not|not what|i said\b|i asked\b|i didn'?t\b|"
    r"you didn'?t\b|you did ?n'?t\b|why did you\b|it didn'?t\b|it'?s not\b|what\?)",
    re.IGNORECASE,
)
# A line in the log that says something went wrong.
TROUBLE = re.compile(
    r"Traceback|\b\w*Error\b|\bexception\b|couldn'?t|can'?t|failed|timed out|timeout|refused", re.IGNORECASE
)
CHAT_LINE = re.compile(r"\((Telegram|telegram)\):")  # a chat message in the log (myself.CHAT_LINE): never read

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["wrong", "wanted", "happened", "cause", "cause_key", "not_code", "turn"],
    "properties": {
        "wrong": {"type": "boolean"},
        "wanted": {"type": "string"},
        "happened": {"type": "string"},
        "cause": {"type": "string"},
        "cause_key": {"type": "string", "description": "a short slug for the cause, like home-assistant-timeout"},
        "not_code": {"type": "boolean"},
        "turn": {"type": ["integer", "null"]},
    },
}

INSTRUCTIONS = """You check one conversation between TARS, a household's voice assistant, and the people in the \
household, for what went wrong in it, so it can be fixed. You see the conversation, each turn with what's known to \
have gone wrong in it ([failed at ...], [rated bad], [... s to answer]), the signs that brought it to you, and \
TARS's log while it went on. You also see what the people who look after TARS said was not a problem before.

Say whether something really went wrong for the person: TARS misheard or misunderstood them, did the wrong thing, \
said it did something it didn't, couldn't do what it should have, answered wrongly, too slowly, or not at all, or \
they had to repeat themselves. Not wrong: they changed their mind, asked something new, or TARS did as asked and \
they simply went on; a warning in the log that changed nothing for them; anything like what was said not to be a \
problem before.

When it went wrong:
- wanted: what the person wanted, in a sentence.
- happened: what TARS did instead, in a sentence.
- cause: the likely cause, from the log and the turns, in a sentence or two; say what points to it.
- cause_key: a short slug for the cause, the same for the same cause another time (stt-misheard-name, \
home-assistant-timeout, said-done-without-tool).
- not_code: true when it isn't TARS's code to fix: a device off or unplugged, the network down, a service's outage.
- turn: the turn where it went wrong, as numbered.
When nothing went wrong: wrong false, and the rest empty (turn null). Most conversations brought to you are fine."""


class Repair:
    """`ask(instructions, text)`: the model's answer, as JSON text matching SCHEMA. `log(start, end)`: the log's lines
    between two times (seconds), oldest first; [] without one. `tell(text, rows)`: to the maintainers' chats, with rows
    of buttons; who was told. `morning_hour`: local time, after which the morning report goes. `clock`: seconds."""

    def __init__(
        self,
        store,
        ask: Callable[[str, str], str],
        log: Callable[[float, float], list[str]],
        tell: Callable[[str, list[list[tuple[str, str]]]], list[str]],
        morning_hour: int = 8,
        clock: Callable[[], float] = time.time,
    ):
        self.store, self._ask, self._log, self._tell = store, ask, log, tell
        self.morning_hour, self._clock = morning_hour, clock

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self._forever, daemon=True, name="repair")
        thread.start()
        return thread

    def _forever(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - one check gone wrong never stops the next
                traceback.print_exc()
            time.sleep(TICK_S)

    def tick(self) -> None:
        for conversation in self.due():
            self.check(conversation)
        self.report()

    def since(self) -> float:
        """When it was turned on: nothing before is checked."""
        row = self.store.row("SELECT value FROM meta WHERE key=?", (SINCE,))
        if row:
            return float(row["value"])
        now = self._clock()
        self._meta(SINCE, str(now))
        return now

    def due(self) -> list[int]:
        """Conversations with something new since they were checked, quiet for long enough, oldest first."""
        rows = self.store.rows(
            "SELECT t.conversation_id AS id FROM turns t "
            "LEFT JOIN repair_checked r ON r.conversation_id = t.conversation_id "
            "WHERE t.ts > ? GROUP BY t.conversation_id "
            "HAVING MAX(t.ts) < ? AND MAX(t.id) > COALESCE(MAX(r.through_turn), 0) "
            "AND COALESCE(MAX(r.tries), 0) < ? "
            "ORDER BY MAX(t.ts) LIMIT ?",
            (self.since(), self._clock() - QUIET_S, MOST_TRIES, MOST_A_TICK),
        )
        return [r["id"] for r in rows]

    def check(self, conversation_id: int) -> dict | None:
        """One conversation: its signs, and if there are any, the model's look. The mistake kept, if any."""
        turns = self.store.rows(
            "SELECT id, ts, role, COALESCE(corrected_text, text) AS text, speaker, rating, timings, failed_at, error "
            "FROM turns WHERE conversation_id=? AND COALESCE(not_for_tars, 0)=0 ORDER BY id DESC LIMIT ?",
            (conversation_id, MOST_TURNS),
        )[::-1]
        last = self.store.row("SELECT MAX(id) AS id FROM turns WHERE conversation_id=?", (conversation_id,))["id"]
        if not turns or any(MUSIC.search(t["text"] or "") for t in turns):
            self._done(conversation_id, last or 0)
            return None
        lines = self._lines(turns)
        found = signs(turns, lines)
        if not found:
            self._done(conversation_id, last)
            return None
        conversation = self.store.row("SELECT * FROM conversations WHERE id=?", (conversation_id,))
        try:
            with usage.turn(None, usage.BACKGROUND):
                answer = json.loads(self._ask(INSTRUCTIONS, self._text(conversation, turns, found, lines)))
        except Exception as e:  # noqa: BLE001 - tried again on the next tick, up to MOST_TRIES
            print(f"(repair: couldn't check conversation {conversation_id}: {e!r})")
            self.store.write(
                "INSERT INTO repair_checked (conversation_id, through_turn, at, tries) VALUES (?, 0, ?, 1) "
                "ON CONFLICT(conversation_id) DO UPDATE SET tries = tries + 1, at = excluded.at",
                (conversation_id, self._clock()),
            )
            return None
        self._done(conversation_id, last)
        if not (isinstance(answer, dict) and answer.get("wrong")):
            print(f"(repair: conversation {conversation_id} had {', '.join(found)}, and nothing went wrong)")
            return None
        mistake = {
            "conversation_id": conversation_id,
            "turn_id": turn
            if isinstance(turn := answer.get("turn"), int) and turn in {t["id"] for t in turns}
            else None,
            "signs": ", ".join(found),
            "wanted": _clip(answer.get("wanted")),
            "happened": _clip(answer.get("happened")),
            "cause": _clip(answer.get("cause")),
            "cause_key": _key(answer.get("cause_key")) or "unknown",
            "not_code": 1 if answer.get("not_code") else 0,
        }
        if not mistake["happened"]:
            print(f"(repair: conversation {conversation_id} went wrong, the model said, but not how; dropped)")
            return None
        mistake["id"] = self.store.write(
            "INSERT INTO mistakes (at, conversation_id, turn_id, signs, wanted, happened, cause, cause_key, not_code) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self._clock(), *(mistake[k] for k in ("conversation_id", "turn_id", "signs", "wanted", "happened",
                                                   "cause", "cause_key", "not_code"))),
        )  # fmt: skip
        print(f"(repair: conversation {conversation_id} went wrong: {mistake['happened']} [{mistake['cause_key']}])")
        return mistake

    def report(self) -> list[str]:
        """Once a day, in the hours after morning_hour: what went wrong since the last time, to the maintainers. Who
        was told."""
        now = datetime.fromtimestamp(self._clock()).astimezone()
        today = now.strftime("%Y-%m-%d")
        done = self.store.row("SELECT value FROM meta WHERE key=?", (DAY,))
        morning = self.morning_hour <= now.hour < self.morning_hour + MORNING_HOURS
        if not morning or (done and done["value"] == today):
            return []
        self._meta(DAY, today)  # first: a message that fails isn't sent twice
        found = self.store.rows("SELECT * FROM mistakes WHERE told IS NULL AND verdict IS NULL ORDER BY id")
        if not found:
            return []
        messages = self.message(found, self.missed_wakes())
        self.store.write(
            f"UPDATE mistakes SET told=? WHERE id IN ({','.join('?' * len(found))})",
            (self._clock(), *(m["id"] for m in found)),
        )
        reached: list[str] = []
        try:
            for text, rows in messages:
                reached = sorted(set(reached) | set(self._tell(text, rows)))
        except Exception as e:  # noqa: BLE001 - kept, and answered from the next message
            print(f"(repair: couldn't tell the maintainers: {e!r})")
            return reached
        print(f"(repair: told {', '.join(reached) or 'nobody'} of {len(found)} mistakes in the morning report)")
        return reached

    def message(self, found: list[dict], missed: int) -> list[tuple[str, list[list[tuple[str, str]]]]]:
        """The morning report: a message a cause, newest cause first, each with its own two buttons (so they need no
        numbers); the first opens with how many, the last ends with the missed "hey TARS"."""
        groups: dict[str, list[dict]] = {}
        for m in sorted(found, key=lambda m: m["id"], reverse=True):
            groups.setdefault(m["cause_key"], []).append(m)
        shown = list(groups.values())[:MOST_LINES]
        things = "thing" if len(found) == 1 else "things"
        messages = []
        for group in shown:
            first = group[0]
            times = f" ({len(group)} times)" if len(group) > 1 else ""
            when = datetime.fromtimestamp(self._happened_at(first)).astimezone().strftime("%a %H:%M")
            lines = [f"{first['happened']}{times}\nWanted: {first['wanted'] or 'not clear'}"]
            lines.append(f"Likely cause: {first['cause'] or 'not clear'}")
            lines.append(f"Conversation {first['conversation_id']}, {when}")
            if first["not_code"]:
                lines.append("Not the code's to fix.")
            number = first["id"]
            rows = [[("Worth fixing", f"{TAP}{FIX}:{number}"), ("Not a problem", f"{TAP}{FINE}:{number}")]]
            messages.append(("\n".join(lines), rows))
        head = f"{len(found)} {things} went wrong since I last told you:\n\n"
        messages[0] = (head + messages[0][0], messages[0][1])
        tail = []
        if len(groups) > MOST_LINES:
            tail.append(f"And {len(groups) - MOST_LINES} more causes: see the conversations in the web UI.")
        if missed:
            tail.append(f'Probably missed {missed} "hey TARS" (said again within seconds); they\'re learned from.')
        if tail:
            messages[-1] = (messages[-1][0] + "\n\n" + "\n".join(tail), messages[-1][1])
        return messages

    def _happened_at(self, mistake: dict) -> float:
        """When it went wrong: the turn it went wrong at, else the conversation's start; not when it was noticed."""
        row = None
        if mistake.get("turn_id"):
            row = self.store.row("SELECT ts FROM turns WHERE id=?", (mistake["turn_id"],))
        if not row:
            row = self.store.row(
                "SELECT MIN(ts) AS ts FROM turns WHERE conversation_id=?", (mistake["conversation_id"],)
            )
        return row["ts"] if row and row["ts"] is not None else mistake["at"]

    def missed_wakes(self) -> int:
        """Over the last day, real wakes a near-miss came just before: a "hey TARS" missed, and said again."""
        since = max(self._clock() - 86400, self.since())
        row = self.store.row(
            "SELECT COUNT(*) AS n FROM events w WHERE w.kind=? AND w.outcome=? AND w.ts > ? AND EXISTS (SELECT 1 "
            "FROM events n WHERE n.kind=? AND n.ts < w.ts AND n.ts >= w.ts - ?)",
            (WAKE, ANSWER, since, NEAR_MISS, MISSED_WINDOW_S),
        )
        return row["n"] if row else 0

    def answer(self, data: str, by: str) -> str | None:
        """A maintainer's tap: every untold or told mistake with that one's cause, marked. What it came to, or None
        for a tap that isn't one of these."""
        parts = data.removeprefix(TAP).split(":")
        if len(parts) != 2 or parts[0] not in (FIX, FINE) or not parts[1].isdigit():
            return None
        row = self.store.row("SELECT cause_key FROM mistakes WHERE id=?", (int(parts[1]),))
        if not row:
            return None
        self.store.write(
            "UPDATE mistakes SET verdict=?, verdict_by=?, verdict_at=? WHERE cause_key=? AND verdict IS NULL",
            (parts[0], by, self._clock(), row["cause_key"]),
        )
        print(f"(repair: {by} said {row['cause_key']} is {'worth fixing' if parts[0] == FIX else 'not a problem'})")
        return parts[0]

    def _lines(self, turns: list[dict]) -> list[str]:
        try:
            lines = self._log(turns[0]["ts"] - LOG_BEFORE_S, turns[-1]["ts"] + LOG_AFTER_S)
        except Exception as e:  # noqa: BLE001 - checked without the log
            print(f"(repair: couldn't read the log: {e!r})")
            return []
        return [line for line in lines if not CHAT_LINE.search(line)][-MOST_LOG:]

    def _text(self, conversation: dict | None, turns: list[dict], found: list[str], lines: list[str]) -> str:
        where = "in writing, on Telegram" if conversation and conversation["via"] == "telegram" else "aloud, at home"
        said = []
        for t in turns:
            who = "TARS" if t["role"] == "tars" else t["speaker"] or "someone TARS couldn't tell"
            said.append(f"[turn {t['id']}, {_when(t['ts'])}] {who}: {t['text'] or ''}{_marks(t)}")
        fine = self.store.rows(
            "SELECT happened, cause FROM mistakes WHERE verdict=? ORDER BY id DESC LIMIT ?", (FINE, MOST_FINE)
        )
        return (
            f"The conversation, {where}:\n"
            + "\n".join(said)
            + "\n\nThe signs that brought it to you: "
            + ", ".join(found)
            + "\n\nTARS's log while it went on:\n"
            + ("\n".join(lines) or "nothing")
            + "\n\nSaid not to be a problem before:\n"
            + ("\n".join(f"- {r['happened']} ({r['cause']})" for r in fine) or "nothing yet")
        )

    def _done(self, conversation_id: int, last: int) -> None:
        self.store.write(
            "INSERT INTO repair_checked (conversation_id, through_turn, at, tries) VALUES (?, ?, ?, 0) "
            "ON CONFLICT(conversation_id) DO UPDATE SET through_turn = excluded.through_turn, at = excluded.at, "
            "tries = 0",
            (conversation_id, last, self._clock()),
        )

    def _meta(self, key: str, value: str) -> None:
        self.store.write(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def signs(turns: list[dict], lines: Iterable[str]) -> list[str]:
    """What, at no cost, says something may have gone wrong in a conversation: [] most of the time."""
    found = []
    people = [t for t in turns if t["role"] == "person" and t["text"]]
    for i, t in enumerate(people):
        if PUSHBACK.search(t["text"]):
            found.append(f"pushed back at turn {t['id']}")
        elif any(t["ts"] - p["ts"] <= AGAIN_S and same_note(t["text"], p["text"]) for p in people[:i]):
            found.append(f"asked again at turn {t['id']}")
    for t in turns:
        if t["role"] != "tars":
            continue
        if t["failed_at"]:
            found.append(f"failed at turn {t['id']}")
        if t["rating"] == "bad":
            found.append(f"rated bad at turn {t['id']}")
        if (total := _total(t)) is not None and total > SLOW_S:
            found.append(f"slow at turn {t['id']}")
    if trouble := sum(1 for line in lines if TROUBLE.search(line)):
        found.append(f"{trouble} {'line' if trouble == 1 else 'lines'} of trouble in the log")
    return found


def _marks(turn: dict) -> str:
    marks = []
    if turn["role"] == "tars":
        if turn["failed_at"]:
            marks.append(f"failed at {turn['failed_at']}: {(turn['error'] or '')[:ERROR_CHARS]}".rstrip(": "))
        if turn["rating"] == "bad":
            marks.append("rated bad")
        if (total := _total(turn)) is not None and total > SLOW_S:
            marks.append(f"{total:.1f} s to answer")
    return "".join(f" [{m}]" for m in marks)


def _total(turn: dict) -> float | None:
    try:
        total = json.loads(turn["timings"] or "{}").get("total")
    except ValueError, AttributeError:
        return None
    return float(total) if isinstance(total, int | float) else None


def _key(value) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")[:60]


def _clip(value) -> str:
    text = " ".join(str(value).split()) if isinstance(value, str) else ""
    return text if len(text) <= TEXT_MAX else text[: TEXT_MAX - 1].rstrip() + "…"


def _when(at: float) -> str:
    return datetime.fromtimestamp(at).astimezone().strftime("%H:%M:%S")


def tap_listener(repair: Repair, maintainers: dict[str, int], bot):
    """For the Telegram service (TelegramTars.listen_first): a maintainer's tap on Worth fixing or Not a problem is
    kept, and that message's buttons go. Anyone else's tap is only acknowledged. `maintainers`: name to chat."""
    names = {chat: name for name, chat in maintainers.items()}

    def take(update: dict) -> bool:
        tap = update.get("callback_query") or {}
        data = str(tap.get("data", ""))
        if not data.startswith(TAP):
            return False
        try:
            bot.answer_tap(tap["id"])
        except Exception as e:  # noqa: BLE001 - only the button's spinner
            print(f"(repair: couldn't answer the tap: {e})")
        chat = (tap.get("from") or {}).get("id")
        if chat not in names or repair.answer(data, names[chat]) is None:
            return True
        message = tap.get("message") or {}
        number = data.rsplit(":", 1)[-1]
        rows = (message.get("reply_markup") or {}).get("inline_keyboard") or []
        kept = [row for row in rows if not any(str(b.get("callback_data", "")).endswith(f":{number}") for b in row)]
        try:
            bot.set_rows(chat, message.get("message_id"), [[(b["text"], b["callback_data"]) for b in r] for r in kept])
        except Exception as e:  # noqa: BLE001 - the answer is kept whether or not the buttons go
            print(f"(repair: couldn't take the buttons away: {e})")
        return True

    return take


def journal(units: list[str], run=None) -> Callable[[float, float], list[str]]:
    """The log's lines between two times, from journalctl for `units`; [] where there's none."""
    run = run or subprocess.run
    prefix = re.compile(r"^\w{3} \d\d (\d\d:\d\d:\d\d) \S+ \S+: ")

    def read(start: float, end: float) -> list[str]:
        if not shutil.which("journalctl"):
            return []
        args = [a for unit in units for a in ("--user-unit", unit)]
        span = [f"@{int(start)}", f"@{int(end) + 1}"]
        done = run(
            ["journalctl", *args, "--since", span[0], "--until", span[1], "--no-pager", "-o", "short"],
            capture_output=True, text=True, timeout=20, check=False,
        )  # fmt: skip
        return [prefix.sub(r"\1 ", raw) for raw in (done.stdout or "").splitlines() if prefix.match(raw)]

    return read
