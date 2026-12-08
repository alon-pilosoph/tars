"""Recording sessions: the scripts, the check on each take, the sessions and their takes (recording.py); the
assistant's take desk (takes.py) and the socket the web UI asks it over (control.py); the assistant held by a
session; and the recording page's API (webui.py)."""

import base64
import random
import shutil
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from voice_assistant import control
from voice_assistant.audio import SAMPLE_RATE, MicrophoneError, wav_bytes
from voice_assistant.commands import DeviceWords
from voice_assistant.control import Refused
from voice_assistant.recording import (
    CUT_OFF,
    HOUSE,
    LOUD,
    MOST_COMMANDS,
    NO_SPEECH,
    NOTHING,
    QUIET,
    SHORT,
    SILENCE,
    TAP,
    VOICE,
    WAKE,
    WAKE_PHRASE,
    Sessions,
    check,
    house_script,
    minutes,
    voice_script,
    wake_script,
)
from voice_assistant.takes import BUSY, GONE, MUTED, TakeDesk
from voice_assistant.wake import DUE
from voice_assistant.webui import create_app

from .conftest import make_assistant


def take_audio(speech_s=1.0, before_s=0.5, after_s=0.5, loudness=0.2, room=0.001, seed=0) -> bytes:
    """Room noise, then a voice-like tone for `speech_s`, then room noise: 16 kHz int16 PCM."""
    rng = np.random.default_rng(seed)

    def n(s):
        return int(s * SAMPLE_RATE)

    t = np.arange(n(speech_s)) / SAMPLE_RATE
    voice = loudness * np.sin(2 * np.pi * 180 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 3 * t))
    x = np.concatenate([np.zeros(n(before_s)), voice, np.zeros(n(after_s))])
    x += rng.normal(0, room, len(x))
    return (np.clip(x, -1, 0.99997) * 32768).astype(np.int16).tobytes()


# ---------- The check ----------


def test_a_clear_take_is_fine():
    assert check(take_audio(), SILENCE) is None


@pytest.mark.parametrize(
    "pcm, stopped, problem",
    [
        (None, NO_SPEECH, NOTHING),
        (take_audio(speech_s=0.0), SILENCE, NOTHING),  # only the room
        (take_audio(loudness=1.2), SILENCE, LOUD),  # clipped
        (take_audio(before_s=0.0), SILENCE, CUT_OFF),  # already talking when it started: the start is missing
        (take_audio(after_s=0.0), TAP, CUT_OFF),  # tapped mid-word
        (take_audio(speech_s=0.2), SILENCE, SHORT),
        (take_audio(loudness=0.012), SILENCE, QUIET),
    ],
    ids=["none", "room only", "clipped", "start cut", "tapped mid-word", "short", "quiet"],
)
def test_what_makes_a_take_worth_doing_again(pcm, stopped, problem):
    assert check(pcm, stopped) == problem


def test_tapping_after_a_pause_isnt_cutting_it_off():
    assert check(take_audio(after_s=0.5), TAP) is None


def test_quiet_is_fine_when_the_prompt_asks_for_it():
    soft = take_audio(loudness=0.012)
    assert check(soft, SILENCE) == QUIET
    assert check(soft, SILENCE, quiet_ok=True) is None


# ---------- Scripts ----------

DEVICES = [  # as the house made them (commands.device_words)
    DeviceWords("front_door", "front door", ("status", "lock", "unlock"), False),
    DeviceWords("ac", "AC", ("status", "on", "off", "set"), True),  # a plugin's, which says it takes a temperature
    DeviceWords("bedroom_ac", "bedroom AC", ("status", "on", "off", "set"), True),
    DeviceWords("tv", "TV", ("status", "on", "off", "do"), False),
    DeviceWords("boiler", "boiler", ("status", "on", "off"), False),
    DeviceWords("temperature", "temperature", ("status", "history"), False),
]


