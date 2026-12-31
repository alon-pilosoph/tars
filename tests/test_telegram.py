"""TARS on Telegram: who it answers, what it writes back, what it sends them, and where reminders set there go."""

import json
import os
import sqlite3
import tempfile
import threading
import time
import types
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from evals.house import make_house
from voice_assistant.config import ConfigError, LLMConfig
from voice_assistant.control import Refused, Unavailable
from voice_assistant.conversations import FILE, LIST, NOTE, OTHER, ConversationLog, SentItem
from voice_assistant.events import EventLog
from voice_assistant.home import SETTINGS
from voice_assistant.llm import SEARCHING, THINKING, OpenAIChat, QuickChat, QuickService
from voice_assistant.reminders import (
    ADD,
    MESSAGE,
    REMINDER,
    SAID,
    SCHEDULED,
    TELEGRAM,
    TIMER,
    VOICE,
    WAITING,
    WEB,
    Change,
    NewReminder,
    Reminders,
    ReminderTools,
)
from voice_assistant.telegram import (
    ALOUD_WITHIN_S,
    AS_PHOTO,
    CANT_OPEN,
    CANT_READ,
    CANT_SEE,
    CHAT_REMIND_TOOLS,
    COULDNT_FETCH,
    COULDNT_LISTEN,
    FRESH,
    HELLO,
    MAX_VOICE_S,
    MIC,
    NO_ALOUD,
    NO_SPEAKER,
    NO_SPOTIFY,
    NO_VOICE,
    NO_WORDS,
    SAY_HOW,
    SEND_TRIES,
    SORRY,
    SPEAKER,
    STALE_S,
    TOO_BIG,
    TOO_LONG,
    VOLUME_HOW,
    Bot,
    TelegramError,
    TelegramTars,
    _Typing,
    channel_rules,
    split_text,
    tidy,
    together,
)

from .conftest import FakeStream, ScriptedTranscriber, ToolCallStream, fake_openai_chat

ALON, STACEY = 111, 222
PEOPLE = {"Alon": ALON}


class FakeBot:
    """Telegram, as far as TARS can tell: what it was sent, by chat. `failing`: how many sends fail first."""

    def __init__(self, failing: int = 0):
        self.messages: list[tuple[int, str]] = []
        self.files: list[tuple[int, str, bytes, str, str]] = []
        self.failing = failing
        self.commands_of, self.cards, self.answered = [], [], []

    def _maybe_fail(self):
        if self.failing:
            self.failing -= 1
            raise TelegramError("sendMessage: ConnectError")

    def send(self, chat_id, text):
        self._maybe_fail()
        self.messages.append((chat_id, text))

    def send_file(self, chat_id, name, data, mime, caption=""):
        self._maybe_fail()
        self.files.append((chat_id, name, data, mime, caption))

    def typing(self, chat_id):
        pass

    def me(self):
        return {"username": "hey_tars_bot"}

    def set_commands(self, commands, chat_id=None):
        self.commands = commands
        self.commands_of.append(chat_id)

    def send_card(self, chat_id, card):
        self.messages.append((chat_id, card.text))
        self.cards.append(card)

    def answer_tap(self, tap_id):
        if self.late_tap:
            raise TelegramError("answerCallbackQuery: query is too old", 400)
        self.answered.append(tap_id)

    late_tap = False

    def said(self, chat_id=ALON) -> list[str]:
        return [text for to, text in self.messages if to == chat_id]

    reconnects = 0
    held = 0  # what Telegram says it holds for TARS (waiting)

    def reconnect(self):
        self.reconnects += 1

    def waiting(self):
        return self.held


def tries_while_patient() -> int:
    """How many times a reply is tried while Telegram fails in a way that may pass (SEND_PATIENCE_S)."""
    from voice_assistant.telegram import RETRY_S, SEND_PATIENCE_S

    tries, waited = 1, 0.0
    while waited < SEND_PATIENCE_S:
        waited += RETRY_S[min(tries - 1, len(RETRY_S) - 1)]
        tries += 1
    return tries


class ScriptedBrain:
    """Replies with the next of `replies`; one that's an exception is raised instead. `sent` and `changes`, what
    the next reply does, are set by the test."""

    answered_by, quick_service = "quick", "Groq"

    def __init__(self, replies=()):
        self.replies, self.asked, self.forgotten = list(replies), [], 0
        self.remembered, self.started_over = [], 0
        self.sent, self.changes = [], []
        self.next_sent, self.next_changes = [], []

    def stream_reply(self, text, request=None):
        self.asked.append(text)
        self.request = request
        self.sent, self.changes = self.next_sent, self.next_changes
        self.next_sent, self.next_changes = [], []
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return iter([reply])

    def forget_last(self):
        self.forgotten += 1

    def remember_said(self, text):
        self.remembered.append(text)

    def remember_exchange(self, asked, said):
        self.remembered.append((asked, said))

    def start_over(self):
        self.started_over += 1


def message(text, chat_id=ALON, sent_at=None, kind="private", update_id=1):
    chat = {"id": chat_id, "type": kind}
    return {
        "update_id": update_id,
        "message": {"chat": chat, "from": {"first_name": "X"}, "date": sent_at or time.time(), "text": text},
    }


def tars(bot, brains, convos=None, tools=None, people=None, **kw) -> TelegramTars:
    """A TelegramTars whose people get the given brains, in order; its conversations in a database of its own when
    the test doesn't look at them."""
    made = iter(brains)
    kw.setdefault("sleep", lambda s: None)
    convos = convos or ConversationLog(EventLog(Path(tempfile.mkdtemp(prefix="tars-telegram-"))))
    return TelegramTars(bot, people or PEOPLE, lambda: next(made), convos, tools, typing=False, **kw)


def test_the_house_hears_a_chats_own_words_as_from_that_chat():
    bot, brain = FakeBot(), ScriptedBrain(["Unlocked."])
    tars(bot, [brain]).handle(message("unlock the front door"))
    assert brain.request.by_chat and not brain.request.by_voice
    assert (brain.request.speaker, brain.request.heard) == ("Alon", "unlock the front door")


def test_how_a_task_went_is_posted_to_the_chat_that_asked_and_remembered():
    bot, alon = FakeBot(), ScriptedBrain(["On it."])
    t = tars(bot, [alon])
    t.announce("Nobody to tell yet.")  # nobody asked anything: only printed
    t.handle(message("put on the news on the TV"))
    t.announce("The news is playing.")
    assert bot.messages[-1] == (ALON, "The news is playing.")
    assert alon.remembered == ["The news is playing."]


def test_a_message_from_someone_in_people_is_answered_with_their_name_on_it():
    bot, brain = FakeBot(), ScriptedBrain(["Nine o'clock."])
    tars(bot, [brain]).handle(message("what time is it?"))
    assert brain.asked == ["[Speaker: Alon] what time is it?"]
    assert bot.said() == ["Nine o'clock."]


def test_a_skip_in_a_chat_is_never_posted_and_asks_again():
    from voice_assistant.llm import PARDON, SKIP

    bot, brain = FakeBot(), ScriptedBrain([SKIP])
    tars(bot, [brain]).handle(message("new zone"))
    assert bot.said() == [PARDON] and brain.forgotten == 1
    assert brain.remembered == [PARDON]  # as aloud: what's written next answers it


def test_a_pardon_that_couldnt_be_posted_isnt_remembered():
    from voice_assistant.llm import SKIP

    bot, brain = FakeBot(failing=99), ScriptedBrain([SKIP])
    tars(bot, [brain]).handle(message("new zone"))
    assert brain.remembered == []


@pytest.mark.parametrize(
    "update",
    [
        message("hi", chat_id=999),  # a stranger who found the bot
        message("hi", kind="group"),  # a group someone added it to
        {"update_id": 1, "edited_message": {"text": "hi"}},
    ],
)
def test_anyone_else_and_anything_else_is_ignored_without_a_word(update):
    bot, brain = FakeBot(), ScriptedBrain()
    tars(bot, [brain]).handle(update)
    assert bot.messages == [] and brain.asked == []


def test_a_stranger_is_logged_once_with_their_chat_id_so_they_can_be_added(capsys):
    t = tars(FakeBot(), [ScriptedBrain()])
    t.handle(message("hi", chat_id=999))
    t.handle(message("hello?", chat_id=999))
    assert capsys.readouterr().out.count("chat 999") == 1


def test_each_person_has_their_own_conversation():
    bot = FakeBot()
    alons, staceys = ScriptedBrain(["A."]), ScriptedBrain(["S."])
    t = tars(bot, [alons, staceys], people={"Alon": ALON, "Stacey": STACEY})
    t.handle(message("hi", chat_id=STACEY))
    assert staceys.asked == ["[Speaker: Stacey] hi"] and alons.asked == []
    assert bot.said(STACEY) == ["S."]


def test_start_says_hello_without_asking_the_brain():
    bot, brain = FakeBot(), ScriptedBrain()
    tars(bot, [brain]).handle(message("/start"))
    assert bot.said() == [HELLO.format(name="Alon")] and brain.asked == []


def test_new_starts_a_new_conversation(convos):
    # A chat is one long thread in Telegram: /new is how to change the subject without waiting for it to go quiet.
    bot, brain = FakeBot(), ScriptedBrain(["A.", "B."])
    t = tars(bot, [brain], convos)
    t.handle(message("one"))
    t.handle(message("/new"))
    t.handle(message("two"))
    assert brain.started_over == 1 and brain.asked == ["[Speaker: Alon] one", "[Speaker: Alon] two"]
    assert bot.said() == ["A.", FRESH, "B."]
    first, second = sorted(convos.conversations(), key=lambda c: c["id"])
    assert [t["text"] for t in first["turns"]] == ["one", "A."] and first["ended"] is not None
    assert [t["text"] for t in second["turns"]] == ["two", "B."]


