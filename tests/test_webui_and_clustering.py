"""The web UI's API and voice clustering."""

import re
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from voice_assistant import webui
from voice_assistant.clustering import MIN_REQUESTS_TO_ENROLL, _unit, enroll_named, recluster
from voice_assistant.events import NOT_PERSON, PERSON, REAL, UNKNOWN
from voice_assistant.reminders import NewReminder, Reminders
from voice_assistant.verify import ANSWER, IGNORE
from voice_assistant.webui import allowed_host, create_app

from .conftest import AUDIO


def voice(direction, rng, n=1):
    """Embeddings of one 'person': a direction plus a little noise."""
    return [direction + rng.normal(0, 0.05, direction.shape) for _ in range(n)]


def add_requests(log, embeddings, room=None):
    ids = []
    for emb in embeddings:
        e = log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9, room=room)
        log.add_request(e, AUDIO, "hi", None, None, emb.astype(np.float32))
        ids.append(e)
    return ids


def test_a_score_kept_as_bytes_reads_back_as_its_number(log, client):
    """A wake logged before scores were made floats has its NumPy float32's bytes in the database."""
    import struct

    event = log.add_wake(AUDIO, 0.5, "ignore", "hey tars", None)  # turned down with the name in it: in Review
    log.store.write("UPDATE events SET wake_score=? WHERE id=?", (struct.pack("<f", 0.618), event))
    (row,) = client.get("/api/events").json()
    assert row["wake_score"] == pytest.approx(0.618)


def test_api_lists_labels_retags_and_deletes(log, client):
    event = log.add_wake(AUDIO, 0.9, IGNORE, "hey tars", 0.3)  # waits in Review
    (row,) = client.get("/api/events").json()
    assert row["id"] == event and row["has_wake_audio"] and not row["has_request_audio"]
    assert set(row) == {
        "id",
        "ts",
        "kind",
        "outcome",
        "wake_score",
        "heard",
        "confidence",
        "transcript",
        "follow",
        "cluster_id",
        "cluster_pinned",
        "label",
        "auto_label",
        "auto_reason",
        "has_wake_audio",
        "has_request_audio",
    }  # never where things are stored, or the voice embedding
    assert client.post(f"/api/events/{event}/label", json={"label": REAL}).status_code == 200
    assert log.get(event)["label"] == REAL
    cluster = client.post("/api/clusters", json={"name": "Stacey"}).json()["id"]
    client.post(f"/api/events/{event}/cluster", json={"cluster_id": cluster})
    assert log.get(event)["cluster_id"] == cluster and log.get(event)["cluster_pinned"] == 1
    assert client.get(f"/api/audio/{event}/wake").status_code == 200
    assert client.get(f"/api/audio/{event}/request").status_code == 404
    assert client.delete(f"/api/events/{event}").status_code == 200 and log.get(event) is None


def test_api_rejects_bad_labels_and_same_voice_merges(log, client):
    event = log.add_wake(AUDIO, 0.9, ANSWER, "", None)
    r = client.post(f"/api/events/{event}/label", json={"label": "maybe"})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", "label"]
    c = log.new_cluster()
    assert client.post("/api/clusters/merge", json={"keep": c, "absorb": c}).status_code == 400
    assert client.post("/api/recluster").status_code == 501  # clustering not wired in this app
    assert client.get("/api/events?limit=-1").status_code == 422


def test_voices_that_dont_exist_are_refused(log, client):
    event = log.add_wake(AUDIO, 0.9, ANSWER, "", None)
    real = log.new_cluster("Alon", PERSON)
    assert client.post(f"/api/events/{event}/cluster", json={"cluster_id": 999}).status_code == 404
    assert log.get(event)["cluster_id"] is None
    assert client.post("/api/clusters/merge", json={"keep": 999, "absorb": real}).status_code == 404
    assert client.post("/api/clusters/999", json={"name": "Stacey"}).status_code == 404
    assert [c["name"] for c in log.clusters()] == ["Alon"]
    assert client.post(f"/api/clusters/{real}", json={"name": "Alon", "kind": "banana"}).status_code == 422


def test_voice_names_are_tidied_and_blank_means_no_name(log, client):
    c = client.post("/api/clusters", json={"name": "  Stacey   Smith "}).json()["id"]
    assert log.cluster(c)["name"] == "Stacey Smith" and log.cluster(c)["kind"] == PERSON
    client.post(f"/api/clusters/{c}", json={"name": "   "})
    assert log.cluster(c)["name"] is None and log.cluster(c)["kind"] == UNKNOWN
    assert client.post(f"/api/clusters/{c}", json={"name": "x" * 61}).status_code == 422


