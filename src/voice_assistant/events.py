"""The event log that self-learning TARS learns from: every wake, every near-miss, and what happened next.

Only raw facts are stored (see store.py). The automatic "was this really hey TARS?" guess is computed on read
(auto_label), so its rules can improve without touching the data. A person's own label and cluster assignment always
win over the automatic ones.
"""

import bisect
import sqlite3
import time
from collections.abc import Collection
from pathlib import Path
from typing import NamedTuple

import numpy as np

from .store import Store
from .verify import ANSWER, ASK, IGNORE, PHRASES, sounds_like_name

WAKE, NEAR_MISS = "wake", "near_miss"
ASKED, SAID_NOTHING, NOT_FOR_US = "asked", "said_nothing", "not_for_us"
REAL, NOT_REAL = "real", "not_real"
# What a wake is for (`status`): training learns from it, it waits in Review for a person, or it settles itself.
TRAIN, REVIEW, SETTLED = "train", "review", "settled"
PERSON, NOT_PERSON, UNKNOWN = "person", "not_person", "unknown"
MISSED_WINDOW_S = 10.0  # a near-miss followed this soon by a real wake was probably a missed "hey TARS"
DAY_S = 24 * 3600
SETTLED_S = 30.0  # by now a wake that follows a near-miss is in the log
REVIEW_SHOWN = 500  # Review shows this many of the newest wakes waiting for an answer, and as many answered ones
REVIEW_CHUNK = 1000  # read this many at a time while looking for them
# The newest requests of each voice stay on the machine whatever a backup does: a person's voiceprint is rebuilt from
# them when voices are regrouped (clustering.enroll_named), and a few dozen make a good one.
VOICEPRINT_REQUESTS = 25


class KeptFile(NamedTuple):
    """A file the event log keeps, by its path in the log's folder: when it was made, and whether it must stay on
    this machine (something reads it from here later) or may live only in a backup."""

    path: str
    ts: float
    stays: bool


SAMPLES = 60  # a voice's requests the Voices page can show, newest first, each to be moved on its own


def person_key(name: str | None) -> str | None:
    """Voiceprint, cluster and "for" names are the same person whatever their case or stray spaces."""
    return (name.strip().lower() or None) if name else None


# Soundex's digits: letters that sound alike share one; vowels, h, w and y have none.
_SOUNDS = {c: d for d, letters in enumerate(["bfpv", "cgjkqsxz", "dt", "l", "mn", "r"], 1) for c in letters}


def _soundex(word: str) -> str:
    """How a word sounds, roughly, as Soundex codes it: "Stacy" and "Stacey" are both s32."""
    letters = [c for c in word.lower() if c.isalpha()]
    if not letters:
        return ""
    code, last = letters[0], _SOUNDS.get(letters[0])
    for c in letters[1:]:
        digit = _SOUNDS.get(c)
        if digit and digit != last:
            code += str(digit)
        if c not in "hw":  # h and w don't part two letters that sound alike
            last = digit
    return code[:4]


def known_as(name: str | None, people: Collection[str]) -> str | None:
    """Which of `people` `name` is: itself, as written, when it's one of them whatever its case; or else the one person
    it sounds like, the way a model may spell what it heard ("Stacy" for Stacey). None if it's nobody, or could be
    more than one."""
    key = person_key(name)
    if key is None:
        return None
    if any(person_key(person) == key for person in people):
        return name
    sound = [_soundex(w) for w in key.split()]
    alike = {person_key(p): p for p in people if [_soundex(w) for w in p.split()] == sound}
    return next(iter(alike.values())) if len(alike) == 1 else None


