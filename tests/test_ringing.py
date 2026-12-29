"""The calls TARS makes (ringing.py, and phone.py's side of them): who's called, what's said, and what becomes of a
reminder nobody took."""

import json
import re
import threading
import time
import types

import httpx
import pytest
from fastapi.testclient import TestClient

from voice_assistant import llm, phone, ringing
from voice_assistant.llm import REMIND_TOOLS, reminding
from voice_assistant.phone import Gate, Settings, make_app, signature
from voice_assistant.reminders import (
    ACKNOWLEDGED,
    CALL,
    SCHEDULED,
    TELEGRAM,
    VOICE,
    WAITING,
    NewReminder,
    Reminders,
    ReminderTools,
    call_line,
)
from voice_assistant.ringing import Caller, Ringing, got_it

NOW = time.time()
THEIRS, OURS = "+15550100", "+15550111"
ENV = {
    "TARS_PHONE_URL": "https://tars.example",
    "TARS_PHONE_ALLOWED": f"{THEIRS},+15550122",
    "TARS_PHONE_PIN": "2468",
    "TARS_PHONE_PERSON": "Robin",
    "TWILIO_AUTH_TOKEN": "secret",
}
LINE = phone.wav(b"\0\0" * 800, 8000)  # 0.1 s
CALLS = {"TWILIO_ACCOUNT_SID": "AC1", "TARS_PHONE_NUMBER": OURS}


def until(check, wait_s=5.0):
    deadline = time.monotonic() + wait_s
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


@pytest.fixture
def reminders(log):
    return Reminders(log.store)


def wake_up(reminders, due=NOW - 1, **kw):
    new = NewReminder(**{"kind": "reminder", "text": "time to wake up", "for_name": "Robin", "due": due, **kw})
    return reminders.add(new, VOICE, now=min(NOW, due), channel=CALL)


class FakeRinging:
    def __init__(self, *reached):
        self.reached, self.said, self.rang, self.busy = list(reached), [], [], False

    def ring(self, to, text, line):
        self.said.append((text, line))
        self.rang.append(to)
        result = self.reached.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def caller(reminders, rings, tmp_path, now, chat=True, voice=lambda text: b"wav", people=None, told=None):
    def tell(person, text):
        told.append((person, text))

    people, kept = people or {"Robin": THEIRS}, tmp_path / "phone" / "calls.json"
    return Caller(reminders, rings, people, voice, ["Robin"] * chat, tell, kept, clock=lambda: now[0])


# Asking for a call


def test_a_call_can_be_asked_for_only_for_the_one_tars_can_call(reminders):
    args = {"kind": "reminder", "text": "time to wake up", "for": "robin", "in_minutes": 5, "call": True}
    tools = ReminderTools(reminders, calls=["Robin"])
    change, said = tools.call("remind", args, now=NOW)
    assert change.call and "calls their phone" in said
    tools.apply(change, "Robin", via=TELEGRAM, channel=TELEGRAM)
    (r,) = reminders.active()
    assert r["channel"] == CALL and r["max_tries"] == 2 and "call them on the phone" in tools.note(NOW)
    for who in ("Sam", None):
        change, said = tools.call("remind", {**args, "for": who}, now=NOW)
        assert change is None and "only call Robin" in said
    change, said = tools.call("remind", {**args, "in_minutes": None, "when_back": True}, now=NOW)
    assert change is None and "needs a time" in said
    assert "can't call anyone" in ReminderTools(reminders).call("remind", args, now=NOW)[1]
    aloud, _ = tools.call("remind", {**args, "call": False}, now=NOW)
    assert aloud and not aloud.call  # the same one said aloud as well is another


def test_the_model_is_offered_a_call_only_when_tars_can_make_one(reminders):
    def remind(calls):
        (tool,) = [t for t in reminding(ReminderTools(reminders, calls=calls), REMIND_TOOLS).tools
                   if t.name == "remind"]  # fmt: skip
        return tool.spec["parameters"]

    assert "call" in remind(["Robin"])["required"] and "Robin" in remind(["Robin"])["properties"]["call"]["description"]
    assert "call" not in remind([])["properties"] and "call" not in REMIND_TOOLS[0]["parameters"]["properties"]