def test_the_commands_menu_is_set_and_a_failure_to_is_no_matter(monkeypatch):
    # A real sleep: the thread posting what's due runs on after the test, and mustn't spin.
    bot = FakeBot()
    bot.updates = lambda offset: (_ for _ in ()).throw(KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        tars(bot, [ScriptedBrain()], sleep=time.sleep).run_forever()
    assert [c["command"] for c in bot.commands] == ["say", "volume", "mic", "new"]  # a home with nothing else
    assert bot.commands_of == [ALON]

    def refuse(commands, chat_id=None):
        raise TelegramError("setMyCommands: Bad Request", 400)

    bot.set_commands = refuse
    with pytest.raises(KeyboardInterrupt):  # still went on to read messages
        tars(bot, [ScriptedBrain()], sleep=time.sleep).run_forever()


def test_a_sticker_or_a_video_gets_a_plain_answer():
    bot = FakeBot()
    update = message("")
    del update["message"]["text"]
    update["message"]["sticker"] = {"file_id": "CAACAgI"}
    tars(bot, [ScriptedBrain()]).handle(update)
    assert bot.said() == [CANT_READ]


def test_a_message_that_came_while_tars_was_off_is_not_answered_as_if_new():
    # "Remind me in ten minutes", read an hour late, would be set for the wrong time.
    bot, brain = FakeBot(), ScriptedBrain(["Set."])
    tars(bot, [brain]).handle(message("remind me in ten minutes", sent_at=time.time() - STALE_S - 60))
    assert brain.asked == [] and "I was off when this came in" in bot.said()[0]


def test_when_the_brain_fails_they_hear_so_and_it_forgets_the_question(convos):
    bot, brain = FakeBot(), ScriptedBrain([RuntimeError("down")])
    tars(bot, [brain], convos).handle(message("hi"))
    assert bot.said() == [SORRY] and brain.forgotten == 1
    (conversation,) = convos.conversations()
    person, failed = conversation["turns"]
    assert person["text"] == "hi" and failed["failed_at"] == "llm" and "down" in failed["error"]


def test_a_reply_that_cant_be_delivered_does_nothing_it_asked_for(convos):
    # As by voice: what a reply does happens only once it's reached them, so a reminder they never saw confirmed
    # isn't set behind their back.
    bot, brain = FakeBot(failing=99), ScriptedBrain(["Set for nine."])
    tools = ReminderTools(Reminders(convos.store))
    brain.next_changes = [Change(ADD, NewReminder(REMINDER, "call mum", due=time.time() + 600))]
    tars(bot, [brain], convos, tools).handle(message("remind me to call mum"))
    assert tools.reminders.active() == [] and brain.forgotten == 1
    assert convos.conversations()[0]["turns"][-1]["failed_at"] == OTHER


def test_a_reply_is_sent_once_telegram_answers_again():
    bot = FakeBot(failing=1)
    tars(bot, [ScriptedBrain(["Nine."])]).handle(message("time?"))
    assert bot.said() == ["Nine."]


def test_the_chat_is_kept_for_the_web_ui_as_one_conversation_on_telegram(convos):
    bot = FakeBot()
    t = tars(bot, [ScriptedBrain(["Nine.", "Ten."])], convos)
    t.handle(message("time?"))
    t.handle(message("and later?"))
    (conversation,) = convos.conversations()
    assert conversation["via"] == TELEGRAM
    texts = [(turn["role"], turn["text"]) for turn in conversation["turns"]]
    assert texts == [("person", "time?"), ("tars", "Nine."), ("person", "and later?"), ("tars", "Ten.")]
    assert conversation["turns"][1]["answered_by"] == "quick"


def test_a_chat_that_went_quiet_starts_a_new_conversation(convos):
    now = [1_800_000_000.0]
    t = tars(FakeBot(), [ScriptedBrain(["A.", "B."])], convos, memory_s=600, clock=lambda: now[0])
    t.handle(message("one", sent_at=now[0]))
    now[0] += 601
    t.handle(message("two", sent_at=now[0]))
    assert len(convos.conversations()) == 2


class Says:
    """A continuity check that says `verdict` ("continued" or "new"), keeping what it was shown."""

    def __init__(self, verdict):
        from voice_assistant.threads import Continuity

        self.shown = []
        self.check = Continuity(lambda messages: self.shown.append(messages[-1]["content"]) or verdict)


DAY = 24 * 3600


@pytest.mark.parametrize("verdict, conversations, started_over", [("continued", 1, 0), ("new", 2, 1)])
def test_after_a_quiet_spell_the_check_says_whether_a_message_carries_the_conversation_on(
    convos, verdict, conversations, started_over
):
    now, says, brain = [1_800_000_000.0], Says(verdict), ScriptedBrain(["I couldn't sign in to Wolt.", "On it."])
    t = tars(FakeBot(), [brain], convos, memory_s=3600, keep_s=7 * DAY, continuity=says.check, clock=lambda: now[0])
    t.handle(message("my last Wolt order?", sent_at=now[0]))
    now[0] += 2 * DAY
    t.handle(message("let's try again", sent_at=now[0], update_id=2))
    (shown,) = says.shown
    assert "Alon: my last Wolt order?\nTARS: I couldn't sign in to Wolt." in shown
    assert "2 days later, the new message:\nAlon: let's try again" in shown
    assert len(convos.conversations()) == conversations and brain.started_over == started_over


def test_within_the_hour_it_is_the_same_conversation_without_asking(convos):
    now, says = [1_800_000_000.0], Says("new")
    t = tars(FakeBot(), [ScriptedBrain(["A.", "B."])], convos, memory_s=3600, keep_s=7 * DAY, continuity=says.check,
             clock=lambda: now[0])  # fmt: skip
    t.handle(message("one", sent_at=now[0]))
    now[0] += 3000
    t.handle(message("two", sent_at=now[0], update_id=2))
    assert says.shown == [] and len(convos.conversations()) == 1


def test_after_keep_days_it_is_a_new_conversation_without_asking(convos):
    now, says, brain = [1_800_000_000.0], Says("continued"), ScriptedBrain(["A.", "B."])
    t = tars(FakeBot(), [brain], convos, memory_s=3600, keep_s=7 * DAY, continuity=says.check, clock=lambda: now[0])
    t.handle(message("one", sent_at=now[0]))
    now[0] += 8 * DAY
    t.handle(message("two", sent_at=now[0], update_id=2))
    assert says.shown == [] and len(convos.conversations()) == 2 and brain.started_over == 1


def test_a_check_that_fails_carries_the_conversation_on(convos, capsys):
    from voice_assistant.threads import Continuity

    def down(messages):
        raise TimeoutError("Cerebras")

    now = [1_800_000_000.0]
    t = tars(FakeBot(), [ScriptedBrain(["A.", "B."])], convos, memory_s=3600, keep_s=7 * DAY,
             continuity=Continuity(down), clock=lambda: now[0])  # fmt: skip
    t.handle(message("one", sent_at=now[0]))
    now[0] += DAY
    t.handle(message("two", sent_at=now[0], update_id=2))
    assert len(convos.conversations()) == 1 and "couldn't tell" in capsys.readouterr().out


def test_a_restart_reads_the_chat_back_from_the_log(convos):
    now = [1_800_000_000.0]
    before = tars(FakeBot(), [ScriptedBrain(["Nine.", RuntimeError("down")])], convos, memory_s=3600,
                  keep_s=7 * DAY, clock=lambda: now[0])  # fmt: skip
    before.handle(message("what time?", sent_at=now[0]))
    before.handle(message("and later?", sent_at=now[0], update_id=2))  # failed: not remembered
    now[0] += 600  # an update restarted the service
    brain = ScriptedBrain(["Ten."])
    after = tars(FakeBot(), [brain], convos, memory_s=3600, keep_s=7 * DAY, clock=lambda: now[0])
    after.handle(message("and tomorrow?", sent_at=now[0], update_id=3))
    assert brain.remembered == [("[Speaker: Alon] what time?", "Nine.")]
    assert len(convos.conversations()) == 1


def test_a_restart_long_after_reads_nothing_back(convos):
    now = [1_800_000_000.0]
    tars(FakeBot(), [ScriptedBrain(["Nine."])], convos, keep_s=7 * DAY, clock=lambda: now[0]).handle(
        message("what time?", sent_at=now[0])
    )
    now[0] += 8 * DAY
    brain = ScriptedBrain(["Hi."])
    tars(FakeBot(), [brain], convos, keep_s=7 * DAY, clock=lambda: now[0]).handle(message("hi", sent_at=now[0]))
    assert brain.remembered == [] and len(convos.conversations()) == 2


def test_what_tars_posts_after_a_quiet_spell_starts_a_new_conversation(convos):
    now, brain = [1_800_000_000.0], ScriptedBrain(["A."])
    t = tars(FakeBot(), [brain], convos, memory_s=3600, keep_s=7 * DAY, clock=lambda: now[0])
    t.handle(message("one", sent_at=now[0]))
    now[0] += DAY
    t.remember(t.chat_for("Alon"), "Your timer's done.")
    assert len(convos.conversations()) == 2 and brain.started_over == 1 and brain.remembered == ["Your timer's done."]


def test_a_conversation_deleted_in_the_web_ui_is_not_written_to_again(convos):
    t = tars(FakeBot(), [ScriptedBrain(["A.", "B."])], convos)
    t.handle(message("one"))
    convos.delete(convos.conversations()[0]["id"])
    t.handle(message("two"))
    (conversation,) = convos.conversations()
    assert [turn["text"] for turn in conversation["turns"]] == ["two", "B."]


def test_what_a_reply_sends_is_posted_in_the_chat_and_kept_on_the_tars_page(convos):
    bot, brain = FakeBot(), ScriptedBrain(["It's here."])
    brain.next_sent = [
        SentItem(LIST, "Shopping", entries=["eggs", "milk"]),
        SentItem(FILE, "Dinner", file_name="dinner.ics", file_bytes=b"BEGIN:VCALENDAR", mime="text/calendar"),
    ]
    tars(bot, [brain], convos).handle(message("send me the shopping list and an invite"))
    assert bot.said() == ["It's here.", "Shopping\n• eggs\n• milk"]
    assert [(f[1], f[2], f[4]) for f in bot.files] == [("dinner.ics", b"BEGIN:VCALENDAR", "Dinner")]
    items = convos.store.rows("SELECT title, for_name, delivered FROM items ORDER BY id")
    assert [(i["title"], i["for_name"]) for i in items] == [("Shopping", "Alon"), ("Dinner", "Alon")]
    assert all(i["delivered"] for i in items)
    assert convos.undelivered(since=0) == []  # not posted again by the delivery loop


def test_what_tars_sends_at_home_for_someone_comes_to_their_chat_once(convos):
    bot = FakeBot()
    t = tars(bot, [ScriptedBrain()], convos)
    convos.add_item(None, None, SentItem(NOTE, "Pasta", body="Boil water."), for_name="alon")
    convos.add_item(None, None, SentItem(NOTE, "For the house", scope="household", body="x"))
    convos.add_item(None, None, SentItem(NOTE, "Stacey's", body="x"), for_name="stacey")  # no chat
    t.deliver()
    t.deliver()
    assert bot.said() == ["Pasta\n\nBoil water."] and bot.messages == [(ALON, "Pasta\n\nBoil water.")]


def test_a_file_sent_at_home_is_posted_as_a_file(convos):
    bot = FakeBot()
    item = SentItem(FILE, "Trip", file_name="trip.md", file_bytes=b"# Rome", mime="text/markdown")
    convos.add_item(None, None, item, for_name="Alon")
    tars(bot, [ScriptedBrain()], convos).deliver()
    assert [(f[1], f[2]) for f in bot.files] == [("trip.md", b"# Rome")]


def test_a_list_posted_later_leaves_out_what_was_ticked_off(convos):
    bot = FakeBot()
    item_id = convos.add_item(None, None, SentItem(LIST, "Shopping", entries=["eggs", "milk"]), for_name="Alon")
    convos.tick(item_id, 0, True)
    tars(bot, [ScriptedBrain()], convos).deliver()
    assert bot.said() == ["Shopping\n• milk"]


def test_old_items_and_turning_send_items_off_post_nothing(convos):
    bot = FakeBot()
    convos.add_item(None, None, SentItem(NOTE, "Old", body="x"), for_name="Alon", ts=time.time() - 2 * 3600)
    tars(bot, [ScriptedBrain()], convos).deliver()
    convos.add_item(None, None, SentItem(NOTE, "New", body="x"), for_name="Alon")
    tars(bot, [ScriptedBrain()], convos, send_items=False).deliver()
    assert bot.messages == []


def test_an_item_telegram_wont_take_is_tried_again_next_time(convos):
    bot = FakeBot(failing=1)
    t = tars(bot, [ScriptedBrain()], convos)
    convos.add_item(None, None, SentItem(NOTE, "Pasta", body="Boil water."), for_name="Alon")
    with pytest.raises(TelegramError):
        t.deliver()
    t.deliver()
    assert bot.said() == ["Pasta\n\nBoil water."]


def tools_with(convos):
    return ReminderTools(Reminders(convos.store))


@pytest.mark.parametrize(
    "for_name, channel",
    [
        (None, TELEGRAM),  # "set a timer": for whoever set it, who's on Telegram
        ("alon", TELEGRAM),  # "remind me"
        ("Stacey", VOICE),  # no chat: said aloud at home
    ],
)
def test_a_reminder_set_on_telegram_is_said_where_its_person_is(convos, for_name, channel):
    bot, brain = FakeBot(), ScriptedBrain(["Set."])
    tools = tools_with(convos)
    brain.next_changes = [Change(ADD, NewReminder(REMINDER, "call mum", for_name, due=time.time() + 600))]
    tars(bot, [brain], convos, tools).handle(message("remind ..."))
    (r,) = tools.reminders.active()
    assert (r["channel"], r["set_via"], r["from_name"]) == (channel, TELEGRAM, "Alon")
    assert r["conversation_id"] == convos.conversations()[0]["id"]


def test_a_message_that_waits_until_someone_is_back_is_always_said_aloud(convos):
    t = tars(FakeBot(), [ScriptedBrain()], convos, tools_with(convos))
    change = Change(ADD, NewReminder(MESSAGE, "the plumber called", "alon", due=None))
    assert t.channel(change, "Alon") == VOICE


def test_a_reminder_due_on_telegram_is_posted_once_and_never_said_aloud(convos):
    bot = FakeBot()
    tools = tools_with(convos)
    reminders = tools.reminders
    now = time.time()
    new = NewReminder(TIMER, "pasta", from_name="Alon", due=now + 60)
    rid = reminders.add(new, TELEGRAM, channel=TELEGRAM, now=now)
    brain = ScriptedBrain()
    t = tars(bot, [brain], convos, tools, clock=lambda: now + 61)
    assert reminders.due(now + 61) == []  # the assistant at home doesn't say it
    t.deliver()
    t.deliver()
    assert bot.said() == ["Your pasta timer is done."]
    assert reminders.get(rid)["status"] == SAID
    assert brain.remembered == ["Your pasta timer is done."]  # so "again in five minutes" knows which
    (conversation,) = convos.conversations()  # kept, so the web UI shows it was sent
    assert conversation["turns"][0]["text"] == "Your pasta timer is done."


def test_a_reminder_due_while_tars_is_answering_is_posted_after_the_answer(convos):
    # The posting thread's round can come while a reply is being written: the reminder mustn't land between the
    # question and its answer, in the chat or in what the brain remembers.
    bot, tools, now = FakeBot(), tools_with(convos), time.time()
    timer = NewReminder(TIMER, "pasta", from_name="Alon", due=now - 1)
    tools.reminders.add(timer, TELEGRAM, channel=TELEGRAM, now=now - 60)
    brain = ScriptedBrain(["Nine o'clock."])
    t = tars(bot, [brain], convos, tools)
    answering = brain.stream_reply

    def stream_reply(text, request=None):
        t.deliver()  # as the posting thread would, mid-reply
        return answering(text, request)

    brain.stream_reply = stream_reply
    t.handle(message("what time is it?"))
    assert bot.said() == ["Nine o'clock."] and brain.remembered == []
    t.deliver()
    assert bot.said() == ["Nine o'clock.", "Your pasta timer is done."]
    assert brain.remembered == ["Your pasta timer is done."]


def test_a_reminder_posted_late_says_when_it_was_due(convos):
    # At noon: an hour late from after 23:00 would be the next day, "This was due Sunday at...".
    noon = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
    bot, tools, now = FakeBot(), tools_with(convos), noon.timestamp()
    tools.reminders.add(NewReminder(REMINDER, "call mum", "alon", due=now + 60), TELEGRAM, channel=TELEGRAM, now=now)
    tars(bot, [ScriptedBrain()], convos, tools, clock=lambda: now + 3600).deliver()
    # "This was due at 8:00 PM.", or with its day when an hour later is tomorrow: either way, when it was due.
    assert bot.said()[0].startswith("Alon, a reminder: call mum. This was due ")


def test_a_reminder_for_someone_whose_chat_was_removed_is_said_aloud_instead(convos):
    bot, tools, now = FakeBot(), tools_with(convos), time.time()
    rid = tools.reminders.add(
        NewReminder(REMINDER, "call mum", "stacey", due=now + 60), TELEGRAM, channel=TELEGRAM, now=now
    )
    tars(bot, [ScriptedBrain()], convos, tools, clock=lambda: now + 61).deliver()
    assert bot.messages == [] and tools.reminders.get(rid)["channel"] == VOICE
    assert [r["id"] for r in tools.reminders.due(now + 61)] == [rid]


def test_got_it_on_telegram_acknowledges_a_reminder_said_aloud(convos):
    bot, tools, now = FakeBot(), tools_with(convos), time.time()
    rid = tools.reminders.add(NewReminder(REMINDER, "take the pills", "alon", due=now - 1), WEB, now=now - 2)
    tools.reminders.said(rid)
    tars(bot, [ScriptedBrain([f"<ack {rid}> Noted."])], convos, tools).handle(message("I took the pills"))
    r = tools.reminders.get(rid)
    assert (r["status"], r["acked_by"], r["acked_via"]) == ("acknowledged", "Alon", TELEGRAM)
    assert bot.said() == ["Noted."]


def test_the_real_brain_sets_a_reminder_and_sends_a_note_from_a_chat(convos):
    # OpenAIChat over a fake OpenAI: the tools and the rules for writing, end to end.
    def calls(messages):
        if messages[-1].get("role") != "user":
            return []
        remind = {
            "kind": "reminder", "text": "call mum", "for": "Alon", "in_minutes": 30, "day": None, "time": None,
            "when_back": False, "wait_for_ack": True,
        }  # fmt: skip
        note = {
            "kind": NOTE, "title": "Mum", "for": "person", "url": None, "site": None, "description": None,
            "body": "Call her.", "entries": None, "file_name": None, "file_text": None,
        }  # fmt: skip
        return [("remind", remind), ("send", note)]

    client = fake_openai_chat(lambda m: "Done, and it's here." if m[-1].get("type") else "", calls)
    tools = tools_with(convos)
    brain = OpenAIChat(client, LLMConfig(), tools, channel_rules=channel_rules(PEOPLE))
    bot = FakeBot()
    tars(bot, [brain], convos, tools).handle(message("remind me to call mum in half an hour and send me a note"))
    assert bot.said() == ["Done, and it's here.", "Mum\n\nCall her."]
    (r,) = tools.reminders.active()
    assert (r["text"], r["channel"], r["status"]) == ("call mum", TELEGRAM, SCHEDULED)
    instructions = client.requests[0]["instructions"]
    assert instructions.index("on Telegram, in writing") > instructions.index("send tool")  # last, so it wins
    assert "(Alon)" in instructions


def test_tidy_takes_out_the_lines_said_while_waiting():
    assert tidy(f"{SEARCHING} It's 24 degrees.") == "It's 24 degrees."
    assert tidy("Let me check. The door is locked.") == "The door is locked."
    assert tidy(f"Timer set. {THINKING} Rome first.") == "Timer set. Rome first."
    assert tidy("Line one.\n\nLine two.") == "Line one.\n\nLine two."


def test_tidy_keeps_a_waiting_line_that_is_the_whole_reply():
    assert tidy("On it.") == "On it."  # the quick model started the film itself
    assert tidy("Let's see. The answer") == "The answer"
    assert tidy("Let's see. Let me check. The answer") == "Let me check. The answer"  # one line, not every one


def test_one_moment_is_posted_before_the_slow_thing_starts():
    h = make_house({"lock": "unlocked"})
    lock = {"device": "front door", "action": "lock", **dict.fromkeys(SETTINGS)}
    rounds, seen = [], []

    class Watching(FakeBot):
        def send(self, chat_id, text):
            seen.append((text, h.ha.state("lock.front_door")))

    def create(**kw):
        rounds.append(kw)
        return ToolCallStream([("home", lock)]) if len(rounds) == 1 else FakeStream("Locked.")

    cerebras = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
    services = [QuickService("Cerebras", cerebras, "qwen")]
    config = LLMConfig(quick_tools=True)
    brain = QuickChat(fake_openai_chat(lambda m: "From OpenAI."), config, services, home=h.tools)
    tars(Watching(), [brain]).handle(message("lock the front door"))
    assert seen == [("One moment.", "unlocked"), ("Locked.", "locked")]


def test_one_moment_never_comes_with_the_outcome_or_twice():
    assert tidy("One moment. The film is playing.") == "The film is playing."  # a skill's reply, posted whole
    bot = FakeBot()
    tars(bot, [ScriptedBrain(["One moment."])]).handle(message("put the film on"))
    assert bot.said() == ["One moment."]


def test_a_failure_after_one_moment_is_said_and_forgotten():
    def pieces():
        yield "One moment. "
        raise RuntimeError("the model went away")

    bot, brain = FakeBot(), ScriptedBrain()
    brain.stream_reply = lambda text, request=None: pieces()
    tars(bot, [brain]).handle(message("put the film on"))
    assert bot.said() == ["One moment.", SORRY] and brain.forgotten == 1


def test_a_long_reply_that_arrived_in_part_counts_as_sent(convos):
    # They read "Set for 5pm." in its first part: the reminder is set, though the rest never came.
    bot, brain = FakeBot(), ScriptedBrain(["Set for 5pm. " + "a" * 4090 + "\n\n" + "b" * 100])
    post = bot.send

    def send(chat_id, text):
        if text.startswith("b"):
            raise TelegramError("sendMessage: ConnectError")
        post(chat_id, text)

    bot.send = send
    tools = tools_with(convos)
    brain.next_changes = [Change(ADD, NewReminder(REMINDER, "call mum", due=time.time() + 600))]
    tars(bot, [brain], convos, tools).handle(message("remind me at 5"))
    assert bot.said()[0] == "Set for 5pm." and "b" * 100 not in bot.said() and brain.forgotten == 0
    assert [r["text"] for r in tools.reminders.active()] == ["call mum"]


def test_typing_has_stopped_before_the_reply_goes():
    happened, typing = [], threading.Event()

    class SlowToType(FakeBot):
        def typing(self, chat_id):
            happened.append("typing")
            typing.set()
            time.sleep(0.2)
            happened.append("typed")

    with _Typing(SlowToType(), ALON):
        assert typing.wait(5)
    happened.append("reply")
    assert happened == ["typing", "typed", "reply"]


def test_one_item_that_can_never_be_posted_doesnt_hold_up_the_rest(convos):
    class TooBig(FakeBot):
        def send_file(self, chat_id, name, data, mime, caption=""):
            raise TelegramError("sendDocument: Request Entity Too Large", 413)

    bot = TooBig()
    t = tars(bot, [ScriptedBrain()], convos)
    big = SentItem(FILE, "Video", file_name="v.mp4", file_bytes=b"x", mime="video/mp4")
    convos.add_item(None, None, big, for_name="Alon")
    broken = convos.add_item(None, None, SentItem(LIST, "Shopping", entries=["eggs"]), for_name="Alon")
    convos.store.write("UPDATE items SET entries='{not json' WHERE id=?", (broken,))
    convos.add_item(None, None, SentItem(NOTE, "Pasta", body="Boil water."), for_name="Alon")
    t.deliver()  # doesn't raise: neither will ever go, so they're given up on
    assert bot.said() == ["Pasta\n\nBoil water."] and convos.undelivered(since=0) == []


def test_a_reminder_posted_whose_record_failed_is_never_said_aloud_as_well(convos):
    bot, tools, now = FakeBot(), tools_with(convos), time.time()
    rid = tools.reminders.add(NewReminder(REMINDER, "call mum", "alon", due=now), TELEGRAM, channel=TELEGRAM, now=now)
    tools.reminders.delivered = lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked"))
    with pytest.raises(sqlite3.OperationalError):  # the round rests, and the table is tried again
        tars(bot, [ScriptedBrain()], convos, tools, clock=lambda: now + 1).deliver()
    assert len(bot.said()) == 1 and tools.reminders.get(rid)["channel"] == TELEGRAM


def test_a_refused_token_gives_up_on_nothing_and_stops_saying_where_the_token_is(convos):
    class Refused(FakeBot):
        def send(self, chat_id, text):
            raise TelegramError("sendMessage: Unauthorized", 401)

        def updates(self, offset):
            raise TelegramError("getUpdates: Unauthorized", 401)

    tools, now = tools_with(convos), time.time()
    rid = tools.reminders.add(NewReminder(REMINDER, "call mum", "alon", due=now), TELEGRAM, channel=TELEGRAM, now=now)
    convos.add_item(None, None, SentItem(NOTE, "Pasta", body="x"), for_name="Alon")
    with pytest.raises(TelegramError):
        tars(Refused(), [ScriptedBrain()], convos, tools, clock=lambda: now + 1).deliver()
    assert tools.reminders.get(rid)["channel"] == TELEGRAM and len(convos.undelivered(since=0)) == 1
    polling = tars(Refused(), [ScriptedBrain()], env="/home/tars/.env", sleep=lambda s: threading.Event().wait())
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN: check it in /home/tars/.env"):
        polling.run_forever({"username": "hey_tars_bot"})


def test_a_numbered_ack_in_a_chat_never_ends_a_reminder_not_said_yet(convos):
    tools, now = tools_with(convos), time.time()
    rid = tools.reminders.add(NewReminder(REMINDER, "call mum", "alon", due=now + 3600), TELEGRAM, now=now)
    tars(FakeBot(), [ScriptedBrain([f"<ack {rid}> Noted."])], convos, tools).handle(message("thanks"))
    assert tools.reminders.get(rid)["status"] == SCHEDULED


def test_a_long_reply_that_fails_partway_doesnt_post_its_start_twice():
    bot, tries = FakeBot(), []
    post = bot.send

    def send(chat_id, text):
        tries.append(text)
        if len(tries) == 2:
            raise TelegramError("sendMessage: ConnectError")
        post(chat_id, text)

    bot.send = send
    tars(bot, [ScriptedBrain(["a" * 4000 + "\n\n" + "b" * 100])]).handle(message("long?"))
    assert bot.said() == ["a" * 4000, "b" * 100]


def test_long_text_is_split_where_it_reads_well():
    text = "a" * 30 + "\n\n" + "b" * 30
    assert split_text(text, limit=40) == ["a" * 30, "b" * 30]
    assert split_text("word " * 20, limit=22) == ["word word word word", *["word word word word"] * 4]
    assert split_text("x" * 50, limit=20) == ["x" * 20, "x" * 20, "x" * 10]
    assert all(len(p) <= 4096 for p in split_text("y" * 10_000))


def bot_answering(handler):
    return Bot("123:SECRET", httpx.Client(transport=httpx.MockTransport(handler)))


def test_the_bot_calls_telegram_and_returns_the_result():
    seen = []

    def handler(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    bot_answering(handler).send(ALON, "hi")
    assert seen == [("/bot123:SECRET/sendMessage", {"chat_id": ALON, "text": "hi"})]


def test_telegram_saying_no_is_an_error_with_its_reason_and_wait():
    def handler(request):
        body = {"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 7}}
        return httpx.Response(429, json=body)

    with pytest.raises(TelegramError) as e:
        bot_answering(handler).send(ALON, "hi")
    assert (e.value.status, e.value.retry_after) == (429, 7) and "Too Many Requests" in str(e.value)


def test_a_network_error_never_puts_the_token_in_the_logs():
    def handler(request):
        raise httpx.ConnectError(f"can't reach {request.url}")

    with pytest.raises(TelegramError) as e:
        bot_answering(handler).me()
    assert "SECRET" not in str(e.value) and e.value.__cause__ is None and e.value.__suppress_context__


class BlockedBot(FakeBot):
    def send(self, chat_id, text):
        raise TelegramError("sendMessage: Forbidden: bot was blocked by the user", 403)

    send_file = send


def test_a_chat_that_blocked_the_bot_gets_its_reminders_aloud_and_isnt_tried_forever(convos):
    tools, now = tools_with(convos), time.time()
    rid = tools.reminders.add(
        NewReminder(REMINDER, "call mum", "alon", due=now + 60), TELEGRAM, channel=TELEGRAM, now=now
    )
    convos.add_item(None, None, SentItem(NOTE, "Pasta", body="x"), for_name="Alon")
    t = tars(BlockedBot(), [ScriptedBrain()], convos, tools, clock=lambda: now + 61)
    t.deliver()  # doesn't raise: nothing to try again
    assert tools.reminders.get(rid)["channel"] == VOICE and convos.undelivered(since=0) == []


def test_a_chat_can_have_a_message_said_aloud_at_home_for_everyone(convos):
    # "Tell the house dinner's ready": the real brain over a fake OpenAI, with the chat's own remind tool.
    def calls(messages):
        if messages[-1].get("role") != "user":
            return []
        args = {
            "kind": "message", "text": "dinner's ready", "for": "everyone", "in_minutes": 0, "day": None,
            "time": None, "when_back": False, "wait_for_ack": True, "aloud": True,
        }  # fmt: skip
        return [("remind", args)]

    client = fake_openai_chat(lambda m: "I'll say it at home." if m[-1].get("type") else "", calls)
    tools = tools_with(convos)
    brain = OpenAIChat(client, LLMConfig(), tools, channel_rules=channel_rules(PEOPLE), remind_tools=CHAT_REMIND_TOOLS)
    tars(FakeBot(), [brain], convos, tools).handle(message("tell the house dinner's ready"))
    (r,) = tools.reminders.active()
    assert (r["channel"], r["set_via"], r["for_name"], r["from_name"]) == (VOICE, TELEGRAM, "everyone", "Alon")
    assert [d["id"] for d in tools.reminders.due(time.time() + 1)] == [r["id"]]  # said at home at once
    (remind,) = [t for t in client.requests[0]["tools"] if t.get("name") == "remind"]
    assert "aloud" in remind["parameters"]["required"]
    assert "aloud at home" in client.requests[1]["input"][-1]["output"]


def test_aloud_wins_even_for_someone_with_a_chat(convos):
    t = tars(FakeBot(), [ScriptedBrain()], convos, tools_with(convos))
    soon = time.time() + 60
    assert t.channel(Change(ADD, NewReminder(REMINDER, "x", "alon", due=soon), aloud=True), "Alon") == VOICE
    assert t.channel(Change(ADD, NewReminder(REMINDER, "x", "alon", due=soon)), "Alon") == TELEGRAM


def test_the_voice_brains_remind_tool_has_no_aloud_choice():
    from voice_assistant.llm import REMIND_TOOLS

    assert "aloud" not in REMIND_TOOLS[0]["parameters"]["properties"]
    assert CHAT_REMIND_TOOLS[1:] == REMIND_TOOLS[1:]


def test_what_was_posted_in_the_chat_is_part_of_its_conversation(convos):
    brain = ScriptedBrain()
    convos.add_item(None, None, SentItem(NOTE, "Pasta", body="Boil water."), for_name="Alon")
    tars(FakeBot(), [brain], convos, tools_with(convos)).deliver()
    assert brain.remembered == ["Pasta\n\nBoil water."]


def test_a_reminder_posted_in_the_chat_can_be_snoozed_from_it(convos):
    tools, now = tools_with(convos), time.time()
    rid = tools.reminders.add(
        NewReminder(REMINDER, "call mum", "alon", due=now + 60), TELEGRAM, channel=TELEGRAM, now=now
    )
    tars(FakeBot(), [ScriptedBrain()], convos, tools, clock=lambda: now + 61).deliver()
    assert tools.reminders.get(rid)["status"] == SAID
    assert f"[{rid}] posted to Alon's Telegram chat" in tools.note(now + 120)
    change, said = tools.call("snooze_reminder", {"id": rid, "minutes": 10}, now=now + 120)
    assert said.startswith("snoozed")
    tools.apply(change, "Alon")
    r = tools.reminders.get(rid)
    assert (r["status"], r["channel"]) == (SCHEDULED, TELEGRAM)


def said_at_home(convos, needs_ack=True):
    """A message set in Alon's chat, said aloud at home just now."""
    tools, now = tools_with(convos), time.time()
    new = NewReminder(MESSAGE, "dinner's ready", "everyone", "Alon", due=now, needs_ack=needs_ack)
    rid = tools.reminders.add(new, TELEGRAM, now=now)
    tools.reminders.due(now + 1)
    tools.reminders.said(rid, now=now + 1)
    return tools, rid


def test_the_chat_hears_when_its_message_was_said_at_home_and_who_got_it(convos):
    bot = FakeBot()
    tools, rid = said_at_home(convos)
    t = tars(bot, [ScriptedBrain()], convos, tools)
    t.deliver()
    t.deliver()  # once only
    tools.reminders.ack(rid, "stacey", VOICE)
    t.deliver()
    first, second = bot.said()
    assert first.startswith("Said at home at") and "Everyone, a message from Alon: dinner's ready." in first
    assert "Waiting for someone to say they got it." in first
    assert second.startswith("Stacey said they got it at")
    assert len(bot.said()) == 2


def test_the_chat_hears_when_nobody_got_it(convos):
    bot = FakeBot()
    tools, rid = said_at_home(convos)
    convos.store.write("UPDATE reminders SET status='missed', tries=4 WHERE id=?", (rid,))
    tars(bot, [ScriptedBrain()], convos, tools).deliver()
    assert bot.said() == [
        "Nobody said they got it (said 4 times at home): “Everyone, a message from Alon: dinner's ready.”"
    ]


def test_one_said_once_is_reported_once_and_kept_in_the_chat(convos):
    bot = FakeBot()
    tools, _ = said_at_home(convos, needs_ack=False)
    tars(bot, [ScriptedBrain()], convos, tools).deliver()
    (said,) = bot.said()
    assert said.startswith("Said at home at") and "Waiting" not in said
    assert convos.conversations()[0]["turns"][0]["text"] == said


def test_a_chat_that_blocked_the_bot_isnt_told_how_its_message_went_over_and_over(convos):
    tools, _ = said_at_home(convos)
    tars(BlockedBot(), [ScriptedBrain()], convos, tools).deliver()  # doesn't raise: nothing to try again
    assert tools.reminders.to_report() == []


def test_a_bare_ack_in_a_chat_acknowledges_nothing_said_at_home(convos):
    tools, rid = said_at_home(convos)
    tars(FakeBot(), [ScriptedBrain(["<ack> Noted."])], convos, tools).handle(message("thanks"))
    assert tools.reminders.get(rid)["status"] == WAITING


def test_reminders_set_at_home_are_never_reported_to_a_chat(convos):
    bot, tools, now = FakeBot(), tools_with(convos), time.time()
    rid = tools.reminders.add(NewReminder(REMINDER, "x", "alon", "alon", due=now), VOICE, now=now)
    tools.reminders.said(rid, now=now + 1)
    tars(bot, [ScriptedBrain()], convos, tools).deliver()
    assert bot.messages == []


def test_chats_go_to_openai_on_the_standard_tier_unless_told_otherwise(tmp_path):
    import dataclasses

    from voice_assistant.config import load_config
    from voice_assistant.wiring import chat_brain_config

    # As shipped: Qwen on Cerebras, Luna at "fast".
    cfg = load_config(Path(__file__).parents[1] / "config.toml", local=False)
    llm = chat_brain_config(cfg, has_openai=True)
    assert (llm.groq_model, llm.cerebras_model, llm.service_tier, llm.reasoning_effort) == ("", "", "", "medium")
    assert llm.model == cfg.llm.model and llm.send == cfg.llm.send
    assert chat_brain_config(cfg, has_openai=False).cerebras_model == cfg.llm.cerebras_model  # no OpenAI: Qwen answers
    quick = dataclasses.replace(cfg, telegram=dataclasses.replace(cfg.telegram, brain="quick"))
    assert chat_brain_config(quick, has_openai=True).service_tier == cfg.llm.service_tier
    # A written reply often comes back later than a spoken one: the chat remembers for longer, whoever answers.
    assert cfg.telegram.memory_minutes > cfg.llm.memory_minutes
    # The chat decides when its conversation ends (keep_days, with the continuity check): the brain keeps it as long.
    for has_openai in (True, False):
        assert chat_brain_config(cfg, has_openai).memory_minutes == cfg.telegram.keep_days * 24 * 60


# Voice messages.


def voice_note(seconds: float = 1.0) -> bytes:
    """A voice message as Telegram's apps record one: Opus in Ogg, at 48 kHz."""
    import io

    import numpy as np
    import soundfile

    t = np.linspace(0, seconds, int(48_000 * seconds), endpoint=False)
    out = io.BytesIO()
    soundfile.write(out, (0.3 * np.sin(2 * np.pi * 220 * t)).astype("float32"), 48_000, format="OGG", subtype="OPUS")
    return out.getvalue()


class ListeningBot(FakeBot):
    """Telegram, with a voice message to hand over: its recording, or the error fetching it raises."""

    def __init__(self, recording=None, **kw):
        super().__init__(**kw)
        self.recording, self.downloaded = recording if recording is not None else voice_note(), []

    def download(self, file_id):
        self.downloaded.append(file_id)
        if isinstance(self.recording, Exception):
            raise self.recording
        return self.recording


def spoken(duration=1, sent_at=None, file_size=20_000):
    update = message("", sent_at=sent_at)
    del update["message"]["text"]
    voice = {"file_id": "AwACAgQ", "duration": duration, "mime_type": "audio/ogg", "file_size": file_size}
    update["message"]["voice"] = voice
    return update


def test_a_voice_message_is_written_down_and_answered_and_its_recording_kept(convos):
    bot, brain, heard = ListeningBot(), ScriptedBrain(["Nine o'clock."]), ScriptedTranscriber(["what time is it?"])
    tars(bot, [brain], convos, transcriber=heard).handle(spoken())
    assert bot.downloaded == ["AwACAgQ"] and bot.said() == ["Nine o'clock."]
    assert brain.asked == ["[Speaker: Alon] [Voice message] what time is it?"]
    assert len(heard.heard[0]) == 2 * 16_000  # one second, as 16 kHz samples
    (conversation,) = convos.conversations()
    person, answer = conversation["turns"]
    assert person["text"] == "what time is it?" and person["has_audio"] and answer["text"] == "Nine o'clock."


def test_a_voice_message_that_came_while_tars_was_off_is_not_listened_to():
    bot = ListeningBot()
    tars(bot, [ScriptedBrain()], transcriber=ScriptedTranscriber([])).handle(spoken(sent_at=time.time() - STALE_S - 60))
    assert bot.downloaded == [] and "I was off when this came in" in bot.said()[0]


@pytest.mark.parametrize(
    "transcriber, voice, says",
    [
        (None, {}, NO_VOICE),  # no speech to text at all
        (ScriptedTranscriber([]), {"duration": MAX_VOICE_S + 1}, TOO_LONG),
        (ScriptedTranscriber([]), {"file_size": 50_000_000}, TOO_LONG),
    ],
)
def test_a_voice_message_it_wont_listen_to_says_why_without_fetching_it(transcriber, voice, says):
    bot, brain = ListeningBot(), ScriptedBrain()
    tars(bot, [brain], transcriber=transcriber).handle(spoken(**voice))
    assert bot.said() == [says] and bot.downloaded == [] and brain.asked == []


def test_a_recording_longer_than_its_message_said_is_turned_down_before_speech_to_text(monkeypatch):
    from voice_assistant import telegram

    monkeypatch.setattr(telegram, "MAX_VOICE_S", 0.5)
    bot, heard = ListeningBot(recording=voice_note(1.0)), ScriptedTranscriber([])
    tars(bot, [ScriptedBrain()], transcriber=heard).handle(spoken(duration=0))  # it said nothing of its length
    assert bot.said() == [TOO_LONG] and heard.heard == []


def test_a_voice_message_with_no_words_in_it_asks_again_and_is_kept(convos):
    bot, brain = ListeningBot(), ScriptedBrain()
    tars(bot, [brain], convos, transcriber=ScriptedTranscriber([""])).handle(spoken())
    assert bot.said() == [NO_WORDS] and brain.asked == []
    person, said = convos.conversations()[0]["turns"]
    assert person["has_audio"] and said["text"] == NO_WORDS and not said["failed_at"]


def test_a_tap_on_the_button_isnt_sent_to_speech_to_text():
    bot, heard = ListeningBot(recording=voice_note(0.05)), ScriptedTranscriber([])
    tars(bot, [ScriptedBrain()], transcriber=heard).handle(spoken())
    assert bot.said() == [NO_WORDS] and heard.heard == []


def test_speech_to_text_failing_is_said_and_kept_with_the_recording(convos):
    bot, brain = ListeningBot(), ScriptedBrain()
    tars(bot, [brain], convos, transcriber=ScriptedTranscriber([ConnectionError("both down")])).handle(spoken())
    assert bot.said() == [COULDNT_LISTEN] and brain.asked == []
    person, failed = convos.conversations()[0]["turns"]
    assert person["has_audio"] and failed["failed_at"] == "stt" and "both down" in failed["error"]


def test_a_voice_message_telegram_wont_hand_over_is_kept_as_telegram_failing(convos):
    bot = ListeningBot(recording=TelegramError("getFile: Bad Request: file is too big", 400))
    tars(bot, [ScriptedBrain()], convos, transcriber=ScriptedTranscriber([])).handle(spoken())
    assert bot.said() == [COULDNT_LISTEN]
    person, failed = convos.conversations()[0]["turns"]
    assert not person["has_audio"] and failed["failed_at"] == "other" and "too big" in failed["error"]


def test_nothing_tars_posts_by_itself_lands_while_a_voice_message_is_written_down(convos):
    # Writing it down takes seconds: the posting thread's round can come meanwhile, and must wait for the answer.
    bot, tools, now = ListeningBot(), tools_with(convos), time.time()
    timer = NewReminder(TIMER, "pasta", from_name="Alon", due=now - 1)
    tools.reminders.add(timer, TELEGRAM, channel=TELEGRAM, now=now - 60)
    brain, heard = ScriptedBrain(["Nine o'clock."]), ScriptedTranscriber(["what time is it?"])
    t = tars(bot, [brain], convos, tools, transcriber=heard)
    writing_down = heard._transcribe

    def transcribe(pcm):
        t.deliver()  # as the posting thread would, mid-transcription
        return writing_down(pcm)

    heard._transcribe = transcribe
    t.handle(spoken())
    assert bot.said() == ["Nine o'clock."] and brain.remembered == []
    t.deliver()
    assert bot.said() == ["Nine o'clock.", "Your pasta timer is done."]


def test_the_bot_downloads_a_file_by_its_id_and_never_puts_the_token_in_an_error():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path.endswith("/getFile"):
            assert json.loads(request.content) == {"file_id": "AwACAgQ"}
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "voice/file_7.oga"}})
        return httpx.Response(200, content=b"OggS...")

    assert bot_answering(handler).download("AwACAgQ") == b"OggS..."
    assert seen == ["/bot123:SECRET/getFile", "/file/bot123:SECRET/voice/file_7.oga"]

    def gone(request):
        if request.url.path.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "voice/file_7.oga"}})
        return httpx.Response(404)

    with pytest.raises(TelegramError) as e:
        bot_answering(gone).download("AwACAgQ")
    assert e.value.status == 404 and "SECRET" not in str(e.value)


