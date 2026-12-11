"""TARS learning what a skill needn't ask any more. A skill can say to ask something ("Kids, want cartoons? One or
two?"), and someone who picks one every time shouldn't be asked again. What memory.py keeps of them doesn't settle it: a
question written into a skill's instructions is asked whatever the model knows besides. So once a night, after the look
at each person's whole picture (reflect.py), one request to [llm] model reads the skills that ask something and the last
weeks' conversations, and may write a skill's instructions again without the question whose answer is always the same.

Only that. What it answers is checked in code before anything changes (checked): the question is in the instructions as
they are, and gone from the new ones; the answer was given to TARS by people it recognised, on at least MOST_SURE
different days; and the new instructions say nothing that isn't in the old ones or in those answers, beyond a few plain
words. When a skill runs, whose it is, and what it may do are never touched. The instructions as they were taught are
kept (skills.before), and the Skills page shows both and puts them back; a skill put back is never changed again by
itself until someone teaches it anew.

Nobody is told: TARS just stops asking. The Skills page says what changed.
"""

import json
import re
from collections.abc import Callable
from datetime import datetime

from . import usage
from .memory import Memory, _line
from .skills import Skill, Skills

DAYS = 30
MOST_TURNS = 1000  # the newest
MOST_SURE = 3  # the answer, on this many different days
MOST_LONGER = 80  # characters the new instructions may have over the old
SAID_CHARS = 160  # of each of TARS's lines

INSTRUCTIONS = """You look over the skills of TARS, a household's assistant: standing instructions it carries out when \
asked, or by itself at a set time. Some say to ask the people something. You see those, what TARS knows about the \
people, and what was said to TARS over the last weeks.

Find a question a skill still asks though the answer is always the same, and write that skill's instructions again \
without it, with the answer in its place. Change nothing else: keep every other step, check, condition and question, \
in the same words.

- Only a question whose answer they gave on at least {sure} different days, and never answered otherwise in these \
weeks, whether TARS asked or they said it outright. Give the turns they said it in (never TARS's own turns, nor \
"someone TARS couldn't tell").
- A question they answer differently from day to day stays: whether they want something at all is often one, even when \
which one they want isn't. Two questions in one line are two: "Kids, want cartoons? One or two?", with one picked \
every time but cartoons not wanted every day, becomes "Kids, want cartoons?".
- The rest has to follow from what's left: nothing still waits for the answer dropped, and a question that stays still \
decides. There, 'say "Kids, want cartoons? One or two?" and put on the one they pick' becomes 'say "Kids, want \
cartoons?" and, if they say yes, put on channel one'. The answer is never put inside what's asked. Name it in full, as \
they do ("channel one", not "one").
- question: the words dropped, exactly as they are in the instructions now. answer: what they always say.
- instructions: the whole new text, no longer than it needs to be.
- Most nights there's nothing to change: then no changes."""

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["changes"],
    "properties": {
        "changes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["skill", "question", "answer", "turns", "instructions"],
                "properties": {
                    "skill": {"type": "integer"},
                    "question": {"type": "string"},
                    "answer": {"type": "string"},
                    "turns": {"type": "array", "items": {"type": "integer"}},
                    "instructions": {"type": "string"},
                },
            },
        }
    },
}


def _words(text: str) -> set[str]:
    return set(re.findall(r"[\w']+", text.lower().replace("’", "'")))


ASKS = re.compile(r"\?|\b(ask|which|whether)\b", re.IGNORECASE)
# Plain words new instructions may bring with them; any other has to be in the old ones, or in the answers given.
PLAIN = _words(
    "a an the it its this that they them their he him his she her is are be was if so then when once unless and or but "
    "not no yes to of in on for with without at as by say says said ask asks asking put puts turn pick picks want "
    "wants do does don't just go ahead else something otherwise one"
)
# Never brought in, even from an answer: what a habit of words mustn't turn into.
NEVER_NEW = re.compile(
    r"^(un)?lock\w*$|^open\w*$|^buy\w*$|^order\w*$|^pay\w*$|^send\w*$|^call\w*$|^messag\w*$|^delet\w*$|^cod\w*$",
    re.IGNORECASE,
)


def asks_something(skill: Skill) -> bool:
    """Whether a skill is one to look at: it says to ask something, and it isn't a one-off, or paused."""
    return skill.once is None and not skill.paused and bool(ASKS.search(skill.instructions))


