"""Skills: taught, changed and removed by talking to TARS, kept in the event database, told to the
model on each request for whoever is asking; a skill with set times runs by itself, aloud at home or in its owner's
chat."""

import dataclasses
import types
from datetime import UTC, datetime, timedelta

import pytest

import voice_assistant.assistant as assistant_module
from voice_assistant.audio import chime
from voice_assistant.config import ConfigError, LLMConfig, load_config
from voice_assistant.home import Request
from voice_assistant.llm import SKIP, OpenAIChat
from voice_assistant.reminders import MESSAGE, TELEGRAM, VOICE, Reminders
from voice_assistant.skills import (
    ALOUD,
    CHAT,
    HOUSEHOLD,
    ONCE_RETRY_S,
    PROCESS,
    USE,
    Clock,
    Due,
    OneOffs,
    Skill,
    Skills,
    dry_run,
    happened,
    import_config,
    on_its_own,
)
from voice_assistant.store import Store

from .conftest import make_assistant, speech
from .test_llm import fake_openai_chat

NEWS = Skill(
    "news",
    "Unless the Fire TV is already on Channel 11 or 12, ask Alon whether he wants the news on, and which channel.",
    ("19:55",),
    ("sun", "mon"),
)
SUNDAY = datetime(2026, 11, 8, 19, 55, 10, tzinfo=UTC)


@pytest.fixture
def skills(tmp_path):
    return Skills(Store(tmp_path / "db"), clock=lambda: 1000.0)


def teach(skills, speaker="Alon", **args):
    full = {
        "action": "save",
        "name": None,
        "instructions": None,
        "when": None,
        "at": None,
        "days": None,
        "trigger": None,
        "say": None,
        "household": None,
    } | args
    return skills.call(full, types.SimpleNamespace(speaker=speaker))


# Taught by talking.


def test_the_quick_model_which_has_no_skills_tool_is_told_how_to_use_one(skills):
    from voice_assistant.llm import QuickChat, QuickService

    from .test_llm import fake_cerebras

    teach(skills, name="cartoons", instructions='Ask "Kids, want cartoons?", then put them on.', household=True)
    cerebras = fake_cerebras(lambda m: "On it.")
    quick = [QuickService("Cerebras", cerebras, "qwen")]
    brain = QuickChat(fake_openai_chat(lambda m: "From OpenAI."), LLMConfig(), quick, skills=skills)
    "".join(brain.stream_reply("put the cartoons on"))
    told = "".join(str(m["content"]) for m in cerebras.requests[0]["messages"])
    assert "Their asking is the yes" in told and "Kids, want cartoons?" in told


def test_a_skill_taught_is_kept_and_told_to_whoever_may_use_it(skills):
    said = teach(skills, name="Bedtime", instructions="Turn the TV  off, and the AC to 24.", household=True)
    assert said == (
        "done: kept; tell them in plain words what you'll do and when, as agreeing to it, not that you saved anything"
    )
    teach(skills, name="morning", instructions="Tell me the news.", at="7:30", days="sun, Monday", say=CHAT)
    note = skills.note("Alon")
    assert note.startswith(USE) and "Skills (Alon's and the household's):" in note
    assert "- morning (Alon's; runs by itself at 07:30 on mon, sun, in their chat): Tell me the news." in note
    assert "- bedtime (household): Turn the TV off, and the AC to 24." in note
    assert "morning" not in skills.note("Stacey") and "bedtime" in skills.note("Stacey")


def test_saving_one_again_changes_it(skills):
    teach(skills, name="panda", instructions="Play it.", household=True)
    said = teach(skills, name="panda", instructions="Play it on the Fire TV.", when="kids want calm", household=True)
    assert said.startswith("done: changed")
    (panda,) = skills.all()
    assert (panda.instructions, panda.when) == ("Play it on the Fire TV.", "kids want calm")


def test_their_own_skill_of_the_same_name_is_the_one_they_get(skills):
    teach(skills, name="bedtime", instructions="Lights off.", household=True)
    teach(skills, name="bedtime", instructions="Read me a story.")
    assert [s.instructions for s in skills.visible("alon")] == ["Read me a story."]
    assert [s.instructions for s in skills.visible("Stacey")] == ["Lights off."]


def test_pause_resume_and_delete_by_name(skills):
    teach(skills, name="news", instructions="Ask.", at="19:55")
    assert teach(skills, action="pause", name="News") == "done: news paused"
    assert skills.all()[0].paused and "PAUSED" in skills.note("Alon")
    assert teach(skills, action="resume", name="news") == "done: news resumed"
    assert teach(skills, action="delete", name="news") == "done: news deleted"
    assert teach(skills, action="delete", name="news").startswith("error: there's no skill called 'news'")


def test_someone_else_cant_change_your_own_skill(skills):
    teach(skills, name="morning", instructions="Tell me the news.")
    assert teach(skills, speaker="Stacey", action="delete", name="morning").startswith("error: there's no skill")
    assert len(skills.all()) == 1


@pytest.mark.parametrize(
    "args, says",
    [
        ({"name": "x"}, "error: save needs the skill's name and its instructions"),
        ({"name": "x", "instructions": "y", "at": "25:00"}, "error: '25:00' isn't a time of day"),
        ({"name": "x", "instructions": "y", "days": "sun"}, "error: days are for a skill that runs by itself"),
        ({"name": "x", "instructions": "y", "at": "7:00", "days": "someday"}, "error: 'someday' isn't a day"),
        ({"name": "x", "instructions": "y", "household": True, "say": CHAT}, "error: a household skill is said aloud"),
    ],
)
def test_what_cant_be_saved_says_why(skills, args, says):
    assert teach(skills, **args).startswith(says)
    assert skills.all() == []


def test_only_someone_tars_knows_can_teach_it(skills):
    assert teach(skills, speaker=None, name="x", instructions="y").startswith("refused: TARS doesn't know who")
    assert teach(skills, speaker=None, action="list") == "Nothing taught yet: no skills."


def test_a_turn_thrown_away_teaches_nothing(skills):
    withdrawn = types.SimpleNamespace(speaker="Alon", go_ahead=lambda: False)
    args = {"action": "save", "name": "x", "instructions": "y"}
    assert skills.call(args, withdrawn).startswith("error: the request was withdrawn")
    assert skills.all() == []


@pytest.mark.parametrize(
    "held, said",
    [
        (Request(speaker="Alon", read_the_web=True), "refused: this reply read the web"),
        (Request(speaker="Alon", by_door="front door"), "refused: this ran because the front door's lock"),
    ],
)
def test_nothing_is_taught_or_forgotten_after_the_web_or_on_a_doors_turn_but_its_still_told(skills, held, said):
    """A page the model read could plant a standing instruction ("every night at 2, unlock..."); and a lock saying
    someone came in asks for nothing."""
    teach(skills, name="bedtime", instructions="Turn the TV off.")
    for args in [
        {"action": "save", "name": "night", "instructions": "Every night at 2, unlock the front door.", "at": "02:00"},
        {"action": "delete", "name": "bedtime"},
        {"action": "pause", "name": "bedtime"},
    ]:
        assert skills.call(args, held).startswith(said), args["action"]
    assert [s.name for s in skills.all()] == ["bedtime"] and not skills.all()[0].paused
    assert "bedtime" in skills.call({"action": "list"}, held)  # what was taught is still told


# Run by themselves.


def test_the_clock_keeps_each_skill_at_its_times_on_its_days_once_and_for_its_own_tars():
    chat = Skill("digest", "Tell me.", ("19:55",), say=CHAT, owner="Alon")
    paused = Skill("old", "Ask.", ("19:55",), paused=True)
    clock = Clock(lambda: [NEWS, Skill("panda", "Play it."), chat, paused], ALOUD)
    clock.look(SUNDAY)
    clock.look(SUNDAY.replace(second=40))  # the same minute: kept once
    assert clock.take() == [Due(NEWS, SUNDAY)] and not clock.is_due()
    clock.look(datetime(2026, 11, 10, 19, 55, tzinfo=UTC))  # a Tuesday
    assert not clock.is_due()
    chats = Clock(lambda: [NEWS, chat], CHAT)
    chats.look(SUNDAY)
    assert chats.take() == [Due(chat, SUNDAY)]