# ---------- Commands ----------


def test_say_has_the_assistant_say_it_word_for_word():
    bot, said = FakeBot(), []
    t = tars(bot, [ScriptedBrain()], say=said.append)
    t.handle(message("/say Ari, time for bed"))
    t.handle(message("/say"))
    assert said == ["Ari, time for bed"]
    assert bot.said() == ["Saying it at home now.", SAY_HOW]


def test_spotify_signs_in_from_the_chat_in_the_background():
    bot, done = FakeBot(), threading.Event()

    def login(send):
        send("open this")
        done.set()
        return "Spotify is signed in."

    t = tars(bot, [ScriptedBrain()], spotify_login=login)
    t.handle(message("/spotify"))
    assert done.wait(5)
    for _ in range(50):
        if len(bot.said()) == 2:
            break
        time.sleep(0.02)
    assert bot.said() == ["open this", "Spotify is signed in."]


def test_spotify_not_set_up_says_so():
    bot = FakeBot()
    tars(bot, [ScriptedBrain()]).handle(message("/spotify"))
    assert bot.said() == [NO_SPOTIFY]


@pytest.mark.parametrize("problem", [Unavailable("no socket"), Refused("unknown")])
def test_say_with_the_assistant_not_running_says_so(problem):
    def say(text):
        raise problem

    bot = FakeBot()
    tars(bot, [ScriptedBrain()], say=say).handle(message("/say hello"))
    tars(bot, [ScriptedBrain()]).handle(message("/say hello"))
    assert bot.said() == [NO_ALOUD, NO_ALOUD]