def test_the_house_script_asks_for_everything_each_device_does_and_mixes_in_what_mustnt_count():
    prompts = house_script(DEVICES, random.Random(1))
    commands = [p for p in prompts if p.means]
    means = {p.means.split(":")[0] for p in commands}
    assert means == {
        "front door|lock", "front door|unlock", "front door|locked",
        "AC|on", "AC|off", "AC|set",
        "bedroom AC|on", "bedroom AC|off", "bedroom AC|set",
        "TV|on", "TV|off",
        "boiler|on", "boiler|off",
    }  # fmt: skip
    for p in commands:
        name = p.means.split("|")[0]
        assert name.lower() in p.say.lower()
    assert len({p.id for p in prompts}) == len(prompts)
    not_commands = [p for p in prompts if p.means == ""]
    assert len(not_commands) == 9  # three that name a device without asking, six plain requests
    assert any(p.how for p in commands) and all(p.quiet == (p.how.startswith(("Quietly", "From"))) for p in prompts)


def test_a_big_house_is_sampled_not_recorded_whole():
    devices = [DeviceWords(f"light_{n}", f"light {n}", ("status", "on", "off"), False) for n in range(40)]
    assert len([p for p in house_script(devices, random.Random(2)) if p.means]) == MOST_COMMANDS


def test_the_voice_script_has_enough_to_enroll_all_plain_talking():
    prompts = voice_script()
    assert len(prompts) >= 10 and len({p.id for p in prompts}) == len(prompts)
    assert not any(p.quiet or p.how for p in prompts) and all(p.means is None for p in prompts)


def test_the_wake_script_says_hey_tars_everywhere_its_said_and_lookalikes_it_mustnt_wake_to():
    prompts = wake_script(on_device=True)
    wakes = [p for p in prompts if p.means == WAKE_PHRASE]
    assert len(wakes) >= 30 and all(p.say.lower().startswith("hey tars") for p in wakes)
    assert {p.how for p in wakes} >= {"", "From across the room", "In one breath, as you'd ask"}
    lookalikes = [p for p in prompts if p.means == "" and not p.seconds]
    assert lookalikes and not any("hey tars" in p.say.lower() for p in lookalikes)
    assert len({p.id for p in prompts}) == len(prompts)
    room = [p for p in prompts if p.seconds]
    assert len(room) == 3 and all(p.means == "" for p in room)


def test_on_a_device_each_take_from_across_the_room_counts_down_first_so_it_can_be_put_down():
    far = [p for p in wake_script(on_device=True) if p.how == "From across the room"]
    assert far and all(p.countdown == 4 for p in far)
    assert not any(p.countdown for p in wake_script(on_device=True) if p.how != "From across the room")
    assert not any(p.countdown for p in wake_script(on_device=False))  # the speakerphone stays where it is


def test_the_weak_spots_wake_test_is_far_and_over_people_enough_to_tell_models_apart():
    prompts = wake_script(on_device=True, weak_spots=True)
    wakes = [p for p in prompts if p.means == WAKE_PHRASE]
    far = [p for p in wakes if p.how == "From across the room"]
    talking = [p for p in wakes if p.how == "While other people are talking nearby"]
    assert len(far) == len(talking) == 30 and len(wakes) == 60
    lookalikes = [p for p in prompts if p.means == ""]
    assert len(lookalikes) == 16 and not any("hey tars" in p.say.lower() for p in lookalikes)
    assert sum(p.how.startswith("From across the room") for p in lookalikes) == 8
    assert all(p.countdown == 4 for p in prompts if p.how.startswith("From across the room"))  # so it can be put down
    assert not any(p.countdown for p in wake_script(on_device=False, weak_spots=True))
    assert not any(p.seconds for p in prompts) and len({p.id for p in prompts}) == len(prompts)


def test_on_tars_s_speakerphone_the_wake_script_has_no_minute_of_the_room():
    # The speakerphone ends a take at a pause; its room is measured from the near misses TARS keeps anyway.
    assert not any(p.seconds for p in wake_script(on_device=False))
    assert minutes(wake_script(on_device=True)) > minutes(wake_script(on_device=False))


def test_a_minute_of_the_room_is_fine_with_nobody_speaking_but_not_when_nothing_came():
    room = take_audio(speech_s=0.0, before_s=30.0, after_s=30.0)
    assert check(room, SILENCE, timed=True) is None
    assert check(bytes(len(room)), SILENCE, timed=True) == NOTHING
    assert check(None, SILENCE, timed=True) == NOTHING


# ---------- Sessions ----------


@pytest.fixture
def sessions(log):
    now = [1000.0]
    s = Sessions(log.store, clock=lambda: now[0])
    s.now = now
    return s


def make_session(sessions, kind=VOICE):
    token = sessions.create(kind, "Alon", voice_script()[:3])
    return token, sessions.open(token)


