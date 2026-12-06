"""The websocket voices: connections kept warm and reused, and each service's end of a sentence."""

import base64
import json
import threading
import time

import numpy as np
import pytest
from websockets.exceptions import ConnectionClosed

from voice_assistant.config import TTSConfig
from voice_assistant.errors import ServiceError
from voice_assistant.tts import CartesiaSpeech, DeepgramSpeech


class FakeSocket:
    """Answers each Speak the way the model family does: Aura-2 audio then Flushed; Flux Flushed, audio, metadata."""

    def __init__(self, flux: bool, dead: bool = False):
        self.flux, self.dead, self.closed = flux, dead, False
        self.inbox: list = []
        self.spoken: list[str] = []

    def send(self, message):
        if self.dead:
            raise ConnectionClosed(None, None)
        event = json.loads(message)
        if event["type"] == "Speak":
            self.spoken.append(event["text"])
            audio = [event["text"].encode()[:4], event["text"].encode()[4:]]
            flushed = json.dumps({"type": "Flushed"})
            self.pending = (
                [flushed, *audio, json.dumps({"type": "SpeechMetadata"})]
                if self.flux
                else [json.dumps({"type": "Metadata"}), *audio, flushed]
            )
        elif event["type"] == "Flush":
            self.inbox += self.pending

    def recv(self, timeout=None):
        return self.inbox.pop(0)

    def close(self):
        self.closed = True


def voice(model: str, sockets: list) -> DeepgramSpeech:
    v = DeepgramSpeech("key", TTSConfig(provider="deepgram", model=model))
    v._connect = lambda: sockets.pop(0)
    v._discard = lambda ws: ws.close()  # the real one closes on another thread
    return v


@pytest.mark.parametrize("model, flux", [("flux-cliff-en", True), ("aura-2-zeus-en", False)])
def test_a_sentence_is_its_audio_and_the_connection_is_used_again(model, flux):
    socket = FakeSocket(flux)
    v = voice(model, [socket])
    assert b"".join(v.stream("Hello there.")) == b"Hello there."
    assert b"".join(v.stream("Again.")) == b"Again."
    assert socket.spoken == ["Hello there.", "Again."] and not socket.closed


def test_a_sentence_cut_short_never_leaves_its_audio_on_a_reused_connection():
    first, second = FakeSocket(True), FakeSocket(True)
    v = voice("flux-cliff-en", [first, second])
    chunks = v.stream("Cut me off.")
    next(chunks)
    chunks.close()  # the reply was stopped mid-sentence
    assert first.closed
    assert b"".join(v.stream("Next.")) == b"Next." and second.spoken == ["Next."]


def test_a_warm_connection_that_died_is_replaced_once():
    dead, fresh = FakeSocket(True, dead=True), FakeSocket(True)
    v = voice("flux-cliff-en", [fresh])
    v._idle.put((time.monotonic(), dead))
    assert b"".join(v.stream("Still here.")) == b"Still here." and dead.closed


def test_an_old_idle_connection_is_not_trusted():
    old, fresh = FakeSocket(True), FakeSocket(True)
    v = voice("flux-cliff-en", [fresh])
    v._idle.put((-1000.0, old))
    assert b"".join(v.stream("Hi.")) == b"Hi." and old.closed and old.spoken == []


def test_a_deepgram_error_ends_the_reply_with_the_reason():
    socket = FakeSocket(True)
    socket.send = lambda message: socket.inbox.append(json.dumps({"type": "Error", "description": "bad model"}))
    v = voice("flux-nobody-en", [socket])
    with pytest.raises(ServiceError, match="bad model"):
        b"".join(v.stream("Hi."))
    assert socket.closed


class DiesOnRecv(FakeSocket):
    """Takes the text, then turns out closed: the server dropped it while it sat idle."""

    def recv(self, timeout=None):
        raise ConnectionClosed(None, None)


class Stalls(FakeSocket):
    def recv(self, timeout=None):
        raise TimeoutError("nothing for 4 s")


def test_a_warm_connection_found_closed_before_any_audio_is_replaced():
    dead, fresh = DiesOnRecv(True), FakeSocket(True)
    v = voice("flux-cliff-en", [fresh])
    v._idle.put((time.monotonic(), dead))
    assert b"".join(v.stream("Still here.")) == b"Still here." and dead.closed


