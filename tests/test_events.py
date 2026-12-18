"""The event log: storage, automatic labels, what training learns from, clusters, and what the trigger and assistant
write into it."""

import sqlite3
import time
import types

import numpy as np
import pytest

from voice_assistant import events, store
from voice_assistant.audio import BLOCK_SAMPLES, SAMPLE_RATE
from voice_assistant.conversations import ConversationLog
from voice_assistant.events import (
    ASKED,
    NEAR_MISS,
    NOT_FOR_US,
    NOT_REAL,
    REAL,
    SAID_NOTHING,
    WAKE,
    EventLog,
    learning_label,
)
from voice_assistant.journal import Journal
from voice_assistant.store import MIGRATIONS, TABLES, NewerDatabaseError
from voice_assistant.verify import ANSWER, ASK, IGNORE, NEAR_QUIET_S

from .conftest import AUDIO, FakeTrigger, SilentMic, make_assistant, speech
from .test_verify import listening


def test_automatic_labels_follow_what_happened_next(log):
    asked = log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9)
    log.set_follow(asked, ASKED)
    unanswered_ask = log.add_wake(AUDIO, 0.7, ASK, "hey cars", 0.1)
    log.set_follow(unanswered_ask, SAID_NOTHING)
    rejected = log.add_wake(AUDIO, 0.6, IGNORE, "hey there", 0.0)
    overheard = log.add_wake(AUDIO, 0.8, ANSWER, "hey tars", 0.8)
    log.set_follow(overheard, NOT_FOR_US)
    reply_failed = log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9)
    log.add_request(reply_failed, AUDIO, "what's the weather", None, None, None)  # and then TARS couldn't answer
    ask_reply_failed = log.add_wake(AUDIO, 0.7, ASK, "hey cars", 0.1)
    log.add_request(ask_reply_failed, AUDIO, "yes, what's the time", None, None, None)
    label = {e["id"]: e["auto_label"] for e in log.events()}
    assert label[asked] == REAL and label[unanswered_ask] == NOT_REAL and label[reply_failed] == REAL
    assert label[ask_reply_failed] == REAL
    assert label[rejected] == NOT_REAL and label[overheard] == NOT_REAL


def test_a_near_miss_right_before_a_real_wake_counts_as_a_missed_hey_tars(log, monkeypatch):
    clock = iter([1000.0, 1003.0, 2000.0])
    monkeypatch.setattr(events.time, "time", lambda: next(clock))
    missed = log.add_near_miss(AUDIO, 0.4)  # t=1000
    log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9)  # t=1003: they said it again, louder
    lonely = log.add_near_miss(AUDIO, 0.35)  # t=2000, nothing after it
    rows = {e["id"]: e for e in log.events()}
    assert rows[missed]["auto_label"] == REAL and rows[lonely]["auto_label"] is None
    assert rows[lonely]["auto_reason"] == "it never woke up"
    # The same whichever rows are asked for: a page that ends at the near-miss.
    assert [e["auto_label"] for e in log.events(limit=3)[-1:]] == [REAL]


def test_a_persons_label_wins_over_the_automatic_one(log):
    event = log.add_wake(AUDIO, 0.6, IGNORE, "hey bars", 0.1)
    log.set_label(event, REAL)  # it WAS "hey TARS", the check got it wrong
    (row,) = log.events()
    assert row["auto_label"] == NOT_REAL and learning_label(row) == REAL


def test_training_learns_from_people_and_from_what_happened_but_not_from_the_check_itself():
    def event(label=None, auto=None, outcome=ANSWER, kind=events.WAKE):
        return {"label": label, "auto_label": auto, "outcome": outcome, "kind": kind}

    assert learning_label(event(auto=REAL)) == REAL  # a request followed
    assert learning_label(event(auto=NOT_REAL, outcome=ASK)) == NOT_REAL  # nobody answered "Did you call me?"
    assert learning_label(event(auto=NOT_REAL, outcome=IGNORE)) is None  # only the check's own verdict
    assert learning_label(event(label=REAL, auto=NOT_REAL, outcome=IGNORE)) == REAL  # a person said it was real
    # A miss guessed only from when it came (a real wake soon after) waits for a person; then it counts.
    assert learning_label(event(auto=REAL, outcome=None, kind=events.NEAR_MISS)) is None
    assert learning_label(event(label=REAL, auto=REAL, outcome=None, kind=events.NEAR_MISS)) == REAL