def test_a_link_works_for_a_day_and_not_after_its_session_finishes(sessions):
    token, _ = make_session(sessions)
    assert sessions.open("not-the-token") is None
    sessions.now[0] += 23 * 3600
    assert sessions.open(token)
    sessions.now[0] += 2 * 3600
    assert sessions.open(token) is None


def test_a_redo_replaces_the_take_and_its_audio(sessions, log):
    _, session = make_session(sessions)
    prompt = sessions.prompts(session)[0]
    first = sessions.add_take(session, prompt, take_audio(), SILENCE)
    second = sessions.add_take(session, prompt, take_audio(loudness=0.012), SILENCE)
    assert [t["id"] for t in sessions.takes(session["id"])] == [second["id"]]
    assert second["problem"] == QUIET and second["seconds"] == pytest.approx(2.0)
    assert not (log.folder / first["audio"]).exists() and (log.folder / second["audio"]).exists()


def test_nothing_heard_is_a_take_without_audio(sessions):
    _, session = make_session(sessions)
    take = sessions.add_take(session, sessions.prompts(session)[0], None, NO_SPEECH)
    assert take["audio"] is None and take["problem"] == NOTHING


def test_a_session_finishes_once_every_prompt_has_a_take_or_was_skipped(sessions):
    token, session = make_session(sessions)
    first, second, third = sessions.prompts(session)
    sessions.add_take(session, first, take_audio(), SILENCE)
    sessions.skip(session, second.id)
    sessions.skip(session, second.id)  # twice is once
    assert not sessions.finish(session)
    sessions.add_take(session, third, take_audio(), SILENCE)
    assert sessions.finish(session) and not sessions.finish(session)  # what follows runs once
    assert sessions.open(token) is None


def test_takes_worth_redoing_dont_stop_a_session_finishing(sessions):
    """The page suggests redoing a take that's too quiet or heard nothing, but keeping it is the person's call."""
    token, session = make_session(sessions)
    first, second, third = sessions.prompts(session)
    assert sessions.add_take(session, first, take_audio(loudness=0.012), SILENCE)["problem"] == QUIET
    assert sessions.add_take(session, second, None, NO_SPEECH)["problem"] == NOTHING
    sessions.add_take(session, third, take_audio(), SILENCE)
    assert sessions.finish(session) and sessions.open(token) is None


def test_a_phrase_left_for_later_and_recorded_after_all_isnt_left_for_later_any_more(sessions):
    token, session = make_session(sessions)
    first, second, _ = sessions.prompts(session)
    sessions.skip(session, first.id)
    sessions.skip(session, second.id)
    sessions.add_take(session, first, take_audio(), SILENCE)  # came back to it
    assert sessions.public(sessions.open(token))["skipped"] == [second.id]


def test_a_wake_test_link_lasts_a_week_and_others_a_day(sessions):
    wake = sessions.create(WAKE, "Alon", wake_script(on_device=True)[:2], device="Alon's phone")
    voice = sessions.create(VOICE, "Alon", voice_script()[:2])
    sessions.now[0] += 2 * 24 * 3600  # two days on
    assert sessions.open(wake) and not sessions.open(voice)
    sessions.now[0] += 6 * 24 * 3600
    assert not sessions.open(wake)


def test_the_page_isnt_told_what_a_command_means(sessions):
    token = sessions.create(HOUSE, "Alon", house_script(DEVICES, random.Random(3)))
    public = sessions.public(sessions.open(token))
    assert public["title"] == "House commands" and public["person"] == "Alon"
    assert all(set(p) == {"id", "say", "how", "seconds", "countdown"} for p in public["prompts"])
    assert public["minutes"] >= 1 and public["takes"] == [] and public["skipped"] == []


def test_a_house_session_says_its_recordings_stay_on_the_pi(sessions):
    public = sessions.public(sessions.open(sessions.create(HOUSE, "Alon", house_script(DEVICES, random.Random(3)))))
    assert "Your recordings stay on the Pi: none of them is sent anywhere." in public["about"]
    assert "kept on the Pi" in public["after"]
    assert "Deepgram" not in public["about"] + public["after"] and "cloud" not in public["about"] + public["after"]