def test_naming_a_voice_that_isnt_a_person_keeps_it_that_way(log, client):
    tv = log.new_cluster(None, NOT_PERSON)
    client.post(f"/api/clusters/{tv}", json={"name": "Living-room TV"})
    assert log.cluster(tv)["kind"] == NOT_PERSON
    client.post(f"/api/clusters/{tv}", json={"name": "Stacey", "kind": "person"})  # the page can still say otherwise
    assert log.cluster(tv)["kind"] == PERSON


def test_status_says_what_the_page_can_offer(client):
    status = client.get("/api/status").json()
    assert status == {
        "aloud": True,
        "clustering": False,
        "enroll_at": MIN_REQUESTS_TO_ENROLL,
        "health": False,
        "talk": False,
        "panel": False,
    }


def test_each_voice_comes_with_its_newest_requests(log, client):
    rng = np.random.default_rng(5)
    ids = add_requests(log, voice(np.eye(16)[0], rng, 6))
    recluster(log)
    (cluster,) = client.get("/api/clusters").json()
    assert cluster["size"] == 6 and [s["event_id"] for s in cluster["samples"]] == ids[::-1]  # all, to go through
    assert cluster["samples"][0]["transcript"] == "hi"


@pytest.mark.parametrize(
    "host, ok",
    [
        ("127.0.0.1:8080", True),
        ("192.168.1.20:8080", True),
        ("[::1]:8080", True),
        ("localhost:5173", True),
        ("tars.local:8080", True),
        ("tars:8080", True),
        ("tars.tail1234.ts.net", True),
        ("evil.example", False),
        ("tars.local.evil.example", False),
        ("", False),
    ],
)
def test_only_home_network_names_are_answered(host, ok):
    assert allowed_host(host) is ok