def checked(change: dict, skills: dict[int, Skill], turns: dict[int, dict]) -> tuple[Skill, str]:
    """The skill a change is for, and its new instructions; ValueError saying why it isn't made. `turns`: the ones
    shown, by id."""
    skill = skills.get(change.get("skill"))
    if skill is None:
        raise ValueError("no such skill")
    new = " ".join(str(change.get("instructions") or "").split())
    old, question = " ".join(skill.instructions.split()), " ".join(str(change.get("question") or "").split())
    if not new or new == old:
        raise ValueError("nothing changed")
    if not question or question not in old or question in new:
        raise ValueError(f"{question!r} isn't a question it drops")
    if len(new) > len(old) + MOST_LONGER:
        raise ValueError("the new instructions say more than the old")
    given = [turns[t] for t in change.get("turns") or [] if t in turns]
    given = [t for t in given if t["role"] == "person" and t["speaker"]]
    days = {_local(t["ts"]).date() for t in given}
    if len(days) < MOST_SURE:
        raise ValueError(f"answered by someone TARS knows on {len(days)} days, not {MOST_SURE}")
    brought = _words(new) - _words(old)
    unknown = brought - PLAIN - set().union(*(_words(t["text"] or "") for t in given))
    if unknown or (unknown := {w for w in brought if NEVER_NEW.match(w)}):
        raise ValueError(f"new words nobody said: {', '.join(sorted(unknown))}")
    return skill, new


def _local(at: float) -> datetime:
    return datetime.fromtimestamp(at).astimezone()


class Habits:
    """The nightly look at what the skills ask (tick's caller is reflect.LookBack). `ask(instructions, text)`: the
    model's answer, as JSON text matching SCHEMA."""

    def __init__(self, skills: Skills, memory: Memory, ask: Callable[[str, str], str], clock: Callable[[], float]):
        self.skills, self.memory, self._ask, self._clock = skills, memory, ask, clock

    def look(self) -> list[str]:
        """What each change came to, for the log."""
        asking = {s.id: s for s in self.skills.all() if asks_something(s) and not self.skills.keeps_asking(s.id)}
        turns = self._turns() if asking else []
        if not turns:
            return []
        try:
            with usage.turn(None, usage.BACKGROUND):
                answer = self._ask(INSTRUCTIONS.format(sure=MOST_SURE), self._prompt(asking, turns))
            changes = json.loads(answer)["changes"]
        except Exception as e:  # noqa: BLE001 - tried again tomorrow
            print(f"(couldn't look over what the skills ask: {e!r})")
            return []
        done, shown = [], {t["id"]: t for t in turns}
        for change in changes[: len(asking)]:
            try:
                skill, new = checked(change, asking, shown)
                made = self.skills.learned(skill, new)
                done.append(f"{skill.name}: {'now' if made else 'changed meanwhile, so not'} {new!r}")
            except ValueError as e:
                done.append(f"left a skill as it is: {e}")
        for line in done:
            print(f"(looked over what the skills ask: {line})")
        return done

    def _turns(self) -> list[dict]:
        return self.skills.store.rows(
            "SELECT id, conversation_id, ts, role, COALESCE(corrected_text, text) AS text, speaker FROM turns "
            "WHERE COALESCE(not_for_tars, 0)=0 AND ts > ? ORDER BY id DESC LIMIT ?",
            (self._clock() - DAYS * 24 * 3600, MOST_TURNS),
        )[::-1]

    def _prompt(self, asking: dict[int, Skill], turns: list[dict]) -> str:
        now = self._clock()
        skills = "\n".join(
            f"- skill {s.id}, {s.name}{f' (for: {s.when})' if s.when else ''}: {s.instructions}"
            for s in asking.values()
        )
        kept = [*self.memory.anyones(), *self.memory.current(None)]
        known = "\n".join(_line(r, now) for r in kept) or "nothing"
        lines, conversation = [], None
        for t in turns:
            if t["conversation_id"] != conversation:
                conversation = t["conversation_id"]
                lines.append(f"\n{_local(t['ts']):%A %Y-%m-%d}:")
            who = "TARS" if t["role"] == "tars" else t["speaker"] or "someone TARS couldn't tell"
            text = (t["text"] or "")[:SAID_CHARS] if t["role"] == "tars" else t["text"] or ""
            lines.append(f"[turn {t['id']}, {_local(t['ts']):%H:%M}] {who}: {text}")
        return f"Skills that ask something:\n{skills}\n\nWhat TARS knows:\n{known}\n\nSaid lately:\n" + "\n".join(lines)