def test_a_house_session_made_for_the_cloud_says_before_it_starts_its_recordings_go_to_deepgram(sessions):
    token = sessions.create(HOUSE, "Alon", house_script(DEVICES, random.Random(3)), cloud=True)
    public = sessions.public(sessions.open(token))
    assert public["title"] == "House commands"
    assert "kept on the Pi" in public["about"] and "stay on the Pi" not in public["about"]
    assert "each one is also sent to Deepgram, a speech to text service in the cloud" in public["about"]
    assert "when they're measured" in public["about"]  # when: not while they're recorded
    assert "kept on the Pi" in public["after"]
    assert "when they're measured, each one is also sent to Deepgram, in the cloud" in public["after"]


def test_a_voice_session_never_goes_to_the_cloud(sessions):
    with pytest.raises(ValueError, match="never go to the cloud"):
        sessions.create(VOICE, "Alon", voice_script()[:3], cloud=True)


def test_an_unknown_kind_of_session_is_refused(sessions):
    with pytest.raises(ValueError):
        sessions.create("karaoke", "Alon", [])


# ---------- The take desk ----------


def recording_thread(desk, pcm, stopped=SILENCE, wait_for_tap=False):
    """The assistant's side: picks up one take, 'beeps', records, ends it."""

    def run():
        take = None
        while take is None:
            take = desk.next(0.05)
        if desk.recording(take):
            if wait_for_tap:
                take.stop.wait(2)
            desk.ended(take, pcm, stopped)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def test_a_take_is_answered_once_recording_and_its_audio_fetched_when_it_ends():
    desk, pcm = TakeDesk(), take_audio()
    recording_thread(desk, pcm, wait_for_tap=True)
    take = desk.ask()
    assert desk.state(take)["state"] == "recording" and desk.held()
    done = desk.finish(take.id)  # the tap
    assert done["state"] == "done" and done["stopped"] == SILENCE
    assert base64.b64decode(done["pcm"]) == pcm and done["seconds"] == pytest.approx(len(pcm) / 2 / SAMPLE_RATE)


def test_a_take_nobody_picks_up_is_refused_as_busy_and_never_recorded():
    desk = TakeDesk()
    with pytest.raises(Refused) as e:
        desk.ask(pickup_s=0.05)
    assert e.value.why == BUSY
    late = desk.next(0.05)
    assert late is None  # the assistant, back from its conversation, skips it


def test_a_take_long_forgotten_is_gone():
    desk = TakeDesk()
    with pytest.raises(Refused) as e:
        desk.find(99)
    assert e.value.why == GONE


def test_the_hold_lapses_unless_the_page_keeps_asking():
    now = [0.0]
    desk = TakeDesk(clock=lambda: now[0])
    desk.hold(seconds=180)
    now[0] = 179
    assert desk.held()
    now[0] = 181
    assert not desk.held()
    desk.hold()
    desk.release()
    assert not desk.held()


def test_each_session_holds_tars_on_its_own():
    desk = TakeDesk()
    desk.hold("1")
    desk.hold("2")
    desk.release("1")  # one page leaves: the other still holds it, so a "hey TARS" prompt doesn't wake it
    assert desk.held()
    desk.release("2")
    assert not desk.held()


def test_take_ids_dont_start_again_after_a_restart():
    # The web UI outlives the assistant and remembers takes by their id: a new run's mustn't be an old one's.
    assert TakeDesk()._ids.__next__() != TakeDesk()._ids.__next__()


# ---------- The socket ----------


@pytest.fixture
def short_folder():
    folder = Path(tempfile.mkdtemp(dir="/tmp"))  # a Unix socket's path must be short (about 100 characters)
    yield folder
    shutil.rmtree(folder)


def test_a_request_and_its_answer_over_the_socket(short_folder):
    def refuse(_):
        raise Refused(MUTED)

    server = control.Server(short_folder, {"echo": lambda r: {"ok": True, "got": r["x"]}, "no": refuse})
    try:
        assert control.ask(short_folder, "echo", x=[1, "two"])["got"] == [1, "two"]
        with pytest.raises(Refused) as e:
            control.ask(short_folder, "no")
        assert e.value.why == MUTED
        with pytest.raises(Refused):
            control.ask(short_folder, "nonsense")
        assert (short_folder / control.SOCKET).stat().st_mode & 0o077 == 0  # this user's only
    finally:
        server.close()
    with pytest.raises(control.Unavailable):
        control.ask(short_folder, "echo", x=1)


