"""Two people put through to each other on the phone (connecting.py, and phone.py's side of it)."""

import json
import re
import threading
import time
import types

import pytest
from fastapi.testclient import TestClient

from voice_assistant import connecting, control, phone
from voice_assistant.connecting import Connect, Connector, agreed
from voice_assistant.phone import Gate, Settings, make_app, signature
from voice_assistant.ringing import MAX_A_DAY, Ringing

ROBIN, SAM, OURS = "+15550100", "+15550133", "+15550111"
ENV = {
    "TARS_PHONE_URL": "https://tars.example",
    "TARS_PHONE_ALLOWED": ROBIN,
    "TARS_PHONE_PIN": "2468",
    "TARS_PHONE_PERSON": "Robin",
    "TARS_PHONE_OTHERS": f"Sam={SAM}",
    "TWILIO_AUTH_TOKEN": "secret",
    "TWILIO_ACCOUNT_SID": "AC1",
    "TARS_PHONE_NUMBER": OURS,
}
CALL = {ROBIN: "CArobin", SAM: "CAsam"}


def until(check, wait_s=5.0):
    deadline = time.monotonic() + wait_s
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


class Twilio:
    """What was asked of it: calls placed, and calls changed or hung up."""

    def __init__(self):
        self.rang, self.changed, self.hung_up, self.refuses = [], [], [], set()

    def __call__(self, to, lasts_s=0):
        self.rang.append(to)
        return CALL[to]

    def change(self, call, **fields):
        if call in self.refuses:
            raise RuntimeError("Twilio refused the call: 404, 20404: not in progress")
        self.changed.append((call, fields["Twiml"]))

    def hang_up(self, call):
        self.hung_up.append(call)


class Phones:
    """The phone's service with a pretend Twilio, and people picking up."""

    def __init__(self, monkeypatch, tmp_path):
        self.events, self.said, self.joined = [], [], threading.Event()

        def link(call, url, ticket, over):
            self.joined.set()
            over.wait(5)

        monkeypatch.setattr(phone, "link_to_brain", link)
        monkeypatch.setattr(phone, "REPLY_S", 0.4)
        monkeypatch.setattr(phone, "RINGBACK_S", 0.05)
        monkeypatch.setattr(phone, "JOIN_S", 1.0)
        self.settings, self.twilio, self.kept = Settings.read(ENV), Twilio(), tmp_path / "calls.json"

        def voice(text):
            self.said.append(text)
            return phone.wav(b"\0\0" * 160, 8000)

        self.ringing = Ringing(self.twilio)
        self.connector = Connector(self.twilio, self.ringing, self.settings.called, voice, self.kept)
        app = make_app(self.settings, "ws://127.0.0.1:1", lambda who: "t", Gate("2468"), {}, None, None, self.listen,
                       self.ringing, self.connector)  # fmt: skip
        self.web = TestClient(app)

    def listen(self, event):
        self.events.append(event)
        return types.SimpleNamespace(feed=lambda pcm: None, close=lambda: None)

    def says(self, text):
        self.events[-1]("EndOfTurn", text, 0.9)

    def _audio(self, path, fields):
        sig = signature("secret", self.settings.url + path, list(fields.items()))
        said = self.web.post(path, data=fields, headers={"X-Twilio-Signature": sig}).text
        if "<Connect>" not in said:
            return None
        token = re.search(r'value="([^"]+)"', said)[1]
        ws, heard = self.web.websocket_connect("/audio").__enter__(), len(self.events)
        begun = {"streamSid": "MZ", "callSid": fields["CallSid"], "customParameters": {"token": token}}
        ws.send_text(json.dumps({"event": "start", "start": begun}))
        until(lambda: len(self.events) > heard)
        return ws

    def picks_up(self, number):
        until(lambda: number in self.twilio.rang)
        return self._audio("/answered", {"From": OURS, "To": number, "CallSid": CALL[number]})

    def calls_tars(self, number):
        ws = self._audio("/voice", {"From": number, "To": OURS, "CallSid": CALL[number]})
        self.says("Two four six eight.")
        assert self.joined.wait(2)
        until(lambda: self.connector.live)
        return ws

    def done(self):
        until(lambda: not self.connector._going)


@pytest.fixture
def phones(monkeypatch, tmp_path):
    return Phones(monkeypatch, tmp_path)


def hangs_up(ws):
    ws.send_text(json.dumps({"event": "stop"}))


def test_what_agreeing_is():
    for said in ("Okay.", "Yes, please!", "Sure, put them through", "Yeah hi", "Of course, okay"):
        assert agreed(said), said
    for said in ("Hello?", "", "Okay who is this", "Sam's not here, leave a message, okay", "No"):
        assert not agreed(said), said


