"""The Household (wiring.py): the parts the processes share, each made the first time it's asked for, and only then;
and what each process asks it for, and doesn't."""

import dataclasses
import threading
from pathlib import Path

import pytest

from voice_assistant import entrypoints, wiring
from voice_assistant.config import load_config
from voice_assistant.reminders import Reminders
from voice_assistant.wiring import Household

REPO_CONFIG = Path(__file__).parents[1] / "config.toml"
PARTS = {"events", "presence", "speaker_id", "reminders", "skills", "feeds", "wishes", "myself"}


def config(log_events: bool = True, presence: bool = True, **parts):
    cfg = load_config(REPO_CONFIG, local=False)
    return dataclasses.replace(
        cfg,
        learning=dataclasses.replace(cfg.learning, log_events=log_events),
        presence=dataclasses.replace(cfg.presence, enabled=presence, people={"Alon": ["ca:fe:00:00:00:01"]}),
        speaker=dataclasses.replace(cfg.speaker, enabled=False),  # its model is a download
        **parts,
    )


def made(household: Household) -> set[str]:
    return set(vars(household)) & PARTS


@pytest.fixture
def factories(monkeypatch):
    """Each factory the household makes its parts with, recording that it was called, in order."""
    calls = []
    for name in ("make_event_log", "make_presence", "make_speaker_id", "make_skills", "make_feeds", "make_wishes"):
        real = getattr(wiring, name)
        monkeypatch.setattr(wiring, name, lambda *a, real=real, name=name: calls.append(name) or real(*a))
    real_myself = wiring.make_myself
    monkeypatch.setattr(wiring, "make_myself", lambda *a: calls.append("make_myself") or real_myself(*a))
    return calls


def test_a_household_makes_nothing_until_a_part_is_asked_for(tmp_path, factories):
    household = Household(config(), tmp_path)
    assert factories == [] and made(household) == set()
    assert not (tmp_path / "voice_data").exists()  # not even the event log's folder


def test_a_part_is_made_once_after_what_it_needs_and_nothing_else(tmp_path, factories):
    household = Household(config(), tmp_path)
    myself = household.myself
    asked = factories.copy()  # with [wishes] off, make_myself asks make_wishes again, as it always has
    assert asked[:3] == ["make_event_log", "make_wishes", "make_myself"] and set(asked[3:]) <= {"make_wishes"}
    assert household.myself is myself and factories == asked
    assert household.presence is not None and factories == [*asked, "make_presence"]
    assert factories.count("make_event_log") == 1
    assert made(household) == {"events", "wishes", "myself", "presence"}


def test_the_reminders_are_the_tables_on_the_event_log_and_none_with_them_off(tmp_path):
    household = Household(config(), tmp_path)
    assert isinstance(household.reminders, Reminders) and household.reminders.store is household.events.store
    assert isinstance(Household(config(log_events=False), tmp_path).reminders, Reminders)  # recording off: still there
    cfg = config()
    off = Household(dataclasses.replace(cfg, reminders=dataclasses.replace(cfg.reminders, enabled=False)), tmp_path)
    assert off.reminders is None and made(off) == {"reminders"}  # the event log isn't needed to know that


def test_with_recording_off_the_database_and_every_part_kept_in_it_are_still_there(tmp_path):
    """[learning] log_events only says whether wakes and audio are recorded: what's kept in the database works."""
    household = Household(config(log_events=False), tmp_path)
    assert household.events is not None and household.events.record is False
    assert all(getattr(household, part) is not None for part in PARTS - {"speaker_id", "wishes"})


def test_every_part_made_starts_no_thread_and_opens_no_device(tmp_path, monkeypatch):
    def no_device(*a, **kw):
        raise AssertionError("a household part opened an audio device")

    monkeypatch.setattr("voice_assistant.audio.Microphone", no_device)
    monkeypatch.setattr("voice_assistant.audio.Speaker", no_device)
    before = set(threading.enumerate())
    household = Household(config(), tmp_path)
    for part in sorted(PARTS):
        getattr(household, part)
    assert made(household) == PARTS
    assert set(threading.enumerate()) == before
    assert household.presence.board.store is household.events.store  # who's home is read, never asked for