def test_what_is_waiting_to_be_learned_from(log):
    log.set_label(log.add_wake(AUDIO, 0.9, IGNORE, "hey cars", 0.1, ts=100), REAL)  # answered in Review
    log.add_wake(AUDIO, 0.9, IGNORE, "guitars", 0.1, ts=101)  # the check's own verdict, the name in it: Review
    log.add_wake(AUDIO, 0.9, IGNORE, "hey cars", 0.1, ts=101.2)  # turned down on other words: settles itself
    log.set_label(log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9, ts=102), NOT_REAL)
    log.set_label(log.add_near_miss(AUDIO, 0.4, ts=103), REAL)
    assert log.learning() == {"real": 1, "not_real": 1, "missed": 1, "to_review": 1}
    assert log.learning(since=101.5) == {"real": 0, "not_real": 1, "missed": 1, "to_review": 0}


def test_a_near_miss_is_a_miss_only_if_an_answered_wake_follows_within_the_window():
    def label(ts, answered):
        return events.auto_label({"kind": events.NEAR_MISS, "ts": ts}, answered)[0]

    w = events.MISSED_WINDOW_S
    assert label(10, [5, 10 + w]) == REAL  # the edge of the window counts
    assert label(10, [5, 10 + w + 0.01]) is None  # just past it doesn't
    assert label(10, [10]) is None  # one at the same moment isn't after it
    assert label(10, [1, 2, 3]) is None and label(10, []) is None


def test_review_gets_the_newest_waiting_and_answered_events(log, monkeypatch):
    monkeypatch.setattr(events, "REVIEW_SHOWN", 2)
    _, waiting, newest_waiting = (log.add_wake(AUDIO, 0.9, IGNORE, "guitars", 0.1, ts=t) for t in (1, 2, 3))
    old, new = (log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9, ts=t) for t in (4, 5))
    log.set_label(old, REAL)
    log.set_label(new, NOT_REAL)
    oldest = log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9, ts=0.5)
    log.set_label(oldest, REAL)
    assert [e["id"] for e in log.for_review()] == [new, old, newest_waiting, waiting]
    assert len(log.events()) == 6


def test_wakes_that_settle_themselves_never_take_a_waiting_ones_place(log, monkeypatch):
    monkeypatch.setattr(events, "REVIEW_SHOWN", 2)
    monkeypatch.setattr(events, "REVIEW_CHUNK", 3)
    older = [log.add_wake(AUDIO, 0.9, IGNORE, "hey tars", 0.1, ts=t) for t in (1, 2, 3)]
    for t in range(10, 20):  # the TV, turned down on other words
        log.add_wake(AUDIO, 0.9, IGNORE, "nothing clear" if t % 2 else "hey cars", 0.1, ts=t)
    assert [e["id"] for e in log.for_review()] == [older[2], older[1]]


def test_review_leaves_out_wakes_a_request_settled_and_ones_without_audio(log):
    settled = log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9, ts=1)
    log.set_follow(settled, ASKED)
    log.add_wake(AUDIO, 0.9, IGNORE, "guitars", 0.1, ts=2)  # turned away and unreviewed: its audio is pruned
    log.prune_audio(keep_days=0, now=1e9)
    waiting = log.add_wake(AUDIO, 0.9, IGNORE, "guitars", 0.1, ts=3)
    assert [e["id"] for e in log.for_review()] == [waiting]


def clip(ms: float) -> np.ndarray:
    """A second of a quiet room, cut to zeros by the speakerphone, with `ms` of sound in it."""
    pcm = np.zeros(SAMPLE_RATE, np.int16)
    pcm[: int(SAMPLE_RATE * ms / 1000)] = 2000
    return pcm