def test_both_are_asked_then_joined(phones):
    assert phones.connector.connect({"caller": "robin", "to": "Sam"}) == {"ok": True, "on_this_call": False}
    robin = phones.picks_up(ROBIN)
    assert phones.twilio.rang == [ROBIN]  # Sam's phone only once Robin has picked up
    phones.says("Okay.")
    phones.picks_up(SAM)
    assert phones.twilio.changed == []
    phones.says("Yes please.")
    until(lambda: len(phones.twilio.changed) == 2)
    (first, one), (second, two) = phones.twilio.changed
    assert (first, second) == (CALL[SAM], CALL[ROBIN]) and one == two and "<Conference" in one
    hangs_up(robin)
    phones.done()
    assert phones.twilio.hung_up == [] and not phones.joined.is_set()
    assert phones.said[0].startswith("Hi Robin, it's TARS.") and "I have Robin for you" in phones.said[1]
    assert len(json.loads(phones.kept.read_text())) == 2


def test_from_a_call_with_tars_they_stay_on_it(phones):
    robin = phones.calls_tars(ROBIN)
    assert phones.connector.connect({"caller": "Robin", "to": "Sam"})["on_this_call"]
    phones.picks_up(SAM)
    phones.says("Okay")
    until(lambda: len(phones.twilio.changed) == 2)
    assert phones.twilio.rang == [SAM]
    hangs_up(robin)
    phones.done()


def test_not_reached_on_a_call_theyre_told_and_go_on(phones):
    robin = phones.calls_tars(ROBIN)
    phones.connector.connect({"caller": "Robin", "to": "Sam"})
    phones.picks_up(SAM)
    phones.says("You've reached Sam, please leave a message.")
    phones.done()
    assert phones.twilio.hung_up == [CALL[SAM]] and phones.twilio.changed == []
    assert phones.said[-1] == "I couldn't get Sam. I can pass on a message."
    assert phones.connector.live
    hangs_up(robin)


def test_not_reached_the_pin_gets_them_tars(phones):
    phones.connector.connect({"caller": "Robin", "to": "Sam"})
    robin = phones.picks_up(ROBIN)
    phones.says("Okay")
    phones.picks_up(SAM)
    heard = len(phones.events)
    until(lambda: len(phones.events) > heard)  # nobody said okay: back to Robin
    assert "Say your PIN" in phones.said[-1]
    phones.says("two four six eight")
    assert phones.joined.wait(2) and phones.twilio.changed == []
    hangs_up(robin)


def test_hanging_up_stops_the_others_phone(phones):
    phones.connector.connect({"caller": "Robin", "to": "Sam"})
    robin = phones.picks_up(ROBIN)
    phones.says("Okay")
    until(lambda: SAM in phones.twilio.rang)
    hangs_up(robin)
    until(lambda: phones.twilio.hung_up == [CALL[SAM]])
    phones.done()
    assert phones.picks_up(SAM) is None  # picked up as it stopped: hung up
    assert phones.connector.reach(CALL[ROBIN], "Robin", "Sam") == connecting.UNREACHED  # nor rung for it after
    assert phones.twilio.rang == [ROBIN, SAM]


def test_one_who_cant_be_joined_isnt_left_alone(phones):
    robin = phones.calls_tars(ROBIN)
    phones.twilio.refuses.add(CALL[ROBIN])
    phones.connector.connect({"caller": "Robin", "to": "Sam"})
    phones.picks_up(SAM)
    phones.says("Okay")
    until(lambda: phones.twilio.hung_up == [CALL[SAM]])
    phones.done()
    hangs_up(robin)


def test_when_nobody_is_rung(phones):
    def why(**asked):
        with pytest.raises(control.Refused) as e:
            phones.connector.connect(asked)
        return e.value.why

    assert why(caller="Robin", to="Kim") == why(caller="Sam", to="sam") == why() == "unknown"
    phones.ringing.busy = True
    assert why(caller="Robin", to="Sam") == "busy"
    phones.ringing.busy = False
    phones.kept.write_text(json.dumps([time.time()] * (MAX_A_DAY - 1)))
    assert why(caller="Robin", to="Sam") == "too many"
    assert phones.twilio.rang == []


# The tool


def test_the_tool_asks_the_phones_service(phones, tmp_path):
    asked = []

    def ask(op, **args):
        asked.append((op, args))
        return {"ok": True, "on_this_call": len(asked) > 1}

    tool, robin = Connect(["Robin", "Sam"], ask), types.SimpleNamespace(speaker="robin")
    assert "Robin's own phone rings first" in tool.call({"to": "Sam", "caller": None}, robin)
    assert "joined to this call" in tool.call({"to": "Sam", "caller": None}, robin)
    assert asked[0] == ("connect", {"caller": "Robin", "to": "Sam"})
    nobody = types.SimpleNamespace(speaker=None)
    assert "whose phone" in tool.call({"to": "Sam", "caller": None}, nobody)
    assert tool.call({"to": "Sam", "caller": "Robin"}, nobody).startswith("started")
    assert "themselves" in tool.call({"to": "Robin", "caller": None}, robin)
    assert "only call" in tool.call({"to": "Kim", "caller": None}, robin)
    assert len(asked) == 3


def test_the_tool_when_the_service_says_no_or_isnt_there():
    def raising(e):
        def ask(op, **args):
            raise e

        return Connect(["Robin", "Sam"], ask).call({"to": "Sam", "caller": "Robin"}, None)

    assert "going on already" in raising(control.Refused("busy"))
    assert "isn't running" in raising(control.Unavailable("no socket"))