class EventLog:
    def __init__(self, folder: Path, record: bool = True, near_misses_an_hour: int = 0):
        """`record` ([learning] log_events): keep wakes, near-misses and their audio, and what was said by voice or
        sent as a voice message, as audio. Off, none of it is written; the database, conversations as text and
        everything else kept here go on. `near_misses_an_hour` ([learning], 0: all): how many near-misses keep their
        audio each hour, past those a real wake followed and those answered in Review (_cap_near_misses)."""
        self.folder, self.record, self._near_misses_an_hour = folder, record, near_misses_an_hour
        self.store = Store(folder)

    def add_wake(
        self,
        pcm: np.ndarray,
        wake_score: float,
        outcome: str,
        heard: str,
        confidence: float | None,
        wake_model: str = "",
        check_model: str = "",
        ts: float | None = None,
        room: str | None = None,
    ) -> int | None:
        """The wake's id; None when nothing is recorded. `room`: whose body heard it (rooms.py)."""
        if not self.record:
            return None
        ts = ts or time.time()
        audio = self.store.save_audio(pcm, f"{int(ts * 1000)}_wake")
        with self.store.removed_on_failure(audio):
            return self.store.write(
                "INSERT INTO events (ts, kind, wake_score, outcome, heard, confidence, wake_model, check_model, audio, "
                "room) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ts, WAKE, float(wake_score), outcome, heard, _num(confidence), wake_model, check_model, audio, room),
            )

    def add_near_miss(
        self, pcm: np.ndarray, peak_score: float, wake_model: str = "", ts: float | None = None
    ) -> int | None:
        if not self.record:
            return None
        ts = ts or time.time()
        audio = self.store.save_audio(pcm, f"{int(ts * 1000)}_near")
        with self.store.removed_on_failure(audio):
            event_id = self.store.write(
                "INSERT INTO events (ts, kind, wake_score, wake_model, audio) VALUES (?, ?, ?, ?, ?)",
                (ts, NEAR_MISS, float(peak_score), wake_model, audio),
            )
        if self._near_misses_an_hour:
            try:
                self._cap_near_misses(ts)
            except Exception as e:  # noqa: BLE001 - it's kept all the same; the next one tries again
                print(f"(couldn't drop old near-misses' audio: {e!r})")
        return event_id

    def _cap_near_misses(self, now: float) -> None:
        """Of this clock hour's near-misses, the audio of only the closest stays: a room with the TV on can make
        hundreds an hour. Their rows all stay. One a real wake followed (a missed "hey TARS") or someone answered is
        never dropped, nor counted, and none is judged until a wake has had time to follow it."""
        hour = now - now % 3600
        rows = self._labeled(
            self.store.rows(
                "SELECT * FROM events WHERE kind=? AND ts >= ? AND ts <= ? AND label IS NULL AND audio IS NOT NULL",
                (NEAR_MISS, hour, now),
            )
        )
        lonely = [r for r in rows if r["auto_label"] is None]
        lonely.sort(key=lambda r: r["wake_score"], reverse=True)
        dropped = []
        with self.store.transaction() as db:
            for r in lonely[self._near_misses_an_hour :]:
                # Someone may have answered it in Review since it was read.
                if (
                    now - r["ts"] > SETTLED_S
                    and db.execute("UPDATE events SET audio=NULL WHERE id=? AND label IS NULL", (r["id"],)).rowcount
                ):
                    dropped.append(r["audio"])
        self.store.remove(dropped)

    def add_request(
        self,
        event_id: int,
        pcm: np.ndarray | bytes,
        transcript: str,
        speaker: str | None,
        speaker_score: float | None,
        embedding: np.ndarray | None,
    ) -> str | None:
        """Returns where the request's audio is stored, so the conversation's first turn can point at it too; None
        when nothing is recorded."""
        if not self.record:
            return None
        audio = self.store.save_audio(pcm, f"{int(time.time() * 1000)}_request")
        blob = np.asarray(embedding, dtype=np.float32).tobytes() if embedding is not None else None
        with self.store.removed_on_failure(audio):
            self.store.write(
                "UPDATE events SET utterance_audio=?, transcript=?, speaker=?, speaker_score=?, embedding=? WHERE id=?",
                (audio, transcript, speaker, speaker_score, blob, event_id),
            )
        return audio

    def set_follow(self, event_id: int, follow: str) -> None:
        self.store.write("UPDATE events SET follow=? WHERE id=?", (follow, event_id))

    def prune_audio(self, keep_days: float, now: float | None = None) -> int:
        """Drops the audio of old events training wouldn't learn from (lonely near-misses, wakes nobody spoke after,
        unreviewed wakes the check turned away); a TV can make dozens a day. Labeled audio is training data and stays.
        Returns how many events lost their audio."""
        cutoff = (now or time.time()) - keep_days * DAY_S
        rows = self._labeled(
            self.store.rows(
                "SELECT * FROM events WHERE ts < ? AND label IS NULL AND "
                "(audio IS NOT NULL OR utterance_audio IS NOT NULL)",
                (cutoff,),
            )
        )
        dropped = []
        with self.store.transaction() as db:
            for r in rows:
                # Someone may have answered it in Review since it was read.
                if (
                    learning_label(r) is None
                    and db.execute(
                        "UPDATE events SET audio=NULL, utterance_audio=NULL WHERE id=? AND label IS NULL", (r["id"],)
                    ).rowcount
                ):
                    db.execute("UPDATE turns SET audio=NULL WHERE audio=?", (r["utterance_audio"],))
                    dropped.append(r)
        self.store.remove([rel for r in dropped for rel in (r["audio"], r["utterance_audio"])])
        return len(dropped)

    def prune_near_misses(self, keep_days: float, now: float | None = None) -> int:
        """Deletes old near-misses whose audio is gone and nobody answered: with nothing to hear they teach nothing and
        can't be reviewed, and a TV makes thousands a day. Only the last day's are counted (repair's missed wakes). One
        answered in Review keeps its audio, so it stays. Returns how many went."""
        cutoff = (now or time.time()) - keep_days * DAY_S
        with self.store.transaction() as db:
            return db.execute(
                "DELETE FROM events WHERE kind=? AND audio IS NULL AND utterance_audio IS NULL AND label IS NULL "
                "AND ts < ?",
                (NEAR_MISS, cutoff),
            ).rowcount

    def kept_files(self) -> list[KeptFile]:
        """Every recording the events keep. A wake window training learns from stays on the machine (training reads
        it from here), as do the newest VOICEPRINT_REQUESTS requests of each voice that may be a person's: a voiceprint
        is rebuilt from them, so a voice named long after it was heard still has them here."""
        rows = self._labeled(
            self.store.rows(
                "SELECT id, ts, kind, label, outcome, follow, transcript, audio, utterance_audio FROM events "
                "WHERE audio IS NOT NULL OR utterance_audio IS NOT NULL"
            )
        )
        voiceprints = {
            r["utterance_audio"]
            for r in self.store.rows(
                "SELECT utterance_audio FROM (SELECT e.utterance_audio, "
                "row_number() OVER (PARTITION BY e.cluster_id ORDER BY e.ts DESC) AS newest "
                "FROM events e JOIN clusters c ON c.id = e.cluster_id "
                "WHERE c.kind != ? AND e.utterance_audio IS NOT NULL) WHERE newest <= ?",
                (NOT_PERSON, VOICEPRINT_REQUESTS),
            )
        }
        files = []
        for r in rows:
            if r["audio"]:
                files.append(KeptFile(r["audio"], r["ts"], learning_label(r) is not None))
            if r["utterance_audio"]:
                files.append(KeptFile(r["utterance_audio"], r["ts"], r["utterance_audio"] in voiceprints))
        return files

    def set_label(self, event_id: int, label: str | None) -> None:
        self.store.write("UPDATE events SET label=? WHERE id=?", (label, event_id))

    def agree(self, ids: list[int]) -> dict[str, int]:
        """Review's "agree with all": each of these events nobody has answered takes TARS's own guess as a person's
        answer, the guess worked out here, not taken from the page. One answered already, or with no guess, is left
        alone. Returns how many took each answer."""
        if not ids:
            return {REAL: 0, NOT_REAL: 0}
        marks = ",".join("?" * len(ids))
        rows = self._labeled(self.store.rows(f"SELECT * FROM events WHERE id IN ({marks}) AND label IS NULL", ids))
        answers = [(r["auto_label"], r["id"]) for r in rows if r["auto_label"]]
        with self.store.transaction() as db:
            db.executemany("UPDATE events SET label=? WHERE id=? AND label IS NULL", answers)
        return {label: sum(a == label for a, _ in answers) for label in (REAL, NOT_REAL)}

    def delete(self, event_id: int) -> None:
        """The wake and its audio. A conversation it started stays, without its wake or the request's audio."""
        with self.store.transaction() as db:
            files = self.delete_rows(db, event_id)
        self.store.remove(files)

    def delete_rows(self, db: sqlite3.Connection, event_id: int) -> list[str | None]:
        """Delete an event inside an open transaction; returns its audio, to remove once that commits."""
        event = db.execute("SELECT audio, utterance_audio FROM events WHERE id=?", (event_id,)).fetchone()
        if not event:
            return []
        db.execute("UPDATE conversations SET wake_event_id=NULL WHERE wake_event_id=?", (event_id,))
        db.execute("UPDATE turns SET audio=NULL WHERE audio=?", (event["utterance_audio"],))
        db.execute("DELETE FROM events WHERE id=?", (event_id,))
        return [event["audio"], event["utterance_audio"]]

    def new_cluster(self, name: str | None = None, kind: str = UNKNOWN) -> int:
        return self.store.write(
            "INSERT INTO clusters (name, kind, created) VALUES (?, ?, ?)", (name, kind, time.time())
        )

    def assign(self, event_id: int, cluster_id: int | None, pinned: bool) -> None:
        self.store.write(
            "UPDATE events SET cluster_id=?, cluster_pinned=? WHERE id=?", (cluster_id, int(pinned), event_id)
        )

    def rename_cluster(self, cluster_id: int, name: str | None, kind: str = PERSON) -> None:
        self.store.write("UPDATE clusters SET name=?, kind=? WHERE id=?", (name, kind, cluster_id))

    def delete_cluster(self, cluster_id: int) -> None:
        """Meant for an empty voice; any events still in it become unassigned."""
        with self.store.transaction() as db:
            db.execute("UPDATE events SET cluster_id=NULL, cluster_pinned=0 WHERE cluster_id=?", (cluster_id,))
            db.execute("DELETE FROM clusters WHERE id=?", (cluster_id,))

    def merge_clusters(self, keep: int, absorb: int) -> None:
        """Moves everything in `absorb` to `keep`, pinned, since a person decided they're the same voice."""
        with self.store.transaction() as db:
            db.execute("UPDATE events SET cluster_id=?, cluster_pinned=1 WHERE cluster_id=?", (keep, absorb))
            db.execute("DELETE FROM clusters WHERE id=?", (absorb,))

    def get(self, event_id: int) -> dict | None:
        return self.store.row("SELECT * FROM events WHERE id=?", (event_id,))

    def events(self, limit: int | None = None) -> list[dict]:
        """Newest first (all of them without a `limit`), each with its automatic label."""
        return self._labeled(
            self.store.rows("SELECT * FROM events ORDER BY ts DESC LIMIT ?", (-1 if limit is None else limit,))
        )

    def for_review(self) -> list[dict]:
        """Newest first: the wakes waiting for a person (`status` REVIEW) and the newest answered ones. Only a wake
        the double-check turned down although it heard the name waits: the one place the check may be wrong in a way
        only a person can tell. The rest settle themselves (see `status`)."""
        # Read a chunk at a time, so the ones that settle themselves never take a waiting wake's place.
        waiting: list[dict] = []
        offset = 0
        while len(waiting) < REVIEW_SHOWN:
            rows = self.store.rows(
                "SELECT * FROM events WHERE label IS NULL AND audio IS NOT NULL AND kind=? AND outcome=? "
                "ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
                (WAKE, IGNORE, REVIEW_CHUNK, offset),
            )
            waiting += [r for r in rows if heard_name(r.get("heard") or "")]
            if len(rows) < REVIEW_CHUNK:
                break
            offset += len(rows)
        answered = self.store.rows(
            "SELECT * FROM events WHERE label IS NOT NULL ORDER BY ts DESC LIMIT ?", (REVIEW_SHOWN,)
        )
        rows = sorted(waiting[:REVIEW_SHOWN] + answered, key=lambda r: r["ts"], reverse=True)
        return self._labeled(rows)

    def _labeled(self, rows: list[dict]) -> list[dict]:
        answered = self._answered_times(rows)
        for r in rows:
            r["auto_label"], r["auto_reason"] = auto_label(r, answered)
            r["status"] = status(r)
        return rows

    def _answered_times(self, rows: list[dict]) -> list[float]:
        """Answered wakes around these rows, looked up on their own so a near-miss gets the same label whichever
        rows were asked for (a near-miss filter, or the edge of a page)."""
        if not rows:
            return []
        lo, hi = min(r["ts"] for r in rows), max(r["ts"] for r in rows) + MISSED_WINDOW_S
        return [
            r["ts"]
            for r in self.store.rows(
                "SELECT ts FROM events WHERE kind=? AND outcome=? AND ts > ? AND ts <= ? ORDER BY ts",
                (WAKE, ANSWER, lo, hi),
            )
        ]

    def wakes_since(self, ts: float) -> int:
        return self.store.rows("SELECT count(*) AS n FROM events WHERE kind=? AND ts >= ?", (WAKE, ts))[0]["n"]

    def last_wake(self) -> float | None:
        return self.store.rows("SELECT max(ts) AS ts FROM events WHERE kind=?", (WAKE,))[0]["ts"]

    def learning(self, since: float | None = None) -> dict:
        """Counts of what training would learn from (see learning_label), plus wakes still waiting in Review."""
        # Only rows with audio, picked in SQL: near-misses are kept by the thousand a day, and reading every row
        # made the page wait seconds for these four numbers.
        rows = self._labeled(
            self.store.rows(
                "SELECT id, ts, kind, label, outcome, follow, transcript, heard FROM events "
                "WHERE audio IS NOT NULL AND ts > ?",
                (float("-inf") if since is None else since,),
            )
        )
        labels = [(e["kind"], learning_label(e)) for e in rows]
        return {
            "real": labels.count((WAKE, REAL)),
            "not_real": labels.count((WAKE, NOT_REAL)),
            "missed": labels.count((NEAR_MISS, REAL)),
            "to_review": sum(e["status"] == REVIEW for e in rows),
        }

    def cluster(self, cluster_id: int) -> dict | None:
        return self.store.row("SELECT * FROM clusters WHERE id=?", (cluster_id,))

    def clusters(self) -> list[dict]:
        return self.store.rows(
            "SELECT c.*, COUNT(e.id) AS size FROM clusters c LEFT JOIN events e ON e.cluster_id = c.id "
            "GROUP BY c.id ORDER BY size DESC"
        )

    def embeddings(self) -> list[tuple[int, np.ndarray, int | None, bool, str | None]]:
        """(event id, embedding, cluster id, pinned, room) for every request with a voice embedding; room None in a
        home with one, or from before rooms."""
        rows = self.store.rows(
            "SELECT id, embedding, cluster_id, cluster_pinned, room FROM events WHERE embedding IS NOT NULL"
        )
        return [
            (
                r["id"],
                np.frombuffer(r["embedding"], dtype=np.float32),
                r["cluster_id"],
                bool(r["cluster_pinned"]),
                r["room"],
            )
            for r in rows
        ]

    def samples(self) -> dict[int, list[dict]]:
        """Per voice, its SAMPLES newest requests that have audio: [{event_id, transcript}]."""
        rows = self.store.rows(
            "SELECT id, cluster_id, transcript FROM (SELECT id, cluster_id, transcript, ROW_NUMBER() OVER "
            "(PARTITION BY cluster_id ORDER BY ts DESC) AS n FROM events "
            "WHERE cluster_id IS NOT NULL AND utterance_audio IS NOT NULL) WHERE n <= ? ORDER BY n",
            (SAMPLES,),
        )
        samples: dict[int, list[dict]] = {}
        for r in rows:
            samples.setdefault(r["cluster_id"], []).append({"event_id": r["id"], "transcript": r["transcript"]})
        return samples

    def request_audio_by_room(self, cluster_id: int) -> list[tuple[Path, str | None]]:
        """A voice's requests that still have their audio, with the room each was heard in (None: a home with one,
        or before rooms)."""
        rows = self.store.rows(
            "SELECT utterance_audio, room FROM events WHERE cluster_id=? AND utterance_audio IS NOT NULL", (cluster_id,)
        )
        return [
            (self.folder / r["utterance_audio"], r["room"])
            for r in rows
            if (self.folder / r["utterance_audio"]).exists()
        ]

    def wakes(self, ids: list[int | None]) -> dict[int, dict]:
        """What conversations show about the wakes that started them, including whether a person decided the voice."""
        ids = [i for i in ids if i is not None]
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        rows = self.store.rows(
            "SELECT e.id, e.heard, e.confidence, e.outcome, e.label, "
            "e.utterance_audio IS NOT NULL AS has_request_audio, e.cluster_id, e.cluster_pinned, "
            "c.name AS cluster_name, c.kind AS cluster_kind "
            f"FROM events e LEFT JOIN clusters c ON c.id = e.cluster_id WHERE e.id IN ({marks})",
            ids,
        )
        for r in rows:
            cluster = {"name": r["cluster_name"], "kind": r["cluster_kind"]} if r["cluster_id"] is not None else None
            r["voice_decided"] = voice_decided(cluster, r["cluster_pinned"])
        return {r["id"]: r for r in rows}


