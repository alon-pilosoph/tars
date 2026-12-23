"""Speech to text: Deepgram's stream, and OpenAI transcribing the same recording when the stream fails; and
whole recordings (a voice message), to Deepgram's endpoint for them, then OpenAI."""

import json
import threading
import types

import httpx
import numpy as np
import pytest

from voice_assistant import stt
from voice_assistant.audio import decode_recording
from voice_assistant.errors import ServiceError
from voice_assistant.stt import (
    BufferedSession,
    DeepgramSession,
    FallbackTranscriber,
    FluxSession,
    HedgedTranscriber,
    TurnState,
)

from .conftest import ScriptedTranscriber


class FakeDeepgram:
    """A websocket that answers each Finalize with what it was told to have heard so far."""

    def __init__(self, heard=(), answer=True):
        self.heard, self.answer = list(heard), answer
        self.sent, self.inbox = [], []
        self.ready = threading.Condition()
        self.closed = False

    def __call__(self, url, additional_headers=None, open_timeout=None, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        with self.ready:
            self.closed = True
            self.ready.notify_all()

    def send(self, item):
        self.sent.append(item)
        if isinstance(item, str) and json.loads(item)["type"] == "Finalize" and self.answer:
            words = self.heard.pop(0) if self.heard else ""
            with self.ready:
                self.inbox.append(
                    json.dumps(
                        {
                            "type": "Results",
                            "is_final": True,
                            "from_finalize": True,
                            "channel": {"alternatives": [{"transcript": words}]},
                        }
                    )
                )
                self.ready.notify_all()

    def __iter__(self):
        while True:
            with self.ready:
                self.ready.wait_for(lambda: self.inbox or self.closed)
                if not self.inbox:
                    return
                message = self.inbox.pop(0)
            yield message


def connected(monkeypatch, session_class):
    """Opens a session of `session_class` on whatever socket (or failing connect) it's given."""

    def use(fake):
        import websockets.sync.client

        monkeypatch.setattr(websockets.sync.client, "connect", fake)
        return session_class("wss://test", "key")

    return use


@pytest.fixture
def deepgram(monkeypatch):
    return connected(monkeypatch, DeepgramSession)


def test_the_words_so_far_and_then_the_rest(deepgram):
    session = deepgram(FakeDeepgram(["what's the weather", "in Haifa"]))
    session.feed(b"12")
    assert session.transcript() == "what's the weather"
    session.feed(b"34")
    assert session.transcript() == "what's the weather in Haifa"
    session.close()


def test_nothing_fed_means_nothing_heard_without_asking(deepgram):
    fake = FakeDeepgram(["never"])
    session = deepgram(fake)
    assert session.transcript() == ""
    session.close()


def test_a_connection_that_fails_raises_instead_of_returning_nothing(deepgram):
    def refuse(*args, **kwargs):
        raise ConnectionRefusedError("no route to Deepgram")

    session = deepgram(refuse)
    session.feed(b"12")
    with pytest.raises(ServiceError, match="no route to Deepgram") as e:
        session.transcript()
    assert isinstance(e.value.__cause__, ConnectionRefusedError)


def test_no_answer_times_out(deepgram, monkeypatch):
    monkeypatch.setattr(stt, "FINAL_TIMEOUT_S", 0.2)
    session = deepgram(FakeDeepgram(answer=False))
    session.feed(b"12")
    with pytest.raises(ServiceError, match="no transcript in time"):
        session.transcript()
    session.close()


def test_a_quiet_stream_is_kept_open(deepgram, monkeypatch):
    monkeypatch.setattr(stt, "KEEPALIVE_S", 0.05)
    fake = FakeDeepgram()
    session = deepgram(fake)
    for _ in range(100):
        if '{"type": "KeepAlive"}' in fake.sent:
            break
        threading.Event().wait(0.01)
    session.close()
    assert '{"type": "KeepAlive"}' in fake.sent


class BrokenStream:
    def session(self, expect=()):
        return self

    def feed(self, pcm):
        pass

    turn_state = None

    def transcript(self):
        raise ConnectionError("the stream dropped")

    def finish(self):
        pass

    def close(self):
        pass


def test_a_dropped_stream_is_transcribed_by_the_backup_from_the_same_audio():
    heard = []

    class Backup:
        def session(self, expect=()):
            return BufferedSession(lambda pcm: heard.append(pcm) or "from the backup")

    session = FallbackTranscriber(BrokenStream(), Backup()).session()
    session.feed(b"12")
    session.feed(b"34")
    assert session.transcript() == "from the backup" and heard == [b"1234"]


def test_once_the_stream_fails_the_backup_writes_down_the_rest_without_waiting_on_it_again():
    class Stalled(BrokenStream):
        tries = 0

        def transcript(self):
            self.tries += 1  # each one a FINAL_TIMEOUT_S wait, on a stream that's connected but stalled
            raise ServiceError("Deepgram didn't finish the transcript in time")

    stalled = Stalled()
    session = FallbackTranscriber(stalled, ScriptedTranscriber(["what's the", "what's the time"])).session()
    session.feed(b"12")
    assert session.transcript() == "what's the"  # at a pause
    session.feed(b"34")
    assert session.transcript() == "what's the time" and stalled.tries == 1  # at the end


def test_a_working_stream_never_calls_the_backup():
    session = FallbackTranscriber(ScriptedTranscriber(["streamed"]), ScriptedTranscriber([])).session()
    session.feed(b"12")
    assert session.transcript() == "streamed"


class FakeFlux(FakeDeepgram):
    """A Flux websocket: sends the turn events it's given, one each time a block of audio arrives."""

    def __init__(self, events):
        super().__init__()
        self.events = list(events)

    def send(self, item):
        self.sent.append(item)
        if isinstance(item, bytes) and self.events:
            kind, words = self.events.pop(0)
            with self.ready:
                self.inbox.append(json.dumps({"type": "TurnInfo", "event": kind, "transcript": words}))
                self.ready.notify_all()


class FluxThatDrops(FakeFlux):
    """Sends its events, then the connection breaks on the next audio."""

    def send(self, item):
        if isinstance(item, bytes) and not self.events:
            raise ConnectionResetError("Flux went away")
        super().send(item)


@pytest.fixture
def flux(monkeypatch):
    return connected(monkeypatch, FluxSession)


def wait_for(session, state):
    for _ in range(200):
        if session.turn_state() == state:
            return
        threading.Event().wait(0.01)
    raise AssertionError(f"never reached {state}, stuck at {session.turn_state()}")


def wait_for_text(session, text):
    for _ in range(200):
        if session.transcript() == text:
            return
        threading.Event().wait(0.01)
    raise AssertionError(f"never heard {text!r}")


def test_flux_follows_the_turn_and_its_words(flux):
    session = flux(
        FakeFlux(
            [
                ("StartOfTurn", "what's"),
                ("Update", "what's the capital"),
                ("EagerEndOfTurn", "what's the capital of"),
                ("TurnResumed", "what's the capital of"),
                ("EndOfTurn", "what's the capital of Australia"),
                ("StartOfTurn", "somebody else"),
            ]
        )
    )
    for _ in range(3):
        session.feed(b"\0\0")
    wait_for(session, TurnState.MAYBE_DONE)
    assert session.transcript() == "what's the capital of"  # a draft gets the words so far, right away
    session.feed(b"\0\0")
    wait_for(session, TurnState.LISTENING)
    session.feed(b"\0\0")
    wait_for(session, TurnState.DONE)
    session.feed(b"\0\0")  # the next turn's words don't overwrite this one's
    assert session.transcript() == "what's the capital of Australia"
    session.close()


def test_a_recording_that_ends_before_flux_does_gets_flux_s_last_words(flux):
    session = flux(FakeFlux([("StartOfTurn", "what should"), ("Update", "what should I cook, um")]))
    session.feed(b"\0\0")
    session.feed(b"\0\0")
    wait_for_text(session, "what should I cook, um")  # a draft reads the words so far without waiting
    session.finish()  # the backstop ended the turn: Flux sends what it has and closes
    assert session.transcript() == "what should I cook, um"


class FluxThatGoesQuiet(FakeFlux):
    """Never ends the turn, and stays open after the recording is over: no last words, and no close."""

    def __exit__(self, *exc):
        pass


def going_quiet(monkeypatch, has_backup):
    """A Flux session that heard "turn off the kitchen" and then never ends the turn, nor closes."""
    monkeypatch.setattr(stt, "FLUX_LAST_WORDS_S", 0.05)
    flux = connected(monkeypatch, lambda url, key: FluxSession(url, key, has_backup=has_backup))
    session = flux(FluxThatGoesQuiet([("StartOfTurn", "turn off the"), ("Update", "turn off the kitchen")]))
    session.feed(b"\0\0")
    session.feed(b"\0\0")
    wait_for_text(session, "turn off the kitchen")
    return session


def test_flux_that_never_sends_the_last_words_hands_the_whole_recording_to_the_backup(monkeypatch):
    fallback = with_backup(going_quiet(monkeypatch, has_backup=True), "turn off the kitchen lights")
    fallback.finish()  # the recorder's backstop ended the turn, and Flux never says it's over
    assert fallback.transcript() == "turn off the kitchen lights"


def test_the_words_so_far_never_wait_nor_ask_the_backup(monkeypatch, flux):
    quiet = with_backup(going_quiet(monkeypatch, has_backup=True), "the backup")
    assert quiet.so_far() == "turn off the kitchen"
    dropped = flux(FluxThatDrops([("Update", "what's the")]))
    failing = with_backup(dropped, "the backup")
    failing.feed(b"\0\0")
    failing.feed(b"\0\0")
    wait_for(dropped, TurnState.FAILED)
    assert failing.so_far() == "what's the"
    assert with_backup(BufferedSession(lambda pcm: "words"), "the backup").so_far is None


def test_without_a_backup_flux_that_never_sends_the_last_words_gives_the_words_it_has(monkeypatch):
    session = going_quiet(monkeypatch, has_backup=False)
    session.finish()
    assert session.transcript() == "turn off the kitchen"


def test_a_turn_with_no_words_is_empty_not_an_error(flux):
    session = flux(FakeFlux([]))
    session.feed(b"\0\0")
    session.finish()
    assert session.transcript() == ""


def test_flux_failing_hands_over_to_the_recorder_and_the_backup(flux):
    def broken(url, additional_headers=None, open_timeout=None, **kwargs):
        raise ConnectionRefusedError("no Flux today")

    session = flux(broken)
    session.feed(b"\0\0")
    wait_for(session, TurnState.FAILED)
    session.finish()
    with pytest.raises(ServiceError, match="no Flux today"):
        session.transcript()


def with_backup(session, backup_text):
    """`session` with a backup that transcribes the recording as `backup_text`."""
    main = types.SimpleNamespace(session=lambda expect=(): session)
    backup = types.SimpleNamespace(session=lambda expect=(): BufferedSession(lambda pcm: backup_text))
    return FallbackTranscriber(main, backup).session()


def test_flux_failing_after_some_words_asks_the_backup_for_all_of_them(flux):
    session = flux(FluxThatDrops([("StartOfTurn", "what's the weather"), ("Update", "what's the weather in")]))
    fallback = with_backup(session, "what's the weather in Haifa")
    for _ in range(3):
        fallback.feed(b"\0\0")
    wait_for(session, TurnState.FAILED)
    assert fallback.turn_state() == TurnState.FAILED  # the recorder's own rules end the turn
    assert fallback.transcript() == "what's the weather in Haifa"  # a draft's words, from the whole recording
    fallback.finish()
    assert fallback.transcript() == "what's the weather in Haifa"


def test_the_fallback_session_passes_flux_s_turns_through(flux):
    fallback = with_backup(flux(FakeFlux([("EndOfTurn", "what time is it")])), "the backup")
    fallback.feed(b"\0\0")
    wait_for(fallback, TurnState.DONE)
    fallback.finish()
    assert fallback.transcript() == "what time is it"
    assert with_backup(BufferedSession(lambda pcm: ""), "").turn_state is None


# A whole recording: a voice message on Telegram.


def recorded(handler):
    """A DeepgramFileTranscriber over a pretend Deepgram that answers with `handler(request)`."""
    from voice_assistant.config import STTConfig

    cfg = STTConfig(provider="flux", deepgram_host="api.eu.deepgram.com")
    return stt.DeepgramFileTranscriber("dg-key", cfg, httpx.Client(transport=httpx.MockTransport(handler)))


def test_a_whole_recording_goes_to_deepgrams_endpoint_for_them_on_its_eu_servers():
    seen = []

    def handler(request):
        seen.append(request)
        alternatives = [{"transcript": " remind me to call mum at six "}]
        return httpx.Response(200, json={"results": {"channels": [{"alternatives": alternatives}]}})

    pcm = np.zeros(1600, dtype=np.int16)
    assert stt.transcribe_recording(recorded(handler), pcm) == "remind me to call mum at six"
    (request,) = seen
    assert request.url.host == "api.eu.deepgram.com" and request.url.path == "/v1/listen"
    assert request.url.params["model"] == "nova-3"  # Flux has no endpoint for whole recordings
    assert request.headers["Authorization"] == "Token dg-key" and request.content.startswith(b"RIFF")


@pytest.mark.parametrize(
    "answer", [httpx.Response(503), httpx.Response(200, text="not json"), httpx.Response(200, json={"results": {}})]
)
def test_a_whole_recording_deepgram_cant_write_down_is_the_service_failing(answer):
    with pytest.raises(ServiceError, match="Deepgram speech to text"):
        stt.transcribe_recording(recorded(lambda request: answer), np.zeros(1600, dtype=np.int16))


def test_a_whole_recording_deepgram_cant_take_goes_to_the_backup():
    deepgram = recorded(lambda request: httpx.Response(503))
    pcm = np.zeros(1600, dtype=np.int16)
    assert stt.transcribe_recording(FallbackTranscriber(deepgram, ScriptedTranscriber(["heard"])), pcm) == "heard"


class Says:
    """A service for whole recordings that answers `text` (or raises it) once `when` is set."""

    def __init__(self, text, when=None):
        self.text, self.when, self.heard = text, when, []

    def session(self, expect=()):
        return BufferedSession(self._transcribe)

    def _transcribe(self, pcm):
        self.heard.append(pcm)
        if self.when:
            assert self.when.wait(5)
        if isinstance(self.text, Exception):
            raise self.text
        return self.text


def test_a_service_that_hangs_on_a_spoken_request_has_the_backup_asked_too():
    never = threading.Event()
    main, backup = Says("too late", never), Says("turn it off")
    try:
        assert stt.transcribe_recording(HedgedTranscriber(main, backup, after_s=0.01), b"1234") == "turn it off"
        assert main.heard == backup.heard == [b"1234"]
    finally:
        never.set()


def test_a_slow_service_still_wins_when_it_answers_before_the_backup_or_the_backup_fails():
    asked, never = threading.Event(), threading.Event()

    class Asked(Says):
        def _transcribe(self, pcm):
            asked.set()
            return super()._transcribe(pcm)

    try:
        slow = HedgedTranscriber(Says("slow", asked), Asked("never", never), after_s=0.01)
        assert stt.transcribe_recording(slow, b"12") == "slow"
    finally:
        never.set()
    asked.clear()
    slow = HedgedTranscriber(Says("slow", asked), Asked(ServiceError("down")), after_s=0.01)
    assert stt.transcribe_recording(slow, b"12") == "slow"


def test_a_prompt_service_never_has_the_backup_asked_and_one_that_fails_has_it_at_once():
    backup = Says("backup")
    assert stt.transcribe_recording(HedgedTranscriber(Says("prompt"), backup, after_s=5), b"12") == "prompt"
    assert backup.heard == []
    down = Says(ServiceError("down"))
    assert stt.transcribe_recording(HedgedTranscriber(down, backup, after_s=60), b"12") == "backup"
    with pytest.raises(ServiceError, match="backup down"):
        both = HedgedTranscriber(down, Says(ServiceError("backup down")), after_s=60)
        stt.transcribe_recording(both, b"12")


def test_a_recording_is_read_as_16_khz_samples_whatever_it_was():
    import io

    import soundfile

    t = np.linspace(0, 1.5, 72_000, endpoint=False)
    tone = (0.5 * np.sin(2 * np.pi * 300 * t)).astype("float32")
    voice = io.BytesIO()
    soundfile.write(voice, tone, 48_000, format="OGG", subtype="OPUS")  # as Telegram sends a voice message
    pcm = decode_recording(voice.getvalue())
    assert pcm.dtype == np.int16 and abs(len(pcm) - 24_000) < 400
    middle = pcm[4_000:-4_000].astype(np.float64) / 32767  # Opus overshoots a little at the edges
    assert 0.3 < np.sqrt(np.mean(middle**2)) < 0.42  # the same loudness, near enough: a 0.5 sine's RMS is 0.354
    with pytest.raises(ValueError, match="can't read the recording") as e:
        decode_recording(b"not audio at all")
    assert "BytesIO" not in str(e.value)


def test_voice_messages_go_to_deepgram_then_openai_as_requests_at_home_do(tmp_path, monkeypatch):
    from pathlib import Path

    from voice_assistant.config import load_config, with_keys
    from voice_assistant.wiring import make_recording_transcriber

    asked = []
    deepgram_up = [True]

    def deepgram(request):
        asked.append("deepgram")
        if not deepgram_up[0]:
            return httpx.Response(503)
        return httpx.Response(200, json={"results": {"channels": [{"alternatives": [{"transcript": "by Deepgram"}]}]}})

    def openai_transcribes(**kw):
        asked.append("openai")
        return types.SimpleNamespace(text="by OpenAI")

    openai = types.SimpleNamespace(audio=types.SimpleNamespace(transcriptions=types.SimpleNamespace(create=None)))
    openai.audio.transcriptions.create = openai_transcribes
    openai.with_options = lambda **kw: openai
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(deepgram)))
    shipped = load_config(Path(__file__).parents[1] / "config.toml", local=False)
    env = tmp_path / ".env"
    env.write_text("DEEPGRAM_API_KEY=x\nOPENAI_API_KEY=x\n")
    pcm = np.zeros(1600, dtype=np.int16)

    def heard(keys: set[str], client) -> str:
        cfg, _ = with_keys(shipped, keys | {"CARTESIA_API_KEY", "CEREBRAS_API_KEY"})
        return stt.transcribe_recording(make_recording_transcriber(cfg, env, client), pcm)

    both = {"DEEPGRAM_API_KEY", "OPENAI_API_KEY"}
    assert heard(both, openai) == "by Deepgram" and asked == ["deepgram"]
    deepgram_up[0] = False
    assert heard(both, openai) == "by OpenAI" and asked[1:] == ["deepgram", "openai"]
    assert heard({"OPENAI_API_KEY"}, openai) == "by OpenAI" and asked[-1] == "openai"
    deepgram_up[0] = True
    assert heard({"DEEPGRAM_API_KEY"}, None) == "by Deepgram"
    # A request said aloud has someone waiting: the backup is asked as soon as Deepgram is slow, not only if it fails.
    cfg, _ = with_keys(shipped, both | {"CARTESIA_API_KEY", "CEREBRAS_API_KEY"})
    assert isinstance(make_recording_transcriber(cfg, env, openai, spoken=True), HedgedTranscriber)