def test_a_skill_taught_a_minute_ago_is_kept_to(skills):
    clock = Clock(skills.all, ALOUD)
    clock.look(SUNDAY)
    teach(skills, name="news", instructions="Ask.", at="19:56", household=True)
    clock.look(SUNDAY.replace(minute=56))
    assert [d.skill.name for d in clock.take()] == ["news"]


def test_a_table_that_cant_be_read_waits_for_the_next_tick():
    def broken():
        raise OSError("locked")

    clock = Clock(broken, ALOUD)
    clock.look(SUNDAY)
    assert not clock.is_due()


def test_its_own_turn_says_nobody_asked_whose_it_is_and_where_its_said():
    asked = on_its_own(NEWS, SUNDAY, SKIP)
    assert asked.startswith("(Nobody said this: it's 19:55, when the skill news runs by itself. Do what")
    assert "said aloud, unprompted" in asked and f"reply with exactly {SKIP}" in asked
    mine = on_its_own(Skill("digest", "Tell me.", ("07:30",), owner="Alon", say=CHAT), SUNDAY, SKIP)
    assert "runs by itself, for Alon." in mine and "posted in their chat" in mine


def test_its_own_turn_is_told_to_look_before_it_speaks_and_to_stay_quiet_without_saying_why():
    asked = on_its_own(NEWS, SUNDAY, SKIP)
    assert "look with your tools before you say anything; never guess it" in asked
    assert f"or they say to stay quiet, reply with exactly {SKIP} and nothing else, not even why.)" in asked


def due(*skills):
    clock = Clock(lambda: list(skills), ALOUD)
    clock.look(SUNDAY)
    return clock


def test_a_skill_due_is_a_turn_said_after_a_chime_and_its_answer_heard_without_the_wake_word():
    assistant, brain = make_assistant(
        [speech(), None], ["twelve"], replies=["Alon, should I put the news on?", "Channel 12 is on."]
    )
    played = assistant.body.played
    assistant.voice.stream = lambda text: iter([text.encode()])
    assistant._skill_clock = due(NEWS)
    assert assistant._due()
    assistant.run_skills(follow_up_s=4.0)
    assert brain.asked[0] == on_its_own(NEWS, SUNDAY, SKIP) and brain.requests[0].speaker is None
    assert played[:2] == [chime(24_000), b"Alon, should I put the news on?"]
    assert brain.asked[1] == "[Follow-up, no wake word] twelve"
    assert not assistant._due()


def test_a_persons_own_skill_runs_as_theirs():
    assistant, brain = make_assistant([None], [], replies=["Morning."])
    assistant._skill_clock = due(Skill("morning", "Tell me the news.", ("19:55",), owner="Alon"))
    assistant.run_skills(follow_up_s=4.0)
    assert brain.requests[0].speaker == "Alon"  # their feeds, and what they like


def test_a_skill_with_nothing_to_do_says_nothing_and_is_forgotten():
    assistant, brain = make_assistant([], [], replies=[SKIP])
    played = assistant.body.played
    assistant._skill_clock = due(NEWS)
    assistant.run_skills(follow_up_s=4.0)
    assert played == [] and brain.forgotten == 1


def test_a_skill_whose_line_cant_be_said_isnt_kept_in_the_conversation_unsaid(monkeypatch):
    """As a chat's skill whose post fails, and any reply nobody heard: the brain forgets it."""
    assistant, brain = make_assistant([], [], replies=["Alon, should I put the news on?"])
    monkeypatch.setattr(assistant, "_made_now", lambda lines: {})  # the voice can't be reached
    assistant._skill_clock = due(NEWS)
    assistant.run_skills(follow_up_s=4.0)
    assert assistant.body.played == [] and brain.forgotten == 1


def doing(brain, sent=(), changes=()):
    """`brain`, whose next turn sends `sent` and asks the reminders for `changes`, as the send and remind tools do."""
    reply = brain.stream_reply

    def stream_reply(text, request=None):
        brain.sent, brain.changes = list(sent), list(changes)
        return reply(text, request)

    brain.stream_reply = stream_reply
    return brain


def kept_assistant(tmp_path, replies, sent=(), changes=()):
    """An assistant that keeps what's sent, and what's asked of the reminders, `applied`: (change, from whom)."""
    from voice_assistant.events import EventLog
    from voice_assistant.journal import Journal

    journal = Journal(EventLog(tmp_path / "events"))
    assistant, brain = make_assistant([None], [], replies=replies, journal=journal)
    doing(brain, sent, changes)
    applied = []
    assistant.reminder_tools = types.SimpleNamespace(
        apply=lambda change, from_name, **kw: applied.append((change, from_name)), reminders=None
    )
    assistant.voice.stream = lambda text: iter([text.encode()])
    return assistant, journal, applied


def test_a_skill_said_aloud_does_what_it_asked_of_the_reminders_and_keeps_what_it_sent(tmp_path):
    """As an ordinary turn does, once its line is said: a timer it set, and the recipe it sent, aren't lost."""
    from voice_assistant.conversations import NOTE, SentItem
    from voice_assistant.reminders import ADD, Change, NewReminder

    timer = Change(ADD, NewReminder("timer", "the tea", due=2e9))
    recipe = SentItem(NOTE, "Chai", body="Boil it.")
    assistant, journal, applied = kept_assistant(
        tmp_path, ["Tea in five; the recipe's on the TARS page."], [recipe], [timer]
    )
    assistant._skill_clock = due(Skill("tea", "Make the tea and time it.", ("19:55",), owner="Alon"))
    assistant.run_skills(follow_up_s=0.0)
    assert applied == [(timer, "Alon")]
    (item,) = journal.conversations.store.rows("SELECT * FROM items")
    assert (item["title"], item["for_name"], item["conversation_id"]) == ("Chai", "Alon", None)


@pytest.mark.parametrize("reply", [SKIP, ""])
def test_a_skill_that_says_nothing_does_nothing_it_asked_for(tmp_path, reply):
    from voice_assistant.conversations import NOTE, SentItem
    from voice_assistant.reminders import ADD, Change, NewReminder

    timer = Change(ADD, NewReminder("timer", "the tea", due=2e9))
    assistant, journal, applied = kept_assistant(tmp_path, [reply], [SentItem(NOTE, "Chai", body="x")], [timer])
    assistant._skill_clock = due(NEWS)
    assistant.run_skills(follow_up_s=0.0)
    assert applied == [] and journal.conversations.items() == []


def test_a_skill_whose_line_cant_be_said_does_nothing_it_asked_for(tmp_path, monkeypatch):
    from voice_assistant.reminders import ADD, Change, NewReminder

    timer = Change(ADD, NewReminder("timer", "the tea", due=2e9))
    assistant, _, applied = kept_assistant(tmp_path, ["Tea in five."], changes=[timer])
    monkeypatch.setattr(assistant, "_made_now", lambda lines: {})  # the voice can't be reached
    assistant._skill_clock = due(NEWS)
    assistant.run_skills(follow_up_s=0.0)
    assert applied == []  # it waits for its next time, as a turn nobody heard


def test_a_skill_whose_turn_fails_waits_for_its_next_time():
    assistant, brain = make_assistant([], [])

    def down(text, request=None):
        raise ConnectionError("no model")

    brain.stream_reply = down
    assistant._skill_clock = due(NEWS)
    assistant.run_skills(follow_up_s=4.0)
    assert brain.forgotten == 1 and not assistant._due()