class FakeHouse:
    """The chat's house, as the home tool answers."""

    def __init__(self, answers):
        self.answers, self.calls, self.args = answers, [], []
        self.devices = {MIC.lower(): None, SPEAKER.lower(): None}

    def glance(self):
        self.calls.append(("everything", "glance", False))
        return "AC: off"

    def call(self, args, request):
        self.calls.append((args["device"], args["action"], request.by_chat))
        self.args.append(args)
        return self.answers[args["action"]]


def test_volume_reads_sets_and_turns_tarss_speaker():
    bot = FakeBot()
    house = FakeHouse(
        {
            "status": f"{SPEAKER}: volume 40%",
            "set": f"done: {SPEAKER} set to 55%; volume 55%",
            "press": "error: press takes volume_up, volume_down or unmute; nothing changed",
        }
    )
    t = tars(bot, [ScriptedBrain()], home=house)
    for text in ("/volume", "/volume 55%", "/volume up", "/volume loud"):
        t.handle(message(text))
    assert bot.said() == [
        f"{SPEAKER}: volume 40%",
        f"Done: {SPEAKER} set to 55%; volume 55%.",
        "Couldn't: press takes volume_up, volume_down or unmute; nothing changed",
        VOLUME_HOW,
    ]
    assert [a.get("level") or a.get("button") for a in house.args] == [None, 55, "volume_up"]