# ---------- The assistant, held ----------


def test_held_it_records_takes_instead_of_listening_for_its_name():
    pcm = take_audio()
    assistant, _ = make_assistant([pcm], [])
    ops = assistant.control_ops()
    ops["hold"]({})
    answers = {}

    def page():
        answers["record"] = ops["record"]({})
        answers["stop"] = ops["stop"]({"id": answers["record"]["id"]})
        ops["release"]({})

    threading.Thread(target=page, daemon=True).start()
    assert assistant._wait_held() is None  # until the page let go
    assert answers["stop"]["id"] == answers["record"]["id"]  # answered with the take it then stopped
    assert base64.b64decode(answers["stop"]["pcm"]) == pcm and answers["stop"]["stopped"] == SILENCE
    assert assistant.body.pauses == 1  # the beep, with the mic shut
    assert assistant.talk().startswith("listening")


def test_held_a_microphone_that_s_gone_still_ends_tars():
    assistant, _ = make_assistant([], [])
    assistant.control_ops()["hold"]({})

    def gone():
        raise MicrophoneError("gone")

    assistant.body.discard = gone
    with pytest.raises(MicrophoneError):
        assistant._wait_held()


def test_tapped_mid_sentence_what_was_said_so_far_is_the_take():
    assistant, _ = make_assistant([], [])
    part = take_audio(speech_s=0.5, after_s=0.0)

    def record(on_audio=None, stop=None, **kw):
        on_audio(part)
        while not stop():
            time.sleep(0.01)
        # None: the recorder's answer to a stop

    assistant.body.record = record
    started = threading.Thread(target=lambda: assistant._take(assistant.takes.next(2)), daemon=True)
    started.start()
    t = assistant.takes.ask()
    done = assistant.takes.finish(t.id)
    assert base64.b64decode(done["pcm"]) == part and done["stopped"] == TAP


def test_muted_no_take_is_recorded_and_held_whats_due_is_still_said(monkeypatch):
    assistant, _ = make_assistant([], [])
    assistant.mute(True)
    with pytest.raises(Refused) as e:
        assistant.control_ops()["record"]({})
    assert e.value.why == MUTED
    assistant.mute(False)
    assistant.takes.hold()
    assert assistant.talk().startswith("ignored: a recording session")
    due = iter([False, True])
    monkeypatch.setattr(assistant, "_due", lambda: next(due, False))
    assert assistant._wait_held() == DUE


# ---------- The page's API ----------


class FakeAssistant:
    """control.ask, as an assistant that records `pcm` for every take, or refuses with `why`."""

    def __init__(self, pcm=None, why=None):
        self.pcm, self.why, self.asked, self.ids = pcm or take_audio(), why, [], 0
        self.sessions = []  # the session each op was asked for

    def __call__(self, op, **args):
        self.asked.append(op)
        self.sessions.append(args.get("session"))
        if self.why == "down":
            raise control.Unavailable("no socket")
        if self.why and op == "record":
            raise Refused(self.why)
        if op == "record":
            self.ids += 1
            return {"ok": True, "id": self.ids, "state": "recording", "seconds": 0.0, "level": 0.0}
        if op == "status":
            return {"ok": True, "id": args["id"], "state": "done", "seconds": 2.0, "level": 0.0}
        if op == "stop":
            pcm = base64.b64encode(self.pcm).decode()
            return {"ok": True, "id": args["id"], "state": "done", "seconds": 2.0, "pcm": pcm, "stopped": SILENCE}
        return {"ok": True}


def page(log, fake=None, finished=None):
    fake = fake or FakeAssistant()
    client = TestClient(create_app(log, ask=fake, finished=finished), base_url="http://tars.local:8080")
    return client, fake


def test_a_take_id_the_assistant_gives_again_isnt_an_old_take(log):
    # Should an id come round again, say after a restart, the new take is recorded, not the old one shown.
    token = Sessions(log.store).create(VOICE, "Alon", voice_script()[:2])
    client, fake = page(log)
    first, second = client.get(f"/api/session/{token}").json()["prompts"]
    a = client.post(f"/api/session/{token}/record", json={"prompt": first["id"]}).json()
    client.get(f"/api/session/{token}/record/{a['id']}")
    fake.ids = 0
    b = client.post(f"/api/session/{token}/record", json={"prompt": second["id"]}).json()
    assert b["id"] == a["id"]
    heard = client.get(f"/api/session/{token}/record/{b['id']}").json()
    assert heard["take"]["prompt"] == second["id"]
    sessions = Sessions(log.store)
    kept = sorted(t["prompt"] for t in sessions.takes(sessions.open(token)["id"]))
    assert kept == sorted([first["id"], second["id"]])