def voice_decided(cluster: dict | None, pinned: bool) -> bool:
    """Whether a person decided which voice a request is (re-clustering leaves it alone, and it wins over speaker
    ID's guess): they moved it by hand, or named its voice or marked it not a person."""
    return cluster is not None and bool(pinned or cluster["name"] or cluster["kind"] == NOT_PERSON)


def nothing_like(event: dict) -> bool:
    """A wake the double-check turned down having heard nothing like the name, not even a "hey"
    (verify.sounds_like_name): not for TARS, without asking anyone, so it stays out of Review. Training still doesn't
    learn from it (learning_label), and its audio is pruned like any unanswered wake's: a TV makes dozens a day."""
    return event["kind"] == WAKE and event["outcome"] == IGNORE and not sounds_like_name(event.get("heard") or "")


def heard_name(heard: str, phrase: str = "hey tars") -> bool:
    """Whether the double-check heard the name in a word: one ending in the last word of a phrase it accepts ("tars",
    "darts", and so "guitars", "stars"). Of a household's 362 answered wakes the check turned down, the one that was
    real had been heard as "guitars"."""
    names = tuple(a.split()[-1] for a in PHRASES[phrase]["accept"])
    return any(w.endswith(names) for w in heard.split())


def status(event: dict) -> str:
    """What a wake is for, the one answer Review, the Models page, training and pruning all go by (needs its
    auto_label, from `_labeled`):
    - TRAIN: a person answered it, or what happened next says what it was (a request followed a wake the check
      heard the name in, nobody answered "Did you call me?", the reply wasn't meant for TARS).
    - REVIEW: the check turned it down although it heard the name. That's where the check may be wrong in a way
      only a person can tell, a handful a day.
    - SETTLED: everything else, learned from by nobody: a wake turned down on other words (the TV, dozens a day), a
      near-miss (one is a missed "hey TARS" only by when it came), a wake nobody spoke after. Its audio goes after
      keep_audio_days.
    Never the check's own verdict: learning from it would teach both stages what the check already thinks,
    including its mistakes on a soft "t"."""
    if event["label"]:
        return TRAIN
    if event["kind"] == WAKE and event["outcome"] == IGNORE:
        return REVIEW if heard_name(event.get("heard") or "") else SETTLED
    if event["kind"] == NEAR_MISS:
        return SETTLED
    return TRAIN if event["auto_label"] else SETTLED