def test_near_misses_never_wait_in_review_but_stay_in_the_log(log):
    log.add_near_miss(AUDIO, 0.2, ts=10)  # any sound that came near
    missed = log.add_near_miss(clip(500), 0.25, ts=100)  # perhaps "hey TARS", missed, then said again
    log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.95, ts=100 + events.MISSED_WINDOW_S - 1)
    assert not [e for e in log.for_review() if e["kind"] == events.NEAR_MISS]
    rows = {e["id"]: e for e in log.events()}
    # Still TARS's guess, shown with the wake, but a miss only by when it came: nothing learns from it unanswered.
    assert rows[missed]["auto_label"] == REAL and rows[missed]["status"] == events.SETTLED
    assert learning_label(rows[missed]) is None
    assert len([e for e in log.events() if e["kind"] == events.NEAR_MISS]) == 2


def test_a_blank_near_miss_someone_answered_stays_in_review(log):
    click = log.add_near_miss(clip(60), 0.18, ts=100)
    log.set_label(click, NOT_REAL)
    assert click in [e["id"] for e in log.for_review()]


def test_requests_keep_audio_transcript_and_voice(log):
    event = log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9)
    log.add_request(event, AUDIO, "what's the weather", "alon", 0.83, np.ones(4, np.float32))
    row = log.get(event)
    assert row["transcript"] == "what's the weather" and row["speaker"] == "alon"
    assert (log.folder / row["utterance_audio"]).exists()
    ((event_id, embedding, cluster, pinned, _room),) = log.embeddings()
    assert event_id == event and embedding.tolist() == [1, 1, 1, 1] and cluster is None and not pinned


def test_audio_is_not_left_behind_when_its_row_cant_be_written(log, monkeypatch):
    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(log.store, "write", locked)
    with pytest.raises(sqlite3.OperationalError):
        log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9)
    assert not any(p.is_file() for p in (log.folder / "audio").rglob("*"))


def test_merge_moves_everything_and_pins_it(log):
    a, b = log.new_cluster(), log.new_cluster()
    e1, e2 = log.add_wake(AUDIO, 0.9, ANSWER, "", None), log.add_wake(AUDIO, 0.9, ANSWER, "", None)
    log.assign(e1, a, pinned=False)
    log.assign(e2, b, pinned=False)
    log.merge_clusters(keep=a, absorb=b)
    assert [c["id"] for c in log.clusters()] == [a]
    assert log.get(e2)["cluster_id"] == a and log.get(e2)["cluster_pinned"] == 1


def test_delete_removes_the_audio_too(log):
    event = log.add_wake(AUDIO, 0.9, ANSWER, "", None)
    path = log.folder / log.get(event)["audio"]
    log.delete(event)
    assert not path.exists() and log.get(event) is None


def test_ids_are_never_reused(log):
    old = log.add_wake(AUDIO, 0.9, ANSWER, "", None)
    log.delete(old)
    assert log.add_wake(AUDIO, 0.9, ANSWER, "", None) != old


# The schema at PRAGMA user_version 0, before numbered migrations.
UNVERSIONED = [
    (
        "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, kind TEXT NOT NULL, "
        "wake_score REAL, outcome TEXT, heard TEXT, confidence REAL, wake_model TEXT, check_model TEXT, audio TEXT, "
        "utterance_audio TEXT, transcript TEXT, follow TEXT, speaker TEXT, speaker_score REAL, embedding BLOB, "
        "label TEXT, cluster_id INTEGER, cluster_pinned INTEGER DEFAULT 0)"
    ),
    (
        "CREATE TABLE clusters (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, kind TEXT DEFAULT 'unknown', "
        "created REAL NOT NULL)"
    ),
    (
        "CREATE TABLE conversations (id INTEGER PRIMARY KEY AUTOINCREMENT, started REAL NOT NULL, ended REAL, "
        "wake_event_id INTEGER)"
    ),
    (
        "CREATE TABLE turns (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER NOT NULL, ts REAL NOT NULL, "
        "role TEXT NOT NULL, text TEXT, audio TEXT, speaker TEXT, speaker_score REAL, embedding BLOB, "
        "not_for_tars INTEGER DEFAULT 0, corrected_text TEXT, rating TEXT)"
    ),
    (
        "CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER, turn_id INTEGER, "
        "ts REAL NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, scope TEXT NOT NULL, for_name TEXT, "
        "seen INTEGER DEFAULT 0, url TEXT, site TEXT, description TEXT, body TEXT, entries TEXT, file TEXT, "
        "mime TEXT, size INTEGER, file_name TEXT)"
    ),
    "CREATE INDEX events_ts ON events(ts)",
    "CREATE INDEX turns_conversation ON turns(conversation_id)",
    "CREATE INDEX items_conversation ON items(conversation_id)",
]


