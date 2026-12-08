"""TARS's own ideas (docs/wishes.md#tarss-own-ideas): once a night, TARS reads back its last day and looks for what it
could do better, and the best of it goes to the maintainers as a wish of its own. With the wish granter on, that comes
with a Build it button; without it, as a plain suggestion in their chat.

What it reads: the conversations since it last looked (at most WINDOW_DAYS), each turn with what went wrong in it
(rated bad in the web UI, an answer that failed, a slow one), and every wish and idea so far, so nothing is offered
twice. One request to [llm] model (structured output), which may well find nothing.

Held in code:
- What was only overheard is never read, and a conversation about music is left out whole: Spotify's terms forbid
  feeding what it gives TARS to a model.
- At most [wishes] ideas_a_night ideas a night, each resting on turns it was shown, and none much like a wish or an
  idea before it (memory.same_note).
- What would be posted to GitHub (the idea and what's missing) never names anyone: the household's names are taken out
  in code, whatever the model wrote. Only the maintainers' own chat hears what was noticed, with names.
- It only suggests: nothing is built until a maintainer taps Build it, within the wish granter's monthly cap.
"""

import json
import re
import threading
import time
import traceback
from collections.abc import Callable, Iterable
from datetime import datetime

from . import usage
from .memory import same_note
from .store import Store

IDEA = "idea"  # a wish's `via` when it's TARS's own idea, not something it was asked for
TICK_S = 300.0
HOUR = 4  # local time: after this, once a day; the look back's nightly look runs then too (reflect.WHOLE_HOUR)
DONE = "ideas_day"  # in the meta table: the last day it looked
LOOKED = "ideas_looked"  # in the meta table: when it last looked, so the next look starts there
WINDOW_DAYS = 2  # never further back than this, even after days of not looking
MOST_TURNS = 400  # of the window, the newest
MOST_PAST = 100  # wishes and ideas shown to it, the newest, so it doesn't offer them again
TARS_SAID_CHARS = 240
ERROR_CHARS = 120
SLOW_S = 4.0  # from the end of a request to TARS's first sound, past which it's shown as slow
NOTICED_MAX, IDEA_MAX, WHY_MAX = 600, 300, 1200  # IDEA_MAX and WHY_MAX are the wish's (wishes.ASKED_MAX, WHY_MAX)
# A conversation that mentions any of these is left out whole: what Spotify gives TARS mustn't reach a model.
MUSIC = re.compile(r"\b(spotify|songs?|playlists?|albums?|music|artists?|tracks?|playing)\b", re.IGNORECASE)