@pytest.fixture
def households(monkeypatch):
    """The Household each entrypoint makes, kept to see what it was asked for."""
    kept = []

    class Kept(Household):
        def __init__(self, cfg, root):
            super().__init__(cfg, root)
            kept.append(self)

    monkeypatch.setattr(entrypoints, "Household", Kept)
    monkeypatch.setattr(entrypoints, "start_heartbeat", lambda *a: None)
    return kept


class Stop(Exception):
    """Raised where a test has seen enough of an entrypoint: before it opens a device or talks to a service."""


def test_the_web_ui_asks_for_the_event_log_the_voices_the_reminders_and_whos_home_only(
    tmp_path, monkeypatch, households
):
    from voice_assistant import webui

    def serve(log, host, port, **kw):
        raise Stop(kw)

    def no_device(*a, **kw):
        raise AssertionError("the web UI opened an audio device")

    monkeypatch.setattr(webui, "serve", serve)
    monkeypatch.setattr(entrypoints, "pair_source", lambda cfg, root: None)
    monkeypatch.setattr(entrypoints, "Microphone", no_device)
    monkeypatch.setattr(entrypoints, "start_presence", no_device)
    with pytest.raises(Stop) as served:
        entrypoints.web_ui(config(), tmp_path, "127.0.0.1", 0)
    (household,) = households
    assert made(household) == {"events", "speaker_id", "reminders", "presence"}
    assert served.value.args[0]["reminders"] is household.reminders


@pytest.mark.parametrize(("push_to_talk", "reminders"), [(False, {"reminders"}), (True, set())])
def test_the_assistant_asks_for_every_part_but_the_reminders_with_push_to_talk(
    tmp_path, monkeypatch, households, push_to_talk, reminders
):
    def pipeline(*a, **kw):
        raise Stop(kw)

    monkeypatch.setattr(entrypoints, "make_pipeline", pipeline)
    with pytest.raises(Stop) as asked:
        entrypoints.run(config(), push_to_talk, tmp_path)
    (household,) = households
    assert made(household) == (PARTS - {"reminders"}) | reminders
    kw = asked.value.args[0]
    assert (kw["skills"], kw["feeds"], kw["myself"]) == (household.skills, household.feeds, household.myself)
    assert (kw["reminders"] is None) == push_to_talk


def test_typed_questions_ask_for_neither_the_voices_nor_the_reminders(tmp_path, monkeypatch, households):
    def pipeline(*a, **kw):
        raise Stop(kw)

    monkeypatch.setattr(entrypoints, "make_pipeline", pipeline)
    with pytest.raises(Stop):
        entrypoints.typed(config(), tmp_path)
    (household,) = households
    assert made(household) == PARTS - {"speaker_id", "reminders"}


def test_the_devices_skills_wait_on_are_followed_and_told_to_the_clock(monkeypatch, tmp_path):
    """The house as make_home makes it, its devices behind the hub: not devices made for the test."""
    from types import SimpleNamespace

    from voice_assistant import hass, wiring

    (tmp_path / ".env").write_text("HOME_ASSISTANT_TOKEN=t\n")
    monkeypatch.setattr(hass.HomeAssistant, "states", lambda self: [])
    told, done = [], threading.Event()

    def follow(url, token, entities, on_state, on_subscribed, on_new):
        assert entities == ["lock.front"]
        on_subscribed()
        on_new({"entity_id": "lock.front", "state": "unlocked", "attributes": {}})
        done.set()

    monkeypatch.setattr(hass, "follow", follow)
    devices = [{"name": "front door", "entity": "lock.front"}]
    cfg = load_config(REPO_CONFIG, local=False)
    cfg = dataclasses.replace(cfg, home=dataclasses.replace(cfg.home, url="http://ha:8123", devices=devices))
    home = wiring.make_home(cfg, tmp_path)
    clock = SimpleNamespace(say="aloud", saw=lambda name, status: told.append((name, status)))
    wiring.follow_devices(cfg, tmp_path, home, clock)
    assert done.wait(5) and told == [("front door", "front door: unlocked")]


