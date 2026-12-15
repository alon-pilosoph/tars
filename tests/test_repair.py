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


def test_each_morning_one_report_a_line_a_cause_and_none_on_a_good_day(log, convos, now, told):
    model = Model(wrong(), wrong(), wrong(cause_key="stt-misheard-name", happened="Heard Dana as Donna"))
    repair = make(log, model, now, told)
    for at in (EVENING, EVENING + 60, EVENING + 120):
        chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=at)
    log.store.write(
        "INSERT INTO events (ts, kind) VALUES (?, ?)", (EVENING + 10, NEAR_MISS)
    )  # a "hey TARS" missed, said again 4 s later
    log.store.write("INSERT INTO events (ts, kind, outcome) VALUES (?, ?, ?)", (EVENING + 14, WAKE, ANSWER))
    log.store.write("INSERT INTO events (ts, kind) VALUES (?, ?)", (EVENING + 500, NEAR_MISS))  # a lone one
    log.store.write("INSERT INTO events (ts, kind) VALUES (?, ?)", (EVENING + 12, NEAR_MISS))  # the same one, again
    later(now, 3600)
    repair.tick()
    assert not told.sent  # not morning yet
    now[0] = MORNING
    repair.tick()
    [(first, first_rows), (last, last_rows)] = told.sent  # a message a cause, each with its own buttons
    assert first.startswith("2 things to look at") and "Heard Dana as Donna" in first
    assert "(2 times)" in last and "Probably missed 1" in last and "to look at" not in last
    for rows in (first_rows, last_rows):
        assert [[label for label, _ in row] for row in rows] == [["Worth fixing", "Not a problem"]]
    noticed = datetime.fromtimestamp(EVENING + 3600).astimezone().strftime("%a %H:%M")
    assert noticed not in first  # when it went wrong, not when it was noticed
    when = datetime.fromtimestamp(EVENING + 121).astimezone().strftime("%a %H:%M")
    assert f"Conversation 3, {when}" in first
    repair.tick()
    assert len(told.sent) == 2  # once a day
    now[0] = MORNING + 86400
    repair.tick()
    assert len(told.sent) == 2  # nothing new: nothing sent


def test_a_maintainers_tap_marks_the_cause_and_takes_that_line_s_buttons_away(log, convos, now, told):
    repair = make(log, Model(wrong(), wrong(), wrong(cause_key="slow-weather")), now, told)
    for at in (EVENING, EVENING + 60, EVENING + 120):
        chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=at)
    later(now)
    repair.tick()
    now[0] = MORNING
    repair.tick()
    rows = [row for _, rows in told.sent for row in rows]

    class Bot:
        def __init__(self):
            self.rows, self.answered = None, []

        def answer_tap(self, tap_id):
            self.answered.append(tap_id)

        def set_rows(self, chat, message_id, rows):
            self.rows = (chat, message_id, rows)

    bot = Bot()
    take = tap_listener(repair, {"Sam": 1}, bot)
    markup = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}
    fine = next(d for row in rows for t, d in row if d.startswith(f"{TAP}{FINE}"))
    assert take({"callback_query": {"id": "a", "data": fine, "from": {"id": 2}, "message": {}}})  # not a maintainer
    assert log.store.rows("SELECT * FROM mistakes WHERE verdict IS NOT NULL") == []
    tap = {"id": "b", "data": fine, "from": {"id": 1}, "message": {"message_id": 7, "reply_markup": markup}}
    assert take({"callback_query": tap})
    marked = log.store.rows("SELECT cause_key, verdict, verdict_by FROM mistakes WHERE verdict IS NOT NULL")
    assert {(m["cause_key"], m["verdict"], m["verdict_by"]) for m in marked} == {("slow-weather", FINE, "Sam")}
    chat_id, message_id, left = bot.rows
    assert (
        (chat_id, message_id) == (1, 7)
        and len(left) == 1
        and all(":" + fine.split(":")[-1] not in d for _, d in left[0])
    )
    assert not take({"callback_query": {"id": "c", "data": "wish:3"}})  # someone else's button
    fix = left[0][0][1]
    assert fix.startswith(f"{TAP}{FIX}") and repair.answer(fix, "Sam") == FIX


def test_what_was_not_a_problem_is_shown_to_the_model_next_time(log, convos, now, told):
    model = Model(wrong(cause_key="slow-weather", happened="Took 6 s on the weather"))
    repair = make(log, model, now, told)
    chat(convos, ("Sam", "Weather?"), ("TARS", "Sunny."), ("Sam", "No, tomorrow's"))
    later(now)
    repair.tick()
    [m] = log.store.rows("SELECT id FROM mistakes")
    repair.answer(f"{TAP}{FINE}:{m['id']}", "Sam")
    chat(convos, ("Sam", "Weather?"), ("TARS", "Sunny."), ("Sam", "No, tomorrow's"), at=now[0])
    later(now, 2 * QUIET_S + 600)
    repair.tick()
    assert "Took 6 s on the weather" in model.asked[-1]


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