def test_the_choices_just_offered_go_to_deepgram_as_keyterms(monkeypatch):
    # "11 or 12?" answered at once loses its first sound: "twelve" comes through as "well" unless Deepgram expects it.
    from urllib.parse import parse_qs, urlsplit

    from voice_assistant.config import STTConfig

    urls = []
    monkeypatch.setattr(stt, "FluxSession", lambda url, key, has_backup=False: urls.append(url))
    monkeypatch.setattr(stt, "DeepgramSession", lambda url, key, model="": urls.append(url))
    stt.FluxTranscriber("k", STTConfig(provider="flux")).session(("12", "twelve"))
    stt.FluxTranscriber("k", STTConfig(provider="flux")).session()
    stt.DeepgramTranscriber("k", STTConfig(provider="deepgram", model="nova-2")).session(("12",))
    keyterms = [parse_qs(urlsplit(url).query).get("keyterm") for url in urls]
    assert keyterms == [["12", "twelve"], None, None]  # Nova-2 doesn't take them

    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"results": {"channels": [{"alternatives": [{"transcript": "twelve"}]}]}})

    assert stt.transcribe_recording(recorded(handler), np.zeros(1600, np.int16)) == "twelve"
    session = recorded(handler).session(("eleven", "living room"))
    session.feed(np.zeros(1600, np.int16).tobytes())
    session.finish()
    session.transcript()
    assert seen[0].url.params.get_list("keyterm") == []
    assert seen[1].url.params.get_list("keyterm") == ["eleven", "living room"]