def test_a_call_with_no_reason_given_says_they_asked(reminders):
    args = {"kind": "reminder", "text": None, "for": "Robin", "in_minutes": 0, "call": True}
    tools = ReminderTools(reminders, calls=["Robin"])
    change, _ = tools.call("remind", args, now=NOW)
    tools.apply(change, "Robin")
    assert call_line(reminders.active()[0]) == "Hi Robin, it's TARS. You asked me to call."
    assert "needs something to say" in tools.call("remind", {**args, "call": False}, now=NOW)[1]


@pytest.mark.parametrize(
    "kw, said",
    [
        ({"text": "The oven is on.", "from_name": "robin"}, "The oven is on."),
        (
            {"kind": "message", "text": "dinner's ready", "from_name": "sam"},
            "Sam asked me to tell you: dinner's ready.",
        ),
        ({"kind": "timer", "text": "pasta", "from_name": "robin"}, "Your pasta timer is done."),
    ],
)
def test_what_is_said_as_they_pick_up(kw, said):
    r = {"kind": "reminder", "for_name": "robin", **kw}
    assert call_line(r) == f"Hi Robin, it's TARS. {said}"


def test_cancelled_and_set_again_in_one_reply_it_is_set(reminders):
    args = {"kind": "reminder", "text": "The oven is on.", "for": "Robin", "in_minutes": 0, "call": True}
    tools = ReminderTools(reminders, calls=["Robin"])
    change, _ = tools.call("remind", args, now=NOW)
    tools.apply(change, "Robin")
    cancel, _ = tools.call("cancel_reminder", {"id": reminders.active()[0]["id"]}, now=NOW + 20)
    again, said = tools.call("remind", args, now=NOW + 20, pending=[cancel])
    assert again is not None and said.startswith("set for")
    assert tools.call("remind", args, now=NOW + 20, pending=[cancel, again])[0] is None  # but not twice


# Making them


def test_one_they_took_is_acknowledged_and_can_be_put_off(reminders, tmp_path):
    i, rings = wake_up(reminders), FakeRinging(True)
    caller(reminders, rings, tmp_path, [NOW]).step()
    r = reminders.get(i)
    assert (r["status"], r["acked_by"], r["acked_via"]) == (ACKNOWLEDGED, "Robin", CALL)
    assert rings.said == [("Hi Robin, it's TARS. Time to wake up. Say got it, or your PIN to talk.", b"wav")]
    assert "you called Robin on the phone" in ReminderTools(reminders).note(NOW)
    assert reminders.snooze(i, 10, now=NOW) and reminders.get(i)["status"] == SCHEDULED


@pytest.mark.parametrize("chat, where", [(True, TELEGRAM), (False, VOICE)])
def test_one_nobody_took_is_tried_once_more_then_goes_elsewhere(reminders, tmp_path, chat, where):
    i, rings, now = wake_up(reminders), FakeRinging(False, RuntimeError("Twilio refused")), [NOW]
    calls = caller(reminders, rings, tmp_path, now, chat)
    calls.step()
    calls.step()  # not again at once
    assert len(rings.said) == 1 and reminders.get(i)["status"] == WAITING
    now[0] += 121
    calls.step()
    r = reminders.get(i)
    assert len(rings.said) == 2 and (r["channel"], r["status"], r["tries"]) == (where, SCHEDULED, 0)
    assert [d["id"] for d in reminders.due(now[0], channel=where)] == [i]


def test_when_it_doesnt_ring(reminders, tmp_path):
    rings, now = FakeRinging(), [NOW]
    calls = caller(reminders, rings, tmp_path, now)
    i = wake_up(reminders)
    rings.busy = True
    calls.step()
    assert reminders.get(i)["channel"] == CALL  # waits for the call going on
    rings.busy = False
    now[0] += ringing.TOO_LATE_S + 1
    calls.step()
    assert reminders.get(i)["channel"] == TELEGRAM
    i, other = wake_up(reminders, due=now[0], text="lunch"), wake_up(reminders, due=now[0], for_name="Sam")
    calls._kept.parent.mkdir(exist_ok=True)
    calls._kept.write_text(json.dumps([now[0] - 60] * ringing.MAX_A_DAY))
    calls.step()
    assert reminders.get(i)["channel"] == TELEGRAM and reminders.get(other)["channel"] == VOICE
    assert rings.said == []