def test_the_event_log_tars_runs_with_caps_near_misses_as_config_says(tmp_path):
    import numpy as np

    from voice_assistant.wiring import Household

    cfg = load_config(REPO_CONFIG, local=False)
    cfg = dataclasses.replace(cfg, learning=dataclasses.replace(cfg.learning, near_misses_an_hour=2))
    log = Household(cfg, tmp_path).events
    for i in range(6):
        log.add_near_miss(np.zeros(1600, dtype=np.int16), 0.1 * i, ts=1_800_000_000.0 + 60 * i)
    kept = log.store.row("SELECT COUNT(*) AS n FROM events WHERE audio IS NOT NULL")["n"]
    assert kept == 2


def test_everything_at_home_is_built_with_an_empty_env_and_speaks_at_every_body_s_rate(tmp_path, monkeypatch):
    from voice_assistant import stt, tts

    (tmp_path / ".env").write_text("")
    (tmp_path / "config.toml").write_text(
        '[stt]\nprovider = "local"\n[tts]\nprovider = "piper"\n[llm]\nlocal_model = "qwen3:4b-instruct"\n'
        'local_url = "http://192.168.1.20:11434/v1"\ncerebras_model = ""'
    )
    voices = tmp_path / tts.PIPER_FOLDER
    voices.mkdir(parents=True)
    for name in ("en_US-joe-medium.onnx", "en_US-joe-medium.onnx.json"):
        (voices / name).write_bytes(b"")
    piper = type("Voice", (), {"config": type("C", (), {"sample_rate": 22050})})()
    monkeypatch.setattr(tts, "_piper", lambda path: piper)
    monkeypatch.setattr(stt, "_whisper", lambda name: object())
    monkeypatch.setattr(stt, "_parakeet", lambda name, folder: object())
    monkeypatch.setattr(stt, "_models", {})
    cfg = load_config(tmp_path / "config.toml")

    transcriber, brain, voice = wiring.make_pipeline(cfg, tmp_path)
    assert isinstance(transcriber, stt.LocalTranscriber) and voice.sample_rate == 24000  # as a body plays it
    (home,) = brain._quick
    assert home.at_home and home.model == "qwen3:4b-instruct" and str(home.client.base_url).startswith("http://192.")
    assert brain._client is None  # nothing in the cloud to hand over to
    assert isinstance(wiring.make_recording_transcriber(cfg, tmp_path / ".env", None), stt.LocalTranscriber)


def test_the_phrases_already_made_keep_their_folder_unless_the_voice_is_piper_s(tmp_path):
    import hashlib
    import json

    from voice_assistant.config import TTSConfig

    cfg = load_config(REPO_CONFIG, local=False)
    new = ("piper_voice", "local_url")
    before = {k: v for k, v in dataclasses.asdict(cfg.tts).items() if k not in new}  # as main hashed them
    old = hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()[:12]
    assert wiring.phrase_folder(cfg, tmp_path).name == old
    piper = dataclasses.replace(cfg, tts=TTSConfig(provider="piper"))
    other = dataclasses.replace(cfg, tts=TTSConfig(provider="piper", piper_voice="en_US-bryce-medium"))
    assert wiring.phrase_folder(piper, tmp_path) != wiring.phrase_folder(other, tmp_path)
    mac = dataclasses.replace(cfg, tts=TTSConfig(provider="local", local_url="http://mac:8103/v1"))
    pc = dataclasses.replace(cfg, tts=TTSConfig(provider="local", local_url="http://pc:8103/v1"))
    assert wiring.phrase_folder(mac, tmp_path) != wiring.phrase_folder(pc, tmp_path)