class Expecting:
    def __init__(self):
        self.expected = []

    def session(self, expect=()):
        self.expected.append(expect)
        return BufferedSession(lambda pcm: "")


def test_every_request_leans_towards_the_households_own_words():
    """ "Turn off the AC, please" was heard as "the AV", which the house doesn't have."""
    inner = Expecting()
    stt.HouseholdWords(inner, lambda: ["TARS", "Alon", "AC"]).session(("11", "eleven", "AC"))
    assert inner.expected == [("11", "eleven", "AC", "TARS", "Alon")]  # what was just offered first, once each


def test_the_households_words_stop_at_fluxs_most():
    inner = Expecting()
    stt.HouseholdWords(inner, lambda: [f"w{i}" for i in range(150)]).session(("12",))
    assert len(inner.expected[0]) == stt.MAX_KEYTERMS and inner.expected[0][0] == "12"


def test_a_request_is_still_heard_when_the_words_cant_be_listed(capsys):
    inner = Expecting()

    def broken():
        raise OSError("voiceprints unreadable")

    stt.HouseholdWords(inner, broken).session(("yes",))
    assert inner.expected == [("yes",)] and "household's words" in capsys.readouterr().out


class FakeWhisper:
    def __init__(self, words=("Set a timer.",), fails=False, silence=()):
        self.words, self.fails, self.silence, self.heard = words, fails, silence, []

    def transcribe(self, audio, **options):
        if self.fails:
            raise RuntimeError("model file is broken\n" + "detail " * 100)
        self.heard.append((audio, options))
        segments = [types.SimpleNamespace(text=f" {w} ", no_speech_prob=0.1) for w in self.words]
        segments += [types.SimpleNamespace(text=f" {w} ", no_speech_prob=0.9) for w in self.silence]
        return iter(segments), None


