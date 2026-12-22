"""Self-repair (docs/self-repair.md): TARS going back over each conversation once it's over, to find what went wrong
in it, and asking the maintainers each morning whether to fix it, so nobody has to notice it, remember it and
describe it; with [repair] fix on, the fixer (fixer.py) then builds the fix.

A conversation is checked once it has been quiet for QUIET_S. First for signs, which cost nothing:

- someone asked again (much the same words as before in it) or pushed back ("no", "that's not what I said");
- an answer failed, someone rated it bad in the web UI, or it was slow;
- the log, while it went on, has an error or a warning in it.

Most conversations have none, and are done. One with a sign goes to [llm] model once (structured output), with the
log lines around it: did something really go wrong, what did they want, what happened instead, the likely cause, how
much it mattered to them (severity), and the change TARS would make (proposal). What it finds is kept as a mistake;
the model is shown the causes found lately, so the same cause gets the same key.

Every morning, after [repair] morning_hour, the model looks at what was found since, once: mistakes with the same
cause are one, however they were worded; one a change merged since has fixed is left out (git's log on the machine
TARS runs from says what was merged); and each cause is written up as TARS would tell it, ending with the change it
would make. Then the maintainers are asked about each cause once, the worst first, at most [repair] most_a_morning:
a message each, with Do it and Leave it. A cause they've answered is never asked about again, only counted, unless
its fix was installed and it happened again since. What isn't the code's to fix (a device off, an outage) is only
asked about once it's happened twice in a week. On Sundays the week is summed up: each cause seen, how often, against
the week before, and what's being done about it.

Held in code:
- What was only overheard is never read, and a conversation about music is left out whole: Spotify's terms forbid
  feeding what it gives TARS to a model.
- Only conversations since it was turned on: it never goes back over months at once.
- A morning with nothing new to ask sends nothing (Sundays aside, when there's a week to sum up).
- It only tells and asks: what changes TARS is the fixer, once a maintainer taps Do it.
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
from .fixer import FAILED, INSTALLED, REPAIR
from .ideas import MUSIC
from .memory import same_note
from .verify import ANSWER

TAP = "repair:"  # what a button sends back: repair:fix:N or repair:fine:N, N a mistake's id
FIX, FINE = "fix", "fine"  # Do it, Leave it: a cause's answer
FIXED = "fixed"  # a mistake's verdict no one tapped: a change merged since fixed it (verdict_by: the commit)
SEVERITIES = ["state", "wrong", "repeat", "slow", "other"]  # the worst first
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
WEEK_S = 7 * 86400.0
OUTSIDE_TIMES = 2  # what isn't the code's to fix is asked about once it's happened this often in a week
MOST_WEEK_LINES = 8
SUNDAY = 6
OPEN_DAYS = 14  # causes found this recently are shown to the model with their keys
MOST_OPEN = 30
MOST_CHANGES = 40  # commits shown to the morning look, the newest
CHANGE_CHARS = 400
MOST_EVIDENCE = 3  # of a cause's conversations, the newest, handed to the fixer
SINCE, DAY = "repair_since", "repair_day"  # in the meta table: when it was turned on; the last morning it told
TEXT_MAX, ERROR_CHARS, MESSAGE_MAX = 300, 160, 600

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
    "required": ["wrong", "wanted", "happened", "cause", "cause_key", "not_code", "turn", "severity", "proposal"],
    "properties": {
        "wrong": {"type": "boolean"},
        "wanted": {"type": "string"},
        "happened": {"type": "string"},
        "cause": {"type": "string"},
        "cause_key": {"type": "string", "description": "a short slug for the cause, like home-assistant-timeout"},
        "not_code": {"type": "boolean"},
        "turn": {"type": ["integer", "null"]},
        "severity": {"type": "string", "enum": SEVERITIES},
        "proposal": {"type": "string"},
    },
}

INSTRUCTIONS = """You check one conversation between TARS, a household's voice assistant, and the people in the \
household, for what went wrong in it, so it can be fixed. You see the conversation, each turn with what's known to \
have gone wrong in it ([failed at ...], [rated bad], [... s to answer]), the signs that brought it to you, and \
TARS's log while it went on.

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
- severity, how much it mattered to the person, the worst that applies: state (the house was left other than they \
wanted, or TARS said something about it that wasn't so: a device on that should be off, "done" for what wasn't), \
wrong (TARS did the wrong thing, or didn't do it, or answered wrongly), repeat (they had to say it again, but it got \
done), slow (only slow), other.
- proposal: the change to TARS that would stop it happening again, in a sentence of plain words, as TARS would say \
it ("check the AC's state before pressing its power button, and ask when I can't tell"). For what isn't the code's \
to fix, what TARS could still do about it ("tell you as soon as the boiler drops off"), or empty.
You also see the causes already found lately, each with its key. When it's one of them (the same thing behind it, \
however it shows), use that key, word for word; a new key only for a new cause.
When nothing went wrong: wrong false, and the rest empty (turn null, severity other). Most conversations brought to \
you are fine."""

TIDY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["groups"],
    "properties": {
        "groups": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["ids", "fixed_by", "cause_key", "title", "message"],
                "properties": {
                    "ids": {"type": "array", "items": {"type": "integer"}},
                    "fixed_by": {"type": "string", "description": "the commit that fixed it, or empty"},
                    "cause_key": {"type": "string", "description": "the known cause it is, word for word, or empty"},
                    "title": {"type": "string"},
                    "message": {"type": "string"},
                },
            },
        }
    },
}

TIDY_INSTRUCTIONS = """You are TARS, a household's voice assistant, writing the morning report to the people who \
look after you: what went wrong in your conversations since the last report, so they can say whether to fix it. \
Each mistake has its number, when it happened, who it was with, what they wanted, what happened, the likely cause \
and the change you'd make. You also see the causes already known, each with its key, a title and what's been said \
about it, and the changes merged into your code since the oldest mistake, newest first, each with its commit and \
when it was merged.

- Group the mistakes that are one problem: the same thing behind them, so one fix would cure them all, even when \
they were in different conversations, worded differently or keyed differently. Different problems stay apart. Every \
mistake goes in exactly one group; one alone is a group of one.
- cause_key: when a group is one of the known causes (the same thing behind it), that cause's key, word for word; \
otherwise empty.
- fixed_by: a commit merged after the group's last mistake happened that clearly fixes that very problem, from what \
it says it changes; empty when none does or you aren't sure.
- title: the problem in two to five plain words, as a heading ("Toggling the AC blind", "False wakes from the TV").
- message: what you'd tell them about it, in your own voice, in two or three short sentences: what happened, in \
plain words and from their side (who asked for what, roughly when: "last night", "yesterday morning"), why, in a \
clause, and then the change you'd make, starting "I'd". You are TARS: always "I" and "me", never "TARS". The \
change must be concrete enough to build: what you'd do differently, and when ("I'd check whether the AC is on before \
pressing its power button, and ask you when I can't tell"), never "fix it", "improve" or "make it better"; take it \
from the mistakes' changes, and from their causes when they have none. When a known cause was fixed and has happened \
again since, say it came back after the fix. Speak to the reader as "you" when it was them; others by name. No log or \
code words (tool, log, state, IR, STT, entity, latency, timeout): say it as you would at home. At most 400 \
characters."""


class Repair:
    """`ask(instructions, text)`: the model's answer, as JSON text matching SCHEMA. `log(start, end)`: the log's lines
    between two times (seconds), oldest first; [] without one. `tell(text, rows)`: to the maintainers' chats, with rows
    of buttons; who was told. `morning_hour`: local time, after which the morning report goes. `clock`: seconds.
    `tidy(instructions, text)`: the model's answer as JSON text matching TIDY_SCHEMA; without it the report groups by
    cause_key alone and is written from the mistakes' own words. `changes(since)`: the commits merged since a time,
    newest first, as dicts of commit, at (seconds) and text; [] without git. `readers`: the maintainers' names, who
    the report is written to. `most`: causes asked about in one morning, the worst first; the rest wait for the
    next."""

    def __init__(
        self,
        store,
        ask: Callable[[str, str], str],
        log: Callable[[float, float], list[str]],
        tell: Callable[[str, list[list[tuple[str, str]]]], list[str]],
        morning_hour: int = 8,
        clock: Callable[[], float] = time.time,
        tidy: Callable[[str, str], str] | None = None,
        changes: Callable[[float], list[dict]] | None = None,
        readers: Iterable[str] = (),
        most: int = 2,
    ):
        self.store, self._ask, self._log, self._tell = store, ask, log, tell
        self.morning_hour, self._clock = morning_hour, clock
        self._tidy, self._changes = tidy, changes
        self.readers, self.most = list(readers), most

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
        turns = self._turns(conversation_id)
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
            "severity": answer.get("severity") if answer.get("severity") in SEVERITIES else "other",
            "proposal": _clip(answer.get("proposal")),
        }
        if not mistake["happened"]:
            print(f"(repair: conversation {conversation_id} went wrong, the model said, but not how; dropped)")
            return None
        if self.store.row(
            "SELECT 1 FROM mistakes WHERE conversation_id=? AND cause_key=?", (conversation_id, mistake["cause_key"])
        ):
            print(f"(repair: conversation {conversation_id}: {mistake['cause_key']} already kept for it)")
            return None
        mistake["id"] = self.store.write(
            "INSERT INTO mistakes (at, conversation_id, turn_id, signs, wanted, happened, cause, cause_key, not_code, "
            "severity, proposal) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self._clock(), *(mistake[k] for k in ("conversation_id", "turn_id", "signs", "wanted", "happened",
                                                   "cause", "cause_key", "not_code", "severity", "proposal"))),
        )  # fmt: skip
        print(f"(repair: conversation {conversation_id} went wrong: {mistake['happened']} [{mistake['cause_key']}])")
        return mistake

    def report(self) -> list[str]:
        """Once a day, in the hours after morning_hour: the causes found since the last time that the maintainers
        haven't answered yet, asked about, the worst first; and on Sundays the week. Who was told."""
        now = datetime.fromtimestamp(self._clock()).astimezone()
        today = now.strftime("%Y-%m-%d")
        done = self.store.row("SELECT value FROM meta WHERE key=?", (DAY,))
        morning = self.morning_hour <= now.hour < self.morning_hour + MORNING_HOURS
        if not morning or (done and done["value"] == today):
            return []
        self._meta(DAY, today)  # first: a message that fails isn't sent twice
        found = self.store.rows("SELECT * FROM mistakes WHERE told IS NULL AND verdict IS NULL ORDER BY id")
        asks = self.morning(found) if found else []
        reached: set[str] = set()
        for group in asks:
            number = group["mistakes"][0]["id"]
            rows = [[("Do it", f"{TAP}{FIX}:{number}"), ("Leave it", f"{TAP}{FINE}:{number}")]]
            if told := self._send(group["message"], rows):
                self._asked(group)
                reached |= told
        if now.weekday() == SUNDAY and (week := self.week()):
            reached |= self._send(week, [])
        who = ", ".join(sorted(reached)) or "nobody"
        print(f"(repair: {len(found)} new mistakes, {len(asks)} to ask about; told {who})")
        return sorted(reached)

    def _send(self, text: str, rows: list[list[tuple[str, str]]]) -> set[str]:
        try:
            return set(self._tell(text, rows))
        except Exception as e:  # noqa: BLE001 - what wasn't said is asked the next morning
            print(f"(repair: couldn't tell the maintainers: {e!r})")
            return set()

    def _asked(self, group: dict) -> None:
        self._mark_told(group["mistakes"])
        self.store.write(
            "UPDATE causes SET asked=?, verdict=NULL, verdict_by=NULL, verdict_at=NULL WHERE key=?",
            (self._clock(), group["key"]),
        )

    def _mark_told(self, mistakes: list[dict]) -> None:
        marks = ",".join("?" * len(mistakes))
        self.store.write(
            f"UPDATE mistakes SET told=? WHERE id IN ({marks})", (self._clock(), *(m["id"] for m in mistakes))
        )

    def morning(self, found: list[dict]) -> list[dict]:
        """The causes to ask about, of the mistakes found since the last report: at most `most`, the worst first; the
        rest wait for the next morning. A cause already asked about is only counted, unless its fix was installed
        since and it happened again; what isn't the code's to fix waits until it's happened OUTSIDE_TIMES in a week."""
        asks = []
        for group in self.tidy(found):
            cause, mistakes = self._cause(group["key"]), group["mistakes"]
            came_back = _fixed_since_asked(cause) and any(self._happened_at(m) > cause["fixed_at"] for m in mistakes)
            counted = (cause["verdict"] or cause["asked"]) and not came_back
            outside = all(m["not_code"] for m in mistakes)
            if counted or (outside and self._times_this_week(group["key"]) < OUTSIDE_TIMES):
                self._mark_told(mistakes)
            else:
                asks.append(group)
        asks.sort(key=lambda g: (min(_rank(m) for m in g["mistakes"]), -len(g["mistakes"]), -g["mistakes"][0]["id"]))
        return asks[: self.most]

    def tidy(self, found: list[dict]) -> list[dict]:
        """The mistakes as groups of one cause each, newest first, each a dict of key, title, message and mistakes
        (newest first), and the cause kept in the causes table. Those a change merged since has fixed are marked so
        (verdict FIXED) and left out. The model's look, once; without it, grouped by cause_key and written from the
        mistakes' own words."""
        by_id = {m["id"]: m for m in found}
        grouped: list[dict] = []
        if self._tidy:
            try:
                grouped = self._tidied(found, by_id)
            except Exception as e:  # noqa: BLE001 - grouped by key instead
                print(f"(repair: couldn't look over the morning report: {e!r})")
                grouped = []
        if not grouped:
            keys: dict[str, list[int]] = {}
            for m in found:
                keys.setdefault(m["cause_key"], []).append(m["id"])
            grouped = [{"ids": ids, "key": "", "title": "", "message": "", "fixed_by": None} for ids in keys.values()]
        groups = []
        for g in grouped:
            mistakes = sorted((by_id[i] for i in g["ids"]), key=lambda m: m["id"], reverse=True)
            ids = [m["id"] for m in mistakes]
            key = g["key"] or mistakes[0]["cause_key"]
            marks = ",".join("?" * len(ids))
            if any(m["cause_key"] != key for m in mistakes):
                self.store.write(f"UPDATE mistakes SET cause_key=? WHERE id IN ({marks})", (key, *ids))
            for m in mistakes:
                m["cause_key"] = key
            title = g["title"] or _title(key)
            self.store.write("INSERT INTO causes (key, title) VALUES (?, ?) ON CONFLICT(key) DO NOTHING", (key, title))
            if change := g["fixed_by"]:
                self.store.write(
                    f"UPDATE mistakes SET verdict=?, verdict_by=?, verdict_at=?, told=? WHERE id IN ({marks})",
                    (FIXED, change["commit"], self._clock(), self._clock(), *ids),
                )
                continue
            message = g["message"] or self._plain(mistakes)
            groups.append({"key": key, "title": title, "message": message, "mistakes": mistakes})
        groups.sort(key=lambda g: g["mistakes"][0]["id"], reverse=True)
        return groups

    def _tidied(self, found: list[dict], by_id: dict[int, dict]) -> list[dict]:
        changes = []
        try:
            changes = self._changes(min(self._happened_at(m) for m in found)) if self._changes else []
        except Exception as e:  # noqa: BLE001 - looked over without them
            print(f"(repair: couldn't read what was merged: {e!r})")
        known = {c["key"]: c for c in self.store.rows("SELECT * FROM causes")}
        with usage.turn(None, usage.BACKGROUND):
            answer = json.loads(self._tidy(TIDY_INSTRUCTIONS, self._tidy_text(found, changes, known)))
        commits = {c["commit"]: c for c in changes}
        seen: set[int] = set()
        grouped = []
        for group in answer["groups"]:
            ids = [i for i in group["ids"] if i in by_id and i not in seen]
            if not ids:
                continue
            seen.update(ids)
            change = commits.get(str(group.get("fixed_by") or "").strip())
            if not (change and change["at"] > max(self._happened_at(by_id[i]) for i in ids)):
                change = None
            key = _key(group.get("cause_key"))
            grouped.append(
                {
                    "ids": ids,
                    "key": key if key in known else "",
                    "title": _clip(group.get("title"), 60),
                    "message": _clip(group.get("message"), MESSAGE_MAX),
                    "fixed_by": change,
                }
            )
        grouped += [
            {"ids": [i], "key": "", "title": "", "message": "", "fixed_by": None} for i in by_id if i not in seen
        ]
        return grouped

    def _plain(self, mistakes: list[dict]) -> str:
        """A cause's message without the model's look: the mistakes' own words."""
        first = mistakes[0]
        times = f" ({len(mistakes)} times, the last {self._when(first)})" if len(mistakes) > 1 else ""
        text = f"{first['happened']}{times or f' ({self._when(first)})'}\nWhy: {first['cause'] or 'not clear'}"
        if first.get("proposal"):
            text += f"\nI'd {first['proposal'][:1].lower()}{first['proposal'][1:]}"
        return text

    def week(self) -> str:
        """The Sunday summary: each cause seen this week, how often, against the week before, and what's being done
        about it; and the "hey TARS" probably missed. "" when there's nothing to say."""
        now = self._clock()
        counts = self.store.rows(
            "SELECT m.cause_key AS key, SUM(m.at > ?) AS this, SUM(m.at <= ?) AS last, MAX(m.not_code) AS outside, "
            "MAX(COALESCE(t.ts, m.at)) AS newest, c.title, c.verdict, c.fixed_at, c.asked FROM mistakes m "
            "LEFT JOIN causes c ON c.key = m.cause_key LEFT JOIN turns t ON t.id = m.turn_id "
            "WHERE m.at > ? AND COALESCE(m.verdict, '') != ? GROUP BY m.cause_key HAVING this > 0 "
            "ORDER BY this DESC, MAX(m.id) DESC",
            (now - WEEK_S, now - WEEK_S, now - 2 * WEEK_S, FIXED),
        )
        lines = []
        for c in counts[:MOST_WEEK_LINES]:
            fix = self.store.row(
                "SELECT state, pr FROM fixes WHERE kind=? AND ref=? ORDER BY id DESC LIMIT 1", (REPAIR, c["key"])
            )
            came_back = bool(c["fixed_at"] and c["newest"] > c["fixed_at"])
            if fix and fix["state"] not in (FAILED, INSTALLED):
                doing = f"fix on its way (#{fix['pr']})" if fix["pr"] else "fix being built"
            elif c["fixed_at"] and not came_back:
                doing = "fixed"
            elif _fixed_since_asked(c):
                doing = "to be asked again"
            elif c["verdict"] == FIX:
                doing = "you said fix it"
            elif c["verdict"] == FINE:
                doing = "you said leave it"
            elif c["asked"]:
                doing = "waiting for your answer"
            elif c["outside"]:
                doing = "not the code"
            else:
                doing = "not asked yet"
            if came_back:
                doing = f"came back after its fix, {doing}"
            title = c["title"] or _title(c["key"])
            lines.append(f"{title}: {c['this']} (week before: {c['last']}); {doing}")
        if len(counts) > MOST_WEEK_LINES:
            lines.append(f"And {len(counts) - MOST_WEEK_LINES} more, once or twice each.")
        if missed := self.missed_wakes(WEEK_S):
            lines.append(f'"Hey TARS" probably missed and said again: {missed}')
        installed = self.store.rows(
            "SELECT title, pr FROM fixes WHERE state=? AND moved > ? ORDER BY id", (INSTALLED, now - WEEK_S)
        )
        lines += [f"Fixed and installed: {f['title']} (#{f['pr']})" for f in installed]
        return "This week:\n" + "\n".join(f"- {line}" for line in lines) if lines else ""

    def _times_this_week(self, key: str) -> int:
        return self.store.row(
            "SELECT COUNT(*) AS n FROM mistakes WHERE cause_key=? AND at > ?", (key, self._clock() - WEEK_S)
        )["n"]

    def _cause(self, key: str) -> dict | None:
        return self.store.row("SELECT * FROM causes WHERE key=?", (key,))

    def _when(self, mistake: dict) -> str:
        return datetime.fromtimestamp(self._happened_at(mistake)).astimezone().strftime("%a %H:%M")

    def _tidy_text(self, found: list[dict], changes: list[dict], known: dict[str, dict]) -> str:
        said = []
        for m in found:
            conversation = self.store.row("SELECT via FROM conversations WHERE id=?", (m["conversation_id"],))
            who = self.store.row(
                "SELECT speaker FROM turns WHERE conversation_id=? AND role='person' AND speaker IS NOT NULL "
                "ORDER BY id LIMIT 1",
                (m["conversation_id"],),
            )
            where = "on Telegram" if conversation and conversation["via"] == "telegram" else "aloud, at home"
            said.append(
                f"[mistake {m['id']}, {self._when(m)}, {where}, with {(who or {}).get('speaker') or 'someone'}] "
                f"Wanted: {m['wanted'] or 'not clear'} Happened: {m['happened']} Cause: {m['cause'] or 'not clear'} "
                f"Change: {m.get('proposal') or 'none said'} Severity: {m.get('severity') or 'other'}"
                + (" (not the code's to fix)" if m["not_code"] else "")
            )
        causes = []
        for c in known.values():
            answer = {FIX: "they said fix it", FINE: "they said leave it"}.get(c["verdict"] or "", "not answered")
            if c["fixed_at"]:
                fixed = datetime.fromtimestamp(c["fixed_at"]).astimezone().strftime("%a %d %b")
                answer += f"; its fix was installed {fixed}"
            causes.append(f"- {c['key']}: {c['title']} ({answer})")
        merged = [
            f"[{c['commit']}, {datetime.fromtimestamp(c['at']).astimezone().strftime('%a %H:%M')}] {c['text']}"
            for c in changes
        ]
        now = datetime.fromtimestamp(self._clock()).astimezone().strftime("%a %d %b %H:%M")
        readers = ", ".join(self.readers) or "the people who look after you"
        return (
            f"It's {now}. You're writing to {readers}.\n\nThe mistakes:\n"
            + "\n".join(said)
            + "\n\nKnown causes:\n"
            + ("\n".join(causes) or "none")
            + "\n\nMerged since:\n"
            + ("\n".join(merged) or "nothing")
        )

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

    def missed_wakes(self, span: float = 86400.0) -> int:
        """Over the last `span` seconds, real wakes a near-miss came just before: a "hey TARS" missed, and said
        again."""
        since = max(self._clock() - span, self.since())
        row = self.store.row(
            "SELECT COUNT(*) AS n FROM events w WHERE w.kind=? AND w.outcome=? AND w.ts > ? AND EXISTS (SELECT 1 "
            "FROM events n WHERE n.kind=? AND n.ts < w.ts AND n.ts >= w.ts - ?)",
            (WAKE, ANSWER, since, NEAR_MISS, MISSED_WINDOW_S),
        )
        return row["n"] if row else 0

    def answer(self, data: str, by: str) -> dict | None:
        """A maintainer's tap: that mistake's cause answered, once and for all (Do it or Leave it), and every
        mistake with it so far marked. The cause (key, title, verdict), or None for a tap that isn't one of these."""
        parts = data.removeprefix(TAP).split(":")
        if len(parts) != 2 or parts[0] not in (FIX, FINE) or not parts[1].isdigit():
            return None
        row = self.store.row("SELECT cause_key FROM mistakes WHERE id=?", (int(parts[1]),))
        if not row:
            return None
        key, now = row["cause_key"], self._clock()
        self.store.write(
            "INSERT INTO causes (key, title) VALUES (?, ?) ON CONFLICT(key) DO NOTHING", (key, _title(key))
        )
        self.store.write(
            "UPDATE causes SET verdict=?, verdict_by=?, verdict_at=? WHERE key=?", (parts[0], by, now, key)
        )
        self.store.write(
            "UPDATE mistakes SET verdict=?, verdict_by=?, verdict_at=? WHERE cause_key=? AND verdict IS NULL",
            (parts[0], by, now, key),
        )
        print(f"(repair: {by} said {'fix' if parts[0] == FIX else 'leave'} {key})")
        return self._cause(key)

    def brief(self, key: str) -> tuple[str, dict[str, str]]:
        """What the fixer is handed for a cause: what to fix, in a few paragraphs, and its evidence, as files (name to
        text): each of its newest conversations, with the log while it went on."""
        mistakes = self.store.rows(
            "SELECT * FROM mistakes WHERE cause_key=? ORDER BY id DESC LIMIT ?", (key, MOST_EVIDENCE)
        )
        cause = self._cause(key) or {"title": _title(key), "fixed_at": None}
        said = [
            f"- {self._when(m)} (evidence/conversation-{m['conversation_id']}.txt): they wanted: {m['wanted']} "
            f"What happened: {m['happened']} Likely cause: {m['cause']}"
            + (f" The change TARS proposed: {m['proposal']}" if m["proposal"] else "")
            for m in mistakes
        ]
        brief = f"The problem: {cause['title']}.\n\nWhere it happened, newest first:\n" + "\n".join(said)
        if cause["fixed_at"]:
            brief += "\n\nA fix for this was installed before, and it happened again since: look at why it didn't hold."
        files = {}
        for m in mistakes:
            turns = self._turns(m["conversation_id"])
            if not turns:
                continue
            conversation = self.store.row("SELECT * FROM conversations WHERE id=?", (m["conversation_id"],))
            lines = self._lines(turns)
            files[f"conversation-{m['conversation_id']}.txt"] = self._text(
                conversation, turns, signs(turns, lines), lines
            )
        return brief, files

    def _turns(self, conversation_id: int) -> list[dict]:
        return self.store.rows(
            "SELECT id, ts, role, COALESCE(corrected_text, text) AS text, speaker, rating, timings, failed_at, error "
            "FROM turns WHERE conversation_id=? AND COALESCE(not_for_tars, 0)=0 ORDER BY id DESC LIMIT ?",
            (conversation_id, MOST_TURNS),
        )[::-1]

    def _lines(self, turns: list[dict]) -> list[str]:
        if not self._log:
            return []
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
        open_ = self.store.rows(
            "SELECT cause_key, MAX(cause) AS cause FROM mistakes WHERE at > ? "
            "GROUP BY cause_key ORDER BY MAX(id) DESC LIMIT ?",
            (self._clock() - OPEN_DAYS * 86400, MOST_OPEN),
        )
        return (
            f"The conversation, {where}:\n"
            + "\n".join(said)
            + "\n\nThe signs that brought it to you: "
            + ", ".join(found)
            + "\n\nTARS's log while it went on:\n"
            + ("\n".join(lines) or "nothing")
            + "\n\nCauses already found lately:\n"
            + ("\n".join(f"- {r['cause_key']}: {r['cause']}" for r in open_) or "none")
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


def _fixed_since_asked(cause: dict) -> bool:
    return bool(cause["fixed_at"] and cause["fixed_at"] > (cause["asked"] or 0))


def _rank(mistake: dict) -> int:
    severity = mistake.get("severity") or "other"
    return SEVERITIES.index(severity) if severity in SEVERITIES else len(SEVERITIES)


def _title(key: str) -> str:
    return key.replace("-", " ").capitalize() or "Unknown"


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


def _clip(value, most: int = TEXT_MAX) -> str:
    text = " ".join(str(value).split()) if isinstance(value, str) else ""
    return text if len(text) <= most else text[: most - 1].rstrip() + "…"


def _when(at: float) -> str:
    return datetime.fromtimestamp(at).astimezone().strftime("%H:%M:%S")


def tap_listener(repair: Repair, maintainers: dict[str, int], bot, fix: Callable[[dict], str] | None = None):
    """For the Telegram service (TelegramTars.listen_first): a maintainer's tap on Do it or Leave it is kept, that
    message's buttons go, and they're told what comes of it: with `fix` (the fixer, given the cause; what to say),
    Do it builds the fix. Anyone else's tap is only acknowledged. `maintainers`: name to chat."""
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
        if chat not in names:
            return True
        cause = repair.answer(data, names[chat])
        if cause is None:
            return True
        try:
            bot.drop_buttons(chat, (tap.get("message") or {}).get("message_id"))
        except Exception as e:  # noqa: BLE001 - the answer is kept whether or not the buttons go
            print(f"(repair: couldn't take the buttons away: {e})")
        if cause["verdict"] == FIX:
            said = fix(cause) if fix else "Noted. Building fixes isn't switched on ([repair] fix), so it waits for you."
        else:
            said = "Left it. I won't ask about it again; you'll see how often it happens on Sundays."
        try:
            bot.send(chat, said)
        except Exception as e:  # noqa: BLE001 - what's done is done whether or not it's said
            print(f"(repair: couldn't answer the maintainer: {e})")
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


def git_changes(root, run=None) -> Callable[[float], list[dict]]:
    """The commits merged into the code at `root` since a time, newest first: commit, at (seconds), text (the subject,
    then the start of the body); [] where there's no git."""
    run = run or subprocess.run

    def read(since: float) -> list[dict]:
        if not shutil.which("git"):
            return []
        done = run(
            ["git", "-C", str(root), "log", f"--since=@{int(since)}", f"-{MOST_CHANGES}",
             "--format=%h%x1f%ct%x1f%B%x1e"],
            capture_output=True, text=True, timeout=20, check=False,
        )  # fmt: skip
        found = []
        for record in (done.stdout or "").split("\x1e"):
            parts = record.strip().split("\x1f")
            if len(parts) == 3 and parts[1].isdigit():
                subject, _, body = parts[2].strip().partition("\n")
                text = f"{subject.strip()}\n{' '.join(body.split())}".strip()
                found.append({"commit": parts[0], "at": float(parts[1]), "text": text[:CHANGE_CHARS]})
        return found

    return read