def test_the_morning_tidy_up_merges_one_cause_keyed_twice_and_leaves_out_what_was_fixed_since(log, convos, now, told):
    model = Model(
        wrong(cause_key="purifier-offline", happened="Couldn't reach the purifier", not_code=True),
        wrong(cause_key="network-outage", happened="Couldn't reach the purifier again", not_code=True),
        wrong(cause_key="panel-dns", happened="The panel never showed the photo"),
        wrong(cause_key="drawing-text-only", happened="Drew from words, not the photo"),
        wrong(cause_key="false-wake", happened="Woke on the TV"),
        wrong(cause_key="slow-timer", happened="Took 9 s to set a timer"),
    )
    repair = make(log, model, now, told)
    for i in range(6):
        chat(convos, ("Sam", "Do it"), ("TARS", "Done."), ("Sam", "No, it isn't"), at=EVENING + 60 * i)
    later(now, 3600)
    repair.tick()
    repair.tick()  # five a tick
    ids = [m["id"] for m in log.store.rows("SELECT id FROM mistakes ORDER BY id")]
    merged = {"commit": "abc1234", "at": EVENING + 1800, "text": "Panel: draw from a photo (#9)\nThe body."}
    before = {"commit": "def5678", "at": EVENING - 60, "text": "Timers: faster (#8)"}  # merged before: fixes nothing
    tidy = Model({
        "groups": [
            {"ids": ids[:2], "fixed_by": ""},
            {"ids": ids[2:4], "fixed_by": "abc1234"},
            {"ids": [ids[5]], "fixed_by": "def5678"},
            {"ids": [ids[4], 999], "fixed_by": "nope"},
        ]
    })  # fmt: skip
    asked = []

    def changes(since):
        asked.append(since)
        return [merged, before]

    repair = make(log, model, now, told, tidy=tidy, changes=changes)
    now[0] = MORNING
    repair.tick()
    assert asked == [EVENING]  # since the oldest went wrong
    assert "abc1234" in tidy.asked[0] and "Couldn't reach the purifier again" in tidy.asked[0]
    [(slow, slow_rows), (wake, _)] = told.sent
    assert slow.startswith("2 things to look at") and "Took 9 s" in slow and slow_rows
    assert "Woke on the TV" in wake and "photo" not in slow + wake.split("Already fixed since")[0]
    assert "Not the code's to fix:\n- Couldn't reach the purifier again (2 times)" in wake
    assert "Already fixed since:\n- Drew from words, not the photo (2 times): Panel: draw from a photo (#9)" in wake
    rows = {m["id"]: m for m in log.store.rows("SELECT * FROM mistakes")}
    assert rows[ids[0]]["cause_key"] == rows[ids[1]]["cause_key"] == "network-outage"  # one tap marks both
    assert {rows[i]["verdict"] for i in ids[2:4]} == {FIXED} and rows[ids[2]]["verdict_by"] == "abc1234"
    assert rows[ids[5]]["verdict"] is None and all(rows[i]["told"] for i in ids)


def test_a_report_with_everything_fixed_since_sends_nothing_and_a_failed_tidy_up_groups_by_key(log, convos, now, told):
    repair = make(log, Model(wrong(), wrong()), now, told)
    for at in (EVENING, EVENING + 60):
        chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=at)
    later(now, 3600)
    repair.tick()
    ids = [m["id"] for m in log.store.rows("SELECT id FROM mistakes ORDER BY id")]
    change = {"commit": "abc1234", "at": EVENING + 600, "text": "Lights: check the state (#9)"}
    repair = make(
        log,
        Model(),
        now,
        told,
        tidy=Model({"groups": [{"ids": ids, "fixed_by": "abc1234"}]}),
        changes=lambda s: [change],
    )
    now[0] = MORNING
    repair.tick()
    assert not told.sent

    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=MORNING)
    chat(convos, ("Sam", "Lights off"), ("TARS", "Done."), ("Sam", "No, they're on"), at=MORNING + 60)
    repair = make(log, Model(wrong(), wrong()), now, told, tidy=Model(RuntimeError("down")), changes=lambda s: [])
    now[0] = MORNING + 3600
    repair.tick()
    now[0] = MORNING + 86400
    repair.tick()
    [(text, rows)] = told.sent
    assert "(2 times)" in text and rows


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