def test_a_stalled_voice_is_not_retried():
    stalled, spare = Stalls(True), FakeSocket(True)
    v = voice("flux-cliff-en", [stalled, spare])
    with pytest.raises(ServiceError, match="nothing for 4 s") as e:
        b"".join(v.stream("Hi."))
    assert isinstance(e.value.__cause__, TimeoutError)
    assert stalled.closed and spare.spoken == []  # no second 4 s wait


def test_no_more_than_a_few_idle_connections_are_kept():
    sockets = [FakeSocket(True) for _ in range(6)]
    v = voice("flux-cliff-en", list(sockets))
    v._turns = threading.BoundedSemaphore(6)  # more in flight than KEEP, as with a service that allows it
    streams = [v.stream(f"Sentence {i}.") for i in range(6)]
    for s_ in streams:
        next(s_)  # six sentences synthesizing at once, like a long reply
    for s_ in streams:
        b"".join(s_)
    assert v._idle.qsize() == DeepgramSpeech.KEEP and sum(s_.closed for s_ in sockets) == 6 - DeepgramSpeech.KEEP


def test_warming_replaces_connections_too_old_to_trust():
    old = FakeSocket(True)
    v = voice("flux-cliff-en", [FakeSocket(True), FakeSocket(True)])
    v._idle.put((-1000.0, old))
    v._top_up()
    assert old.closed and v._idle.qsize() == DeepgramSpeech.READY


class CartesiaSocket:
    """Answers each request the way Cartesia does: base64 chunks for its context, then done."""

    def __init__(self, error: str = ""):
        self.error, self.closed = error, False
        self.inbox: list = []
        self.requests: list[dict] = []

    def send(self, message):
        request = json.loads(message)
        self.requests.append(request)
        if self.error:
            self.inbox.append(json.dumps({"type": "error", "message": self.error}))
            return
        audio = request["transcript"].encode()
        self.inbox += [
            json.dumps({"type": "chunk", "data": base64.b64encode(part).decode(), "context_id": request["context_id"]})
            for part in (audio[:4], audio[4:])
        ]
        self.inbox.append(json.dumps({"type": "done", "done": True, "context_id": request["context_id"]}))

    def recv(self, timeout=None):
        return self.inbox.pop(0)

    def close(self):
        self.closed = True


def cartesia(sockets: list) -> CartesiaSpeech:
    v = CartesiaSpeech("key", TTSConfig(provider="cartesia", model="sonic-3.6", cartesia_voice="voice-id"))
    v._connect = lambda: sockets.pop(0)
    v._discard = lambda ws: ws.close()
    return v


def test_cartesia_speaks_each_sentence_as_its_own_context_on_a_reused_connection():
    socket = CartesiaSocket()
    v = cartesia([socket])
    assert b"".join(v.stream("Hello there.")) == b"Hello there."
    assert b"".join(v.stream("Again.")) == b"Again."
    first, second = socket.requests
    assert first["transcript"] == "Hello there." and first["context_id"] != second["context_id"]
    assert (first["model_id"], first["voice"], first["continue"]) == ("sonic-3.6", "voice-id", False)
    assert first["output_format"] == {"container": "raw", "encoding": "pcm_s16le", "sample_rate": 24_000}
    assert not socket.closed


def test_a_cartesia_error_ends_the_reply_with_the_reason():
    socket = CartesiaSocket(error="voice not found")
    with pytest.raises(ServiceError, match="voice not found"):
        b"".join(cartesia([socket]).stream("Hi."))
    assert socket.closed


class Slow(FakeSocket):
    """Speaks only when the test lets it, so several sentences are in flight at once."""

    def __init__(self, gate, busy):
        super().__init__(True)
        self.gate, self.busy = gate, busy

    def send(self, message):
        if json.loads(message)["type"] == "Speak":
            self.busy.append(self)
            self.gate.wait()
        super().send(message)


def test_no_more_than_a_few_sentences_synthesize_at_once_and_the_rest_wait_their_turn():
    gate, busy = threading.Event(), []
    v = voice("flux-wes-en", [Slow(gate, busy) for _ in range(6)])
    results: list[bytes] = []
    threads = [
        threading.Thread(target=lambda i=i: results.append(b"".join(v.stream(f"Sentence {i}.")))) for i in range(6)
    ]
    for t in threads:
        t.start()
    time.sleep(0.2)
    in_flight = len(busy)
    gate.set()
    for t in threads:
        t.join(timeout=5)
    assert in_flight == DeepgramSpeech.AT_ONCE
    assert sorted(results) == sorted(f"Sentence {i}.".encode() for i in range(6))


def test_cartesia_makes_no_more_sentences_at_once_than_its_free_plan_allows():
    assert cartesia([])._turns._value == CartesiaSpeech.AT_ONCE == 2


