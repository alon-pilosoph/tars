"""TARS's own ideas (ideas.py): once a night, after HOUR, it reads back its day and offers what it could do better as a
wish of its own; only from turns it was shown, never one much like a wish before it, never about music, and with no
names in what would be posted to GitHub."""

import json
from datetime import datetime

import pytest

from voice_assistant.ideas import HOUR, IDEA, MUSIC, WINDOW_DAYS, Ideas, docs_index, unnamed
from voice_assistant.wishes import issue

NIGHT = datetime(2026, 12, 2, HOUR, 30).astimezone().timestamp()
DAY = NIGHT - 10 * 3600  # yesterday afternoon


class Model:
    """Answers with the next of `answers` (a list of ideas, or an exception), and keeps what it was asked."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def __call__(self, instructions: str, text: str) -> str:
        self.asked.append((instructions, text))
        answer = self.answers.pop(0) if self.answers else []
        if isinstance(answer, Exception):
            raise answer
        return json.dumps({"ideas": answer})


def idea(turns, **fields) -> dict:
    return {
        "noticed": "Alon asked twice for the bus times and I couldn't give them.",
        "turns": turns,
        "idea": "Say when Alon's next bus leaves",
        "why": "No public transport times; a transit API for the stop would do.",
    } | fields


class Told:
    def __init__(self, offered: bool = True):
        self.offers, self.plain, self.offered = [], [], offered

    def offer(self, number: int, text: str) -> list[str]:
        self.offers.append((number, text))
        return ["Alon"] if self.offered else []

    def tell(self, text: str) -> list[str]:
        self.plain.append(text)
        return ["Alon"]


@pytest.fixture
def now():
    return [NIGHT]


@pytest.fixture
def told():
    return Told()


def make(log, model, told, now, offer=True, most=1):
    return Ideas(
        log.store,
        model,
        told.offer if offer else None,
        told.tell,
        lambda: ["Alon", "Stacey"],
        "- The house: devices through Home Assistant",
        most,
        clock=lambda: now[0],
    )


def chat(convos, *said, at=DAY, via=None):
    """A conversation of (who, text) turns, TARS's as ("TARS", text); the turn ids."""
    conversation = convos.start(None, ts=at, via=via)
    ids = []
    for i, (who, text) in enumerate(said):
        when = at + i
        if who == "TARS":
            ids.append(convos.add_tars_turn(conversation, text, ts=when))
        else:
            ids.append(convos.add_person_turn(conversation, text, speaker=who, ts=when))
    return ids


def test_once_a_night_after_the_hour_an_idea_is_kept_as_a_wish_and_offered(log, convos, told, now):
    ids = chat(convos, ("Alon", "When's the next bus?"), ("TARS", "I can't look up bus times."))
    model = Model([idea(ids)])
    ideas = make(log, model, told, now)
    now[0] = NIGHT - 2 * 3600  # before HOUR: not yet
    assert ideas.tick() == [] and not model.asked
    now[0] = NIGHT
    [number] = ideas.tick()
    wish = log.store.row("SELECT * FROM wishes WHERE id=?", (number,))
    assert wish["via"] == IDEA and wish["person"] is None and wish["build"] is None
    [(offered, text)] = told.offers
    assert offered == number and "Alon asked twice" in text and "What I'd build:" in text
    assert ideas.tick() == [] and len(model.asked) == 1  # once a day


def test_what_would_be_posted_names_nobody(log, convos, told, now):
    ids = chat(convos, ("Stacey", "Remind Dana about the vet"), ("TARS", "I can't."))
    wish_idea = idea(ids, idea="Tell STACEY's sister Dana", why="Alon and stacey both asked; Dana isn't on Telegram")
    [number] = make(log, Model([wish_idea]), told, now).look()
    wish = log.store.row("SELECT * FROM wishes WHERE id=?", (number,))
    title, body = issue(dict(wish))
    for name in ("Stacey", "Alon"):
        assert name.lower() not in (title + body).lower()
    assert "someone's sister" in wish["asked"]
    assert "TARS suggested this" in body and "**The idea:**" in body
    assert "Alon asked twice" in told.offers[0][1]  # the maintainers' own chat keeps the names