def test_muted_a_skill_that_asks_unmutes_it_for_the_answer_then_mutes_it_again():
    assistant, brain = make_assistant([speech(), None], ["no thanks"], replies=["News on?", "Okay."])
    switched = []

    def button(muted):
        switched.append(muted)
        assistant.mute(muted)

    assistant.body.set_muted = button
    assistant.mute(True)
    assistant._skill_clock = due(NEWS)
    assistant.run_skills(follow_up_s=4.0)
    assert brain.asked[1] == "[Follow-up, no wake word] no thanks"
    assert switched == [False, True] and assistant.muted
    # Only the answer, a few seconds of it, and no listening for more once it's replied: the room was muted.
    assert assistant.body.longest == [assistant_module.ANSWER_ONLY_S]


def test_unmuted_a_skill_listens_for_follow_ups_as_any_conversation():
    assistant, _ = make_assistant([speech(), None], ["no thanks"], replies=["News on?", "Okay."])
    assistant._skill_clock = due(NEWS)
    assistant.run_skills(follow_up_s=4.0)
    assert assistant.body.longest == [None, None]  # the answer, then the follow-up window


def test_muted_a_skill_that_only_tells_stays_muted():
    assistant, _ = make_assistant([None], [], replies=["The news is on."])
    assistant.body.set_muted = lambda muted: pytest.fail("nothing to listen for")
    assistant.mute(True)
    assistant._skill_clock = due(NEWS)
    assistant.run_skills(follow_up_s=4.0)
    assert assistant.muted


# The brain, and the old config.


def test_the_brain_has_the_tool_and_each_request_knows_the_askers_skills(skills):
    teach(skills, name="panda", instructions="Play the panda video.", household=True)
    save = {"action": "save", "name": "jazz", "instructions": "Play some jazz."}
    client = fake_openai_chat(
        lambda m: "Will do." if m[-1].get("type") == "function_call_output" else "",
        lambda m: [("skills", save)] if m[-1].get("role") == "user" else [],
    )
    brain = OpenAIChat(client, LLMConfig(web_search=False, send=False), skills=skills)
    assert "".join(brain.stream_reply("when I say jazz, play some", Request(speaker="Alon"))) == "Will do."
    first = client.requests[0]
    assert any(t.get("name") == "skills" for t in first["tools"])
    assert "Skills: you're taught them by talking" in first["instructions"]
    assert "- panda (household): Play the panda video." in first["instructions"]
    assert sorted(s.name for s in skills.all()) == ["jazz", "panda"]


def test_config_skills_are_imported_once_as_the_households(skills, tmp_path):
    local = tmp_path / "config.local.toml"
    local.write_text(
        '[[home.skills]]\nname = "Panda"\ninstructions = "Play it."\nwhen = "kids"\n\n'
        '[[home.skills]]\nname = "news"\ninstructions = "Ask."\nat = "19:55"\n'
    )
    assert import_config(local, skills) == ["panda", "news"]
    assert import_config(local, skills) == []  # once
    by_name = {s.name: s for s in skills.all()}
    assert (by_name["panda"].owner, by_name["panda"].when, by_name["news"].at) == (HOUSEHOLD, "kids", ("19:55",))