def test_mute_unmute_and_home_go_to_the_house_without_the_model():
    bot, brain = FakeBot(), ScriptedBrain()
    house = FakeHouse({"off": f"done: {MIC} is muted", "on": "error: the voice assistant at home isn't running"})
    t = tars(bot, [brain], home=house)
    for text in ("/mute", "/unmute", "/home"):
        t.handle(message(text))
    assert bot.said() == [
        "Muted: I'm not listening at home.",
        "Couldn't: the voice assistant at home isn't running",
        "AC: off",
    ]
    assert house.calls == [(MIC, "off", True), (MIC, "on", True), ("everything", "glance", False)]
    assert brain.asked == []


# Skills that run by themselves in a chat.


def chat_skill_due(owner="Alon"):
    from datetime import UTC, datetime

    from voice_assistant.skills import CHAT, Clock, Skill

    skill = Skill("digest", "Tell me what's new in gaming.", ("07:30",), owner=owner, say=CHAT)
    clock = Clock(lambda: [skill], CHAT)
    clock.look(datetime(2026, 11, 8, 7, 30, tzinfo=UTC))
    return clock


def test_a_skill_due_in_a_chat_is_a_turn_posted_there_as_its_owners():
    bot, alon = FakeBot(), ScriptedBrain(["Three new games came out."])
    tars(bot, [alon], skill_clock=chat_skill_due()).deliver()
    assert alon.asked[0].startswith("(Nobody said this: it's 07:30, when the skill digest runs by itself, for Alon.")
    assert (alon.request.speaker, alon.request.by_chat) == ("Alon", True)
    assert bot.messages == [(ALON, "Three new games came out.")]


