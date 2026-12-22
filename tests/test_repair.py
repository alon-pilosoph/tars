"""Self-repair, phase 1 (repair.py): each conversation, once quiet, is checked for signs that something went wrong; only
one with a sign goes to the model; what went wrong is told to the maintainers once each morning, a line a cause, and
their taps are kept."""

import json
from datetime import datetime

import pytest

from voice_assistant.events import NEAR_MISS, WAKE
from voice_assistant.repair import (
    FINE,
    FIX,
    FIXED,
    QUIET_S,
    SINCE,
    TAP,
    Repair,
    git_changes,
    journal,
    signs,
    tap_listener,
)
from voice_assistant.verify import ANSWER

MORNING = datetime(2026, 12, 12, 8, 30).astimezone().timestamp()
EVENING = MORNING - 14 * 3600  # yesterday evening


class Model:
    """Answers with the next of `answers` (a dict, or an exception), and keeps what it was asked."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def __call__(self, instructions: str, text: str) -> str:
        self.asked.append(text)
        answer = self.answers.pop(0) if self.answers else {"wrong": False}
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer)


def wrong(turn=None, cause_key="home-assistant-timeout", **fields) -> dict:
    return {
        "wrong": True,
        "wanted": "The bedroom light off",
        "happened": "Said it was off; it stayed on",
        "cause": "Home Assistant timed out and the reply said done anyway",
        "cause_key": cause_key,
        "not_code": False,
        "turn": turn,
    } | fields


class Told:
    def __init__(self):
        self.sent = []

    def __call__(self, text, rows):
        self.sent.append((text, rows))
        return ["Sam"]


@pytest.fixture
def now():
    return [EVENING]


@pytest.fixture
def told():
    return Told()


def make(log, model, now, told, lines=(), tidy=None, changes=None):
    repair = Repair(
        log.store, model, lambda start, end: list(lines), told, 8, clock=lambda: now[0], tidy=tidy, changes=changes
    )
    log.store.write("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (SINCE, str(EVENING - 3600)))
    return repair


def chat(convos, *said, at=EVENING, via=None, timings=None, failed=None):
    """A conversation of (who, text) turns, TARS's as ("TARS", text); the turn ids."""
    conversation = convos.start(None, ts=at, via=via)
    ids = []
    for i, (who, text) in enumerate(said):
        if who == "TARS":
            ids.append(convos.add_tars_turn(conversation, text, ts=at + i, timings=timings, failed_at=failed))
        else:
            ids.append(convos.add_person_turn(conversation, text, speaker=who, ts=at + i))
    return ids


def later(now, seconds=QUIET_S + 60):
    now[0] = EVENING + seconds


def turn(role, text, at=0.0, **fields):
    return (
        {"id": int(at) + 1, "ts": at, "role": role, "text": text, "rating": None, "timings": None}
        | {
            "failed_at": None,
            "error": None,
        }
        | fields
    )


def test_a_conversation_that_went_fine_costs_nothing(log, convos, now, told):
    chat(convos, ("Sam", "What's the weather?"), ("TARS", "Sunny, 24."), ("Sam", "Thanks"))
    model = Model()
    repair = make(log, model, now, told)
    repair.tick()
    assert not model.asked  # not quiet long enough yet
    later(now)
    repair.tick()
    assert not model.asked and log.store.rows("SELECT * FROM mistakes") == []
    assert log.store.row("SELECT through_turn FROM repair_checked")["through_turn"] > 0


def test_the_signs():
    assert signs([turn("person", "Turn off the light"), turn("tars", "Done.", 1)], []) == []
    pushed = [turn("person", "Turn off the light"), turn("tars", "Done.", 1), turn("person", "No, it's still on", 2)]
    assert signs(pushed, []) == ["pushed back at turn 3"]
    again = [turn("person", "Turn off the bedroom light"), turn("tars", "Done.", 1)]
    again.append(turn("person", "turn off the bedroom light", 30))
    assert signs(again, []) == ["asked again at turn 31"]
    slow = [turn("person", "Hi"), turn("tars", "Hello", 1, timings=json.dumps({"total": 6.2}))]
    assert signs(slow, []) == ["slow at turn 2"]
    failed = [turn("person", "Hi"), turn("tars", "Sorry", 1, failed_at="llm", rating="bad")]
    assert signs(failed, []) == ["failed at turn 2", "rated bad at turn 2"]
    log = ["20:01:02 (home: couldn't reach Home Assistant: ReadTimeout)", "20:01:03 (said: Done.)"]
    assert signs([turn("person", "Hi")], log) == ["1 line of trouble in the log"]