@pytest.fixture
def whisper_models(monkeypatch):
    monkeypatch.setattr(stt, "_models", {})


def local(load, preload=False):
    from voice_assistant.config import STTConfig

    return stt.LocalTranscriber(STTConfig(provider="local", local_model="base.en"), load=load, preload=preload)


def test_on_this_machine_the_recording_is_written_down_once_it_s_over(whisper_models):
    whisper, loads = FakeWhisper(("Set a timer", "for ten minutes.")), []
    transcriber = local(lambda m: loads.append(m) or whisper)
    session = transcriber.session()
    session.feed(np.full(1600, 16384, np.int16).tobytes())
    assert session.transcript() == "Set a timer for ten minutes."
    audio, options = whisper.heard[0]
    assert audio.dtype == np.float32 and audio[0] == 0.5 and options["language"] == "en"
    assert options["vad_filter"] and not options["condition_on_previous_text"]
    local(lambda m: loads.append(m) or whisper).session().transcript()
    session.transcript()
    assert loads == ["base.en"]  # loaded once, for every transcriber in the process


def test_what_whisper_thinks_is_silence_is_not_heard(whisper_models):
    session = local(lambda m: FakeWhisper(("Lights off.",), silence=("You",))).session()
    session.feed(b"\x00\x01" * 160)
    assert session.transcript() == "Lights off."