def learning_label(event: dict) -> str | None:
    """The label training learns from: a person's, else the automatic one where `status` says it's TRAIN."""
    if event["label"]:
        return event["label"]
    return event["auto_label"] if status(event) == TRAIN else None


def auto_label(event: dict, answered_wake_times: list[float]) -> tuple[str | None, str]:
    """Whether someone really said the wake phrase, with the reason shown in the UI. `answered_wake_times` is sorted."""
    if event["kind"] == NEAR_MISS:
        # answered_wake_times is sorted: the first one after this near-miss decides.
        i = bisect.bisect_right(answered_wake_times, event["ts"])
        if i < len(answered_wake_times) and answered_wake_times[i] - event["ts"] <= MISSED_WINDOW_S:
            return REAL, "a real wake followed within seconds, so it was probably a missed hey TARS"
        return None, "it never woke up"
    follow, outcome = event["follow"], event["outcome"]
    if outcome == IGNORE:
        if nothing_like(event):
            return NOT_REAL, "the double-check heard nothing like hey TARS"
        return NOT_REAL, "the double-check heard something else"
    if follow == ASKED or (follow is None and event["transcript"]):  # a request but no follow: the reply failed
        if outcome != ANSWER:
            return REAL, "they answered “Did you call me?”"
        if heard_name(event.get("heard") or ""):
            return REAL, "a request followed"
        # Answered without the check hearing the name (its learned layer, the sure rule, a second chance): often a
        # TV, whose next words then count as a request.
        return None, "a request followed, but the double-check didn't hear the name: maybe the TV"
    if follow == NOT_FOR_US:
        return NOT_REAL, "the reply wasn't meant for TARS"
    if follow == SAID_NOTHING:
        if outcome == ASK:
            return NOT_REAL, "nobody answered “Did you call me?”"
        return None, "it woke, but nobody spoke"
    return None, ""


def _num(x: float | None) -> float | None:
    """A plain float for SQLite: NumPy's float32 isn't one, and would be kept as its bytes."""
    return None if x is None else float(x)