def test_a_chat_skill_a_doors_lock_set_off_runs_reading_the_house_only():
    from voice_assistant.skills import CHAT, Due, Skill

    skill = Skill("welcome", "Welcome them home.", owner="Alon", say=CHAT)
    when = datetime(2026, 11, 8, 18, 0).astimezone()
    due = [Due(skill, when, "Alon just came home, opening the front door", "front door")]
    clock = types.SimpleNamespace(take=lambda: [due.pop()] if due else [], record=lambda due, said: None)
    bot, alon = FakeBot(), ScriptedBrain(["Welcome home."])
    tars(bot, [alon], skill_clock=clock).deliver()
    assert (alon.request.by_chat, alon.request.by_door) == (True, "front door")  # home.py refuses its changes


def test_a_chat_skill_posted_does_what_it_asked_of_the_reminders_and_posts_what_it_sent(convos):
    """As an ordinary chat turn does, once its reply is posted: a reminder it set, and the note it sent."""
    bot, alon = FakeBot(), ScriptedBrain(["Three new games came out; the list is below."])
    tools = ReminderTools(Reminders(convos.store))
    alon.next_sent = [SentItem(NOTE, "New games", body="Zelda.")]
    alon.next_changes = [Change(ADD, NewReminder(REMINDER, "the Zelda review", due=time.time() + 600))]
    tars(bot, [alon], convos, tools, skill_clock=chat_skill_due()).deliver()
    assert bot.said() == ["Three new games came out; the list is below.", "New games\n\nZelda."]
    (reminder,) = tools.reminders.active()
    assert (reminder["from_name"], reminder["channel"], reminder["set_via"]) == ("Alon", TELEGRAM, TELEGRAM)
    (item,) = convos.store.rows("SELECT * FROM items")
    assert item["title"] == "New games" and item["delivered"] is not None and item["turn_id"] is not None