def test_an_older_database_is_upgraded_keeping_every_row(tmp_path):
    folder = tmp_path / "events"
    folder.mkdir()
    with sqlite3.connect(folder / "events.db") as db:
        for statement in UNVERSIONED:
            db.execute(statement)
        db.execute("INSERT INTO events (id, ts, kind) VALUES (7, 1.0, 'wake')")
        db.execute("INSERT INTO conversations (id, started) VALUES (1, 1.0)")
        db.execute(
            "INSERT INTO turns (conversation_id, ts, role, text, speaker_score) VALUES (1, 1.0, 'person', 'hi', 0.8)"
        )
    log = EventLog(folder)
    assert log.get(7)["kind"] == WAKE and log.store.rows("SELECT text FROM turns") == [{"text": "hi"}]
    assert log.add_wake(AUDIO, 0.9, ANSWER, "", None) == 8
    assert "speaker_score" not in {r["name"] for r in log.store.rows("PRAGMA table_info(turns)")}
    assert log.store.rows("PRAGMA user_version")[0]["user_version"] == len(MIGRATIONS)
    EventLog(folder)  # opening it again changes nothing


def test_an_upgraded_database_has_the_same_columns_as_a_new_one(tmp_path):
    old = tmp_path / "old"
    old.mkdir()
    with sqlite3.connect(old / "events.db") as db:
        for statement in UNVERSIONED:
            db.execute(statement)

    def columns(log):
        return {t: [r["name"] for r in log.store.rows(f"PRAGMA table_info({t})")] for t in TABLES}

    assert columns(EventLog(old)) == columns(EventLog(tmp_path / "new"))


def test_what_was_sent_before_telegram_isnt_posted_there_after_the_upgrade(tmp_path):
    folder = tmp_path / "events"
    folder.mkdir()
    with sqlite3.connect(folder / "events.db") as db:
        for statement in UNVERSIONED:
            db.execute(statement)
        db.execute("INSERT INTO items (ts, kind, title, scope, for_name) VALUES (5.0, 'note', 'Old', 'person', 'alon')")
    log = EventLog(folder)
    assert log.store.rows("SELECT delivered FROM items") == [{"delivered": 5.0}]


def test_a_new_database_starts_at_the_latest_version(log):
    assert log.store.rows("PRAGMA user_version")[0]["user_version"] == len(MIGRATIONS)


def test_a_database_made_by_newer_code_is_refused_and_left_as_it_was(tmp_path):
    folder = tmp_path / "events"
    EventLog(folder)
    newer = len(MIGRATIONS) + 1
    with sqlite3.connect(folder / "events.db") as db:
        db.execute(f"PRAGMA user_version={newer}")
    with pytest.raises(NewerDatabaseError, match="newer TARS"):
        EventLog(folder)
    with sqlite3.connect(folder / "events.db") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == newer