def test_requests_to_other_names_and_changes_from_other_sites_are_refused(log):
    event = log.add_wake(AUDIO, 0.9, ANSWER, "", None)
    home = TestClient(create_app(log), base_url="http://tars.local:8080")
    elsewhere = TestClient(create_app(log), base_url="http://evil.example").get("/api/events")
    assert elsewhere.status_code == 421 and "allowed_hosts" in elsewhere.json()["detail"]
    assert (
        TestClient(create_app(log, allowed_hosts=frozenset({"tars.example.com"})), base_url="http://tars.example.com")
        .get("/api/events")
        .status_code
        == 200
    )
    url = f"/api/events/{event}/label"
    refused = home.post(url, json={"label": REAL}, headers={"Origin": "https://evil.example"})
    assert refused.status_code == 403
    assert refused.json() == {"detail": "changes can only come from the TARS page itself"}
    assert home.post(url, json={"label": REAL}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert home.post(url, json={"label": REAL}, headers={"Origin": "http://tars.local:8080"}).status_code == 200
    assert home.post(url, json={"label": None}, headers={"Origin": "http://localhost:5173"}).status_code == 403
    dev = TestClient(create_app(log), base_url="http://localhost:5173")  # Vite's proxy keeps its own Host
    assert dev.post(url, json={"label": None}, headers={"Origin": "http://localhost:5173"}).status_code == 200
    assert dev.post(url, json={"label": None}, headers={"Origin": "http://localhost:3000"}).status_code == 403
    assert home.get("/api/events", headers={"Origin": "https://evil.example"}).status_code == 200  # reads: CORS


def test_two_voices_become_two_clusters_and_stay_put_on_rerun(log):
    rng = np.random.default_rng(0)
    a, b = np.eye(16)[0], np.eye(16)[1]
    ids_a, ids_b = add_requests(log, voice(a, rng, 4)), add_requests(log, voice(b, rng, 3))
    recluster(log)
    groups = {log.get(i)["cluster_id"] for i in ids_a}, {log.get(i)["cluster_id"] for i in ids_b}
    assert len(groups[0]) == 1 and len(groups[1]) == 1 and groups[0] != groups[1]
    before = {i: log.get(i)["cluster_id"] for i in ids_a + ids_b}
    recluster(log)
    assert {i: log.get(i)["cluster_id"] for i in ids_a + ids_b} == before  # voice numbers are stable


def test_regrouping_sorts_only_whats_new_and_moves_nothing_already_in_a_voice(log):
    rng = np.random.default_rng(9)
    first = add_requests(log, voice(np.eye(16)[0], rng, 3))
    recluster(log)
    (stray,) = add_requests(log, voice(np.eye(16)[1], rng, 1))  # someone else, left in the voice by an older grouping
    log.assign(stray, log.get(first[0])["cluster_id"], pinned=False)
    before = {i: log.get(i)["cluster_id"] for i in [*first, stray]}
    later = add_requests(log, voice(np.eye(16)[0], rng, 2))
    said = recluster(log)["summary"]
    assert {i: log.get(i)["cluster_id"] for i in [*first, stray]} == before  # nothing in a voice moved
    assert {log.get(i)["cluster_id"] for i in later} == {before[first[0]]}  # the new ones, where they sound like
    assert said == "Sorted 2 new requests into voices, 0 of them new. Nothing already in a voice was moved."
    assert recluster(log)["summary"].startswith("Nothing new to sort")


def test_manual_moves_and_named_voices_survive_reclustering(log):
    rng = np.random.default_rng(1)
    a, b = np.eye(16)[0], np.eye(16)[1]
    ids = add_requests(log, voice(a, rng, 3) + voice(b, rng, 2))
    recluster(log)
    mine = log.get(ids[0])["cluster_id"]
    log.rename_cluster(mine, "Alon")
    odd_one = ids[3]  # a "b" voice, but a person says it's Alon's
    log.assign(odd_one, mine, pinned=True)
    recluster(log)
    assert log.get(odd_one)["cluster_id"] == mine
    assert all(log.get(i)["cluster_id"] == mine for i in ids[:3])
    assert [c["name"] for c in log.clusters() if c["id"] == mine] == ["Alon"]


def test_a_voice_marked_not_a_person_survives_reclustering(log):
    rng = np.random.default_rng(3)
    ids = add_requests(log, voice(np.eye(16)[0], rng, 3))
    recluster(log)
    tv = log.get(ids[0])["cluster_id"]
    log.rename_cluster(tv, None, NOT_PERSON)
    log.new_cluster(None, NOT_PERSON)  # an empty one someone made and classified
    recluster(log)
    assert all(log.get(i)["cluster_id"] == tv for i in ids)
    assert sum(c["kind"] == NOT_PERSON for c in log.clusters()) == 2


def test_reclustering_clears_old_empty_voices_but_not_one_just_made(log):
    old = log.new_cluster()
    log.store.write("UPDATE clusters SET created=0 WHERE id=?", (old,))
    fresh = log.new_cluster()  # "New voice", its request about to be moved in
    log.store.write("UPDATE clusters SET created=? WHERE id=?", (1e12, fresh))
    recluster(log)
    assert [c["id"] for c in log.clusters()] == [fresh]


class RecordingSpeakerID:
    def __init__(self):
        self.enrolled = {}

    def voiceprint(self, clips):
        return len(clips)

    def set_cluster_voiceprints(self, voiceprints):
        self.enrolled = voiceprints


def test_named_voices_with_enough_requests_are_enrolled(log):
    rng = np.random.default_rng(2)
    ids = add_requests(log, voice(np.eye(16)[0], rng, MIN_REQUESTS_TO_ENROLL) + voice(np.eye(16)[1], rng, 2))
    recluster(log)
    big, small = log.get(ids[0])["cluster_id"], log.get(ids[-1])["cluster_id"]
    log.rename_cluster(big, "Stacey")
    log.rename_cluster(small, "Guest")
    sid = RecordingSpeakerID()
    enrolled = {("stacey", ""): MIN_REQUESTS_TO_ENROLL, ("stacey", "home"): MIN_REQUESTS_TO_ENROLL}
    assert enroll_named(log, sid) == ["Stacey"] and sid.enrolled == enrolled  # one mic: the home's (no room), and all


def test_voices_sharing_a_name_are_one_person(log):
    rng = np.random.default_rng(4)
    ids = add_requests(log, voice(np.eye(16)[0], rng, 3) + voice(np.eye(16)[1], rng, 3))
    recluster(log)
    log.rename_cluster(log.get(ids[0])["cluster_id"], "Alon")
    log.rename_cluster(log.get(ids[-1])["cluster_id"], " alon")  # far from the mic: a second voice, same person
    sid = RecordingSpeakerID()
    assert enroll_named(log, sid) == ["Alon"] and sid.enrolled == {("alon", ""): 6, ("alon", "home"): 6}


def test_a_voice_gets_a_voiceprint_for_each_mic_it_has_enough_requests_on_and_one_of_all(log):
    rng = np.random.default_rng(5)
    ids = add_requests(log, voice(np.eye(16)[0], rng, MIN_REQUESTS_TO_ENROLL), room="Bedroom")
    add_requests(log, voice(np.eye(16)[0], rng, 2), room="home")  # too few on the speakerphone for its own
    recluster(log)
    log.rename_cluster(log.get(ids[0])["cluster_id"], "Alon")
    sid = RecordingSpeakerID()
    assert enroll_named(log, sid) == ["Alon"]
    assert sid.enrolled == {("alon", ""): MIN_REQUESTS_TO_ENROLL + 2, ("alon", "Bedroom"): MIN_REQUESTS_TO_ENROLL}


def test_a_voice_marked_not_a_person_takes_in_what_sounds_like_it_later(log):
    rng = np.random.default_rng(6)
    tv = add_requests(log, voice(np.eye(16)[3], rng, 3))
    recluster(log)
    log.rename_cluster(log.get(tv[0])["cluster_id"], None, kind=NOT_PERSON)
    later = add_requests(log, voice(np.eye(16)[3], rng, 2))  # the TV again, days later
    recluster(log)
    assert {log.get(i)["cluster_id"] for i in later} == {log.get(tv[0])["cluster_id"]}


def test_a_request_about_as_close_to_two_voices_joins_neither(log):
    rng = np.random.default_rng(7)
    mum, son = np.eye(16)[0], np.eye(16)[1]
    ids = add_requests(log, voice(mum, rng, 3) + voice(son, rng, 3))
    recluster(log)
    log.rename_cluster(log.get(ids[0])["cluster_id"], "Stacey")
    log.rename_cluster(log.get(ids[-1])["cluster_id"], "Ari")
    (between,) = add_requests(log, [_unit(mum + son)])  # half one, half the other: 0.7 to each
    recluster(log)
    assert log.get(between)["cluster_id"] not in {log.get(ids[0])["cluster_id"], log.get(ids[-1])["cluster_id"]}


def test_a_voice_is_compared_as_heard_on_the_same_mic(log):
    rng = np.random.default_rng(8)
    through_atom, through_speakerphone = np.eye(16)[0], np.eye(16)[1]  # Alon, as each mic hears him
    atom = add_requests(log, voice(through_atom, rng, 3), room="Bedroom")
    speakerphone = add_requests(log, voice(through_speakerphone, rng, 3), room="home")
    recluster(log)
    alon = log.get(atom[0])["cluster_id"]
    log.rename_cluster(alon, "Alon")
    for i in speakerphone:  # told they're his too
        log.assign(i, alon, pinned=True)
    # On the speakerphone, 0.55 like him as it hears him; against both mics at once it would be under 0.5.
    (again,) = add_requests(log, [_unit(0.55 * through_speakerphone + 0.835 * np.eye(16)[3])], room="home")
    recluster(log)
    assert log.get(again)["cluster_id"] == alon


def test_serves_the_built_page_and_its_assets(log, client):
    if not (webui.STATIC / "index.html").exists():
        pytest.skip("the web UI isn't built (npm run build in webui/)")
    page = client.get("/")
    assert page.status_code == 200 and '<div id="root">' in page.text
    (script,) = re.findall(r'src="(/assets/[^"]+\.js)"', page.text)
    assert client.get(script).status_code == 200


def test_the_api_works_without_the_built_page(log, monkeypatch, tmp_path):
    monkeypatch.setattr(webui, "STATIC", tmp_path / "not_built")
    client = TestClient(create_app(log))
    assert client.get("/").status_code == 503 and "npm" in client.get("/").text
    assert client.get("/api/events").status_code == 200


@pytest.fixture
def reminding(log):
    reminders = Reminders(log.store, repeat_every_s=120, max_tries=10)
    return TestClient(create_app(log, reminders=reminders, voice_names=lambda: ["Stacey"])), reminders


def test_reminders_are_set_on_the_page_and_listed_with_what_tars_will_say(reminding):
    client, reminders = reminding
    due = time.time() + 600
    body = {"kind": "message", "text": "dinner's at eight", "for_name": "stacey", "from_name": "Alon", "due": due}
    rid = client.post("/api/reminders", json=body).json()["id"]
    got = client.get("/api/reminders").json()
    assert got["enabled"] and got["voices"] == ["Stacey"]
    assert got["defaults"] == {"repeat_every_min": 2, "max_tries": 10, "timer_ring_min": 15}
    (r,) = got["reminders"]
    assert (r["id"], r["set_via"], r["status"], r["needs_ack"]) == (rid, "web", "scheduled", True)
    assert r["says"] == "Stacey, a message from Alon: dinner's at eight."
    assert "reported" not in r and r["channel"] == "voice"
    custom = {**body, "repeat_every_min": 5, "max_tries": 3, "needs_ack": False}
    r = reminders.get(client.post("/api/reminders", json=custom).json()["id"])
    assert (r["repeat_every_s"], r["max_tries"], r["needs_ack"]) == (300, 3, 0)


@pytest.mark.parametrize(
    "body, why",
    [
        ({"kind": "message", "text": "hi", "due": None}, "give a time"),
        ({"kind": "message", "text": "hi", "for_name": "bo", "due": None, "when_back": True}, "doesn't know bo"),
        ({"kind": "reminder", "text": "hi", "due": 1.0}, "already passed"),
        ({"kind": "alarm", "due": 1.0}, "Input should be"),
    ],
)
def test_what_cant_be_set_says_why(reminding, body, why):
    r = reminding[0].post("/api/reminders", json=body)
    assert r.status_code in (400, 422) and why in r.text


def test_waiting_until_someone_is_back_needs_their_voice(reminding):
    client, reminders = reminding
    body = {"kind": "message", "text": "the plumber called", "for_name": "stacey", "when_back": True}
    r = reminders.get(client.post("/api/reminders", json=body).json()["id"])
    assert r["due"] is None and r["next_at"] is None


def test_acknowledged_on_the_page_snoozed_and_cancelled(reminding):
    client, reminders = reminding
    rid = reminders.add(NewReminder("timer", due=time.time() + 60), "voice")
    reminders.said(rid)
    assert client.post(f"/api/reminders/{rid}/ack").status_code == 200
    r = reminders.get(rid)
    assert (r["status"], r["acked_via"], r["acked_by"]) == ("acknowledged", "web", None)
    assert client.post(f"/api/reminders/{rid}/ack").status_code == 409
    rid = reminders.add(NewReminder("timer", due=time.time() + 60), "voice")
    assert client.post(f"/api/reminders/{rid}/snooze", json={"minutes": 10}).status_code == 200
    assert reminders.get(rid)["next_at"] > time.time() + 590
    assert client.post(f"/api/reminders/{rid}/snooze", json={"minutes": 0}).status_code == 400
    assert client.post(f"/api/reminders/{rid}/cancel").status_code == 200
    assert reminders.get(rid)["status"] == "cancelled"
    assert client.post(f"/api/reminders/{rid}/cancel").status_code == 409
    assert client.post("/api/reminders/999/ack").status_code == 404


def test_with_reminders_off_the_page_says_so(log):
    client = TestClient(create_app(log))
    assert client.get("/api/reminders").json()["enabled"] is False
    assert client.post("/api/reminders", json={"kind": "timer", "due": time.time() + 60}).status_code == 501


def test_agree_with_all_answers_each_with_tars_s_own_guess_never_one_answered_or_unguessed(log, client):
    from voice_assistant.events import IGNORE, NOT_REAL, SAID_NOTHING

    turned_away = [log.add_wake(AUDIO, 0.3, IGNORE, "nothing clear", 0.1, ts=t) for t in (1, 2)]
    mine = log.add_wake(AUDIO, 0.3, IGNORE, "hey tars", 0.3, ts=3)
    log.set_label(mine, REAL)  # answered by a person first: kept
    silent = log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9, ts=4)
    log.set_follow(silent, SAID_NOTHING)  # no guess: left waiting
    r = client.post("/api/events/agree", json={"ids": [*turned_away, mine, silent, 999]})
    assert r.status_code == 200 and r.json() == {REAL: 0, NOT_REAL: 2}
    assert [log.get(e)["label"] for e in turned_away] == [NOT_REAL, NOT_REAL]
    assert log.get(mine)["label"] == REAL and log.get(silent)["label"] is None
    assert client.post("/api/events/agree", json={"ids": []}).json() == {REAL: 0, NOT_REAL: 0}
    too_many = client.post("/api/events/agree", json={"ids": list(range(10_000))})
    assert too_many.status_code == 422


