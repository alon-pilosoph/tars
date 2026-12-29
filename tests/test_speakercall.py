"""Phone calls on TARS's own speaker (speakercall.py), from the room's microphone to the phone and back."""

import base64
import json
import queue
import shutil
import tempfile
import threading
import types
from pathlib import Path

import numpy as np
import pytest

from tests.conftest import AUDIO, make_assistant
from tests.test_connecting import CALL, SAM, Phones, hangs_up, until
from voice_assistant import connecting, control, phone, speakercall
from voice_assistant.audio import BLOCK_SAMPLES
from voice_assistant.speakercall import OVER, UNREACHED, Asked, Desk, hold

RATE = 24000
LOUD = np.full(BLOCK_SAMPLES, 8000, np.int16)


class Room:
    """A body whose microphone hears LOUD, and whose speaker keeps what it's given."""

    def __init__(self):
        self.mic = self.speaker = self
        self.played, self.cleared, self.blocks = [], 0, queue.Queue()
        self.watch = types.SimpleNamespace(called=threading.Event(), feed=lambda pcm: None, close=lambda: None)

    def watch_name(self, journal=None):
        self.journal = journal
        return self.watch

    def read(self):
        threading.Event().wait(0.01)
        return LOUD

    def clear(self):
        self.cleared += 1

    def play_pcm_stream(self, chunks, sample_rate, on_first_audio=None, prebuffer_s=None):
        for chunk in chunks:
            self.played.append(chunk)
        return False


@pytest.fixture
def home(monkeypatch, tmp_path):
    """The phone's service, its socket, and a room."""
    phones = Phones(monkeypatch, tmp_path)
    folder = Path(tempfile.mkdtemp(dir="/tmp"))  # a Unix socket's path has to be short
    server = control.Server(folder, phones.connector.ops(), connecting.SOCKET)
    phones.folder, phones.room, phones.stop, phones.how = folder, Room(), threading.Event(), []
    yield phones
    server.close()
    shutil.rmtree(folder)


def call_sam(home, caller="Robin", muted=False):
    def run():
        try:
            how = hold(home.room, RATE, Asked("Sam", caller), home.folder, home.stop.is_set, lambda: muted)
        except Exception as e:  # noqa: BLE001 - looked at by the test
            how = e
        home.how.append(how)

    threading.Thread(target=run, daemon=True).start()


def ended(home):
    until(lambda: home.how)
    home.done()
    return home.how[0]


def answered(home, **kw):
    call_sam(home, **kw)
    sam = home.picks_up(SAM)
    home.says("Okay")
    return sam


def from_the_room(ws):
    """The first sound of the room's that Sam hears, after TARS's own line."""
    while True:
        said = json.loads(ws.receive_text())
        if said["event"] == "media":
            pcm = phone.mulaw_decode(base64.b64decode(said["media"]["payload"]))
            if len(pcm) == BLOCK_SAMPLES // 2:  # TARS's line comes in frames of 20 ms
                return pcm


def test_the_room_and_the_phone_hear_each_other(home):
    sam = answered(home)
    assert abs(int(np.median(from_the_room(sam))) - 8000) < 400
    loud = base64.b64encode(phone.mulaw_encode(np.full(160, -6000, np.int16))).decode()
    before = len(home.room.played)
    for _ in range(5):
        sam.send_text(json.dumps({"event": "media", "media": {"payload": loud}}))
    until(lambda: len(home.room.played) >= before + 5)
    heard = np.frombuffer(home.room.played[-1], np.int16)
    assert len(heard) == 160 * RATE // 8000 and abs(int(np.median(heard)) + 6000) < 400
    assert home.said == [
        "Hi Sam, it's TARS. I have Robin for you, on the speaker. Say okay, and I'll put them through."
    ]
    hangs_up(sam)
    assert ended(home) == OVER and home.twilio.changed == []
    assert home.room.journal.events is None  # what sounds like the name on a call isn't kept
    assert home.connector.connect({"caller": "Robin", "to": "Sam"})["ok"]  # and the next call can be made


@pytest.mark.parametrize("how", ["stop", "name"])
def test_the_room_hangs_up(home, how):
    sam = answered(home, caller=None)
    from_the_room(sam)
    assert "someone at home" in home.said[0]
    (home.stop if how == "stop" else home.room.watch.called).set()
    assert ended(home) == OVER and home.twilio.hung_up == [CALL[SAM]]


def test_muted_nothing_goes_out(home):
    sam = answered(home, muted=True)
    assert not np.abs(from_the_room(sam)).max() > 8
    home.stop.set()
    ended(home)


def test_not_reached(home):
    call_sam(home)
    home.picks_up(SAM)
    home.says("You've reached Sam, leave a message")
    assert ended(home) == UNREACHED and home.twilio.hung_up == [CALL[SAM]]
    assert home.room.played[0] == speakercall.ringback(RATE)


def test_called_off_as_it_rings(home):
    call_sam(home)
    until(lambda: home.twilio.rang)
    home.stop.set()
    assert ended(home) == OVER and home.twilio.hung_up == [CALL[SAM]]
    assert home.picks_up(SAM) is None


def test_busy_or_no_service(home, tmp_path):
    home.ringing.busy = True
    call_sam(home)
    assert ended(home).why == "busy" and home.twilio.rang == []
    with pytest.raises(control.Unavailable):
        hold(home.room, RATE, Asked("Sam", None), tmp_path, home.stop.is_set)


def test_the_tool_leaves_it_for_the_speaker_only_when_said_to_it():
    asked, desk = [], Desk("Living room")
    tool = connecting.Connect(["Robin", "Sam"], lambda op, **a: asked.append(a) or {"ok": True}, desk)
    assert "on" in tool.tool["parameters"]["required"]
    args = {"to": "Sam", "caller": None, "on": "speaker"}

    def said(**kw):
        return types.SimpleNamespace(**{"speaker": None, "by_voice": True, "room": "Living room", **kw})

    assert "on the speaker here" in tool.call(args, said()) and desk.take() == Asked("Sam", None)
    assert desk.take() is None and asked == []
    for elsewhere in ({"room": "Bedroom"}, {"by_voice": False}):
        assert "own phone rings first" in tool.call(args, said(speaker="Robin", **elsewhere))
    tool.call({**args, "on": "phone"}, said(speaker="Robin"))
    assert desk.take() is None and len(asked) == 3
    assert "on" not in connecting.Connect(["Robin", "Sam"], None).tool["parameters"]["properties"]


@pytest.mark.parametrize("how, listens_on", [(OVER, False), (UNREACHED, True), (OSError("gone"), True)])
def test_the_call_follows_the_reply(monkeypatch, tmp_path, how, listens_on):
    def held(body, rate, asked, *rest):
        calls.append((asked, len(body.plays)))
        if isinstance(how, Exception):
            raise how
        return how

    calls, desk = [], Desk("here")
    monkeypatch.setattr("voice_assistant.assistant.hold", held)
    assistant, _ = make_assistant([AUDIO, None], ["call Sam"], ["Ringing Sam."])
    body = assistant.body
    assistant._speaker_calls, assistant._calls_folder = desk, tmp_path
    desk.ask(Asked("Sam", "Robin"))
    assistant.converse(follow_up_s=4)
    assert calls == [(Asked("Sam", "Robin"), 1)]  # once "Ringing Sam." has been said
    assert (len(body.timeouts) == 2) == listens_on and len(body.plays) == 2
    assert (assistant._last_reply == "I couldn't get Sam. I can pass on a message.") == listens_on