def test_a_sign_sends_it_to_the_model_with_the_log_and_what_it_finds_is_kept(log, convos, now, told):
    ids = chat(convos, ("Sam", "Bedroom light off"), ("TARS", "Done."), ("Sam", "No, it's still on"))
    lines = ["20:00:01 (home: couldn't reach Home Assistant: ReadTimeout)", "20:00:02 Robin (Telegram): hello"]
    model = Model(wrong(ids[1]))
    repair = make(log, model, now, told, lines)
    later(now)
    repair.tick()
    [asked] = model.asked
    assert "pushed back at turn" in asked and "ReadTimeout" in asked
    assert "Robin (Telegram)" not in asked  # chat messages in the log are never read
    [m] = log.store.rows("SELECT * FROM mistakes")
    assert m["turn_id"] == ids[1] and m["cause_key"] == "home-assistant-timeout" and m["told"] is None
    repair.tick()
    assert len(model.asked) == 1  # checked once


def test_the_model_saying_it_was_fine_keeps_nothing_and_a_failure_is_tried_again(log, convos, now, told):
    chat(convos, ("Sam", "Bedroom light off"), ("TARS", "Done."), ("Sam", "No wait, the kitchen one"))
    model = Model(RuntimeError("down"), {"wrong": False})
    repair = make(log, model, now, told)
    later(now)
    repair.tick()
    repair.tick()
    assert len(model.asked) == 2 and log.store.rows("SELECT * FROM mistakes") == []


def test_overheard_music_and_old_conversations_are_never_read(log, convos, now, told):
    overheard = chat(convos, ("Sam", "Hi TARS"), ("TARS", "Yes?"), ("Robin", "No, I said the plumber is useless"))
    convos.mark_not_for_tars(overheard[2])
    chat(convos, ("Sam", "Play some jazz"), ("TARS", "Playing."), ("Sam", "No, not that"))
    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No they're not"), at=EVENING - 2 * 86400)
    model = Model()
    later(now)
    make(log, model, now, told).tick()
    assert not model.asked


def three_causes(log, convos, now, told, **kw):
    """Three causes from three conversations last evening: a light said off that wasn't (state), a slow answer,
    a name misheard (repeat); the repair that found them."""
    model = Model(
        wrong(severity="slow", cause_key="slow-weather", happened="Took 6 s on the weather"),
        wrong(severity="state", proposal="Check the light after switching it, and say so when I can't"),
        wrong(severity="repeat", cause_key="stt-misheard-name", happened="Heard Dana as Donna"),
    )
    repair = make(log, model, now, told, **kw)
    for at in (EVENING, EVENING + 60, EVENING + 120):
        chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=at)
    later(now, 3600)
    repair.tick()
    return repair