def test_a_chat_only_home_tells_the_page_to_hide_what_is_about_hearing(log):
    assert TestClient(create_app(log)).get("/api/status").json()["aloud"] is True
    assert TestClient(create_app(log, aloud=False)).get("/api/status").json()["aloud"] is False


def test_the_panel_page_shows_a_photo_and_darkens_the_panel(log):
    import base64 as b64
    import io

    from PIL import Image

    class Shown:
        frames, dark = [], 0

        def show_photo(self, frame):
            self.frames.append(frame)

        def turn_off(self):
            self.dark += 1

    shown = Shown()
    client = TestClient(create_app(log, panel=lambda: shown))
    assert client.get("/api/status").json()["panel"] is True
    buf = io.BytesIO()
    Image.new("RGB", (256, 256), (90, 160, 220)).save(buf, "JPEG")
    look = client.post("/api/panel/look", content=buf.getvalue())
    assert look.status_code == 200 and len(b64.b64decode(look.json()["frame"])) == 64 * 64 * 3
    assert not shown.frames  # a look shows nothing
    assert client.post("/api/panel/show", content=buf.getvalue()).status_code == 200 and len(shown.frames) == 1
    assert client.post("/api/panel/off").status_code == 200 and shown.dark == 1
    assert client.post("/api/panel/show", content=b"nope").status_code == 422
    assert client.post("/api/panel/show", content=b"").status_code == 422