def test_a_garbled_message_from_the_voice_is_the_service_failing_not_a_bug():
    garbled = FakeSocket(True)
    garbled.recv = lambda timeout=None: "<html>502 Bad Gateway</html>"
    with pytest.raises(ServiceError, match="Deepgram voice"):
        b"".join(voice("flux-cliff-en", [garbled]).stream("Hi."))
    no_audio = CartesiaSocket()
    no_audio.recv = lambda timeout=None: json.dumps({"type": "chunk"})
    with pytest.raises(ServiceError, match="Cartesia voice"):
        b"".join(cartesia([no_audio]).stream("Hi."))


class AlongSocket:
    """Cartesia's side of a context: two bytes and a timestamp for each input, done once told there's no more."""

    def __init__(self, error=""):
        import queue

        self.sent, self.out, self.error, self.closed = [], queue.Queue(), error, False

    def send(self, message):
        said = json.loads(message)
        self.sent.append(said)
        about = {"context_id": said["context_id"]}
        if self.error:
            self.out.put({**about, "type": "error", "message": self.error})
        elif said["continue"]:
            n = len(self.sent)
            self.out.put(
                {
                    **about,
                    "type": "timestamps",
                    "word_timestamps": {"words": [said["transcript"].strip()], "start": [n - 1], "end": [n]},
                }
            )
            self.out.put({**about, "type": "chunk", "data": base64.b64encode(b"ab").decode()})
        else:
            self.out.put({**about, "type": "done"})

    def recv(self, timeout=None):
        return json.dumps(self.out.get(timeout=timeout))

    def close(self):
        self.closed = True


def test_cartesia_says_several_sentences_in_one_breath():
    socket = AlongSocket()
    voice = cartesia([socket])
    rest = iter(["Two.", None])
    got = list(voice.along("One.", lambda: next(rest)))
    assert got == [[("One.", 1)], b"ab", [("Two.", 2)], b"ab"]
    assert [(m["transcript"], m["continue"]) for m in socket.sent] == [("One.", True), (" Two.", True), ("", False)]
    assert len({m["context_id"] for m in socket.sent}) == 1 and socket.sent[0]["add_timestamps"]
    assert voice._idle.qsize() == 1  # kept for the next reply


def test_a_breath_that_fails_or_is_cut_short_is_not_kept():
    voice = cartesia([AlongSocket(error="no")])
    with pytest.raises(ServiceError, match="Cartesia voice: no"):
        list(voice.along("One.", lambda: None))
    voice = cartesia([AlongSocket()])
    pieces = voice.along("One.", lambda: None)
    next(pieces)
    pieces.close()
    assert voice._idle.qsize() == 0 and voice._turns._value == voice.AT_ONCE


class FakePiper:
    def __init__(self, rate=24000, fails=False):
        self.config = type("Config", (), {"sample_rate": rate})
        self.fails = fails

    def synthesize(self, text):
        if self.fails:
            raise RuntimeError("no espeak data")
        for n, _ in enumerate(text.split(". ")):
            yield type("Chunk", (), {"audio_int16_bytes": np.full(2205, 1000 * (n + 1), np.int16).tobytes()})


def piper(tmp_path, voice):
    from voice_assistant.tts import PiperSpeech

    (tmp_path / "en_US-joe-medium.onnx").write_bytes(b"")
    (tmp_path / "en_US-joe-medium.onnx.json").write_text("{}")
    loaded = []
    speech = PiperSpeech(TTSConfig(provider="piper"), tmp_path, load=lambda p: loaded.append(p) or voice)
    assert loaded == [tmp_path / "en_US-joe-medium.onnx"]
    return speech


def test_piper_speaks_a_sentence_at_a_time(tmp_path):
    voice = piper(tmp_path, FakePiper(rate=24000))
    chunks = list(voice.stream("One. Two"))
    assert voice.sample_rate == 24000 and [np.frombuffer(c, np.int16)[0] for c in chunks] == [1000, 2000]


def test_piper_s_voices_are_brought_to_24_khz_like_every_other_voice(tmp_path):
    voice = piper(tmp_path, FakePiper(rate=22050))
    audio = np.frombuffer(b"".join(voice.stream("One. Two")), np.int16)
    assert voice.sample_rate == 24000
    assert abs(len(audio) - 2 * 2205 * 24000 / 22050) < 50  # the same length of time, at the new rate
    assert abs(int(np.median(audio[100:2000])) - 1000) <= 2  # and the same sound