def test_each_morning_asks_about_each_new_cause_once_the_worst_first_two_at_most(log, convos, now, told):
    repair = three_causes(log, convos, now, told)
    assert not told.sent  # not morning yet
    now[0] = MORNING
    repair.tick()
    [(first, first_rows), (second, _)] = told.sent
    assert first.startswith("Said it was off; it stayed on") and "I'd check the light after switching it" in first
    assert "Heard Dana as Donna" in second and "Took 6 s" not in first + second  # two a morning: slow waits
    assert [[label for label, _ in row] for row in first_rows] == [["Do it", "Leave it"]]
    when = datetime.fromtimestamp(EVENING + 61).astimezone().strftime("%a %H:%M")
    assert when in first  # when it went wrong, not when it was noticed
    repair.tick()
    assert len(told.sent) == 2  # once a day
    log.store.write("INSERT INTO events (ts, kind) VALUES (?, ?)", (EVENING + 10, NEAR_MISS))  # missed, said again
    log.store.write("INSERT INTO events (ts, kind, outcome) VALUES (?, ?, ?)", (EVENING + 14, WAKE, ANSWER))
    log.store.write("INSERT INTO events (ts, kind) VALUES (?, ?)", (EVENING + 500, NEAR_MISS))  # a lone one
    now[0] = MORNING + 86400  # Sunday: the slow one, and the week
    repair.tick()
    [(slow, slow_rows), (week, week_rows)] = told.sent[2:]
    assert "Took 6 s" in slow and slow_rows and not week_rows
    assert week.startswith("This week:")
    assert "Home assistant timeout: 1 (week before: 0); waiting for your answer" in week
    assert '"Hey TARS" probably missed and said again: 1' in week
    now[0] = MORNING + 2 * 86400
    repair.tick()
    assert len(told.sent) == 4
    assert {c["key"] for c in log.store.rows("SELECT key FROM causes WHERE asked IS NOT NULL")} == {
        "home-assistant-timeout",
        "stt-misheard-name",
        "slow-weather",
    }


def test_a_cause_asked_about_is_only_counted_after_unless_it_came_back_after_its_fix(log, convos, now, told):
    model = Model(wrong(), wrong(), wrong(), wrong())
    repair = make(log, model, now, told)
    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"))
    later(now, 3600)
    repair.tick()
    now[0] = MORNING
    repair.tick()
    [m] = log.store.rows("SELECT id FROM mistakes")
    assert repair.answer(f"{TAP}{FINE}:{m['id']}", "Sam")["verdict"] == FINE
    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=now[0])
    now[0] += QUIET_S + 60
    repair.tick()
    now[0] = MORNING + 86400 - 3600
    repair.tick()
    now[0] = MORNING + 86400
    repair.tick()
    [_, (week, _)] = told.sent
    assert "Home assistant timeout: 2 (week before: 0); you said leave it" in week
    log.store.write("UPDATE causes SET verdict=?, fixed_at=?", (FIX, now[0]))
    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=now[0] + 60)
    now[0] += QUIET_S + 600
    repair.tick()
    now[0] = MORNING + 2 * 86400
    repair.tick()
    [(back, rows)] = told.sent[2:]
    assert "Said it was off" in back and rows  # it came back after its fix: asked again
    fixed = MORNING + 86400
    assert log.store.row("SELECT verdict, fixed_at FROM causes") == {"verdict": None, "fixed_at": fixed}
    assert "it happened again since" in repair.brief("home-assistant-timeout")[0]  # the fixer hears it didn't hold
    assert (
        "Home assistant timeout: 3 (week before: 0); came back after its fix, waiting for your answer" in repair.week()
    )
    log.store.write("UPDATE causes SET verdict=?", (FIX,))
    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=now[0] + 60)
    now[0] += QUIET_S + 600
    repair.tick()
    now[0] = MORNING + 3 * 86400
    repair.tick()
    assert len(told.sent) == 3  # asked again once, not every morning until the new fix is in


def test_a_fix_installed_and_holding_is_said_to_be_fixed(log, convos, now, told):
    repair = three_causes(log, convos, now, told)
    log.store.write("UPDATE causes SET verdict=?", (FIX,))
    now[0] = MORNING
    repair.tick()
    log.store.write("UPDATE causes SET verdict=?, fixed_at=? WHERE key='stt-misheard-name'", (FIX, now[0] + 60))
    assert "Stt misheard name: 1 (week before: 0); fixed" in repair.week()


def test_a_morning_that_reached_nobody_is_asked_again_the_next(log, convos, now, told):
    repair = make(log, Model(wrong()), now, told)
    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"))
    later(now, 3600)
    repair.tick()
    repair._tell = lambda text, rows: []
    now[0] = MORNING
    repair.tick()
    assert log.store.row("SELECT asked FROM causes")["asked"] is None
    repair._tell = told
    now[0] = MORNING + 86400
    repair.tick()
    assert "Said it was off" in told.sent[0][0] and log.store.row("SELECT asked FROM causes")["asked"]