def test_old_audio_nothing_learns_from_is_dropped_and_the_rest_kept(log):
    now = time.time()
    old = now - 90 * events.DAY_S
    lonely = log.add_near_miss(AUDIO, 0.35, ts=old)  # nothing labels it
    silent = log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9, ts=old + 100)
    log.set_follow(silent, SAID_NOTHING)  # it woke and nobody spoke: no guess either way
    turned_away = log.add_wake(AUDIO, 0.6, IGNORE, "hey there", 0.0, ts=old + 150)  # the TV, never reviewed
    asked = log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9, ts=old + 200)
    log.set_follow(asked, ASKED)  # automatically real: training data
    mine = log.add_near_miss(AUDIO, 0.35, ts=old + 300)
    log.set_label(mine, REAL)  # a person said it was real
    recent = log.add_near_miss(AUDIO, 0.35)
    paths = {e: log.folder / log.get(e)["audio"] for e in (lonely, silent, turned_away, asked, mine, recent)}
    assert log.prune_audio(keep_days=60, now=now) == 3
    assert [e for e, p in paths.items() if not p.exists()] == [lonely, silent, turned_away]
    assert log.get(lonely)["audio"] is None and log.get(asked)["audio"] is not None


def test_old_near_misses_with_nothing_to_hear_are_deleted(log):
    now = time.time()
    old = now - 30 * events.DAY_S
    lonely = log.add_near_miss(AUDIO, 0.35, ts=old)  # loses its audio first
    capped = log.add_near_miss(AUDIO, 0.35, ts=old + 1)
    log.store.write("UPDATE events SET audio=NULL WHERE id=?", (capped,))  # beyond the hour's cap: no audio kept
    missed = log.add_near_miss(AUDIO, 0.35, ts=old + 50)  # a real wake followed, and someone said so in Review
    log.set_follow(log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9, ts=old + 55), ASKED)
    log.set_label(missed, REAL)
    recent = log.add_near_miss(AUDIO, 0.35, ts=now - 60)
    recent_bare = log.add_near_miss(AUDIO, 0.35, ts=now - 50)
    log.store.write("UPDATE events SET audio=NULL WHERE id=?", (recent_bare,))  # repair counts the last day's
    log.prune_audio(keep_days=7, now=now)
    assert log.prune_near_misses(keep_days=7, now=now) == 2
    assert log.get(lonely) is None and log.get(capped) is None
    assert all(log.get(e) for e in (missed, recent, recent_bare))
    assert log.prune_near_misses(keep_days=7, now=now) == 0


def test_audio_answered_in_review_while_pruning_is_kept(log, monkeypatch):
    old = time.time() - 90 * events.DAY_S
    lonely = log.add_near_miss(AUDIO, 0.35, ts=old)
    rows = log.store.rows

    def answered_meanwhile(sql, args=()):
        found = rows(sql, args)
        log.set_label(lonely, REAL)  # someone answers it in Review just after pruning read it
        return found

    monkeypatch.setattr(log.store, "rows", answered_meanwhile)
    assert log.prune_audio(keep_days=60) == 0
    monkeypatch.undo()
    assert (log.folder / log.get(lonely)["audio"]).exists()


class ScriptedTrigger(FakeTrigger):
    def __init__(self, scores):
        super().__init__(fire_at=[])
        self.scores = list(scores)

    def score(self, block):
        self.n += 1
        return self.scores[self.n - 1] if self.n <= len(self.scores) else 0.0


def verifier_saying(*outcomes):
    answers = iter(outcomes)
    return types.SimpleNamespace(
        decide=lambda pcm: next(answers), last_confidence=0.5, name_end_s=lambda pcm: None, use_check=lambda spec: None
    )


def test_trigger_logs_near_misses_and_every_wake(log):
    quiet = int(NEAR_QUIET_S * SAMPLE_RATE / BLOCK_SAMPLES) + 1
    # The fake trigger wakes at 0.9, so 0.6-0.7 is a near-miss (above 60% of the threshold).
    scores = [0.1, 0.6, 0.7, 0.2] + [0.0] * quiet + [0.9] + [0.0] * 5 + [0.95]
    journal = Journal(log)
    trigger = listening(
        ScriptedTrigger(scores),
        verifier_saying((IGNORE, "hey there"), (ANSWER, "hey tars")),
        journal,
        wake_model="m.tflite",
    )
    assert trigger.wait(SilentMic(len(scores) + 5)) == ANSWER
    journal.flush()
    # Near-misses are written in the background, so ids can come in any order; times are when it happened.
    rows = sorted(log.events(), key=lambda r: r["ts"])
    assert [(r["kind"], r["outcome"]) for r in rows] == [(NEAR_MISS, None), (WAKE, IGNORE), (WAKE, ANSWER)]
    assert rows[0]["wake_score"] == pytest.approx(0.7) and rows[2]["wake_model"] == "m.tflite"