def test_an_idea_must_rest_on_a_turn_it_was_shown_and_not_repeat_a_wish(log, convos, told, now):
    ids = chat(convos, ("Alon", "When's the next bus?"), ("TARS", "I can't."))
    log.store.write(
        "INSERT INTO wishes (at, person, via, asked, why) VALUES (?, ?, ?, ?, ?)",
        (DAY - 86400, "Stacey", "voice", "Say when someone's next bus leaves", "no transit times"),
    )
    answer = [idea([99999]), idea(ids), idea(ids, idea="Read out the school's updates")]
    noted = make(log, Model(answer), told, now, most=3).look()
    assert len(noted) == 1  # the first cites nothing shown, the second is the earlier wish again
    assert log.store.row("SELECT asked FROM wishes WHERE id=?", (noted[0],))["asked"] == "Read out the school's updates"


def test_at_most_a_night_s_worth_and_none_when_nothing_happened(log, convos, told, now):
    model = Model()
    assert make(log, model, told, now).look() == [] and not model.asked  # no turns: no request at all
    ids = chat(convos, ("Alon", "When's the next bus?"), ("TARS", "I can't."))
    two = [idea(ids), idea(ids, idea="Read out the school's updates")]
    assert len(make(log, Model(two), told, now, most=1).look()) == 1


def test_overheard_turns_and_conversations_about_music_are_never_read(log, convos, told, now):
    ids = chat(convos, ("Alon", "What's the weather?"), ("TARS", "Sunny, 24."))
    convos.mark_not_for_tars(chat(convos, ("Stacey", "I'm telling you, the plumber is useless"))[0])
    chat(convos, ("Alon", "Play some jazz"), ("TARS", "Playing jazz on Spotify."))
    model = Model([])
    make(log, model, told, now).look()
    [(_, text)] = model.asked
    assert f"[turn {ids[0]}] Alon: What's the weather?" in text
    assert "plumber" not in text and "jazz" not in text.lower()
    assert MUSIC.search("next song") and not MUSIC.search("a playful answer")


def test_what_went_wrong_is_marked_and_the_next_look_starts_where_this_one_ended(log, convos, told, now):
    conversation = convos.start(None, ts=DAY)
    convos.add_person_turn(conversation, "Turn on the boiler", speaker="Alon", ts=DAY)
    slow = convos.add_tars_turn(conversation, "Done.", ts=DAY + 1, timings={"total": 6.2})
    failed = convos.add_tars_turn(conversation, "Sorry.", ts=DAY + 2, failed_at="llm", error="timed out")
    convos.rate(slow, "bad")
    model = Model([], [])
    ideas = make(log, model, told, now)
    ideas.look()
    text = model.asked[0][1]
    assert f"[turn {slow}] TARS: Done. [rated bad] [6.2 s to answer]" in text
    assert f"[turn {failed}] TARS: Sorry. [failed at llm: timed out]" in text
    now[0] += 86400
    assert ideas.look() == [] and len(model.asked) == 1  # nothing new since: not asked again


def test_a_failed_look_is_tried_again_on_the_same_turns_never_further_back_than_the_window(log, convos, told, now):
    chat(convos, ("Alon", "Long ago"), at=NIGHT - (WINDOW_DAYS + 1) * 86400)
    ids = chat(convos, ("Alon", "When's the next bus?"), ("TARS", "I can't."))
    model = Model(RuntimeError("down"), [idea(ids)])
    ideas = make(log, model, told, now)
    assert ideas.look() == []
    assert len(ideas.look()) == 1
    assert "Long ago" not in model.asked[1][1] and "next bus" in model.asked[1][1]


def test_without_the_wish_granter_it_s_a_plain_suggestion(log, convos, told, now):
    ids = chat(convos, ("Alon", "When's the next bus?"), ("TARS", "I can't."))
    make(log, Model([idea(ids)]), told, now, offer=False).look()
    assert not told.offers
    [text] = told.plain
    assert "What I'd build:" in text and "wish granter" in text


def test_the_docs_index_and_names_taken_out():
    readme = "| [The house](docs/home.md) | devices through Home Assistant |\n| Part | Result |\n"
    assert docs_index(readme) == "- The house: devices through Home Assistant"
    said = unnamed("Ask Al about Alon's car; ALON knows", ["Al", "Alon"])
    assert said == "Ask someone about someone's car; someone knows"