def test_the_panel_page_puts_the_fish_tank_in_a_place(log):
    import base64 as b64

    import numpy as np

    from voice_assistant.home import HomeError

    class Tank:
        place = None

        def tank_on(self, place):
            self.place = place or "reef"
            return {"tank": self.place, "cast": ["clownfish", "6 chromis"]}

        def feed(self):
            if not self.place:
                raise HomeError("the fish tank isn't on, so there are no fish to feed")

        def now_shown(self):
            return np.full((64, 64, 3), 7, np.uint8)

    tank = Tank()
    client = TestClient(create_app(log, panel=lambda: tank))
    fed = client.post("/api/panel/feed")
    assert fed.status_code == 409 and fed.json()["detail"] == "The fish tank isn't on."
    places = client.get("/api/panel/places").json()
    assert len(places) == 24 and {"name": "koi pond", "title": "Koi pond"} in places
    assert client.post("/api/panel/tank", json={"place": "koi pond"}).json()["tank"] == "koi pond"
    assert client.post("/api/panel/tank", json={}).json()["tank"] == "reef"  # a surprise
    assert client.post("/api/panel/tank", json={"place": "the moon"}).status_code == 422
    assert client.post("/api/panel/feed").status_code == 200
    assert b64.b64decode(client.get("/api/panel/frame").json()["frame"]) == bytes([7]) * 64 * 64 * 3
    picture = client.get("/api/panel/places/koi pond/picture")
    assert picture.headers["content-type"] == "image/gif" and "max-age" in picture.headers["cache-control"]
    still = client.get("/api/panel/places/koi pond/picture?moving=false")
    assert still.headers["content-type"] == "image/png"
    assert client.get("/api/panel/places/nowhere/picture").status_code == 404