def test_a_near_miss_that_turns_into_a_wake_is_just_a_wake(log):
    journal = Journal(log)
    trigger = listening(ScriptedTrigger([0.6, 0.7, 0.95]), verifier_saying((ANSWER, "hey tars")), journal)
    assert trigger.wait(SilentMic(40)) == ANSWER
    journal.flush()
    assert [r["kind"] for r in log.events()] == [WAKE]


def test_a_broken_event_log_never_stops_the_trigger(log, monkeypatch):
    monkeypatch.setattr(log, "add_wake", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    trigger = listening(ScriptedTrigger([0.0, 0.95]), verifier_saying((ANSWER, "hey tars")), Journal(log))
    assert trigger.wait(SilentMic(5)) == ANSWER


def woken_assistant(log, utterances, transcripts, replies=(), outcome=ANSWER):
    journal = Journal(log)
    assistant, _ = make_assistant(utterances, transcripts, replies, journal=journal)
    journal.wake(AUDIO, 0.9, outcome, "hey tars", 0.9, "", "")
    return assistant, journal, log.events(limit=1)[0]["id"]


def test_assistant_records_what_followed_each_wake(log):
    assistant, journal, event = woken_assistant(log, [speech(), None], ["what time is it"])
    assistant.converse(follow_up_s=4.0)
    journal.flush()
    row = log.get(event)
    assert row["follow"] == ASKED and row["transcript"] == "what time is it"

    assistant, journal, ask = woken_assistant(log, [None], [], outcome=ASK)
    assistant.say = lambda text: True
    assistant.ask_if_called(follow_up_s=4.0)
    journal.flush()
    assert log.get(ask)["follow"] == SAID_NOTHING

    assistant, journal, no = woken_assistant(log, [speech()], ["no"], replies=["<skip>"], outcome=ASK)
    assistant.say = lambda text: True
    assistant.ask_if_called(follow_up_s=4.0)
    journal.flush()
    assert log.get(no)["follow"] == NOT_FOR_US

    assistant, journal, noise = woken_assistant(log, [speech()], [""])
    assistant.converse(follow_up_s=4.0)
    journal.flush()
    assert log.get(noise)["follow"] == SAID_NOTHING and log.get(noise)["utterance_audio"]


def test_a_wishes_table_from_before_builds_gains_their_columns_and_keeps_its_wishes(tmp_path, monkeypatch):
    folder = tmp_path / "events"
    EventLog(folder)
    with sqlite3.connect(folder / "events.db") as db:
        db.execute("DROP TABLE wishes")
        db.execute(
            "CREATE TABLE wishes (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, person TEXT, "
            "via TEXT NOT NULL, asked TEXT NOT NULL, why TEXT NOT NULL, granted REAL)"
        )
        db.execute("INSERT INTO wishes (at, via, asked, why) VALUES (1, 'voice', 'dim the hall', 'no hall light')")
        step = next(i for i, m in enumerate(MIGRATIONS) if "ALTER TABLE wishes ADD COLUMN build TEXT" in m)
        db.execute(f"PRAGMA user_version={step}")  # just before wishes gained their columns
    monkeypatch.setattr(store, "MIGRATIONS", MIGRATIONS[: step + 1])  # later steps may come after it
    log = EventLog(folder)
    (wish,) = log.store.rows("SELECT * FROM wishes")
    assert wish["asked"] == "dim the hall" and wish["tries"] == 0
    assert {"build", "issue", "pr", "sha", "checked", "built_at", "head", "moved"} <= set(wish)


# Recording off ([learning] log_events = false): the database is there, wakes and audio aren't kept


def audio_files(folder) -> list:
    return [p for p in (folder / "audio").rglob("*") if p.is_file()] if (folder / "audio").exists() else []


def test_with_recording_off_a_conversation_is_kept_as_text_and_no_wake_or_audio_is_written(tmp_path):
    quiet = EventLog(tmp_path / "events", record=False)
    journal = Journal(quiet)
    journal.near_miss(AUDIO, 0.7, "m.tflite")
    journal.wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9, "m.tflite", "")
    journal.heard(speech(), "what time is it", "Alon", 0.8, None, first=True)
    journal.answered("It's ten.", [], "Alon")
    journal.flush()
    assert quiet.events() == []  # no wake, no near-miss
    [conversation] = ConversationLog(quiet).conversations()
    turns = ConversationLog(quiet).get(conversation["id"])["turns"]
    assert [t["text"] for t in turns] == ["what time is it", "It's ten."]
    assert not any(t.get("has_audio") for t in turns) and audio_files(quiet.folder) == []  # TARS's turns have none