def test_on_this_machine_nothing_said_is_nothing_heard_and_a_failure_is_a_service_s(whisper_models):
    transcriber = local(lambda m: FakeWhisper(fails=True))
    assert transcriber.session().transcript() == ""
    session = transcriber.session()
    session.feed(b"\x00\x01" * 160)
    with pytest.raises(ServiceError, match="local speech to text failed: model file is broken") as failed:
        session.transcript()
    assert len(str(failed.value)) < 220  # one short line, not the download's page of detail


def test_on_this_machine_the_model_loads_in_the_background_from_the_start(whisper_models):
    loaded = threading.Event()
    local(lambda m: loaded.set() or FakeWhisper(), preload=True)
    assert loaded.wait(2)


def test_a_model_that_won_t_load_in_the_background_is_one_line_not_a_traceback(whisper_models, capsys):
    def fails(name):
        raise OSError("couldn't reach huggingface.co\n" + "frame " * 200)

    transcriber = local(fails)
    transcriber._quiet_load()
    said = capsys.readouterr().out
    assert said.startswith("(speech to text's base.en didn't load: couldn't reach huggingface.co") and len(said) < 260


def test_a_server_at_home_is_asked_for_its_own_model_and_isn_t_metered(monkeypatch):
    from voice_assistant import usage
    from voice_assistant.config import STTConfig

    asked, metered = [], []
    monkeypatch.setattr(usage, "stt", lambda *a, **k: metered.append(a))
    client = types.SimpleNamespace(
        audio=types.SimpleNamespace(
            transcriptions=types.SimpleNamespace(
                create=lambda **kw: asked.append(kw) or types.SimpleNamespace(text=" Lights off.\n")
            )
        )
    )
    session = stt.OpenAITranscriber(client, STTConfig(provider="local", local_model="small.en"), at_home=True).session()
    session.feed(b"\x00\x01" * 160)
    assert session.transcript() == "Lights off." and asked[0]["model"] == "small.en" and metered == []


