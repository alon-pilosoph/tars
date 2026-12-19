"""The Models page's list of what TARS listens through: this machine's microphone and each paired body."""

from voice_assistant.bodykeys import BodyKeys
from voice_assistant.listeners import WEEK_S, listeners
from voice_assistant.verify import ANSWER, IGNORE

from .conftest import AUDIO


def test_each_microphone_with_its_wake_model_and_last_week(log):
    now = 1_000_000.0
    keys = BodyKeys(log.store, clock=lambda: now - 60)
    keys.add("Bedroom")  # paired before bodies said their kind
    keys.add("Phone", kind="web")  # the web page has no wake word: not listed
    keys.seen(keys.listed("Bedroom")[0]["device"])
    for t, outcome in ((now - 100, ANSWER), (now - 200, IGNORE), (now - WEEK_S - 10, ANSWER)):
        log.add_wake(AUDIO, 0.9, outcome, "hey tars", 0.9, "models/generic/hey_tars.onnx", ts=t, room="home")
    log.add_wake(AUDIO, 0.9, IGNORE, "hey cars", 0.1, "models/generic/hey_tars.onnx", ts=now - 300)  # before rooms
    log.add_wake(AUDIO, 0.9, IGNORE, "hey tars", 0.2, "atom:2026.10.1", ts=now - 900, room="bedroom")
    log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9, "atom:2026.10.2", ts=now - 800, room="Bedroom")
    here, bedroom = listeners(log.store, "home", "models/generic/hey_tars.onnx", now=now)
    assert here == {
        "name": "home",
        "kind": "this machine",
        "model": "models/generic/hey_tars.onnx",
        "on_device": False,
        "last_seen": None,
        "wakes": 3,
        "answered": 1,
    }
    assert (bedroom["name"], bedroom["kind"], bedroom["model"], bedroom["on_device"]) == (
        "Bedroom",
        "atom",
        "atom:2026.10.2",  # the newest firmware it heard with
        True,
    )
    assert (bedroom["wakes"], bedroom["answered"], bedroom["last_seen"]) == (2, 1, now - 60)


def test_a_home_without_its_own_microphone_lists_only_its_bodies(log):
    BodyKeys(log.store).add("Kitchen", kind="pi")
    (kitchen,) = listeners(log.store, None, "")
    assert (kitchen["name"], kitchen["kind"], kitchen["model"], kitchen["wakes"]) == ("Kitchen", "pi", "", 0)


def test_the_models_page_lists_what_listens(log):
    from fastapi.testclient import TestClient

    from voice_assistant.webui import create_app

    BodyKeys(log.store).add("Bedroom", kind="atom")
    page = TestClient(create_app(log, room="Living room")).get("/api/models").json()
    assert [(h["name"], h["kind"]) for h in page["listeners"]] == [("Living room", "this machine"), ("Bedroom", "atom")]
    chat_only = TestClient(create_app(log, aloud=False)).get("/api/models").json()
    assert [h["name"] for h in chat_only["listeners"]] == ["Bedroom"]  # no microphone of its own