def test_with_recording_off_a_voice_message_is_kept_as_text_without_its_audio(tmp_path):
    quiet = ConversationLog(EventLog(tmp_path / "events", record=False))
    conversation = quiet.start(None, via="telegram")
    turn = quiet.add_person_turn(conversation, "remind me at five", speech(), "Alon")
    assert quiet.turn(turn)["audio"] is None and audio_files(quiet.events.folder) == []


def test_with_recording_on_the_same_turn_keeps_its_audio(tmp_path):
    kept = ConversationLog(EventLog(tmp_path / "events"))
    turn = kept.add_person_turn(kept.start(None, via="telegram"), "remind me at five", speech(), "Alon")
    assert kept.turn(turn)["audio"] and len(audio_files(kept.events.folder)) == 1


def test_only_a_wake_turned_down_with_the_name_in_it_waits_in_review(log):
    # Of a household's 362 answered wakes the check turned down, the one that was real had been heard as "guitars".
    other = [
        log.add_wake(AUDIO, 0.4, IGNORE, heard, 0.0, ts=t)
        for t, heard in enumerate(["nothing clear", "[unk]", "there", "[unk] hey", "hey there", "tara", "lars"])
    ]
    named = [
        log.add_wake(AUDIO, 0.4, IGNORE, heard, 0.0, ts=10 + t)
        for t, heard in enumerate(["guitars", "hey tars", "[unk] darts", "stars"])
    ]
    answered = log.add_wake(AUDIO, 0.4, IGNORE, "[unk]", 0.0, ts=20)
    log.set_label(answered, REAL)  # someone said otherwise: it stays, among the answered
    shown = {e["id"] for e in log.for_review()}
    assert not shown & set(other) and set(named) <= shown and answered in shown
    rows = {e["id"]: e for e in log.events()}
    assert all(rows[i]["auto_label"] == NOT_REAL and rows[i]["status"] == events.SETTLED for i in other)
    assert rows[other[0]]["auto_reason"] == "the double-check heard nothing like hey TARS"
    assert all(rows[i]["status"] == events.REVIEW for i in named)
    assert all(learning_label(rows[i]) is None for i in other + named)  # only the check's verdict: not taught
    assert rows[answered]["status"] == events.TRAIN and learning_label(rows[answered]) == REAL


def test_a_request_counts_as_a_real_wake_only_if_the_check_heard_the_name(log):
    heard = log.add_wake(AUDIO, 0.9, ANSWER, "hey tars", 0.9, ts=1)
    log.set_follow(heard, ASKED)
    tv = log.add_wake(AUDIO, 0.9, ANSWER, "hey bars", 0.6, ts=2)  # answered all the same: the sure rule, say
    log.set_follow(tv, ASKED)  # and the TV's next words counted as a request
    asked = log.add_wake(AUDIO, 0.7, ASK, "hey bars", 0.1, ts=3)
    log.set_follow(asked, ASKED)  # someone answered "Did you call me?": real whatever the check heard
    rows = {e["id"]: e for e in log.events()}
    assert (rows[heard]["status"], learning_label(rows[heard])) == (events.TRAIN, REAL)
    assert (rows[tv]["status"], learning_label(rows[tv]), rows[tv]["auto_label"]) == (events.SETTLED, None, None)
    assert "maybe the TV" in rows[tv]["auto_reason"]
    assert (rows[asked]["status"], learning_label(rows[asked])) == (events.TRAIN, REAL)
    assert tv not in {e["id"] for e in log.for_review()}
    log.set_label(tv, REAL)  # a person said it was them after all
    assert learning_label(log._labeled([log.get(tv)])[0]) == REAL