def test_what_isnt_the_code_s_is_asked_about_once_it_happens_twice_in_a_week(log, convos, now, told):
    outage = {"cause_key": "boiler-unreachable", "not_code": True, "happened": "Couldn't reach the boiler"}
    repair = make(log, Model(wrong(**outage), wrong(**outage)), now, told)
    chat(convos, ("Sam", "Boiler on"), ("TARS", "I couldn't reach it."), ("Sam", "No, try again"))
    later(now, 3600)
    repair.tick()
    now[0] = MORNING
    repair.tick()
    assert not told.sent
    chat(convos, ("Sam", "Boiler on"), ("TARS", "I couldn't reach it."), ("Sam", "No, try again"), at=now[0])
    now[0] += QUIET_S + 60
    repair.tick()
    now[0] = MORNING + 86400 - 3600 * 2
    repair.tick()
    now[0] = MORNING + 86400
    repair.tick()
    [(text, rows), _] = told.sent  # twice in a week: asked, and Sunday's summary
    assert "Couldn't reach the boiler" in text and rows


def test_a_maintainers_tap_answers_the_cause_and_do_it_hands_it_to_the_fixer(log, convos, now, told):
    repair = three_causes(log, convos, now, told)
    now[0] = MORNING
    repair.tick()

    class Bot:
        def __init__(self):
            self.dropped, self.answered, self.said = [], [], []

        def answer_tap(self, tap_id):
            self.answered.append(tap_id)

        def drop_buttons(self, chat, message_id):
            self.dropped.append((chat, message_id))

        def send(self, chat, text):
            self.said.append((chat, text))

    bot, handed = Bot(), []
    take = tap_listener(repair, {"Sam": 1}, bot, fix=lambda cause: handed.append(cause) or "On it.")
    [first_rows, second_rows] = [rows for _, rows in told.sent]
    fix, _ = (d for _, d in first_rows[0])
    _, leave = (d for _, d in second_rows[0])
    assert take({"callback_query": {"id": "a", "data": fix, "from": {"id": 2}, "message": {}}})  # not a maintainer
    assert log.store.rows("SELECT * FROM causes WHERE verdict IS NOT NULL") == [] and not handed
    assert take({"callback_query": {"id": "b", "data": fix, "from": {"id": 1}, "message": {"message_id": 7}}})
    [cause] = handed
    assert cause["key"] == "home-assistant-timeout" and cause["verdict"] == FIX and cause["verdict_by"] == "Sam"
    assert bot.dropped == [(1, 7)] and bot.said == [(1, "On it.")]
    assert take({"callback_query": {"id": "c", "data": leave, "from": {"id": 1}, "message": {"message_id": 8}}})
    assert "won't ask about it again" in bot.said[-1][1] and len(handed) == 1
    marked = log.store.rows("SELECT cause_key, verdict FROM mistakes WHERE verdict IS NOT NULL ORDER BY id")
    assert {(m["cause_key"], m["verdict"]) for m in marked} == {
        ("home-assistant-timeout", FIX),
        ("stt-misheard-name", FINE),
    }
    assert not take({"callback_query": {"id": "d", "data": "wish:3"}})  # someone else's button
    without = tap_listener(repair, {"Sam": 1}, bot)
    take = without({"callback_query": {"id": "e", "data": fix, "from": {"id": 1}, "message": {"message_id": 7}}})
    assert "isn't switched on" in bot.said[-1][1]