def test_hearing_on_another_machine_at_home_goes_to_its_server_for_requests_and_voice_messages(tmp_path):
    from voice_assistant import stt
    from voice_assistant.config import STTConfig

    cfg = dataclasses.replace(
        load_config(REPO_CONFIG, local=False),
        stt=STTConfig(provider="local", local_url="http://192.168.1.20:8101/v1", local_model="small.en"),
    )
    spoken = wiring.home_transcriber(cfg)
    assert isinstance(spoken, stt.OpenAITranscriber) and spoken._model == "small.en" and spoken._at_home
    assert str(spoken._client.base_url).startswith("http://192.168.1.20:8101/v1")
    message = wiring.make_recording_transcriber(cfg, tmp_path / ".env", None)
    assert isinstance(message, stt.OpenAITranscriber) and message._client.timeout.read > spoken._client.timeout.read
    assert wiring.home_transcriber(dataclasses.replace(cfg, stt=STTConfig(provider="local"))) is None


def test_a_voice_from_a_server_at_home_needs_no_key_and_isn_t_metered(tmp_path, monkeypatch):
    import types

    from voice_assistant import tts, usage

    (tmp_path / ".env").write_text("")
    (tmp_path / "config.toml").write_text(
        '[stt]\nprovider = "local"\n[tts]\nprovider = "local"\nlocal_url = "http://192.168.1.20:8103/v1"\n'
        'model = "mlx-community/Kokoro-82M-bf16"\nvoice = "am_michael"\ninstructions = "Dry."\n'
        '[llm]\nlocal_model = "qwen3:4b-instruct"\ncerebras_model = ""'
    )
    cfg, _ = wiring.with_keys(load_config(tmp_path / "config.toml"), {})
    loads = []
    monkeypatch.setattr(tts.OpenAISpeech, "_load", lambda self, client: loads.append(client))
    voice = wiring.make_voice(cfg, tmp_path / ".env")
    assert isinstance(voice, tts.OpenAISpeech) and str(voice._client.base_url) == "http://192.168.1.20:8103/v1/"
    asked, metered = [], []
    monkeypatch.setattr(usage, "tts", lambda *a: metered.append(a))

    class Answer:
        def __enter__(self):
            return types.SimpleNamespace(iter_bytes=lambda size: iter([b"\x00\x00" * 8]))

        def __exit__(self, *_):
            return False

    speech = types.SimpleNamespace(create=lambda **kw: asked.append(kw) or Answer())
    voice._client = types.SimpleNamespace(
        audio=types.SimpleNamespace(speech=types.SimpleNamespace(with_streaming_response=speech))
    )
    assert list(voice.stream("Hi.")) == [b"\x00\x00" * 8] and metered == [] and len(loads) == 1
    assert asked == [
        {"model": "mlx-community/Kokoro-82M-bf16", "voice": "am_michael", "input": "Hi.", "response_format": "pcm"}
    ]
    list(voice.stream("Hey TARS, the AC is off. TARSIER."))
    assert asked[1]["input"] == "Hey Tars, the AC is off. TARSIER."  # said as a name, not spelled out


def test_a_voice_at_home_needs_its_address(tmp_path):
    from voice_assistant.config import ConfigError

    for url in ("", "mac:8103"):
        (tmp_path / "config.toml").write_text(f'[tts]\nprovider = "local"\nlocal_url = "{url}"\n')
        with pytest.raises(ConfigError, match="provider local needs local_url"):
            load_config(tmp_path / "config.toml")


def test_a_server_at_home_is_asked_for_its_own_names(tmp_path):
    from voice_assistant.config import ConfigError

    for section, match in (
        ('[stt]\nprovider = "local"\nlocal_url = "http://mac:8103/v1"\n', "the name local_url's server knows"),
        ('[tts]\nprovider = "local"\nlocal_url = "http://mac:8103/v1"\nmodel = "sonic-3.6"\n', "the server's model"),
    ):
        (tmp_path / "config.toml").write_text(section)
        with pytest.raises(ConfigError, match=match):
            load_config(tmp_path / "config.toml")