def test_a_numpy_score_is_kept_as_a_number(log):
    """openWakeWord scores are NumPy float32s, which SQLite would keep as their bytes (and the Review page crashed)."""
    wake = log.add_wake(AUDIO, np.float32(0.62), IGNORE, "hey tara", np.float32(0.26))
    near = log.add_near_miss(AUDIO, np.float32(0.4))
    rows = {r["id"]: r for r in log.store.rows("SELECT id, wake_score, confidence FROM events")}
    assert rows[wake]["wake_score"] == pytest.approx(0.62) and rows[wake]["confidence"] == pytest.approx(0.26)
    assert rows[near]["wake_score"] == pytest.approx(0.4)


def test_only_the_closest_near_misses_of_an_hour_keep_their_audio_and_missed_ones_always_do(tmp_path):
    log = EventLog(tmp_path / "db", near_misses_an_hour=2)
    hour, pcm = 1_800_000_000.0, np.zeros(1600, dtype=np.int16)
    ids = {}
    ids["missed"] = log.add_near_miss(pcm, 0.10, ts=hour + 1)
    wake = log.add_wake(pcm, 0.9, "answer", "hey tars", 0.9)
    log.store.write("UPDATE events SET ts=? WHERE id=?", (hour + 5, wake))
    for i, score in enumerate((0.20, 0.50, 0.30, 0.40)):
        ids[score] = log.add_near_miss(pcm, score, ts=hour + 60 * (i + 1))
    kept = lambda: {
        r["id"] for r in log.store.rows("SELECT id FROM events WHERE kind='near_miss' AND audio IS NOT NULL")
    }
    files = lambda: len(list((tmp_path / "db").rglob("*_near.wav")))
    assert kept() == {ids["missed"], ids[0.50], ids[0.40]} and files() == 3
    assert log.store.row("SELECT COUNT(*) AS n FROM events WHERE kind='near_miss'")["n"] == 5  # the rows stay
    fresh = log.add_near_miss(pcm, 0.05, ts=hour + 500)  # too new to judge
    assert fresh in kept()
    log.add_near_miss(pcm, 0.06, ts=hour + 3600)  # the next hour starts over
    assert fresh in kept() and ids[0.50] in kept()


def test_a_near_miss_answered_in_review_is_never_dropped_by_the_cap(tmp_path):
    log = EventLog(tmp_path / "db", near_misses_an_hour=1)
    hour, pcm = 1_800_000_000.0, np.zeros(1600, dtype=np.int16)
    answered = log.add_near_miss(pcm, 0.10, ts=hour)
    log.store.write("UPDATE events SET label='real' WHERE id=?", (answered,))
    for i in range(1, 4):
        log.add_near_miss(pcm, 0.2 + i / 10, ts=hour + 60 * i)
    rows = log.store.rows("SELECT id FROM events WHERE audio IS NOT NULL ORDER BY id")
    assert rows[0]["id"] == answered and len(rows) == 2


def test_with_no_cap_every_near_miss_keeps_its_audio(tmp_path):
    log, pcm = EventLog(tmp_path / "db"), np.zeros(1600, dtype=np.int16)
    for i in range(5):
        log.add_near_miss(pcm, 0.1, ts=1_800_000_000.0 + 60 * i)
    assert log.store.row("SELECT COUNT(*) AS n FROM events WHERE audio IS NOT NULL")["n"] == 5