def test_the_fixer_is_handed_the_cause_s_conversations_with_the_log(log, convos, now, told):
    lines = ["20:00:01 (home: couldn't reach Home Assistant: ReadTimeout)", "20:00:02 Robin (Telegram): hello"]
    repair = make(log, Model(wrong(), wrong()), now, told, lines)
    for at in (EVENING, EVENING + 60):
        chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=at)
    later(now, 3600)
    repair.tick()
    brief, files = repair.brief("home-assistant-timeout")
    assert brief.startswith("The problem: Home assistant timeout.") and "Said it was off" in brief
    assert sorted(files) == ["conversation-1.txt", "conversation-2.txt"]
    assert "ReadTimeout" in files["conversation-1.txt"] and "Robin (Telegram)" not in files["conversation-1.txt"]
    assert "Sam: No, they're on" in files["conversation-2.txt"]


def test_the_journal_reads_the_span_and_drops_the_prefix(monkeypatch):
    monkeypatch.setattr("voice_assistant.repair.shutil.which", lambda name: "/usr/bin/journalctl")
    calls = []

    class Done:
        stdout = "Dec 11 20:00:01 homepi uv[123]: (home: couldn't reach it)\n-- No entries --\n"

    def run(args, **kwargs):
        calls.append(args)
        return Done()

    read = journal(["voice-assistant", "voice-assistant-telegram"], run)
    assert read(1000.0, 2000.5) == ["20:00:01 (home: couldn't reach it)"]
    assert calls[0][calls[0].index("--since") + 1] == "@1000" and "voice-assistant-telegram" in calls[0]
    monkeypatch.setattr("voice_assistant.repair.shutil.which", lambda name: None)
    assert read(1000.0, 2000.5) == []  # no system log here


def test_an_answer_with_a_turn_it_wasn_t_shown_or_no_happened_is_handled(log, convos, now, told):
    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"))
    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=EVENING + 60)
    repair = make(log, Model(wrong(turn=[3]), wrong(happened="")), now, told)
    later(now, QUIET_S + 600)
    repair.tick()
    [m] = log.store.rows("SELECT * FROM mistakes")
    assert m["turn_id"] is None  # not a turn it was shown


def test_the_morning_look_groups_one_cause_keyed_twice_writes_it_up_and_leaves_out_what_was_fixed(
    log, convos, now, told
):
    model = Model(
        wrong(cause_key="purifier-offline", happened="Couldn't reach the purifier", not_code=True),
        wrong(cause_key="network-outage", happened="Couldn't reach the purifier again", not_code=True),
        wrong(cause_key="panel-dns", happened="The panel never showed the photo"),
        wrong(cause_key="drawing-text-only", happened="Drew from words, not the photo"),
        wrong(cause_key="false-wake", happened="Woke on the TV", severity="other"),
        wrong(cause_key="slow-timer", happened="Took 9 s to set a timer", severity="slow"),
    )
    repair = make(log, model, now, told)
    for i in range(6):
        chat(convos, ("Sam", "Do it"), ("TARS", "Done."), ("Sam", "No, it isn't"), at=EVENING + 60 * i)
    later(now, 3600)
    repair.tick()
    repair.tick()  # five a tick
    ids = [m["id"] for m in log.store.rows("SELECT id FROM mistakes ORDER BY id")]
    log.store.write("INSERT INTO causes (key, title, asked, verdict) VALUES ('tv-wakes', 'False wakes', 1, 'fine')")
    merged = {"commit": "abc1234", "at": EVENING + 1800, "text": "Panel: draw from a photo (#9)\nThe body."}
    before = {"commit": "def5678", "at": EVENING - 60, "text": "Timers: faster (#8)"}  # merged before: fixes nothing

    def group(ids, fixed_by="", cause_key="", title="", message=""):
        return {"ids": ids, "fixed_by": fixed_by, "cause_key": cause_key, "title": title, "message": message}

    tidy = Model({
        "groups": [
            group(ids[:2], title="Purifier offline", message="The purifier dropped off twice."),
            group(ids[2:4], "abc1234"),
            group([ids[5]], "def5678", title="Slow timers", message="Setting a timer took 9 s. I'd keep it short."),
            group([ids[4], 999], "nope", cause_key="tv-wakes"),
        ]
    })  # fmt: skip
    asked = []

    def changes(since):
        asked.append(since)
        return [merged, before]

    repair = make(log, model, now, told, tidy=tidy, changes=changes)
    repair.readers = ["Sam"]
    now[0] = MORNING
    repair.tick()
    assert asked == [EVENING]  # since the oldest went wrong
    text = tidy.asked[0]
    assert "abc1234" in text and "Couldn't reach the purifier again" in text and "You're writing to Sam" in text
    assert "- tv-wakes: False wakes (they said leave it)" in text and "with Sam" in text
    [(slow, slow_rows), (outage, _)] = told.sent  # the wake was answered, the photo fixed; slow is worse
    assert slow == "Setting a timer took 9 s. I'd keep it short." and slow_rows
    assert outage == "The purifier dropped off twice."  # not the code's, but twice in a week
    rows = {m["id"]: m for m in log.store.rows("SELECT * FROM mistakes")}
    assert rows[ids[0]]["cause_key"] == rows[ids[1]]["cause_key"] == "network-outage"  # one tap marks both
    assert rows[ids[4]]["cause_key"] == "tv-wakes"  # the known cause it is
    assert {rows[i]["verdict"] for i in ids[2:4]} == {FIXED} and rows[ids[2]]["verdict_by"] == "abc1234"
    assert rows[ids[5]]["verdict"] is None and all(rows[i]["told"] for i in ids)
    titles = {c["key"]: c["title"] for c in log.store.rows("SELECT key, title FROM causes")}
    assert titles["network-outage"] == "Purifier offline" and titles["slow-timer"] == "Slow timers"