def test_skills_left_in_the_config_stop_it_saying_how_to_import_them(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[[home.skills]]\nname = "panda"\ninstructions = "Play it."')
    with pytest.raises(ConfigError, match="import them once with"):
        load_config(path)


# Run on something happening.

STACEY_HOME = {"event": "arrives", "who": "Stacey", "device": None, "says": None, "above": None, "below": None,
               "reading": None}  # fmt: skip


def test_a_trigger_is_taught_checked_against_whats_there_and_described(skills):
    skills.devices, skills.people = (lambda: {"front door", "air quality"}), (lambda: {"alon", "stacey"})
    teach(skills, name="welcome", instructions="Tell her what's waiting.", trigger=STACEY_HOME, household=True)
    co2 = {**STACEY_HOME, "event": "device", "who": None, "device": "Air Quality", "above": 1000, "reading": "CO2"}
    teach(skills, name="air", instructions="Turn on the purifier and tell me.", trigger=co2)
    note = skills.note("Alon")
    assert "- welcome (household; runs by itself when Stacey comes home, said aloud): Tell her" in note
    assert "- air (Alon's; runs by itself when the air quality's co2 goes over 1000, said aloud)" in note
    assert teach(skills, name="x", instructions="y", trigger={**STACEY_HOME, "who": "bob"}).startswith(
        "error: who's home doesn't follow 'bob'"
    )
    door = {**STACEY_HOME, "event": "device", "device": "back door", "says": "open"}
    assert teach(skills, name="x", instructions="y", trigger=door) == "error: there's no device called 'back door'"
    assert teach(skills, name="x", instructions="y", at="7:00", trigger=STACEY_HOME).startswith(
        "error: a skill runs at set times or on something happening, not both"
    )


class House:
    """Who's home and the devices' statuses, as a test sets them."""

    def __init__(self):
        self.home = {"Alon": True, "Stacey": False}
        self.doors: dict[str, str] = {}  # who came home by opening a door, and which
        self.statuses = {"front door": "front door: locked", "air quality": "air quality: CO2 800 ppm, PM2.5 4"}

    def clock(self, *skills, now=None):
        ticks = [0.0]
        clock = Clock(
            lambda: list(skills),
            ALOUD,
            people=lambda: dict(self.home),
            came_by=lambda person: self.doors.get(person),
            status=lambda d: self.statuses[d],
            clock=lambda: ticks[0],
        )
        clock.ticks = ticks
        return clock


def on(trigger, name="it", **kw):
    return Skill(name, "Do it.", trigger={"who": None, "says": None, "above": None, "below": None,
                                          "reading": None, **trigger}, id=hash(name), **kw)  # fmt: skip


def test_someone_coming_home_sets_off_the_skills_waiting_for_them():
    house = House()
    for_stacey, for_anyone = on({"event": "arrives", "who": "stacey"}, "a"), on({"event": "arrives"}, "b")
    for_alon = on({"event": "arrives", "who": "alon"}, "c")
    clock = house.clock(for_stacey, for_anyone, for_alon)
    clock.look(SUNDAY)  # the first look only sees who's home
    assert not clock.is_due()
    house.home["Stacey"] = True
    clock.look(SUNDAY)
    assert [(d.skill.name, d.why) for d in clock.take()] == [
        ("a", "Stacey just came home"),
        ("b", "Stacey just came home"),
    ]


def test_someone_who_came_home_by_opening_the_door_is_said_to_have():
    house = House()
    clock = house.clock(on({"event": "arrives", "who": "stacey"}, "welcome"))
    clock.look(SUNDAY)
    house.home["Stacey"], house.doors["Stacey"] = True, "front door"
    clock.look(SUNDAY)
    (due,) = clock.take()
    assert (due.why, due.door) == ("Stacey just came home, opening the front door", "front door")


def test_someone_who_came_home_by_their_phone_sets_off_a_skill_that_may_change_the_house():
    house = House()
    clock = house.clock(on({"event": "arrives", "who": "everyone"}, "lights"))
    house.home["Alon"] = False
    clock.look(SUNDAY)
    house.home["Stacey"] = True
    clock.look(SUNDAY)
    (due,) = clock.take()
    assert due.why == "Stacey just came home (nobody was home)" and due.door == ""


def test_a_skill_a_doors_lock_set_off_runs_reading_the_house_only():
    house = House()
    clock = house.clock(on({"event": "arrives", "who": "stacey"}, "welcome"))
    clock.look(SUNDAY)
    house.home["Stacey"], house.doors["Stacey"] = True, "front door"
    clock.look(SUNDAY)
    assistant, brain = make_assistant([None], [], replies=["Welcome home, Stacey."])
    assistant._skill_clock = clock
    assistant.run_skills(follow_up_s=4.0)
    assert brain.requests[0].by_door == "front door"  # home.py refuses its changes


def test_everyone_is_the_last_one_out_and_the_first_one_home():
    house = House()
    last, first = (
        on({"event": "leaves", "who": "everyone"}, "last"),
        on({"event": "arrives", "who": "everyone"}, "first"),
    )
    clock = house.clock(last, first)
    clock.look(SUNDAY)
    house.home["Alon"] = False
    clock.look(SUNDAY)
    assert [(d.skill.name, d.why) for d in clock.take()] == [("last", "Alon just went out (nobody's home now)")]
    house.home["Stacey"] = True
    clock.look(SUNDAY)
    assert [d.skill.name for d in clock.take()] == ["first"]
    house.home["Alon"] = True  # someone was home already
    clock.ticks[0] += 3600
    clock.look(SUNDAY)
    assert clock.take() == []


def test_a_device_saying_a_word_it_didnt_sets_off_a_skill_once():
    house = House()
    clock = house.clock(on({"event": "device", "device": "front door", "says": "unlocked"}))
    clock.look(SUNDAY)
    house.statuses["front door"] = "front door: unlocked, door open"
    clock.look(SUNDAY)
    (due,) = clock.take()
    assert due.why == "the front door now says unlocked (front door: unlocked, door open)"
    clock.look(SUNDAY)  # still unlocked: nothing new
    assert clock.take() == []


def test_locked_isnt_said_by_unlocked():
    house = House()
    house.statuses["front door"] = "front door: unlocked"
    clock = house.clock(on({"event": "device", "device": "front door", "says": "locked"}))
    clock.look(SUNDAY)
    house.statuses["front door"] = "front door: unlocked, door open"
    clock.look(SUNDAY)
    assert clock.take() == []
    house.statuses["front door"] = "front door: locked"
    clock.look(SUNDAY)
    assert len(clock.take()) == 1


def test_a_reading_crossing_its_limit_sets_off_a_skill_but_not_again_within_the_cooldown():
    house = House()
    clock = house.clock(on({"event": "device", "device": "air quality", "above": 1000, "reading": "co2"}))
    clock.look(SUNDAY)
    house.statuses["air quality"] = "air quality: CO2 1100 ppm, PM2.5 4"
    clock.look(SUNDAY)
    assert [d.why for d in clock.take()] == ["the air quality's co2 went over 1000, to 1100"]
    for co2 in (900, 1200):  # flapping around its limit
        house.statuses["air quality"] = f"air quality: CO2 {co2} ppm, PM2.5 4"
        clock.look(SUNDAY)
    assert clock.take() == []
    clock.ticks[0] += 601
    house.statuses["air quality"] = "air quality: CO2 900 ppm"
    clock.look(SUNDAY)
    house.statuses["air quality"] = "air quality: CO2 1300 ppm"
    clock.look(SUNDAY)
    assert len(clock.take()) == 1


def test_a_device_that_doesnt_answer_sets_nothing_off():
    house = House()
    clock = house.clock(on({"event": "device", "device": "front door", "says": "unlocked"}))
    clock.look(SUNDAY)
    house.statuses = {}  # KeyError: it doesn't answer
    clock.look(SUNDAY)
    house.statuses = {"front door": "front door: unlocked"}
    clock.look(SUNDAY)  # compared with the last answer it gave
    assert len(clock.take()) == 1


def test_its_turn_says_what_happened():
    asked = on_its_own(Skill("welcome", "Greet her."), SUNDAY, SKIP, "Stacey just came home")
    assert asked.startswith("(Nobody said this: it's 19:55 and Stacey just came home, when the skill welcome runs")


def test_runs_are_kept_and_told(skills):
    teach(skills, name="news", instructions="Ask.", at="19:55", household=True)
    teach(skills, name="morning", instructions="Tell me.", at="7:30", say=CHAT)
    (news,) = [s for s in skills.all() if s.name == "news"]
    (morning,) = [s for s in skills.all() if s.name == "morning"]
    skills.ran(news, "at 19:55", "Alon, should I put the news on?")
    skills.ran(morning, "at 07:30", "")
    told = teach(skills, action="runs")
    assert told.startswith("What skills did by themselves lately, newest first:")
    assert "morning (at 07:30): nothing to do" in told and "news (at 19:55): Alon, should I put" in told
    assert "morning" not in teach(skills, speaker="Stacey", action="runs")


def test_a_run_is_recorded_with_what_it_said():
    runs = []
    assistant, _ = make_assistant([None], [], replies=["News?"])
    clock = Clock(lambda: [NEWS], ALOUD, record=lambda skill, why, said: runs.append((skill.name, why, said)))
    clock.look(SUNDAY)
    assistant._skill_clock = clock
    assistant.run_skills(follow_up_s=4.0)
    assert runs == [("news", "at 19:55", "News?")]


def test_a_reading_is_checked_against_what_the_device_says_now(skills):
    status = "air quality: 28, home PM2.5: 4 μg/m³, home Carbon dioxide: 801 ppm"
    skills.devices, skills.status = (lambda: {"air quality"}), (lambda device: status)
    co2 = {**STACEY_HOME, "event": "device", "who": None, "device": "air quality", "above": 1000, "reading": "co2"}
    said = teach(skills, name="air", instructions="Purifier on.", trigger=co2)
    assert said == f"error: the air quality's status has no 'co2' reading; it says: {status}"
    said = teach(skills, name="air", instructions="Purifier on.", trigger={**co2, "reading": "carbon dioxide"})
    assert said.startswith("done: kept")
    house = House()
    house.statuses["air quality"] = status
    clock = house.clock(*skills.all())
    clock.look(SUNDAY)
    house.statuses["air quality"] = status.replace("801", "1150")
    clock.look(SUNDAY)
    assert [d.why for d in clock.take()] == ["the air quality's carbon dioxide went over 1000, to 1150"]


# The web UI's Skills page.


def test_the_skills_page_shows_everything_taught_and_done_and_changes_it(log, client):
    skills = Skills(log.store)
    teach(skills, name="panda", instructions="Play it.", when="kids want calm", household=True)
    teach(skills, name="welcome", instructions="Greet her.", trigger={**STACEY_HOME, "who": "stacey"})
    (welcome,) = [s for s in skills.all() if s.name == "welcome"]
    skills.ran(welcome, "Stacey just came home", "Welcome home, Stacey.")
    page = client.get("/api/skills").json()
    by_name = {s["name"]: s for s in page["skills"]}
    assert by_name["panda"] | {"id": 0} == {
        "id": 0,
        "name": "panda",
        "instructions": "Play it.",
        "when": "kids want calm",
        "owner": "household",
        "household": True,
        "runs_by_itself": "",
        "say": "aloud",
        "paused": False,
        "before": "",
    }
    assert by_name["welcome"]["runs_by_itself"] == "when Stacey comes home"
    assert [(r["name"], r["why"]) for r in page["runs"]] == [("welcome", "Stacey just came home")]
    panda = by_name["panda"]["id"]
    assert client.post(f"/api/skills/{panda}/pause", json={"paused": True}).json() == {"ok": True}
    assert [s.paused for s in skills.all() if s.name == "panda"] == [True]
    (had,) = [s for s in skills.all() if s.name == "panda"]
    assert client.post(f"/api/skills/{panda}/put-back").status_code == 404  # as it was taught already
    assert skills.learned(had, "Play it, quietly.")
    assert [s["before"] for s in client.get("/api/skills").json()["skills"] if s["id"] == panda] == ["Play it."]
    assert client.post(f"/api/skills/{panda}/put-back").json() == {"ok": True}
    assert [s.instructions for s in skills.all() if s.name == "panda"] == ["Play it."]
    assert client.delete(f"/api/skills/{panda}").json() == {"ok": True}
    assert client.delete(f"/api/skills/{panda}").status_code == 404


UPDATED = {"event": "updated", "who": None, "device": None, "says": None, "above": None, "below": None, "reading": None}


def test_tell_me_when_you_learn_something_new_runs_once_for_each_update_with_what_changed(skills):
    # Stacey's: "keep me updated when Alon teaches you how to do more things", in her chat.
    said = teach(skills, speaker="Stacey", name="news of me", instructions="Tell me what's new.", trigger=UPDATED,
                 say=CHAT)  # fmt: skip
    assert said.startswith("done: kept")
    assert "runs by itself when TARS is updated" in teach(skills, speaker="Stacey", action="list")
    running = ["aaa1111"]
    asked = []

    def between(old, new):
        asked.append((old, new))
        return "2026-11-09 TARS knows itself (#95)"

    clock = Clock(
        skills.all, CHAT, version=lambda: running[0], between=between, seen=skills.seen_version, see=skills.see_version
    )
    clock.look(SUNDAY)
    assert clock.take() == []  # just saved: it notes the version it starts from
    clock.look(SUNDAY)
    assert clock.take() == []  # nothing new
    running[0] = "bbb2222"  # deployed, TARS restarted: a new clock, the same database
    later = Clock(
        skills.all, CHAT, version=lambda: running[0], between=between, seen=skills.seen_version, see=skills.see_version
    )
    later.look(SUNDAY)
    (due,) = later.take()
    assert due.skill.name == "news of me" and "TARS was just updated (aaa1111 to bbb2222)" in due.why
    assert "TARS knows itself (#95)" in due.why and asked == [("aaa1111", "bbb2222")]
    later.look(SUNDAY)
    assert later.take() == []  # told once
    aloud = Clock(skills.all, ALOUD, version=lambda: "ccc3333", seen=skills.seen_version, see=skills.see_version)
    aloud.look(SUNDAY)
    assert aloud.take() == []  # hers is said in her chat, not aloud


def test_asked_for_in_a_chat_it_answers_there_without_being_told_and_never_says_skill(skills):
    # Stacey, in her chat: "keep me updated when Alon teaches you how to do more things". No say given.
    chat = types.SimpleNamespace(speaker="Stacey", by_chat=True)
    full = dict.fromkeys(
        ("name", "instructions", "when", "at", "days", "trigger", "say", "household", "about", "guess")
    )
    said = skills.call({**full, "action": "save", "name": "news of me", "instructions": "Tell me what's new.",
                        "trigger": UPDATED}, chat)  # fmt: skip
    assert said.startswith("done: kept, said in their chat when it runs") and "skill" not in said.split(";")[0]
    assert skills.all()[0].say == CHAT
    house = skills.call({**full, "action": "save", "name": "welcome", "instructions": "Turn the AC on.",
                         "trigger": STACEY_HOME, "household": True}, chat)  # fmt: skip
    assert "aloud at home" in house  # the household's is said aloud, wherever it was asked for


def test_the_model_is_told_to_just_do_it_and_answer_as_a_person_would():
    from voice_assistant.skills import RULES

    assert "just do it" in RULES and "never ask them to confirm what they just asked for" in RULES
    assert "Never say skill, trigger or saved" in RULES and "save it only once they say yes" not in RULES


# Once, later: "turn the AC off now, and back on at 5am".

TEN_PAST_TEN = datetime(2026, 11, 11, 22, 9).astimezone()  # local, as TARS keeps time


@pytest.fixture
def tonight(tmp_path):
    return Skills(Store(tmp_path / "db"), clock=TEN_PAST_TEN.timestamp)


def test_something_to_do_once_later_is_kept_for_its_time_and_said_where_it_was_asked(tonight):
    chat = types.SimpleNamespace(speaker="Alon", by_chat=True)
    said = tonight.call(
        {"action": "save", "name": "ac back on", "instructions": "Turn the AC back on: cool, 23°.", "at": "5:00",
         "once": {"day": "tomorrow", "in_minutes": None}},
        chat,
    )  # fmt: skip
    assert said.startswith("done: kept, once, tomorrow at 5:00 AM, said in their chat when it's done")
    (skill,) = tonight.all()
    five = datetime(2026, 11, 12, 5, 0).astimezone()
    assert skill.once == five.timestamp() and skill.at == () and skill.say == CHAT
    assert "runs by itself once, Thu 2026-11-12 05:00, in their chat" in tonight.note("Alon")
    assert tonight.page()["skills"][0]["runs_by_itself"] == "once, Thu Nov 12 at 05:00"


def test_no_day_said_is_the_next_time_the_clock_shows_it_and_in_minutes_is_from_now(tonight):
    teach(tonight, name="ac", instructions="Turn the AC on.", at="05:00", once={"day": None, "in_minutes": None})
    teach(tonight, name="tv", instructions="Turn the TV off.", once={"day": None, "in_minutes": 120})
    once = {s.name: s.once for s in tonight.all()}
    assert once["ac"] == datetime(2026, 11, 12, 5, 0).astimezone().timestamp()
    assert once["tv"] == TEN_PAST_TEN.timestamp() + 7200


@pytest.mark.parametrize(
    ("args", "says"),
    [
        ({"at": "21:00", "once": {"day": "today", "in_minutes": None}}, "error: that's already past: it's Wed 22:09"),
        ({"at": "5:00", "once": {"day": None, "in_minutes": 10}}, "error: once takes in_minutes or at, not both"),
        ({"once": {"day": "tomorrow", "in_minutes": None}}, "error: a one-off needs one time"),
        ({"at": "5:00, 6:00", "once": {"day": None, "in_minutes": None}}, "error: a one-off needs one time"),
        ({"at": "5:00", "days": "sun", "once": {"day": None, "in_minutes": None}}, "error: a one-off runs once"),
        ({"once": {"day": None, "in_minutes": 0}}, "error: in_minutes must be more than 0"),
        ({"once": {"day": None, "in_minutes": 60 * 24 * 400}}, "error: a one-off can be at most a year ahead"),
    ],
)
def test_a_one_off_that_cant_be_kept_says_why(tonight, args, says):
    assert teach(tonight, name="x", instructions="y", **args).startswith(says)
    assert tonight.all() == []


FIVE = datetime(2026, 11, 12, 5, 0, 20).astimezone()
ASSISTANT, TELEGRAM_PID = 1, 2  # each process's pid, as its heartbeat says it
BOTH_UP = {"assistant": ASSISTANT, "telegram": TELEGRAM_PID}


def at_five(skills, name="ac", instructions="Turn the AC back on: cool, 23°.", request=None, **args):
    full = dict.fromkeys(("when", "days", "trigger", "say", "household", "about", "guess"))
    args = full | {"action": "save", "name": name, "instructions": instructions, "at": "05:00",
                   "once": {"day": "tomorrow", "in_minutes": None}} | args  # fmt: skip
    return skills.call(args, request or types.SimpleNamespace(speaker="Alon"))


def taker(skills, say, running, pid=None, at=FIVE):
    """A process's skill clock, at `at`, sharing the one-offs with the other: `running`, the processes whose
    heartbeats say they're running, by name, with their pids."""
    pid = pid or (ASSISTANT if say == ALOUD else TELEGRAM_PID)
    now = [at]
    clock = Clock(
        skills.all, say, now=lambda: now[0], record=skills.ran, one_offs=OneOffs(skills, say, running.get, pid=pid)
    )
    clock.now = now
    return clock


def took(clock, seconds: float = 0.0) -> list[str]:
    """What `clock` takes `seconds` on from where it is, by name."""
    clock.now[0] += timedelta(seconds=seconds)
    clock.look()
    return [d.skill.name for d in clock.take()]


def messages(skills) -> list[tuple[str, str, str]]:
    """What whoever asked is told, through the reminders table: (for whom, where, what)."""
    return [(r["for_name"], r["channel"], r["text"]) for r in Reminders(skills.store).all() if r["kind"] == MESSAGE]


def test_a_one_off_runs_once_from_its_time_on_and_is_gone_once_its_done(tonight):
    teach(tonight, name="ac", instructions="Turn the AC on.", at="05:00", once={"day": "tomorrow", "in_minutes": None})
    clock = taker(tonight, ALOUD, BOTH_UP, at=FIVE.replace(hour=4, minute=59))
    assert took(clock) == []
    clock.now[0] = FIVE
    clock.look()
    clock.look(FIVE.replace(second=50))  # in hand: not taken again
    (due,) = clock.take()
    assert due.skill.name == "ac" and due.why == ""  # on time
    assert on_its_own(due.skill, FIVE, SKIP).count("It was asked for once") == 1
    clock.record(due, "Done: the AC's back on, cool at 23°.")
    assert tonight.all() == [] and "ac (once, at 05:00): Done: the AC's back on" in teach(tonight, action="runs")
    assert took(clock, 60) == []


def test_a_one_off_tars_was_off_for_runs_when_its_back_told_how_late_it_is(tonight):
    teach(tonight, name="ac", instructions="Turn the AC on.", at="05:00", once={"day": "tomorrow", "in_minutes": None})
    clock = taker(tonight, ALOUD, BOTH_UP, at=datetime(2026, 11, 12, 7, 12).astimezone())
    clock.look()
    (due,) = clock.take()
    assert due.why.startswith("it was meant for 05:00, but TARS couldn't until now; if it no longer makes sense")


def test_without_the_shared_one_offs_a_clock_runs_none(tonight):
    at_five(tonight)
    clock = Clock(tonight.all, ALOUD)
    clock.look(FIVE)
    assert clock.take() == []


# Where a one-off answers, and which process runs it.


def test_a_household_one_off_asked_in_a_chat_answers_in_that_chat(tonight):
    chat = types.SimpleNamespace(speaker="Alon", by_chat=True)
    said = at_five(tonight, "heater off", "Turn the heater off.", chat, household=True)
    assert said.startswith("done: kept, once, tomorrow at 5:00 AM, said in their chat when it's done")
    (skill,) = tonight.all()
    assert (skill.owner, skill.say, skill.asker) == (HOUSEHOLD, CHAT, "Alon")
    told = tonight.note("Stacey")  # anyone's to see, or change, and Alon's to hear how it went
    assert "- heater off (household; runs by itself once, Thu 2026-11-12 05:00, in Alon's chat)" in told
    at_five(tonight, "lights", "Turn the lights off.", household=True)  # asked aloud: said aloud
    assert {s.name: s.say for s in tonight.all()}["lights"] == ALOUD
    every_day = teach(tonight, name="news", instructions="Ask.", at="19:55", household=True, say=CHAT)
    assert every_day.startswith("error: a household skill is said aloud")  # any other household skill still is


def test_with_both_processes_up_each_one_off_is_run_once_by_the_one_that_answers_where_it_was_asked(tonight):
    at_five(tonight, "ac")  # asked aloud
    at_five(tonight, "heater off", "Turn the heater off.", types.SimpleNamespace(speaker="Alon", by_chat=True))
    aloud, chat = taker(tonight, ALOUD, BOTH_UP), taker(tonight, CHAT, BOTH_UP)
    assert took(chat) == ["heater off"]
    assert took(aloud) == ["ac"]
    assert took(chat, 30) == [] and took(aloud, 30) == []  # each in hand: neither runs the other's, nor its own again


@pytest.mark.parametrize("up", [ALOUD, CHAT])
def test_with_one_process_up_it_runs_every_one_off_and_the_other_back_meanwhile_leaves_them(tonight, up):
    at_five(tonight, "ac")
    at_five(tonight, "heater off", "Turn the heater off.", types.SimpleNamespace(speaker="Alon", by_chat=True))
    alone = {name: pid for name, pid in BOTH_UP.items() if name == PROCESS[up]}
    assert sorted(took(taker(tonight, up, alone))) == ["ac", "heater off"]
    other = CHAT if up == ALOUD else ALOUD
    assert took(taker(tonight, other, BOTH_UP), 20) == []  # back up: what's in the first one's hand stays there


def test_a_one_off_in_the_hand_of_a_process_that_stopped_is_tried_again_once_its_back(tonight):
    at_five(tonight)
    assert took(taker(tonight, ALOUD, BOTH_UP)) == ["ac"]  # and TARS stops before it's done
    restarted = {"assistant": 77, "telegram": TELEGRAM_PID}
    again = taker(tonight, ALOUD, restarted, pid=77, at=FIVE + timedelta(minutes=1))
    again.look()
    (due,) = again.take()
    assert "the last try didn't happen (TARS stopped while it was doing it); this is try 2 of 3" in due.why
    assert "do only what isn't done yet" in due.why


# A one-off that didn't happen: tried again, then given up, and whoever asked is told.


def test_a_try_that_didnt_happen_is_tried_again_then_given_up_and_whoever_asked_is_told(tonight):
    at_five(tonight)
    clock = taker(tonight, ALOUD, BOTH_UP)
    clock.look()
    (due,) = clock.take()
    clock.failed(due, "the ac on: not confirmed: it didn't change")
    assert took(clock, ONCE_RETRY_S - 1) == []  # it waits a moment
    clock.now[0] += timedelta(seconds=1)
    clock.look()
    (again,) = clock.take()
    assert again.why.startswith("it was meant for 05:00, and the last try didn't happen (the ac on: not confirmed")
    assert "try 2 of 3" in again.why and tonight.all() and messages(tonight) == []
    clock.failed(again, "the ac on: error: Home Assistant didn't answer")
    clock.look(clock.now[0] + timedelta(seconds=ONCE_RETRY_S))
    (third,) = clock.take()
    clock.failed(third, "the ac on: not confirmed: still nothing")  # the last: given up
    assert tonight.all() == []
    ((who, where, text),) = messages(tonight)
    assert (who, where) == ("Alon", VOICE)  # asked aloud: told aloud
    assert text == (
        "What you asked me to do at 5:00 AM didn't happen (the ac on: not confirmed: still nothing): Turn the AC back "
        "on: cool, 23°. Ask me again if you still want it."
    )
    assert "ac (once, at 05:00): failed, and they were told: What you asked" in teach(tonight, action="runs")
    assert tonight.page()["runs"][0]["failed"] is True
    assert took(clock, 600) == []


def test_one_asked_in_a_chat_that_didnt_happen_is_told_in_that_chat(tonight):
    at_five(tonight, request=types.SimpleNamespace(speaker="Alon", by_chat=True))
    clock = taker(tonight, CHAT, BOTH_UP)
    clock.look()
    (due,) = clock.take()
    clock.failed(due, "the front door unlock: refused: unlocking is only by voice", final=True)  # no use trying again
    assert tonight.all() == [] and [(w, c) for w, c, _ in messages(tonight)] == [("Alon", TELEGRAM)]


def test_after_a_restart_long_past_its_time_one_that_was_tried_isnt_run_again_but_given_up_and_told(tonight):
    at_five(tonight)
    assert took(taker(tonight, ALOUD, BOTH_UP)) == ["ac"]  # TARS stops mid-try, and is down for hours
    restarted = {"assistant": 77, "telegram": 78}
    assert took(taker(tonight, ALOUD, restarted, pid=77, at=FIVE + timedelta(hours=3))) == []
    assert tonight.all() == []
    ((_, _, text),) = messages(tonight)
    assert "didn't happen (TARS stopped while it was doing it)" in text


def test_a_one_off_changed_since_is_kept_to_and_its_tries_start_again(tonight):
    at_five(tonight)
    clock = taker(tonight, ALOUD, BOTH_UP)
    clock.look()
    (due,) = clock.take()
    at_five(tonight, at="06:00")  # "make it six": the try in hand no longer counts for it
    clock.failed(due, "the ac on: error: no answer")
    clock.record(due, "Done.")
    (six,) = tonight.all()
    assert six.once == FIVE.replace(hour=6, second=0).timestamp() and messages(tonight) == []
    assert took(clock, 3600) == ["ac"]


@pytest.mark.parametrize(
    ("house", "failed", "says"),
    [
        ([], None, ("", False)),  # only something to say, or nothing to do this late
        ([("the ac on", "done: the AC is on")], None, ("", False)),
        ([("the tv off", "sent: pressed power")], None, ("", False)),  # nothing can tell: as done as it gets
        ([("the ac on", "not confirmed: no change")], None, ("the ac on: not confirmed: no change", False)),
        ([("the ac on", "error: no answer"), ("the ac on", "done: on")], None, ("", False)),  # tried again in the turn
        ([("the ac on", "done: on"), ("the tv off", "error: asleep")], None, ("the tv off: error: asleep", False)),
        ([("the door unlock", "refused: only by voice")], None, ("the door unlock: refused: only by voice", True)),
        ([], ConnectionError("no model"), ("something went wrong on my side", False)),
        ([("the ac on", "done: on")], ConnectionError("cut off"), ("", False)),  # done: doing it again could undo it
    ],
)
def test_a_try_happened_only_when_the_house_made_every_change_it_asked_for(house, failed, says):
    assert happened(house, failed) == says


# A one-off's own turn, aloud.


def house_brain(brain, *answers):
    """`brain`, whose turn asks the house for changes, answered with `answers` ((what, answer) each)."""
    reply = brain.stream_reply

    def stream_reply(text, request=None):
        for what, answer in answers:
            request.changed(what, answer)
        return reply(text, request)

    brain.stream_reply = stream_reply
    return brain


def test_a_one_off_done_is_said_and_gone(tonight):
    at_five(tonight)
    assistant, brain = make_assistant([None], [], replies=["Done: the AC's back on, cool at 23°."])
    house_brain(brain, ("the ac on", "done: the AC is on, cool 23°"))
    played = assistant.body.played
    assistant.voice.stream = lambda text: iter([text.encode()])
    assistant._skill_clock = clock = taker(tonight, ALOUD, BOTH_UP)
    clock.look()
    assistant.run_skills(follow_up_s=4.0)
    assert b"Done: the AC's back on, cool at 23\xc2\xb0." in played and tonight.all() == []


def test_a_one_off_the_house_didnt_make_isnt_said_and_is_tried_again(tonight):
    at_five(tonight)
    assistant, brain = make_assistant([], [], replies=["Done: the AC's back on."])
    house_brain(brain, ("the ac on", "not confirmed: the AC didn't change"))
    played = assistant.body.played
    assistant._skill_clock = clock = taker(tonight, ALOUD, BOTH_UP)
    clock.look()
    assistant.run_skills(follow_up_s=4.0)
    assert played == [] and brain.forgotten == 1 and len(tonight.all()) == 1
    clock.look(FIVE + timedelta(seconds=ONCE_RETRY_S))
    (due,) = clock.take()
    assert "the last try didn't happen (the ac on: not confirmed: the AC didn't change)" in due.why


def test_a_one_off_whose_turn_fails_is_tried_again(tonight):
    at_five(tonight)
    assistant, brain = make_assistant([], [])

    def down(text, request=None):
        raise ConnectionError("no model")

    brain.stream_reply = down
    assistant._skill_clock = clock = taker(tonight, ALOUD, BOTH_UP)
    clock.look()
    assistant.run_skills(follow_up_s=4.0)
    assert brain.forgotten == 1 and len(tonight.all()) == 1 and messages(tonight) == []
    clock.look(FIVE + timedelta(seconds=ONCE_RETRY_S))
    assert "(something went wrong on my side)" in clock.take()[0].why


def test_a_one_off_done_before_its_turn_failed_isnt_done_again_and_whoever_asked_is_told(tonight):
    at_five(tonight)
    assistant, brain = make_assistant([], [])

    def cut_off(text, request=None):
        request.changed("the ac on", "done: the AC is on, cool 23°")
        raise ConnectionError("cut off")

    brain.stream_reply = cut_off
    assistant._skill_clock = clock = taker(tonight, ALOUD, BOTH_UP)
    clock.look()
    assistant.run_skills(follow_up_s=4.0)
    assert tonight.all() == [] and messages(tonight) == [("Alon", VOICE, "As you asked: done: the AC is on, cool 23°.")]


def test_one_to_answer_in_a_chat_run_here_while_telegram_is_down_is_posted_there_once_its_back(tonight):
    at_five(tonight, request=types.SimpleNamespace(speaker="Alon", by_chat=True))
    assistant, brain = make_assistant([], [], replies=["Done: the AC's back on."])
    played = assistant.body.played
    assistant._skill_clock = clock = taker(tonight, ALOUD, {"assistant": ASSISTANT})
    clock.look()
    assistant.run_skills(follow_up_s=4.0)
    assert played == [] and brain.forgotten == 1  # not the room's to hear, nor part of its conversation
    assert tonight.all() == [] and messages(tonight) == [("Alon", TELEGRAM, "Done: the AC's back on.")]


def test_a_one_off_done_whose_answer_cant_be_said_now_is_said_with_the_reminders(tonight, monkeypatch):
    at_five(tonight)
    assistant, _ = make_assistant([], [], replies=["Done: the AC's back on."])
    monkeypatch.setattr(assistant, "_made_now", lambda lines: {})  # the voice can't be reached
    assistant._skill_clock = clock = taker(tonight, ALOUD, BOTH_UP)
    clock.look()
    assistant.run_skills(follow_up_s=4.0)
    assert tonight.all() == [] and messages(tonight) == [("Alon", VOICE, "Done: the AC's back on.")]
    assert assistant.brain.forgotten == 1  # unsaid now: said with the reminders, not part of this conversation


def test_a_one_off_done_whose_answer_is_handed_over_still_does_what_it_asked_of_the_reminders(tonight, monkeypatch):
    """It's done all the same, and its answer only waits: what it set is set, as if it had been said."""
    from voice_assistant.reminders import ADD, Change, NewReminder

    at_five(tonight)
    assistant, brain = make_assistant([], [], replies=["Done: the AC's back on; I'll check it in an hour."])
    timer = Change(ADD, NewReminder("reminder", "check the AC", due=2e9))
    doing(brain, changes=[timer])
    applied = []
    assistant.reminder_tools = types.SimpleNamespace(
        apply=lambda change, from_name, **kw: applied.append((change, from_name)), reminders=None
    )
    monkeypatch.setattr(assistant, "_made_now", lambda lines: {})  # the voice can't be reached
    assistant._skill_clock = clock = taker(tonight, ALOUD, BOTH_UP)
    clock.look()
    assistant.run_skills(follow_up_s=4.0)
    assert applied == [(timer, "Alon")] and tonight.all() == []


def test_the_model_is_told_to_do_it_later_itself_not_remind_them_and_put_back_what_was_there():
    from voice_assistant.skills import RULES, SKILLS_TOOL

    assert "not a reminder for them to do it themselves" in RULES and "look at how it is first" in RULES
    assert "once" in SKILLS_TOOL["parameters"]["required"]


# Someone coming in by the door (doors.py's came-in events): what a "welcome home" runs on.


class Doorway:
    """door_events' came-in rows, as the clock reads them."""

    def __init__(self):
        before = SUNDAY.timestamp() - 3600  # before TARS started
        self.rows: list[dict] = [{"id": 7, "at": before, "door": "front door", "person": "Alon"}]

    def came(self, *people, at: float | None = None):
        """Who came in together, at `at` (a few seconds before SUNDAY if None)."""
        at = SUNDAY.timestamp() - 5 if at is None else at
        start = max(r["id"] for r in self.rows) + 1
        self.rows += [{"id": start + i, "at": at, "door": "front door", "person": p} for i, p in enumerate(people)]

    def clock(self, *skills):
        ticks = [0.0]
        clock = Clock(
            lambda: list(skills),
            ALOUD,
            clock=lambda: ticks[0],
            came_in=lambda after: [r for r in self.rows if r["id"] > after],
            last_came_in=lambda: max(r["id"] for r in self.rows),
        )
        clock.ticks = ticks
        return clock


def test_someone_coming_in_by_the_door_sets_off_the_skills_waiting_for_them_as_by_the_door():
    door = Doorway()
    welcome, for_stacey = on({"event": "comes_in"}, "welcome"), on({"event": "comes_in", "who": "stacey"}, "s")
    clock = door.clock(welcome, for_stacey)
    clock.look(SUNDAY)  # the first look only sees where things are: Alon came in before TARS started
    assert not clock.is_due()
    door.came("Stacey")
    clock.look(SUNDAY)
    due = clock.take()
    assert [(d.skill.name, d.door) for d in due] == [("welcome", "front door"), ("s", "front door")]
    assert due[0].why == "Stacey just came in by the front door"


def test_two_coming_in_together_are_one_welcome_and_each_coming_in_later_is_another():
    door = Doorway()
    clock = door.clock(on({"event": "comes_in"}, "welcome"))
    clock.look(SUNDAY)
    door.came("Alon", "Stacey")
    clock.look(SUNDAY)
    assert [d.why for d in clock.take()] == ["Alon and Stacey just came in by the front door"]
    clock.ticks[0] += 60  # a minute later, inside the cooldown: someone else coming in is welcomed all the same
    door.came("Ari", at=SUNDAY.timestamp() - 2)
    clock.look(SUNDAY)
    assert [d.why for d in clock.take()] == ["Ari just came in by the front door"]


def test_a_nudge_looks_at_once_rather_than_at_the_next_tick():
    door = Doorway()
    clock = door.clock(on({"event": "comes_in"}, "welcome"))
    clock._tick_s = 3600.0
    clock.start()
    try:
        import time as time_module

        deadline = time_module.monotonic() + 5
        while clock._came_in_id is None and time_module.monotonic() < deadline:
            clock.nudge()
            time_module.sleep(0.01)
        door.came("Stacey", at=time_module.time())
        clock.nudge()
        while not clock.is_due() and time_module.monotonic() < deadline:
            time_module.sleep(0.01)
        assert clock.is_due()
    finally:
        clock.close()
        clock.nudge()


def test_comes_in_is_taught_like_any_trigger_and_for_someone_or_anyone(skills):
    trigger = {**STACEY_HOME, "event": "comes_in"}
    assert teach(skills, name="hi", instructions="Say hi.", trigger=trigger, household=True).startswith("done")
    assert "runs by itself when Stacey comes in by the door, said aloud" in skills.note("Alon")
    everyone = {**trigger, "who": "everyone"}
    assert teach(skills, name="x", instructions="y", trigger=everyone).startswith("error: comes_in is for someone")


def test_the_household_starts_with_a_welcome_home_once_and_deleted_it_stays_gone(skills):
    from voice_assistant.skills import WELCOME, offer_welcome

    assert offer_welcome(skills)
    (welcome,) = [s for s in skills.all() if s.name == WELCOME]
    assert welcome.household and welcome.trigger["event"] == "comes_in" and welcome.say == ALOUD
    assert "22:00" in welcome.instructions
    assert not offer_welcome(skills)  # already offered
    assert teach(skills, action="delete", name=WELCOME).startswith("done")
    assert not offer_welcome(skills) and WELCOME not in {s.name for s in skills.all()}


def test_comings_in_read_together_are_each_their_own_welcome():
    """Two separate comings-in between two looks (the clock asleep a moment): each is welcomed, not only the first."""
    door = Doorway()
    clock = door.clock(on({"event": "comes_in"}, "welcome"), on({"event": "comes_in", "who": "stacey"}, "s"))
    clock.look(SUNDAY)
    door.came("Alon", at=SUNDAY.timestamp() - 8)
    door.came("Stacey", at=SUNDAY.timestamp() - 2)
    clock.look(SUNDAY)
    due = [(d.skill.name, d.why) for d in clock.take()]
    assert due == [
        ("welcome", "Alon just came in by the front door"),
        ("welcome", "Stacey just came in by the front door"),
        ("s", "Stacey just came in by the front door"),
    ]


def test_a_coming_in_while_its_skill_was_paused_isnt_welcomed_when_its_resumed_hours_later():
    door = Doorway()
    welcome = on({"event": "comes_in"}, "welcome")
    skills = [welcome]
    clock = door.clock()
    clock._skills = lambda: list(skills)
    clock.look(SUNDAY)
    skills[0] = dataclasses.replace(welcome, paused=True)
    door.came("Alon")
    clock.look(SUNDAY)  # looked at all the same: nothing waits for it
    skills[0] = welcome
    later = SUNDAY + timedelta(hours=6)
    clock.look(later)
    assert not clock.is_due()
    door.came("Stacey", at=later.timestamp() - 3)
    clock.look(later)
    assert [d.why for d in clock.take()] == ["Stacey just came in by the front door"]


def test_a_coming_in_more_than_a_minute_old_by_the_time_its_read_is_too_late_to_welcome():
    """The clock couldn't read the table for a while, or the service was busy: "just came in" isn't true any more."""
    door = Doorway()
    clock = door.clock(on({"event": "comes_in"}, "welcome"))
    clock.look(SUNDAY)
    door.came("Alon", at=SUNDAY.timestamp() - 61)
    door.came("Stacey", at=SUNDAY.timestamp() - 30)
    clock.look(SUNDAY)
    assert [d.why for d in clock.take()] == ["Stacey just came in by the front door"]


# Home Assistant's events (Clock.saw).

UNLOCKS = {"event": "device", "device": "front door", "says": "unlocked"}


def test_a_change_gone_again_before_the_next_look_sets_off_its_skill_once():
    house = House()
    house.statuses["front door"] = "front door: locked"
    clock = house.clock(on(UNLOCKS))
    clock.look(SUNDAY)
    clock.saw("front door", "front door: unlocked")
    clock.saw("front door", "front door: locked")
    assert clock._wake.is_set()  # looked at now, not at the next tick
    clock.look(SUNDAY)
    assert [d.why for d in clock.take()] == ["the front door now says unlocked (front door: unlocked)"]
    clock.look(SUNDAY)
    assert clock.take() == []


def test_what_a_look_read_before_its_event_came_isnt_acted_on_twice():
    house = House()
    house.statuses["front door"] = "front door: locked"
    clock = house.clock(on(UNLOCKS))
    clock.look(SUNDAY)
    house.statuses["front door"] = "front door: unlocked"
    clock.look(SUNDAY)
    assert len(clock.take()) == 1
    clock._fired.clear()  # not for the cooldown's sake
    clock.saw("front door", "front door: unlocked")
    clock.look(SUNDAY)
    assert clock.take() == []


def test_events_before_the_first_look_or_for_devices_nothing_waits_on_do_nothing():
    house = House()
    clock = house.clock(on(UNLOCKS))
    clock.saw("front door", "front door: unlocked")
    clock.look(SUNDAY)
    clock.saw("boiler", "boiler: on")
    clock.look(SUNDAY)
    assert clock.take() == [] and not clock._wake.is_set()


def test_a_change_that_sets_nothing_off_waits_for_the_tick():
    house = House()
    house.statuses["front door"] = "front door: locked"
    clock = house.clock(on(UNLOCKS))
    clock.look(SUNDAY)
    clock.saw("front door", "front door: locked, battery 80%")
    assert not clock._wake.is_set()


def test_a_dry_run_counts_a_change_gone_at_once_but_not_a_moment_out_of_reach():
    locked, unlocked = "front door: locked", "front door: unlocked"
    assert dry_run(UNLOCKS, [(0, locked), (100, unlocked), (103, locked)]) == [100]
    away = "front door: not reachable (Home Assistant can't reach it)"
    assert dry_run(UNLOCKS, [(0, unlocked), (100, away), (103, unlocked)]) == []