def test_without_a_panel_there_is_no_panel_page(log):
    client = TestClient(create_app(log))
    assert client.get("/api/status").json()["panel"] is False
    assert client.post("/api/panel/off").status_code == 501
    assert client.get("/api/panel/places").status_code == 501


def test_the_panel_page_says_how_the_panel_is(log):
    class Lit:
        def state(self):
            return {"brightness": 0, "reachable": True}

    client = TestClient(create_app(log, panel=lambda: Lit()))
    assert client.get("/api/panel").json() == {"brightness": 0, "reachable": True}


def test_the_panel_page_draws_on_the_panel_as_it_goes(log):
    class Drawn:
        def __init__(self):
            self.frames = []

        def draw_live(self, frame, done):
            self.frames.append((frame.shape, frame[0, 0].tolist(), done))

    drawn = Drawn()
    client = TestClient(create_app(log, panel=lambda: drawn))
    frame = bytes([200, 30, 30]) + bytes(64 * 64 * 3 - 3)
    assert client.post("/api/panel/draw", content=frame).status_code == 200
    assert client.post("/api/panel/draw?done=true", content=frame).status_code == 200
    assert drawn.frames == [((64, 64, 3), [200, 30, 30], False), ((64, 64, 3), [200, 30, 30], True)]
    assert client.post("/api/panel/draw", content=b"short").status_code == 422