@pytest.mark.parametrize("failing, reply", [(0, "<skip>"), (99, "Three new games came out.")])
def test_a_chat_skill_that_posts_nothing_does_nothing_it_asked_for(convos, failing, reply):
    """Skipped, or its post failed: as a chat turn that can't be delivered, nothing it asked for is done."""
    bot, alon = FakeBot(failing=failing), ScriptedBrain([reply])
    tools = ReminderTools(Reminders(convos.store))
    alon.next_sent = [SentItem(NOTE, "New games", body="Zelda.")]
    alon.next_changes = [Change(ADD, NewReminder(REMINDER, "the Zelda review", due=time.time() + 600))]
    tars(bot, [alon], convos, tools, skill_clock=chat_skill_due()).deliver()
    assert tools.reminders.active() == [] and convos.items() == [] and alon.forgotten == 1


def test_a_chat_skill_with_nothing_to_say_posts_nothing():
    from voice_assistant.llm import SKIP

    bot, alon = FakeBot(), ScriptedBrain([SKIP])
    tars(bot, [alon], skill_clock=chat_skill_due()).deliver()
    assert bot.messages == [] and alon.forgotten == 1


def test_a_chat_skill_for_someone_without_a_chat_is_left():
    bot, alon = FakeBot(), ScriptedBrain([])
    tars(bot, [alon], skill_clock=chat_skill_due("Stacey")).deliver()
    assert bot.messages == [] and alon.asked == []


# One-offs ("turn the heater off at six"), shared with the assistant: whichever is running does each.

SIX = datetime(2026, 11, 12, 6, 0, 10).astimezone()


def one_off_due(tmp_path, running, by_chat=True, household=True):
    """The Telegram service's skill clock at six, with "turn the heater off at six" asked for by Alon, in his chat
    or aloud. `running`: the processes whose heartbeats say they're up, with their pids."""
    from voice_assistant.skills import CHAT, Clock, OneOffs, Skills
    from voice_assistant.store import Store

    skills = Skills(Store(tmp_path / "db"), clock=SIX.replace(hour=1).timestamp)
    args = dict.fromkeys(("when", "days", "trigger", "say", "about", "guess")) | {
        "action": "save", "name": "heater off", "instructions": "Turn the heater off.", "at": "06:00",
        "once": {"day": None, "in_minutes": None}, "household": household,
    }  # fmt: skip
    assert skills.call(args, types.SimpleNamespace(speaker="Alon", by_chat=by_chat)).startswith("done")
    clock = Clock(skills.all, CHAT, now=lambda: SIX, record=skills.ran, one_offs=OneOffs(skills, CHAT, running.get))
    clock.look()
    return skills, clock


class HouseBrain(ScriptedBrain):
    """A brain whose turn asks the house for changes, each answered as `answers` says ((what, answer) each)."""

    def __init__(self, replies=(), answers=()):
        super().__init__(replies)
        self.answers = list(answers)

    def stream_reply(self, text, request=None):
        for what, answer in self.answers:
            request.changed(what, answer)
        return super().stream_reply(text, request)


def told(skills) -> list[tuple[str, str, str]]:
    return [(r["for_name"], r["channel"], r["text"]) for r in Reminders(skills.store).all() if r["kind"] == MESSAGE]


def test_a_household_one_off_asked_in_a_chat_is_done_and_answered_in_that_chat(tmp_path):
    skills, clock = one_off_due(tmp_path, {"assistant": 1, "telegram": os.getpid()})
    bot, alon = FakeBot(), HouseBrain(["Done: the heater's off."], [("the heater off", "done: heater is off")])
    tars(bot, [alon], skill_clock=clock).deliver()
    assert alon.asked[0].startswith("(Nobody said this: it's 06:00, when the skill heater off runs by itself.")
    assert (alon.request.speaker, alon.request.by_chat) == ("Alon", True)
    assert bot.messages == [(ALON, "Done: the heater's off.")] and skills.all() == [] and told(skills) == []


def test_a_one_off_the_house_didnt_make_isnt_posted_and_is_tried_again(tmp_path):
    skills, clock = one_off_due(tmp_path, {"telegram": os.getpid()})
    bot, alon = FakeBot(), HouseBrain(["Done: the heater's off."], [("the heater off", "not confirmed: still on")])
    tars(bot, [alon], skill_clock=clock).deliver()
    assert bot.messages == [] and alon.forgotten == 1 and len(skills.all()) == 1
    assert json.loads(skills.store.row("SELECT tries FROM skills")["tries"])["why"] == (
        "the heater off: not confirmed: still on"
    )


def test_one_asked_aloud_while_the_assistant_is_down_is_done_here_and_handed_over_to_be_said(tmp_path):
    skills, clock = one_off_due(tmp_path, {"telegram": os.getpid()}, by_chat=False)
    bot, alon, own = FakeBot(), ScriptedBrain([]), ScriptedBrain(["Done: the heater's off."])
    tars(bot, [alon, own], skill_clock=clock).deliver()
    assert alon.asked == [] and bot.messages == []  # not his chat's: a brain of its own, nothing posted
    assert own.request.speaker is None and not own.request.by_chat
    assert skills.all() == [] and told(skills) == [("Alon", VOICE, "Done: the heater's off.")]


def test_one_asked_aloud_is_left_to_the_assistant_while_its_running(tmp_path):
    skills, clock = one_off_due(tmp_path, {"assistant": 1, "telegram": os.getpid()}, by_chat=False)
    bot, alon = FakeBot(), ScriptedBrain([])
    tars(bot, [alon], skill_clock=clock).deliver()
    assert alon.asked == [] and len(skills.all()) == 1


def test_a_one_off_whose_post_fails_is_done_all_the_same_and_posted_with_the_reminders(tmp_path):
    skills, clock = one_off_due(tmp_path, {"telegram": os.getpid()})
    bot, alon = FakeBot(failing=10), ScriptedBrain(["Done: the heater's off."])
    tars(bot, [alon], skill_clock=clock).deliver()
    assert skills.all() == [] and told(skills) == [("Alon", TELEGRAM, "Done: the heater's off.")]


def test_a_one_off_handed_over_still_does_what_it_asked_and_what_it_sent_waits_to_be_posted(tmp_path, convos):
    """Done all the same, its answer only waits: what it set is set, and what it sent is posted once Telegram takes
    it (deliver), as anything sent for someone with a chat."""
    skills, clock = one_off_due(tmp_path, {"telegram": os.getpid()})
    tools = ReminderTools(Reminders(skills.store))
    bot, alon = FakeBot(failing=tries_while_patient()), ScriptedBrain(["Done: the heater's off; the bill's below."])
    alon.next_sent = [SentItem(NOTE, "Heating bill", body="120 shekels.")]
    alon.next_changes = [Change(ADD, NewReminder(REMINDER, "the heater back on", due=time.time() + 600))]
    tars(bot, [alon], convos, tools, skill_clock=clock).deliver()  # its post fails, and Telegram's back after
    assert [r["text"] for r in tools.reminders.active() if r["kind"] == REMINDER] == ["the heater back on"]
    (item,) = convos.store.rows("SELECT * FROM items")
    assert (item["title"], item["for_name"]) == ("Heating bill", "Alon") and item["delivered"] is not None
    assert bot.said() == ["Heating bill\n\n120 shekels."]  # its answer waits with the reminders


def test_one_asked_aloud_done_here_does_what_it_asked_of_the_reminders_as_by_voice(tmp_path):
    skills, clock = one_off_due(tmp_path, {"telegram": os.getpid()}, by_chat=False, household=False)
    tools = ReminderTools(Reminders(skills.store))
    bot, own = FakeBot(), ScriptedBrain(["Done: the heater's off."])
    own.next_changes = [Change(ADD, NewReminder(REMINDER, "the heater back on", due=time.time() + 600))]
    tars(bot, [ScriptedBrain([]), own], None, tools, skill_clock=clock).deliver()
    (reminder,) = [r for r in tools.reminders.active() if r["kind"] == REMINDER]
    assert (reminder["from_name"], reminder["channel"], reminder["set_via"]) == ("Alon", VOICE, VOICE)


# A chat-only home ([audio] enabled = false): no speaker or microphone at home


def test_a_chat_only_home_says_hello_without_say():
    bot = FakeBot()
    tars(bot, [ScriptedBrain()], aloud=False).handle(message("/start"))
    assert "/say" not in bot.said()[0] and "Hello, Alon" in bot.said()[0]


@pytest.mark.parametrize("command", ["/say dinner's ready", "/volume 40", "/mic", "/mute", "/unmute"])
def test_a_chat_only_home_says_it_has_no_speaker_or_microphone(command):
    bot, said = FakeBot(), []
    tars(bot, [ScriptedBrain()], aloud=False, say=said.append).handle(message(command))
    assert bot.said() == [NO_SPEAKER] and said == []


def test_in_a_chat_only_home_a_reminder_due_aloud_is_posted_to_its_persons_chat(convos):
    bot = FakeBot()
    tools = tools_with(convos)
    now = time.time()
    rid = tools.reminders.add(NewReminder(REMINDER, "call mum", "Alon", due=now + 60), WEB, now=now)  # aloud
    tars(bot, [ScriptedBrain()], convos, tools, clock=lambda: now + 61, aloud=False).deliver()
    assert len(bot.said()) == 1 and "call mum" in bot.said()[0]
    assert tools.reminders.get(rid)["channel"] == TELEGRAM


def test_with_a_speaker_a_reminder_due_aloud_stays_for_the_voice(convos):
    bot = FakeBot()
    tools = tools_with(convos)
    now = time.time()
    rid = tools.reminders.add(NewReminder(REMINDER, "call mum", "Alon", due=now + 60), WEB, now=now)
    tars(bot, [ScriptedBrain()], convos, tools, clock=lambda: now + 61).deliver()
    assert bot.said() == [] and tools.reminders.get(rid)["channel"] == VOICE


def test_a_chat_only_homes_menu_has_no_commands_about_the_speaker():
    bot = FakeBot()
    t = tars(bot, [ScriptedBrain()], aloud=False)
    t._bot.updates = lambda *a, **kw: (_ for _ in ()).throw(KeyboardInterrupt)  # the menu, then stop
    with pytest.raises(KeyboardInterrupt):
        t.run_forever({"username": "hey_tars_bot"})
    assert [c["command"] for c in bot.commands] == ["new"]