def test_holds_and_releases_are_by_session(log):
    token = Sessions(log.store).create(VOICE, "Alon", voice_script()[:2])
    client, fake = page(log)
    session_id = Sessions(log.store).open(token)["id"]
    client.post(f"/api/session/{token}/begin")
    client.post(f"/api/session/{token}/leave")
    assert list(zip(fake.asked, fake.sessions, strict=True)) == [("hold", session_id), ("release", session_id)]


def test_enrolling_waits_for_a_regroup_of_the_voices(log):
    # A finished voice session changes the voices, so it waits its turn behind a regroup, and the other way round.
    token = Sessions(log.store).create(VOICE, "Alon", voice_script()[:1])
    regrouping, let_go, enrolled = threading.Event(), threading.Event(), threading.Event()

    def regroup():
        regrouping.set()
        let_go.wait(5)
        return {"ok": True}

    client = TestClient(
        create_app(log, ask=FakeAssistant(), recluster=regroup, finished=lambda s: enrolled.set()),
        base_url="http://tars.local:8080",
    )
    (prompt,) = client.get(f"/api/session/{token}").json()["prompts"]
    rec = client.post(f"/api/session/{token}/record", json={"prompt": prompt["id"]}).json()
    client.post(f"/api/session/{token}/record/{rec['id']}/stop")
    threading.Thread(target=lambda: client.post("/api/recluster"), daemon=True).start()
    assert regrouping.wait(5)
    assert client.post(f"/api/session/{token}/finish").status_code == 200
    assert not enrolled.wait(0.3)  # still regrouping
    let_go.set()
    assert enrolled.wait(5)


def test_a_whole_session_from_the_page(log):
    token = Sessions(log.store).create(VOICE, "Alon", voice_script()[:2])
    ended = threading.Event()
    client, fake = page(log, finished=lambda s: ended.set())
    first, second = client.get(f"/api/session/{token}").json()["prompts"]
    assert client.post(f"/api/session/{token}/begin").status_code == 200
    rec = client.post(f"/api/session/{token}/record", json={"prompt": first["id"]}).json()
    assert rec["state"] == "recording"
    heard = client.get(f"/api/session/{token}/record/{rec['id']}").json()  # it ended at a pause
    assert heard["state"] == "done" and heard["take"]["problem"] is None
    assert client.post(f"/api/session/{token}/record/{rec['id']}/stop").json() == heard  # kept once
    audio = client.get(f"/api/session/{token}/takes/{heard['take']['id']}/audio")
    assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"
    assert client.post(f"/api/session/{token}/finish").status_code == 409  # the second isn't done
    client.post(f"/api/session/{token}/skip", json={"prompt": second["id"]})
    assert client.post(f"/api/session/{token}/finish").status_code == 200
    assert ended.wait(2) and fake.asked.count("release") == 1
    assert client.get(f"/api/session/{token}").status_code == 404  # the link is used up


@pytest.mark.parametrize(
    "why, status, says",
    [("busy", 409, "middle of a conversation"), ("muted", 409, "muted"), ("down", 503, "isn't running")],
)
def test_when_tars_cant_record_the_page_says_why(log, why, status, says):
    token = Sessions(log.store).create(VOICE, "Alon", voice_script()[:1])
    client, _ = page(log, FakeAssistant(why=why))
    r = client.post(f"/api/session/{token}/record", json={"prompt": "v1"})
    assert r.status_code == status and says in r.json()["detail"]


def test_a_link_only_reaches_its_own_session(log):
    sessions = Sessions(log.store)
    mine, theirs = (sessions.create(VOICE, who, voice_script()[:1]) for who in ("Alon", "Stacey"))
    client, _ = page(log)
    rec = client.post(f"/api/session/{theirs}/record", json={"prompt": "v1"}).json()
    assert client.get(f"/api/session/{mine}/record/{rec['id']}").status_code == 404
    assert client.post(f"/api/session/{mine}/record", json={"prompt": "nope"}).status_code == 404
    assert client.get("/api/session/made-up").status_code == 404