def test_stopped_halfway_it_isnt_rung_for_ever(reminders, tmp_path):
    i = wake_up(reminders)
    reminders.said(i, NOW)
    reminders.said(i, NOW)  # both tries were made, and the service stopped before what came of them was kept
    caller(reminders, FakeRinging(), tmp_path, [NOW + 200]).step()
    assert reminders.get(i)["channel"] == TELEGRAM


def test_without_tars_voice_it_still_calls(reminders, tmp_path):
    def broken(text):
        raise OSError("no voice")

    wake_up(reminders)
    rings = FakeRinging(True)
    caller(reminders, rings, tmp_path, [NOW], voice=broken).step()
    assert rings.said[0][1] is None


def test_what_got_it_is():
    for said in ("Got it.", "Okay, thanks.", "Yep, I'm up!", "OK", "All right, got it, thank you"):
        assert got_it(said), said
    for said in ("Hello?", "Yeah?", "What's up?", "Thank you.", "Say got it, or your PIN to talk.", "",
                 "You've reached Robin, leave a message", "Two four six eight"):  # fmt: skip
        assert not got_it(said), said


# Twilio's side


def test_the_settings_for_making_calls(monkeypatch):
    assert Settings.read(ENV).dialer is None
    d = Settings.read(ENV | CALLS | {"TWILIO_API_HOST": "api.dublin.ie1.twilio.com"}).dialer
    assert (d.number, d.answered) == (OURS, "https://tars.example/answered") and "secret" not in repr(d)
    for host in ("evil.example", "api.twilio.com.evil.example", "evil.example/api.twilio.com"):
        with pytest.raises(SystemExit):
            Settings.read(ENV | CALLS | {"TWILIO_API_HOST": host})
    asked = []

    def post(url, data, auth, timeout):
        asked.append((url, data, auth))
        return httpx.Response(201 if len(asked) == 1 else 400, json={"code": 21215, "message": "not enabled"})

    monkeypatch.setattr(ringing.httpx, "post", post)
    d(THEIRS)
    url, data, auth = asked[0]
    assert url == "https://api.dublin.ie1.twilio.com/2010-04-01/Accounts/AC1/Calls.json" and auth == ("AC1", "secret")
    assert (data["From"], data["To"], data["Url"]) == (OURS, THEIRS, d.answered)
    with pytest.raises(RuntimeError, match="21215: not enabled"):
        d(THEIRS)


class Heard:
    event = None

    def __call__(self, event):
        self.event = event
        return self

    def feed(self, pcm):
        pass

    def close(self):
        pass

    def says(self, text):
        self.event("EndOfTurn", text, 0.9)


class Line:
    """A call TARS makes, with a pretend Twilio: placed at once, and answered by pick_up()."""

    def __init__(self, monkeypatch, env=ENV | CALLS, to=THEIRS):
        self.to = to
        self.joined, self.told, self.result, self.lets_in = threading.Event(), [], [], []

        def link(call, url, ticket, over):
            ticket()
            self.joined.set()
            over.wait(5)

        monkeypatch.setattr(phone, "link_to_brain", link)
        monkeypatch.setattr(phone, "REPLY_S", 0.4)
        self.settings = Settings.read(env)
        self.ears, self.gate, self.placed = Heard(), Gate("2468"), threading.Event()
        dialer = type("D", (), {"__call__": lambda _, to, lasts_s: self.placed.set()})()
        self.ringing = Ringing(dialer)

        def ticket(who):
            self.lets_in.append(who)
            return "t"

        app = make_app(self.settings, "ws://127.0.0.1:1", ticket, self.gate, {}, self.told.append, None, self.ears,
                       self.ringing)  # fmt: skip
        self.web = TestClient(app)

    def call(self, line=LINE):
        def ring():
            self.result.append(self.ringing.ring(self.to, "Time to <wake> up.", line))

        threading.Thread(target=ring, daemon=True).start()
        assert self.placed.wait(2)

    def post(self, to=None, signed=True, sid="CA9"):
        fields = {"From": OURS, "To": to or self.to, "CallSid": sid}
        sig = signature("secret", self.settings.url + "/answered", list(fields.items())) if signed else "no"
        return self.web.post("/answered", data=fields, headers={"X-Twilio-Signature": sig}).text

    def pick_up(self):
        said = self.post()
        token = re.search(r'value="([^"]+)"', said)[1]
        ws = self.web.websocket_connect("/audio").__enter__()
        ws.send_text(json.dumps({"event": "start", "start": {"streamSid": "MZ", "callSid": "CA9",
                                                             "customParameters": {"token": token}}}))  # fmt: skip
        until(lambda: self.ears.event)
        return ws

    def came_of_it(self):
        until(lambda: self.result)
        return self.result[0]