def test_a_morning_with_everything_fixed_since_sends_nothing_and_a_failed_look_groups_by_key(log, convos, now, told):
    repair = make(log, Model(wrong(), wrong()), now, told)
    for at in (EVENING, EVENING + 60):
        chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=at)
    later(now, 3600)
    repair.tick()
    ids = [m["id"] for m in log.store.rows("SELECT id FROM mistakes ORDER BY id")]
    change = {"commit": "abc1234", "at": EVENING + 600, "text": "Lights: check the state (#9)"}
    fixed = {"ids": ids, "fixed_by": "abc1234", "cause_key": "", "title": "", "message": ""}
    repair = make(log, Model(), now, told, tidy=Model({"groups": [fixed]}), changes=lambda s: [change])
    now[0] = MORNING
    repair.tick()
    assert not told.sent

    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=MORNING)
    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=MORNING + 60)
    other = {"cause_key": "lights-unchecked"}
    repair = make(log, Model(wrong(**other), wrong(**other)), now, told, tidy=Model(RuntimeError("down")))
    now[0] = MORNING + 3600
    repair.tick()
    now[0] = MORNING + 86400
    repair.tick()
    [(text, rows), (week, _)] = told.sent
    assert "(2 times, the last" in text and "\nWhy: Home Assistant timed out" in text and rows
    assert "Lights unchecked: 2" in week


def test_the_model_sees_open_causes_and_one_conversation_keeps_a_cause_once(log, convos, now, told):
    model = Model(wrong(), wrong())
    repair = make(log, model, now, told)
    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"))
    later(now)
    repair.tick()
    convos.add_person_turn(1, "No, still on", speaker="Sam", ts=now[0])
    later(now, 2 * QUIET_S + 600)
    repair.tick()
    assert "home-assistant-timeout: Home Assistant timed out" in model.asked[-1]
    assert len(log.store.rows("SELECT id FROM mistakes")) == 1


def test_git_changes_reads_commits_since():
    class Done:
        stdout = "abc1234\x1f1700000000\x1fLights: check (#9)\n\nIt now  checks\nthe state.\n\x1e\ngarbage\x1e"

    calls = []
    changes = git_changes("/repo", run=lambda args, **kw: calls.append(args) or Done())
    found = changes(1699990000.5)
    if not found:  # no git here
        return
    assert found == [{"commit": "abc1234", "at": 1700000000.0, "text": "Lights: check (#9)\nIt now checks the state."}]
    assert "--since=@1699990000" in calls[0] and calls[0][:3] == ["git", "-C", "/repo"]