def test_only_a_wake_test_is_recorded_on_the_device_its_page_is_on(sessions):
    token = sessions.create(WAKE, "Alon", wake_script(on_device=True), device="Alon's phone")
    shown = sessions.public(sessions.open(token))
    assert shown["mic"] == "here" and shown["device"] == "Alon's phone"
    assert any(p["seconds"] for p in shown["prompts"])
    assert sessions.public(sessions.open(sessions.create(WAKE, "Alon", wake_script(False))))["mic"] == "tars"
    with pytest.raises(ValueError):
        sessions.create(VOICE, "Alon", voice_script(), device="Alon's phone")


def wav_at(rate, seconds=2.0):
    t = np.arange(int(rate * seconds)) / rate
    speech = (0.2 * np.sin(2 * np.pi * 220 * t) * ((t > 0.5) & (t < 1.5))).astype(np.float32)
    return wav_bytes((speech * 32767).astype(np.int16)) if rate == SAMPLE_RATE else _wav(speech, rate)


def _wav(samples, rate):
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes((samples * 32767).astype(np.int16).tobytes())
    return buf.getvalue()


def test_a_take_recorded_on_a_phone_is_kept_at_16_khz_and_checked(log):
    token = Sessions(log.store).create(WAKE, "Alon", wake_script(on_device=True)[:2], device="Alon's phone")
    client, fake = page(log)
    r = client.post(f"/api/session/{token}/upload?prompt=w1&stopped=silence", content=wav_at(48_000))
    assert r.status_code == 200 and r.json()["take"]["problem"] is None
    assert abs(r.json()["take"]["seconds"] - 2.0) < 0.01  # 48 kHz in, TARS's 16 kHz kept
    assert fake.asked == ["hold"]  # TARS stays deaf to the "hey TARS" said into the phone
    audio = client.get(f"/api/session/{token}/takes/{r.json()['take']['id']}/audio")
    assert audio.status_code == 200
    # A redo replaces it, as on the speakerphone.
    again = client.post(f"/api/session/{token}/upload?prompt=w1&stopped=tap", content=wav_at(44_100))
    assert again.status_code == 200 and len(client.get(f"/api/session/{token}").json()["takes"]) == 1


def test_a_phone_s_take_is_kept_with_tars_not_running(log):
    token = Sessions(log.store).create(WAKE, "Alon", wake_script(on_device=True)[:1], device="the MacBook")
    client, _ = page(log, FakeAssistant(why="down"))
    assert client.post(f"/api/session/{token}/upload?prompt=w1&stopped=silence", content=wav_at(16_000)).is_success


def test_uploads_only_go_to_a_session_recorded_on_its_device(log):
    sessions = Sessions(log.store)
    on_tars = sessions.create(WAKE, "Alon", wake_script(on_device=False)[:1])
    here = sessions.create(WAKE, "Alon", wake_script(on_device=True)[:1], device="Alon's phone")
    client, _ = page(log)
    upload = "/api/session/{}/upload?prompt={}&stopped={}"
    assert client.post(upload.format(on_tars, "w1", "silence"), content=wav_at(16_000)).status_code == 409
    assert client.post(f"/api/session/{here}/record", json={"prompt": "w1"}).status_code == 409
    assert client.post(upload.format(here, "nope", "silence"), content=wav_at(16_000)).status_code == 404
    assert client.post(upload.format(here, "w1", "whenever"), content=wav_at(16_000)).status_code == 422
    assert client.post(upload.format(here, "w1", "silence"), content=b"not a recording").status_code == 422


def test_a_voice_session_becomes_a_voiceprint_on_the_speakerphones_own_mic(log, tmp_path):
    from voice_assistant.entrypoints import enroll_from_session

    sessions = Sessions(log.store)
    token = sessions.create(VOICE, "Alon", voice_script()[:5])
    session = sessions.open(token)
    for prompt in sessions.prompts(session):
        sessions.add_take(session, prompt, take_audio(), "silence")
    made = []
    speaker_id = SimpleNamespace(enroll=lambda name, clips, mic="": made.append((name, len(clips), mic)))
    enroll_from_session(speaker_id, log.store, sessions.open(token), mic="Living room")
    assert made == [("Alon", 5, "Living room")]