@pytest.fixture
def call_out(monkeypatch):
    return Line(monkeypatch)


def test_only_the_call_being_made_is_answered_for_and_once(call_out):
    assert "<Hangup/>" in call_out.post()  # none is being made
    call_out.call(line=None)
    assert "<Hangup/>" in call_out.post(signed=False) and "<Hangup/>" in call_out.post(to="+15550199")
    assert "<Say>Time to &lt;wake&gt; up.</Say><Connect>" in call_out.post()  # Twilio's voice, without TARS's
    assert "<Hangup/>" in call_out.post(sid="CA10")


def test_got_it_ends_it_and_tars_never_joins(call_out):
    call_out.call()
    ws = call_out.pick_up()
    events = [json.loads(ws.receive_text())["event"] for _ in range(7)]
    assert events == ["clear", *["media"] * 5, "mark"]
    call_out.ears.says("Hello?")
    call_out.ears.says("Got it, thanks.")
    assert call_out.came_of_it() is True and not call_out.joined.is_set()


def test_the_pin_lets_them_talk(call_out):
    call_out.call()
    ws = call_out.pick_up()
    call_out.ears.says("Two four six eight.")
    assert call_out.joined.wait(2) and call_out.came_of_it() is True and call_out.ringing.busy
    ws.send_text(json.dumps({"event": "stop"}))
    until(lambda: not call_out.ringing.busy)


def test_hanging_up_counts_only_once_it_was_heard(call_out):
    call_out.call()
    ws = call_out.pick_up()
    ws.send_text(json.dumps({"event": "stop"}))
    assert call_out.came_of_it() is False
    call_out.placed.clear()
    call_out.result.clear()
    call_out.call()
    until(lambda: not call_out.ringing.busy)
    ws = call_out.pick_up()
    ws.send_text(json.dumps({"event": "mark", "mark": {"name": "why"}}))
    ws.send_text(json.dumps({"event": "stop"}))
    assert call_out.came_of_it() is True


def test_a_voicemail_isnt_them_and_the_number_it_reads_out_isnt_a_pin(call_out):
    call_out.call()
    ws = call_out.pick_up()
    call_out.ears.says("You've reached the voicemail of five five five one, please leave a message.")
    ws.send_text(json.dumps({"event": "mark", "mark": {"name": "why"}}))
    assert call_out.came_of_it() is False and call_out.gate.wrong == 0 and call_out.told == []


def test_a_wrong_pin_is_counted_and_told(call_out):
    call_out.call()
    ws = call_out.pick_up()
    call_out.ears.says("one two three four")
    until(lambda: call_out.told)
    assert call_out.gate.wrong == 1 and not call_out.joined.is_set()
    # The wrong PIN cut the line short: its mark comes back all the same, and hanging up isn't having heard it.
    until(lambda: json.loads(ws.receive_text())["event"] == "mark")
    until(lambda: json.loads(ws.receive_text())["event"] == "clear")
    ws.send_text(json.dumps({"event": "mark", "mark": {"name": "why"}}))
    ws.send_text(json.dumps({"event": "stop"}))
    assert call_out.came_of_it() is False


# Someone else