def test_on_this_machine_the_household_s_words_go_to_whisper_as_hotwords(whisper_models):
    whisper = FakeWhisper(("Turn off the Eight Sleep.",))
    session = local(lambda m: whisper).session(("TARS", "Eight Sleep"))
    session.feed(b"\x00\x01" * 160)
    session.transcript()
    assert whisper.heard[0][1]["hotwords"] == "TARS Eight Sleep"
    plain = local(lambda m: whisper).session()
    plain.feed(b"\x00\x01" * 160)
    plain.transcript()
    assert whisper.heard[1][1]["hotwords"] is None


def test_parakeet_hears_on_this_machine_by_default_from_its_own_folder(whisper_models, monkeypatch, tmp_path):
    from voice_assistant.config import STTConfig

    loads = []
    monkeypatch.setattr(stt, "_parakeet", lambda name, folder: loads.append((name, folder)) or FakeWhisper(("Hi.",)))
    session = stt.LocalTranscriber(STTConfig(provider="local"), preload=False, folder=tmp_path).session(("TARS",))
    session.feed(b"\x00\x01" * 160)
    assert session.transcript() == "Hi." and loads == [("parakeet-110m", tmp_path)]


def test_parakeet_answers_like_whisper_and_takes_no_hints():
    class Stream:
        def accept_waveform(self, rate, audio):
            self.heard = (rate, audio)

    class Recognizer:
        def create_stream(self):
            self.stream = Stream()
            return self.stream

        def decode_stream(self, stream):
            stream.result = types.SimpleNamespace(text=" Lights off. ")

    recognizer = Recognizer()
    segments, _ = stt._Parakeet(recognizer).transcribe(np.zeros(160, np.float32), hotwords="TARS")
    assert [s.text for s in segments] == ["Lights off."] and segments[0].no_speech_prob == 0.0
    assert recognizer.stream.heard[0] == 16000
    recognizer.decode_stream = lambda stream: setattr(stream, "result", types.SimpleNamespace(text=" "))
    assert stt._Parakeet(recognizer).transcribe(np.zeros(160, np.float32))[0] == []