def test_piper_failing_is_said_like_a_service_failing(tmp_path):
    voice = piper(tmp_path, FakePiper(fails=True))
    with pytest.raises(ServiceError, match="Piper"):
        list(voice.stream("Hello."))


def piper_files(status=200, fails=False):
    import httpx

    asked = []

    def answer(request):
        asked.append(request.url.path)
        if fails:
            raise httpx.ConnectError("no route to host")
        return httpx.Response(status, content=b"voice")

    return httpx.Client(transport=httpx.MockTransport(answer)), asked


def test_a_piper_voice_not_there_yet_is_downloaded_once_from_where_piper_keeps_it(tmp_path):
    from voice_assistant.tts import piper_voice

    http, asked = piper_files()
    folder = tmp_path / "models" / "piper"
    assert piper_voice("en_GB-alan-medium", folder, http) == folder / "en_GB-alan-medium.onnx"
    piper_voice("en_GB-alan-medium", folder, http)
    assert asked == [
        "/rhasspy/piper-voices/resolve/main/en/en_GB/alan/medium/en_GB-alan-medium.onnx",
        "/rhasspy/piper-voices/resolve/main/en/en_GB/alan/medium/en_GB-alan-medium.onnx.json",
    ]
    assert sorted(f.name for f in folder.iterdir()) == ["en_GB-alan-medium.onnx", "en_GB-alan-medium.onnx.json"]


@pytest.mark.parametrize(
    "status, fails, says",
    [(404, False, "there's no Piper voice en_GB-alan-medium"), (200, True, "check the network, or put")],
)
def test_a_voice_that_can_t_be_downloaded_stops_startup_saying_what_to_do(tmp_path, status, fails, says):
    from voice_assistant.config import ConfigError
    from voice_assistant.tts import piper_voice

    http, _ = piper_files(status, fails)
    with pytest.raises(ConfigError, match=says):
        piper_voice("en_GB-alan-medium", tmp_path, http)
    assert not any(f.suffix == ".onnx" for f in tmp_path.iterdir())  # nothing half there to load next time


def test_a_voice_at_home_is_asked_for_a_word_from_the_start_and_a_failure_is_one_line(capsys):
    import types

    from voice_assistant.tts import OpenAISpeech

    asked = []

    class Client:
        def with_options(self, **kw):
            return self

        @property
        def audio(self):
            def create(**kw):
                asked.append(kw)
                raise ConnectionError("nothing at mac:8103")

            return types.SimpleNamespace(
                speech=types.SimpleNamespace(with_streaming_response=types.SimpleNamespace(create=create))
            )

    cfg = TTSConfig(provider="local", local_url="http://mac:8103/v1", model="kokoro", voice="am_michael")
    voice = OpenAISpeech(Client(), cfg, at_home=False)
    voice._load(Client())
    assert asked[0]["input"] == "Hi." and asked[0]["model"] == "kokoro"
    assert capsys.readouterr().out == "(the voice at http://mac:8103/v1 didn't answer: nothing at mac:8103)\n"


def test_piper_makes_one_piece_at_a_time_in_the_order_asked(tmp_path):
    import types

    from voice_assistant.tts import PiperSpeech

    making, most, order = [0], [0], []

    class Voice:
        config = types.SimpleNamespace(sample_rate=22050)

        def synthesize(self, text):
            making[0] += 1
            most[0] = max(most[0], making[0])
            order.append(text)
            time.sleep(0.02)
            making[0] -= 1
            yield types.SimpleNamespace(audio_int16_bytes=np.zeros(2205, np.int16).tobytes())

    for name in ("en_US-joe-medium.onnx", "en_US-joe-medium.onnx.json"):
        (tmp_path / name).write_bytes(b"")
    piper = PiperSpeech(TTSConfig(provider="piper"), tmp_path, load=lambda path: Voice())
    asked = [piper.stream(text) for text in ("one", "two", "three", "four")]  # asked in order, started in reverse
    threads = [threading.Thread(target=lambda audio=audio: list(audio)) for audio in reversed(asked)]
    for thread in threads:
        thread.start()
        time.sleep(0.005)
    for thread in threads:
        thread.join(2)
    assert most[0] == 1 and order == ["one", "two", "three", "four"]
    stopped = piper.stream("cut short")
    next(stopped)
    stopped.close()
    dropped = piper.stream("never started")
    del dropped
    piper.stream("never started either").close()
    assert list(piper.stream("after")) and order[-1] == "after"  # turns cut short or dropped let the next one go