SCHEMA = {
    "type": "object",
    "properties": {
        "ideas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "noticed": {"type": "string"},
                    "turns": {"type": "array", "items": {"type": "integer"}},
                    "idea": {"type": "string"},
                    "why": {"type": "string"},
                },
                "required": ["noticed", "turns", "idea", "why"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["ideas"],
    "additionalProperties": False,
}

INSTRUCTIONS = """You are TARS, a household voice assistant, looking back on your own last day to find how you could \
be better. You're given the conversations since you last looked, each turn marked with what went wrong in it, if \
anything: [rated bad] by someone in the web UI, [failed at ...] with the error, [... s to answer] when it was slow. \
You're also given what your documentation covers, and every wish and idea so far.

Look for something worth building into TARS itself:
- something you were asked for and couldn't do, or did badly, or only half;
- someone repeating themselves, correcting you, or giving up on a request;
- the same kind of request coming up again and again that could be quicker or need less from them;
- an error or slowness that keeps coming back.

Give at most {most} idea, and only one that's clearly worth it: most days, give none. Each:
- noticed: what you saw, in a sentence or two, for the people who look after you; names are fine here.
- turns: the turn numbers that show it, as given.
- idea: what TARS should be able to do, in one sentence, as a request ("Read out the kindergarten's updates").
- why: what's missing in TARS today and what would make it possible, for the coding agent that would build it.
idea and why are posted publicly: no names, no places, nothing about the household; say "someone", "a person".

Never offer:
- something your documentation says you already do, or a wish or an idea already listed;
- a change to who may unlock, the keys, or anything that would weaken a safeguard;
- anything about music or Spotify;
- a fix for a one-off: a mishearing, a network blip, a single slow answer."""


class Ideas:
    """`ask(instructions, text)`: the model's answer, as JSON text matching SCHEMA. `offer(wish_id, text)`: the wish
    granter's (wishes.Wishes.offer), with a Build it button; None without it. `tell(text)`: to the maintainers'
    chats, plainly; who was told. `names()`: the household's names, to keep out of what's posted. `docs`: what TARS's
    documentation covers, one line a page."""

    def __init__(
        self,
        store: Store,
        ask: Callable[[str, str], str],
        offer: Callable[[int, str], list[str]] | None,
        tell: Callable[[str], list[str]],
        names: Callable[[], Iterable[str]],
        docs: str = "",
        most: int = 1,
        clock: Callable[[], float] = time.time,
    ):
        self.store, self._ask, self._offer, self._tell, self._names = store, ask, offer, tell, names
        self.docs, self.most, self._clock = docs, most, clock

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self._forever, daemon=True, name="ideas")
        thread.start()
        return thread

    def _forever(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - tomorrow's look still happens
                traceback.print_exc()
            time.sleep(TICK_S)

    def tick(self) -> list[int]:
        """Once a day, after HOUR: the look. The wishes it noted."""
        now = datetime.fromtimestamp(self._clock()).astimezone()
        today = now.strftime("%Y-%m-%d")
        done = self.store.row("SELECT value FROM meta WHERE key=?", (DONE,))
        if now.hour < HOUR or (done and done["value"] == today):
            return []
        self._meta(DONE, today)  # first: a look that fails isn't tried again until tomorrow
        return self.look()

    def look(self) -> list[int]:
        """Reads back what's new since the last look and notes what's worth building, as wishes. The wishes noted."""
        now = self._clock()
        last = self.store.row("SELECT value FROM meta WHERE key=?", (LOOKED,))
        since = max(float(last["value"]) if last else 0.0, now - WINDOW_DAYS * 86400)
        turns = self._turns(since)
        if not turns:
            return []
        try:
            with usage.turn(None, usage.BACKGROUND):
                answer = self._ask(INSTRUCTIONS.format(most=self.most), self._text(turns, now))
            ideas = json.loads(answer)["ideas"]
        except Exception as e:  # noqa: BLE001 - tried again tomorrow, over the same turns
            print(f"(ideas: couldn't look back on the day: {e!r})")
            return []
        self._meta(LOOKED, str(now))
        shown = {t["id"] for t in turns}
        past = [r["asked"] for r in self.store.rows("SELECT asked FROM wishes")]
        noted = []
        for idea in ideas:
            if len(noted) >= self.most:
                break
            if (number := self._note(idea, shown, past, turns)) is not None:
                noted.append(number)
                past.append(idea["idea"])
        return noted

    def _note(self, idea: dict, shown: set[int], past: list[str], turns: list[dict]) -> int | None:
        """One idea, checked, kept as a wish and told to the maintainers. Its number, or None if it was refused."""
        noticed, raw = _clean(idea.get("noticed")), _clean(idea.get("idea"))
        cited = [t for t in idea.get("turns") or [] if isinstance(t, int) and t in shown]
        if not (noticed and raw and _clean(idea.get("why"))):
            print("(ideas: one came back without what it noticed, the idea or what's missing; dropped)")
            return None
        if not cited:
            print(f"(ideas: “{raw}” rests on no turn it was shown; dropped)")
            return None
        if any(same_note(raw, before) for before in past):
            print(f"(ideas: “{raw}” is much like a wish or an idea before it; dropped)")
            return None
        names = self._household(turns)
        asked = _clip(unnamed(raw, names), IDEA_MAX)
        why = _clip(unnamed(_clean(idea["why"]), names), WHY_MAX)
        number = self.store.write(
            "INSERT INTO wishes (at, person, via, asked, why) VALUES (?, NULL, ?, ?, ?)",
            (self._clock(), IDEA, asked, why),
        )
        text = f"An idea, from looking back on my day: {_clip(noticed, NOTICED_MAX).rstrip('.')}.\n\nWhat I'd build: "
        text += asked.rstrip(".") + "."
        try:
            reached = self._offer(number, text) if self._offer else None
            if not reached:
                tail = "" if self._offer else "\n\nWith the wish granter set up, I'd offer to have it built."
                reached = self._tell(text + tail)
        except Exception as e:  # noqa: BLE001 - it's kept, and listed with the wishes
            print(f"(ideas: couldn't tell the maintainers about {number}: {e!r})")
            reached = []
        print(f"(ideas: {number}, “{asked}”, told to {', '.join(reached) or 'nobody'})")
        return number

    def _household(self, turns: list[dict]) -> set[str]:
        """Everyone's name to keep out of what's posted: the household's, and whoever spoke in the turns."""
        names = {n for n in self._names() if n}
        names |= {t["speaker"] for t in turns if t["speaker"]}
        return {n.strip() for n in names if len(n.strip()) >= 2}

    def _turns(self, since: float) -> list[dict]:
        """What was said to TARS and its replies since `since`, newest MOST_TURNS, oldest first; conversations about
        music left out whole."""
        rows = self.store.rows(
            "SELECT t.id, t.ts, t.role, COALESCE(t.corrected_text, t.text) AS text, t.speaker, t.rating, t.timings, "
            "t.failed_at, t.error, t.conversation_id, c.via "
            "FROM turns t JOIN conversations c ON c.id = t.conversation_id "
            "WHERE t.ts > ? AND COALESCE(t.not_for_tars, 0) = 0 ORDER BY t.id DESC LIMIT ?",
            (since, MOST_TURNS),
        )[::-1]
        music = {r["conversation_id"] for r in rows if MUSIC.search(r["text"] or "")}
        return [r for r in rows if r["conversation_id"] not in music]

    def _text(self, turns: list[dict], now: float) -> str:
        lines, conversation = [], None
        for t in turns:
            if t["conversation_id"] != conversation:
                conversation = t["conversation_id"]
                where = "in a chat" if t["via"] == "telegram" else "aloud"
                lines.append(f"\nConversation {conversation}, {_when(t['ts'], '%A %H:%M')}, {where}:")
            who = "TARS" if t["role"] == "tars" else t["speaker"] or "someone TARS couldn't tell"
            text = (t["text"] or "")[:TARS_SAID_CHARS] if t["role"] == "tars" else t["text"] or ""
            lines.append(f"[turn {t['id']}] {who}: {text}{_marks(t)}")
        past = self.store.rows(
            "SELECT id, at, person, via, asked, granted FROM wishes ORDER BY id DESC LIMIT ?", (MOST_PAST,)
        )
        wishes = [
            f"- {r['asked']} ({'TARS’s own idea' if r['via'] == IDEA else 'asked for'}"
            f"{', done' if r['granted'] else ''})"
            for r in past
        ]
        return (
            f"Today is {_when(now, '%A %Y-%m-%d')}.\n\nWhat TARS's documentation covers:\n{self.docs or 'nothing'}"
            + "\n\nWishes and ideas so far:\n"
            + ("\n".join(wishes) or "none")
            + "\n\nThe conversations since TARS last looked:"
            + "\n".join(lines)
        )

    def _meta(self, key: str, value: str) -> None:
        self.store.write(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def _marks(turn: dict) -> str:
    """What went wrong in a turn, for the model: rated bad, failed, slow."""
    marks = []
    if turn["rating"] == "bad":
        marks.append("rated bad")
    if turn["failed_at"]:
        marks.append(f"failed at {turn['failed_at']}: {(turn['error'] or '')[:ERROR_CHARS]}".rstrip(": "))
    try:
        total = json.loads(turn["timings"] or "{}").get("total")
    except ValueError:
        total = None
    if isinstance(total, int | float) and total > SLOW_S:
        marks.append(f"{total:.1f} s to answer")
    return "".join(f" [{m}]" for m in marks)


def unnamed(text: str, names: Iterable[str]) -> str:
    """`text` with each of `names` (and its possessive) said as "someone", whatever its case."""
    for name in sorted(names, key=len, reverse=True):
        text = re.sub(rf"\b{re.escape(name)}'s\b", "someone's", text, flags=re.IGNORECASE)
        text = re.sub(rf"\b{re.escape(name)}\b", "someone", text, flags=re.IGNORECASE)
    return text


def docs_index(readme: str) -> str:
    """What TARS's documentation covers, from the README's table of docs: one line a page."""
    rows = re.findall(r"^\| \[([^\]]+)\]\(docs/[^)]+\) \| (.+?) \|$", readme, re.MULTILINE)
    return "\n".join(f"- {title}: {what}" for title, what in rows)


def _clean(value) -> str:
    return " ".join(str(value).split()) if isinstance(value, str) else ""


def _clip(text: str, most: int) -> str:
    return text if len(text) <= most else text[: most - 1].rstrip() + "…"


def _when(at: float, form: str) -> str:
    return datetime.fromtimestamp(at).astimezone().strftime(form)