SAMS = "+15550133"
WITH_SAM = ENV | CALLS | {"TARS_PHONE_OTHERS": f"Sam={SAMS}"}


def message(reminders, for_name="Sam", from_name="Robin", text="They're running late."):
    new = NewReminder("message", text, for_name, from_name, due=NOW - 1)
    return reminders.add(new, VOICE, now=NOW - 1, channel=CALL)


def test_the_settings_for_others():
    s = Settings.read(WITH_SAM)
    assert s.called == {"Robin": THEIRS, "Sam": SAMS} and SAMS in s.allowed
    assert (s.who(SAMS), s.who(THEIRS)) == ("Sam", "Robin")
    for wrong in ("Sam", "Sam=0501234567", f"Robin={SAMS}", f"Sam={THEIRS}", f"Sam={SAMS}, sam=+15550144"):
        with pytest.raises(SystemExit):
            Settings.read(ENV | CALLS | {"TARS_PHONE_OTHERS": wrong})
    with pytest.raises(SystemExit):
        Settings.read(WITH_SAM | {"TARS_PHONE_PERSON": ""})


def test_someone_else_can_be_called_with_a_message(reminders):
    tools = ReminderTools(reminders, calls=["Robin", "Sam"])
    args = {"kind": "message", "text": "They're running late.", "for": "sam", "in_minutes": 0, "call": True}
    change, _ = tools.call("remind", args, now=NOW)
    tools.apply(change, "robin")
    (r,) = reminders.active()
    assert (r["for_name"], r["channel"]) == ("Sam", CALL)
    assert call_line(r) == "Hi Sam, it's TARS. Robin asked me to tell you: They're running late."
    assert "needs something to say" in tools.call("remind", {**args, "text": None}, now=NOW)[1]
    assert "only call Robin or Sam" in tools.call("remind", {**args, "for": "Kim"}, now=NOW)[1]
    (tool,) = [t for t in reminding(tools, REMIND_TOOLS).tools if t.name == "remind"]
    assert "Robin or Sam" in tool.spec["parameters"]["properties"]["call"]["description"]
    no_reason = {"kind": "reminder", "text": "you asked me to call", "for_name": "sam", "from_name": "robin"}
    assert call_line(no_reason) == "Hi Sam, it's TARS. Robin asked me to call you."


def test_whoever_had_them_called_is_told_how_it_went(reminders, tmp_path):
    people, told, now = {"Robin": THEIRS, "Sam": SAMS}, [], [NOW]
    rings = FakeRinging(True, False, False, True, True)
    calls = caller(reminders, rings, tmp_path, now, people=people, told=told)
    message(reminders)
    calls.step()
    assert rings.rang == [SAMS] and told == [("Robin", 'Sam got your message on the phone: "They\'re running late."')]
    i = message(reminders)
    calls.step()
    assert len(told) == 1  # tried again first
    now[0] += 121
    calls.step()
    assert "couldn't reach Sam" in told[1][1] and "aloud at home" in told[1][1]  # Sam has no chat
    assert reminders.get(i)["channel"] == VOICE
    message(reminders, from_name=None)  # nobody known to tell
    wake_up(reminders, from_name="robin")  # theirs
    calls.step()
    calls.step()
    assert len(rings.said) == 5 and len(told) == 2


def test_the_number_says_who_talks_to_tars(monkeypatch):
    line = Line(monkeypatch, WITH_SAM, SAMS)
    line.call()
    line.pick_up()
    line.ears.says("Two four six eight.")
    assert line.joined.wait(2) and line.lets_in == ["Sam"]


def test_the_model_is_told_whom_it_cant_call(reminders):
    chat = types.SimpleNamespace(
        _cfg=types.SimpleNamespace(web_search=True, send=True), _home=None, _reminders=ReminderTools(reminders)
    )
    assert llm.CANT_CALL in llm.OpenAIChat._cant(chat)
    chat._reminders = ReminderTools(reminders, calls=["Robin", "Sam"])
    cant = llm.OpenAIChat._cant(chat)
    assert llm.CANT_CALL not in cant and "call anyone on the phone but Robin or Sam" in cant