def _archive(name: str, files) -> bytes:
    import io
    import tarfile

    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:bz2") as tar:
        for f in files:
            info = tarfile.TarInfo(f"{name}/{f}")
            info.size = 2
            tar.addfile(info, io.BytesIO(b"ok"))
    return packed.getvalue()


def _http(handler):
    import httpx

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_parakeet_is_downloaded_once_and_unpacked_into_its_folder(tmp_path):
    import httpx

    archive = stt.PARAKEET["parakeet-110m"]
    asked = []

    def handler(request):
        asked.append(str(request.url))
        return httpx.Response(200, content=_archive(archive, (*stt.PARAKEET_FILES, "test_wavs/0.wav")))

    where = stt.parakeet_model("parakeet-110m", tmp_path, _http(handler))
    assert where == tmp_path / "parakeet-110m" and asked == [f"{stt.PARAKEET_RELEASES}/{archive}.tar.bz2"]
    assert sorted(p.name for p in where.iterdir()) == sorted(stt.PARAKEET_FILES)
    assert [p.name for p in tmp_path.iterdir()] == ["parakeet-110m"]  # nothing half-done left behind
    stt.parakeet_model("parakeet-110m", tmp_path, _http(handler))
    assert len(asked) == 1


def test_a_parakeet_download_that_fails_says_what_to_do_and_leaves_nothing(tmp_path):
    import httpx

    with pytest.raises(ServiceError, match="check the network, or unpack"):
        stt.parakeet_model("parakeet-110m", tmp_path, _http(lambda request: httpx.Response(503)))
    archive = stt.PARAKEET["parakeet-0.6b"]
    wrong = _archive(archive, ("encoder.int8.onnx",))
    with pytest.raises(ServiceError, match="isn't the model it should be"):
        stt.parakeet_model("parakeet-0.6b", tmp_path, _http(lambda request: httpx.Response(200, content=wrong)))
    assert list(tmp_path.iterdir()) == []
    cut = _archive(archive, stt.PARAKEET_FILES)[:200]
    with pytest.raises(ServiceError, match="check the network, or unpack"):
        stt.parakeet_model("parakeet-0.6b", tmp_path, _http(lambda request: httpx.Response(200, content=cut)))
    assert list(tmp_path.iterdir()) == []


def test_a_model_that_can_t_be_downloaded_fails_the_request_not_tars(whisper_models, tmp_path, monkeypatch):
    def offline(name, folder):
        raise ServiceError("Couldn't download speech to text's parakeet-110m")

    from voice_assistant.config import STTConfig

    monkeypatch.setattr(stt, "_parakeet", offline)
    transcriber = stt.LocalTranscriber(STTConfig(provider="local"), preload=False, folder=tmp_path)
    transcriber._quiet_load()
    session = transcriber.session()
    session.feed(b"\x00\x01" * 160)
    with pytest.raises(ServiceError, match="local speech to text failed: Couldn't download"):
        session.transcript()