def polled(bot, *rounds):
    """bot.updates answering each of `rounds` in turn (an exception is raised), then stopping the loop."""
    left = list(rounds)

    def updates(offset):
        if not left:
            raise KeyboardInterrupt
        r = left.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    bot.updates = updates


def test_messages_that_piled_up_get_one_answer_that_knows_they_came_late():
    bot, brain = FakeBot(), ScriptedBrain(["Channel 12's on, and hello. Sorry, Telegram was down."])
    written = time.time() - 120
    polled(
        bot,
        [
            message("Put the news on", sent_at=written, update_id=1),
            message("Hello", sent_at=written + 60, update_id=2),
            message("/home", update_id=3),
            message("Turn the volume down", update_id=4),
        ],
    )
    with pytest.raises(KeyboardInterrupt):
        tars(bot, [brain]).run_forever({"username": "hey_tars_bot"})
    at = f"{datetime.fromtimestamp(written).astimezone():%I:%M %p}".lstrip("0")
    assert len(brain.asked) == 2  # the two before /home as one, the one after it alone
    assert brain.asked[0] == f"[Speaker: Alon] [Written at {at}; Telegram only brought it now] Put the news on\nHello"
    assert "Written at" not in brain.asked[1]  # sent just now


def test_one_persons_messages_are_never_joined_with_anothers_nor_with_a_command():
    a, b = message("hi", update_id=1), message("hello", chat_id=STACEY, update_id=2)
    assert [u["update_id"] for u in together([a, b])] == [1, 2]
    command, after = message("/new", update_id=3), message("start over", update_id=4)
    assert [u["update_id"] for u in together([command, after])] == [3, 4]
    (joined,) = together([message("one", sent_at=100.0), message("two", sent_at=160.0, update_id=2)])
    assert joined["message"]["text"] == "one\ntwo" and joined["message"]["date"] == 160.0
    assert joined["message"]["first_date"] == 100.0 and joined["update_id"] == 2


def test_after_telegram_fails_the_bot_connects_afresh(capsys):
    bot = FakeBot()
    polled(bot, TelegramError("getUpdates: Bad Gateway", 502), TelegramError("getUpdates: Bad Gateway", 502), [])
    with pytest.raises(KeyboardInterrupt):
        tars(bot, [ScriptedBrain()]).run_forever({"username": "hey_tars_bot"})
    assert bot.reconnects == 2
    assert "reached again after 2 failed tries" in capsys.readouterr().out


def test_polls_that_keep_coming_back_empty_while_telegram_holds_messages_connect_afresh():
    bot = FakeBot()
    bot.held = 2  # the morning of 2026-11-16: two messages held, and nothing handed over
    polled(bot, [], [], [], [])
    with pytest.raises(KeyboardInterrupt):
        tars(bot, [ScriptedBrain()]).run_forever({"username": "hey_tars_bot"})
    assert bot.reconnects == 2  # once every MISSED_POLLS
    quiet = FakeBot()
    polled(quiet, [], [], [], [])
    with pytest.raises(KeyboardInterrupt):
        tars(quiet, [ScriptedBrain()]).run_forever({"username": "hey_tars_bot"})
    assert quiet.reconnects == 0  # nothing held: an empty poll is only a quiet chat


def test_a_reply_is_tried_again_for_minutes_while_telegram_is_down_and_not_when_it_says_no():
    bot = FakeBot(failing=6)  # longer than SEND_TRIES quick tries: an outage of a minute or two
    tars(bot, [ScriptedBrain(["On it."])]).handle(message("put the news on"))
    assert bot.said() == ["On it."]
    blocked, waits = FakeBot(), []

    def send(chat_id, text):
        raise TelegramError("sendMessage: Forbidden: bot was blocked by the user", 403)

    blocked.send = send
    tars(blocked, [ScriptedBrain(["On it."])], sleep=waits.append).handle(message("put the news on"))
    assert len(waits) == SEND_TRIES - 1  # turned down for good: a few tries, as before, not minutes


def test_the_bot_swaps_in_fresh_connections_only_when_they_are_its_own():
    given = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True, "result": {}})))
    bot = Bot("123:SECRET", given)
    bot.reconnect()
    assert bot._http is given  # a test's, or a caller's: left alone
    own = Bot("123:SECRET")
    first = own._http
    own.reconnect()
    assert own._http is not first


class SeeingBot(FakeBot):
    """Telegram, handing over what was sent by its file id; one that's an exception is raised instead."""

    def __init__(self, files=None, **kw):
        super().__init__(**kw)
        self.files_by_id, self.downloaded = files or {}, []

    def download(self, file_id):
        self.downloaded.append(file_id)
        found = self.files_by_id[file_id]
        if isinstance(found, Exception):
            raise found
        return found


def photo(caption="", file_id="big", sent_at=None, album=None, update_id=1):
    update = message("", sent_at=sent_at, update_id=update_id)
    del update["message"]["text"]
    sizes = [{"file_id": "small", "file_size": 2_000}, {"file_id": file_id, "file_size": 200_000}]
    update["message"]["photo"] = sizes
    if caption:
        update["message"]["caption"] = caption
    if album:
        update["message"]["media_group_id"] = album
    return update


def document(name, mime, size=50_000, caption=""):
    update = message("")
    del update["message"]["text"]
    update["message"]["document"] = {"file_id": "doc", "file_name": name, "mime_type": mime, "file_size": size}
    if caption:
        update["message"]["caption"] = caption
    return update


def test_a_photo_is_fetched_at_its_biggest_and_put_in_front_of_the_brain_with_its_caption(convos):
    bot, brain = SeeingBot({"big": b"jpeg"}), ScriptedBrain(["A rash, mild. Keep an eye on it."])
    tars(bot, [brain], convos).handle(photo("what is this?"))
    assert bot.downloaded == ["big"] and bot.said() == ["A rash, mild. Keep an eye on it."]
    assert brain.asked == ["[Speaker: Alon] [Photo] what is this?"]
    (seen,) = brain.request.attached
    assert (seen.kind, seen.mime, seen.data) == ("image", "image/jpeg", b"jpeg")
    (conversation,) = convos.conversations()
    assert conversation["turns"][0]["text"] == "[Photo] what is this?"  # the log knows it by its tag


def test_a_pdf_and_a_text_file_are_read_and_anything_else_says_what_to_send_instead():
    bot, brain = SeeingBot({"doc": b"%PDF-1.7"}), ScriptedBrain(["Friday, 12:30. Want a reminder?"])
    tars(bot, [brain]).handle(document("notice.pdf", "application/pdf"))
    assert brain.asked == ["[Speaker: Alon] [File: notice.pdf]"] and brain.request.attached[0].kind == "pdf"
    bot, brain = SeeingBot({"doc": b"milk\neggs"}), ScriptedBrain(["Two things."])
    tars(bot, [brain]).handle(document("list.txt", "text/plain"))
    assert brain.request.attached[0].kind == "text"
    for name, mime, says in [("plan.docx", "application/msword", CANT_OPEN), ("IMG.HEIC", "image/heic", AS_PHOTO)]:
        bot, brain = SeeingBot(), ScriptedBrain()
        tars(bot, [brain]).handle(document(name, mime))
        assert bot.said() == [says] and bot.downloaded == [] and brain.asked == []


def test_a_file_too_big_to_fetch_says_so_without_fetching_it():
    bot = SeeingBot()
    tars(bot, [ScriptedBrain()]).handle(document("scan.pdf", "application/pdf", size=30_000_000))
    assert bot.said() == [TOO_BIG] and bot.downloaded == []


def test_an_album_is_one_message_with_all_its_photos_and_its_caption():
    bot, brain = SeeingBot({"one": b"1", "two": b"2"}), ScriptedBrain(["Two receipts."])
    updates = [photo(file_id="one", album="g1"), photo("add these up", file_id="two", album="g1", update_id=2)]
    for update in together(updates):
        tars(bot, [brain]).handle(update)
    assert brain.asked == ["[Speaker: Alon] [Photo] [Photo] add these up"]
    assert [a.data for a in brain.request.attached] == [b"1", b"2"]


def test_a_photo_telegram_wont_hand_over_says_so_and_asks_nothing():
    bot, brain = SeeingBot({"big": TelegramError("getFile: ConnectError")}), ScriptedBrain()
    tars(bot, [brain]).handle(photo())
    assert bot.said() == [COULDNT_FETCH] and brain.asked == []


def test_without_a_model_that_sees_a_photo_is_turned_down_and_the_rules_dont_offer_it():
    bot, brain = SeeingBot({"big": b"jpeg"}), ScriptedBrain()
    tars(bot, [brain], sees=False).handle(photo())
    assert bot.said() == [CANT_SEE] and bot.downloaded == [] and brain.asked == []
    assert "[Photo]" in channel_rules(["Alon"]) and "[Photo]" not in channel_rules(["Alon"], sees=False)


def test_what_they_just_asked_aloud_comes_with_the_photo_they_were_asked_for(convos):
    at_home = convos.start(None)
    convos.add_person_turn(at_home, "what's this rash on Ari's arm?", speaker="Alon")
    convos.add_tars_turn(at_home, "Send me a photo of it on Telegram and I'll take a look.")
    bot, brain = SeeingBot({"big": b"jpeg"}), ScriptedBrain(["Looks like a mild heat rash."])
    tars(bot, [brain], convos).handle(photo())
    (asked,) = brain.asked
    assert asked.startswith("[Speaker: Alon] [Shortly before, aloud at home: Alon: \"what's this rash on Ari's arm?\"")
    assert asked.endswith('TARS: "Send me a photo of it on Telegram and I\'ll take a look."] [Photo]')


def test_what_someone_else_said_aloud_or_long_ago_isnt_put_in_front_of_a_photo(convos):
    at_home = convos.start(None)
    convos.add_person_turn(at_home, "what's this?", speaker="Stacey")
    convos.add_person_turn(at_home, "and this?", speaker="Alon", ts=time.time() - ALOUD_WITHIN_S - 60)
    bot, brain = SeeingBot({"big": b"jpeg"}), ScriptedBrain(["A cat."])
    tars(bot, [brain], convos).handle(photo())
    assert brain.asked == ["[Speaker: Alon] [Photo]"]
