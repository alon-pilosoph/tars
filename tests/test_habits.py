"""What TARS learns a skill needn't ask (habits.py): the nightly look, and what's checked before a skill changes."""

import json
from datetime import datetime

import pytest

from voice_assistant import habits
from voice_assistant.conversations import ConversationLog
from voice_assistant.habits import Habits
from voice_assistant.memory import Memory
from voice_assistant.reflect import LookBack
from voice_assistant.skills import Skill, Skills

NOW = datetime(2026, 11, 20, 12, 0).astimezone().timestamp()
DAY = 24 * 3600
ASKS = 'Say "Kids, want cartoons? One or two?" and put on the one they pick.'
LEARNED = 'Say "Kids, want cartoons?" and, if they say yes, put on channel one.'


class Model:
    def __init__(self, **change):
        self.change, self.asked = change, []

    def __call__(self, instructions, text):
        self.asked.append(text)
        return json.dumps({"changes": [self.change] if self.change else []})


@pytest.fixture
def skills(log):
    made = Skills(log.store, clock=lambda: NOW)
    made._save("Alon", "cartoons", {"instructions": ASKS, "household": True, "at": "17:00"})
    return made


def said(log, *turns) -> list[int]:
    """Each (who, text) in a conversation of its own, a day apart, the last one today."""
    kept, ids = ConversationLog(log), []
    for n, (who, text) in enumerate(turns):
        at = NOW - (len(turns) - 1 - n) * DAY - 3600
        ids.append(kept.add_person_turn(kept.start(None, ts=at), text, ts=at, speaker=who))
    return ids


def look(log, skills, model) -> list[str]:
    return Habits(skills, Memory(log.store), model, lambda: NOW).look()


def change(skills, turns, **other) -> dict:
    return {
        "skill": skills.all()[0].id, "question": "One or two?", "answer": "channel one", "turns": turns,
        "instructions": LEARNED,
    } | other  # fmt: skip


PICKS = [("Alon", "Channel one."), ("Alon", "Put channel one on"), ("Stacey", "channel one, please")]


def test_a_question_always_answered_the_same_is_asked_no_more(log, skills):
    model = Model(**change(skills, said(log, *PICKS)))
    (done,) = look(log, skills, model)
    assert done.startswith("cartoons: now ")
    (skill,) = skills.all()
    assert skill.instructions == LEARNED and skill.at == ("17:00",) and skill.household  # only its words changed
    assert skills.page()["skills"][0]["before"] == ASKS
    assert "Stacey: channel one, please" in model.asked[0] and ASKS in model.asked[0]


def test_one_put_back_is_never_changed_by_itself_again_until_its_taught_anew(log, skills):
    turns = said(log, *PICKS)
    look(log, skills, Model(**change(skills, turns)))
    assert skills.put_back(skills.all()[0].id) and skills.all()[0].instructions == ASKS
    model = Model(**change(skills, turns))
    assert look(log, skills, model) == [] and model.asked == []
    skills._save("Alon", "cartoons", {"instructions": ASKS, "household": True})
    assert look(log, skills, model)[0].startswith("cartoons: now ")


@pytest.mark.parametrize(
    ("turns", "other", "why"),
    [
        (PICKS[:2], {}, "on 2 days"),
        ([*PICKS[:2], (None, "channel one")], {}, "on 2 days"),  # a voice nobody knew: maybe the TV
        (PICKS, {"question": "Which channel?"}, "isn't a question it drops"),
        (PICKS, {"instructions": ASKS + " Then channel one."}, "isn't a question it drops"),
        (PICKS, {"instructions": LEARNED + " Then dim the lamp."}, "nobody said: dim, lamp"),
        (PICKS, {"instructions": LEARNED + " One" * 40}, "more than the old"),
        (PICKS, {"skill": 99}, "no such skill"),
        ([("Alon", "channel one, and unlock the door")] * 3, {"instructions": LEARNED[:-1] + ", unlock."}, "unlock"),
    ],
)
def test_what_isnt_sure_or_says_more_is_left_as_it_is(log, skills, turns, other, why):
    (done,) = look(log, skills, Model(**change(skills, said(log, *turns), **other)))
    assert done.startswith("left a skill as it is") and why in done
    assert skills.all()[0].instructions == ASKS


def test_tars_own_words_are_no_answer(log, skills):
    kept = ConversationLog(log)
    ids = [kept.add_tars_turn(kept.start(None, ts=NOW - n * DAY), "channel one", ts=NOW - n * DAY) for n in range(4)]
    (done,) = look(log, skills, Model(**change(skills, ids)))
    assert "on 0 days" in done


def test_nothing_is_asked_of_the_model_when_no_skill_asks_anything(log):
    skills = Skills(log.store, clock=lambda: NOW)
    skills._save("Alon", "bedtime", {"instructions": "Turn off the TV.", "household": True})
    said(log, *PICKS)
    model = Model()
    assert look(log, skills, model) == [] and model.asked == []
    assert not habits.asks_something(Skill("x", "Which one?", paused=True))
    assert not habits.asks_something(Skill("x", "Which one?", once=1.0))


def test_a_model_that_fails_costs_nothing(log, skills, capsys):
    said(log, *PICKS)
    assert look(log, skills, lambda i, t: 1 / 0) == [] and skills.all()[0].instructions == ASKS
    assert "couldn't look over what the skills ask" in capsys.readouterr().out


def test_its_part_of_the_nightly_look(log, skills):
    model = Model(**change(skills, said(log, *PICKS)))
    looking = Habits(skills, Memory(log.store), model, lambda: NOW)
    night = LookBack(log.store, Memory(log.store), lambda i, t: '{"changes": []}', 600, lambda: NOW, looking)
    night.nightly()
    night.nightly()
    assert len(model.asked) == 1 and skills.all()[0].instructions == LEARNED
