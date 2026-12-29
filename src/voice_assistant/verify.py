"""Second check on every wake: a small offline speech recognizer confirms the words.

The wake-word model is fast but can't reliably tell "hey TARS" from "hey cars". Vosk, restricted to a short list of
phrases, has to pick which one it heard, so it can.
"""

import json
import queue
import tempfile
import threading
import zipfile
from collections import deque
from collections.abc import Callable, Collection, Iterable
from concurrent.futures import Future
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from .audio import BLOCK_SAMPLES, BLOCK_SECONDS, SAMPLE_RATE, Microphone
from .models import fetch
from .versions import INSTALLED
from .wake import DUE, Due, WakeModel, wake_word_trigger

if TYPE_CHECKING:
    from .journal import Journal
    from .versions import Pair, PairSource

MODEL_NAME = "vosk-model-small-en-us-0.15"  # 40 MB download, runs fine on a Raspberry Pi
MODEL_URL = f"https://alphacephei.com/vosk/models/{MODEL_NAME}.zip"
MODEL_SHA256 = "30f26242c4eb449f948e42cb302dd7a686cb29a3423a8367f99ff41780942498"  # 41,205,931 bytes

# Gives the recognizer somewhere else to put a lookalike. The learned layer scores each of these
# (training/stage2/train_check.py) and its weights follow this order, so append only.
LOOKALIKES = [
    "hey cars",
    "hey bars",
    "hey mars",
    "hey stars",
    "hey lars",
    "hey parts",
    "hey guitars",
    "hey guards",
    "hey tara",
    "hey jarvis",
    "hey there",
    "hey star",
    "hey tarot",
    "hey car",
    "hey bar",
    "hey tar",
    "tars stop",
    "stop",
]
# "darts" is how "TARS" often comes out with a soft t, so the plain match accepts it; the learned layer tells a clear
# "hey darts" from a soft "hey TARS" by how close the two scored.
PHRASES = {
    "hey tars": {
        "accept": ["hey tars", "hey darts"],
        "lookalikes": [*LOOKALIKES, "hey"],
        # "hey" + one of these is close to the name but nobody says it: worth a "Did you call me?". Plausible
        # phrases ("hey there", "hey Jarvis", "hey Tara", a bare "stars") are ignored instead.
        "ask_after_hey": [
            "tars",
            "darts",
            "cars",
            "bars",
            "mars",
            "stars",
            "parts",
            "guitars",
            "guards",
            "tarot",
            "car",
            "bar",
            "tar",
        ],
        # The name alone, its "hey" lost or never said: worth a "Did you call me?" too.
        "ask_alone": ["tars"],
        # Lookalike words nothing like the name: a wake turned down on only these (and no "hey") was not the phrase.
        "not_name": ["there", "jarvis", "stop"],
    },
    "tars stop": {
        "accept": ["tars stop", "tar stop", "darts stop"],
        "lookalikes": [
            "stop",
            "stars stop",
            "star stop",
            "cars stop",
            "car stop",
            "bus stop",
            "pit stop",
            "hard stop",
            "please stop",
            "don't stop",
            "stop it",
            "hey tars",
            "tars",
            "stars",
        ],
        "ask_after_hey": [],
        "ask_alone": [],
    },
}

ANSWER, ASK, IGNORE = "answer", "ask", "ignore"


def sounds_like_name(heard: str, phrase: str = "hey tars") -> bool:
    """Whether what the double-check heard has the name in it, a word like it, or a "hey" that may have lost it.
    Anything else ("nothing clear", "[unk]", "there", "jarvis") was nothing like the wake phrase: on the household's
    first 271 answered such wakes, none was."""
    spec = PHRASES[phrase]
    first = spec["accept"][0].split()[0]
    close = {w for a in spec["accept"] + spec["lookalikes"] for w in a.split()} | set(spec.get("ask_after_hey", ()))
    close -= set(spec.get("not_name", ()))
    return any(w in close or w == first for w in heard.split())


def ensure_model(models_dir: Path) -> Path:
    path = models_dir / MODEL_NAME
    if not path.exists():
        archive = fetch(
            models_dir / f"{MODEL_NAME}.zip", MODEL_URL, "the speech recognizer for wake checks", MODEL_SHA256
        )
        with tempfile.TemporaryDirectory(dir=models_dir) as unpacked, zipfile.ZipFile(archive) as z:
            z.extractall(unpacked)
            (Path(unpacked) / MODEL_NAME).rename(path)
        archive.unlink()
    return path


class PhraseVerifier:
    def __init__(self, phrase: str, models_dir: Path, check_path: Path | None = None):
        from vosk import Model, SetLogLevel

        if phrase not in PHRASES:
            raise ValueError(f"No wake check is set up for '{phrase}'; add it to PHRASES in verify.py.")
        SetLogLevel(-1)
        self._model = Model(str(ensure_model(models_dir)))
        spec = PHRASES[phrase]
        # "[unk]" is Vosk's catch-all for speech that matches none of the phrases.
        self._phrase_grammar = json.dumps(spec["accept"] + spec["lookalikes"] + ["[unk]"])
        self._accept = [a.split() for a in spec["accept"]]
        self._ask_after_hey = set(spec["ask_after_hey"])
        self._ask_alone = set(spec["ask_alone"])
        # What may follow "hey" as the name, where the name ends; None for a phrase without "hey".
        self._names = (
            {a[1] for a in self._accept if a[0] == "hey" and len(a) > 1} | self._ask_after_hey
            if any(a[0] == "hey" for a in self._accept)
            else None
        )
        self.last_confidence: float | None = None
        self._tuned: TunedCheck | None = None
        self.use_check(json.loads(check_path.read_text()) if check_path else None)

    def use_check(self, spec: dict | None) -> None:
        self._tuned = TunedCheck(spec) if spec else None
        self._grammar = self._tuned.grammar if self._tuned else self._phrase_grammar

    def heard(self, pcm: np.ndarray) -> str:
        return self._recognize(pcm, alternatives=0)["text"]

    def name_end_s(self, pcm: np.ndarray) -> float | None:
        """Where the name ends in `pcm`, in seconds; None if it can't tell. A pass of its own: asking for word times
        changes the check's alternatives, and so its confidence."""
        from vosk import KaldiRecognizer

        recognizer = KaldiRecognizer(self._model, SAMPLE_RATE, self._grammar)
        recognizer.SetWords(True)
        recognizer.AcceptWaveform(np.asarray(pcm, dtype=np.int16).tobytes())
        return end_of_name(json.loads(recognizer.FinalResult()).get("result", []), self._names)

    def _recognize(self, pcm: np.ndarray, alternatives: int) -> dict:
        from vosk import KaldiRecognizer

        recognizer = KaldiRecognizer(self._model, SAMPLE_RATE, self._grammar)
        if alternatives:
            recognizer.SetMaxAlternatives(alternatives)
        recognizer.AcceptWaveform(np.asarray(pcm, dtype=np.int16).tobytes())
        return json.loads(recognizer.FinalResult())

    def check(self, pcm: np.ndarray) -> tuple[bool, str]:
        """Whether the wake phrase is in this audio, and what the recognizer heard."""
        if self._tuned:
            alts = self._recognize(pcm, self._tuned.max_alternatives).get("alternatives", [])
            self.last_confidence = self._tuned.confidence(alts)
            return self.last_confidence >= self._tuned.threshold, (alts[0]["text"] if alts else "") or "nothing clear"
        words = self.heard(pcm).split()
        ok = any(words[i : i + len(a)] == a for a in self._accept for i in range(len(words)))
        return ok, " ".join(words) or "nothing clear"

    def decide(self, pcm: np.ndarray) -> tuple[str, str]:
        """ANSWER, ASK ("Did you call me?") or IGNORE, plus what the recognizer heard."""
        ok, heard = self.check(pcm)
        if ok:
            return ANSWER, heard
        words = heard.split()
        close = any(a == "hey" and b in self._ask_after_hey for a, b in pairwise(words)) or any(
            w in self._ask_alone for w in words
        )
        return (ASK if close else IGNORE), heard


def heard_nothing(heard: str) -> bool:
    """The recognizer made out no words: only its catch-all for unclear speech, or nothing."""
    return heard == "nothing clear" or not [w for w in heard.split() if w != "[unk]"]


def end_of_name(words: list[dict], names: Collection[str] | None = None) -> float | None:
    """Where the name ends, in seconds into the audio. With `names` (a phrase that starts with "hey"): the end of the
    word straight after the last "hey", if it's one of them; anything else there may be the request itself. Without:
    the end of the last word recognized. None when it can't tell."""
    if names is None:
        known = [w for w in words if w.get("word") != "[unk]"]
        return known[-1]["end"] if known else None
    heys = [i for i, w in enumerate(words) if w.get("word") == "hey"]
    if not heys or heys[-1] + 1 == len(words) or (name := words[heys[-1] + 1])["word"] not in names:
        return None
    return name["end"]


def after_name(audio: np.ndarray, end_s: float | None) -> np.ndarray:
    """What the wake window holds after the name: "hey TARS, what's new" said in one breath has "what" there, read
    off the mic before the wake fired. Nothing if the name's end isn't known."""
    if end_s is None:
        return np.zeros(0, dtype=np.int16)
    return audio[min(len(audio), round(end_s * SAMPLE_RATE)) :]


def wake_line(
    outcome: str, heard: str, phrase: str, score: float, check: float | None, room: str | None, why: str = ""
) -> str:
    """The log line for one wake: what the check heard and what came of it, with the wake model's score, the check's
    confidence and the room, so a run of false wakes can be traced to a mic and a bar from the log alone."""
    numbers = f"wake {score:.2f}" + (f", check {check:.2f}" if check is not None else "")
    numbers += f", {room}" if room else ""
    if outcome == IGNORE:
        return f"(heard '{heard}', not '{phrase}'; still listening; {numbers})"
    verdict = "answering" if outcome == ANSWER else "asking"
    return f"(heard '{heard}': {verdict}{f', {why}' if why else ''}; {numbers})"


class TunedCheck:
    """How likely "hey TARS" is, from how the recognizer ranked every listed phrase (its top guesses and scores).

    Trained on the enrolled person's recordings plus synthetic voices, so a soft "t" that the recognizer scores as a
    near-tie between "tars" and "darts" or "cars" still counts, while a clear "hey cars" doesn't.
    """

    def __init__(self, spec: dict):
        self.phrases = [p.split() for p in spec["phrases"]]
        self.grammar = json.dumps(spec["phrases"] + spec["extra_grammar"])
        self.max_alternatives = spec["max_alternatives"]
        self.floor = spec["floor"]
        self.weights = np.array(spec["weights"])
        self.bias = spec["bias"]
        self.threshold = spec["threshold"]
        if self.weights.shape != (len(self.phrases) + 1,):  # one per phrase, and one for "heard nothing it knows"
            raise ValueError(f"{len(self.weights)} weights for {len(self.phrases)} phrases")

    def features(self, alternatives: list[dict]) -> np.ndarray:
        top = alternatives[0]["confidence"] if alternatives else 0.0
        best = [self.floor] * len(self.phrases)
        for alt in alternatives:
            words = alt["text"].split()
            for i, phrase in enumerate(self.phrases):
                if any(words[j : j + len(phrase)] == phrase for j in range(len(words))):
                    best[i] = max(best[i], alt["confidence"] - top)
        unknown = not alternatives or not alternatives[0]["text"].strip() or "[unk]" in alternatives[0]["text"]
        return np.array(best + [float(unknown)])

    def confidence(self, alternatives: list[dict]) -> float:
        return float(1 / (1 + np.exp(-(self.features(alternatives) @ self.weights + self.bias))))


class RecentAudio:
    def __init__(self, seconds: float):
        self._blocks = deque(maxlen=max(1, round(seconds / BLOCK_SECONDS)))

    def add(self, block: np.ndarray) -> None:
        self._blocks.append(block)

    def audio(self) -> np.ndarray:
        return np.concatenate(self._blocks) if self._blocks else np.zeros(0, dtype=np.int16)


# A score this close to the threshold without reaching it is logged as a near-miss (a possible missed wake).
NEAR_FRACTION = 0.6
NEAR_QUIET_S = 1.0  # a near-miss ends once the score has stayed below the near line this long
FOLLOW_EVERY_S = 3.0  # how often TARS looks for newly installed wake models while it listens


class NearMisses:
    """Wake scores into near-misses, shared by the assistant and the mic test so both count the same."""

    def __init__(self, threshold: float):
        self.threshold = threshold
        self.near = threshold * NEAR_FRACTION
        self.peak = 0.0
        self.rose = False  # the last score was the near-miss's new peak
        self._quiet = 0.0

    def update(self, score: float, seconds: float) -> float | None:
        """Feed one score, and how much audio it covers. Returns the peak once a near-miss has ended."""
        self.rose = False
        if score >= self.threshold:
            self.peak = 0.0
        elif score >= self.near:
            self.rose, self.peak, self._quiet = score > self.peak, max(self.peak, score), 0.0
        elif self.peak:
            self._quiet += seconds
            if self._quiet >= NEAR_QUIET_S:
                peak, self.peak = self.peak, 0.0
                return peak
        return None


SURE_BLOCKS = 4  # how long a wake listens on before the check when `sure` is on: 4 x 80 ms
# With `sure` on, a first check runs this far into it (2 x 80 ms): a clear "TARS" is whole by then, so a check this
# confident of it answers without the rest. Measured on 231 wakes on the Pi: 29 of the 36 answered got through it, at
# 0.93-0.96; two the full check turns down scored 0.45-0.49 on it, below EARLY_SURE, so they're checked again.
EARLY_BLOCKS = 2
EARLY_SURE = 0.8


class NameWatch:
    """The name, listened for while a follow-up is recorded: said then, it's a call like any other, and what's being
    recorded (people talking, the TV) is no longer what matters. On its own thread, so the recording never waits on
    the models. `called` is set once the double-check confirms it, with `audio` and `after_name` as a wake's."""

    def __init__(self, trigger: VerifiedTrigger, journal: Journal | None = None):
        """`journal`: where the calls it checks are kept, if not the trigger's."""
        self._trigger, self._blocks, self._journal = trigger, queue.SimpleQueue(), journal
        self._closed, self._thread = threading.Event(), None
        self.called = threading.Event()
        self.audio: np.ndarray | None = None
        self.after_name: Future[np.ndarray] | None = None

    def feed(self, pcm: bytes) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True, name="name-watch")
            self._thread.start()
        self._blocks.put(pcm)

    def close(self) -> None:
        self._closed.set()
        self._blocks.put(b"")

    def _run(self) -> None:
        try:
            with self._trigger._busy:
                self._listen()
        except Exception as e:  # noqa: BLE001 - the follow-up is heard as ever
            print(f"(couldn't listen for the name in a follow-up: {e!r})")

    def _listen(self) -> None:
        t = self._trigger
        t._fired = True  # whatever comes of this, the model is reset before it listens again
        t._trigger.reset()
        recent, held = RecentAudio(t.pair.check_window_s), b""
        size = BLOCK_SAMPLES * 2
        while not self._closed.is_set():
            held += self._blocks.get()
            while len(held) >= size and not self._closed.is_set():
                block, held = np.frombuffer(held[:size], dtype=np.int16), held[size:]
                recent.add(block)
                score = t._trigger.score(block)
                if score < t._trigger.threshold:
                    continue
                if t.confirm(audio := recent.audio(), score, self._journal, again=False) == ANSWER:
                    self.audio, self.after_name = audio, t.after_name
                    self.called.set()
                    return
                t._trigger.reset()


class VerifiedTrigger:
    last_audio: np.ndarray | None = None  # what woke it, for hearing that voice alone over others
    # On a confirmed wake, what followed the name in the wake window: found while TARS gets on with it.
    after_name: Future[np.ndarray] | None = None
    pair: Pair

    def __init__(
        self,
        pairs: PairSource,
        models_dir: Path,
        journal: Journal | None = None,
        make_trigger: Callable[[str, float], WakeModel] = wake_word_trigger,
        make_verifier: Callable[[str, Path], PhraseVerifier] = PhraseVerifier,
        second_chance: Callable[[np.ndarray], Iterable[np.ndarray]] | None = None,
        sure: float = 0.0,
        ask: bool = True,
    ):
        """The wake model, threshold, check and check window come from the pair `pairs` has in use, and follow it
        while TARS runs. `second_chance` (extract.SecondChance): for a wake the check turns down, other versions of
        its audio to check again, such as an enrolled voice taken out of the TV; the first that passes answers.
        `sure` (0 = off): a wake the installed model scored at least this high stands when the check heard no words
        at all, as over a loud TV, where the recognizer often makes out nothing; heard words decide. `ask`: a close call
        is ASK ("Did you call me?"); off, it's turned down like any other lookalike."""
        self._pairs, self._models_dir, self._journal, self._sure, self._ask = pairs, models_dir, journal, sure, ask
        self._second_chance = second_chance
        self._make_trigger, self._make_verifier = make_trigger, make_verifier
        self._stamp, self.pair, self._verifier = None, None, None
        self._fired = False  # a wake was answered and the model not reset since
        self._busy = threading.Lock()  # the models are one listener's at a time: wait()'s, or a NameWatch's
        self._follow_versions(quiet=True)
        self.phrase = self._trigger.phrase

    def wait(self, mic: Microphone, due: Due | None = None) -> str:
        """Returns ANSWER for a confirmed wake, ASK when it sounded close but not quite, DUE when `due` says a
        reminder is due."""
        with self._busy:
            return self._wait(mic, due)

    def watch(self, journal: Journal | None = None) -> NameWatch:
        """Listens for the name in audio someone else reads: a follow-up being recorded, or a phone call."""
        return NameWatch(self, journal)

    def _wait(self, mic: Microphone, due: Due | None) -> str:
        self.after_name = None
        if self._fired:  # the last wake's reset, put off until now: nobody waits on it here
            self._trigger.reset()
            self._fired = False
        mic.clear()

        def fresh() -> tuple[RecentAudio, NearMisses, None]:
            return RecentAudio(self.pair.check_window_s), NearMisses(self._trigger.threshold), None

        recent, near, peak_audio = fresh()
        follow_blocks, blocks = max(1, round(FOLLOW_EVERY_S / BLOCK_SECONDS)), 0
        while True:
            blocks += 1
            if blocks % follow_blocks == 0 and self._follow_versions():
                recent, near, peak_audio = fresh()
            block = mic.read()
            recent.add(block)
            score = self._trigger.score(block)
            peak = near.update(score, len(block) / SAMPLE_RATE)
            if near.rose:
                peak_audio = recent.audio()
            if peak is not None and self._journal:
                self._journal.near_miss(peak_audio, peak, self.pair.wake_model)
            if score < self._trigger.threshold:
                if due and due():
                    return DUE
                continue
            if self._sure and self.pair.version == INSTALLED:
                # The model fires partway through the name and is surest a moment later, as the rest comes in. A clear
                # "TARS" is whole EARLY_BLOCKS on, and a check sure of it answers then; anything else hears the moment
                # out, so a slow "TARS" is heard whole, and one the check can't make out is judged on how sure the
                # model got.
                score = self._listen_on(mic, recent, score, EARLY_BLOCKS)
                early = self._verifier.decide(audio := recent.audio())
                if early[0] == ANSWER and (self._verifier.last_confidence or 0.0) >= EARLY_SURE:
                    self._fired = True
                    return self.confirm(audio, score, decided=early)
                score = self._listen_on(mic, recent, score, SURE_BLOCKS - EARLY_BLOCKS)
            outcome = self.confirm(recent.audio(), score)
            # The model's reset stops the same name firing again, and takes about 0.6 s on a Pi 4 (openWakeWord
            # rebuilds its feature buffers): a wake turned down has it now, before listening on; one TARS answers has
            # it when TARS next listens for its name, so the greeting doesn't wait on it.
            if outcome != IGNORE:
                self._fired = True
                return outcome
            self._trigger.reset()

    def _listen_on(self, mic: Microphone, recent: RecentAudio, score: float, blocks: int) -> float:
        """`blocks` more of the wake, into `recent`; the highest score the model gave, `score` included."""
        for _ in range(blocks):
            block = mic.read()
            recent.add(block)
            score = max(score, self._trigger.score(block))
        return score

    def confirm(
        self,
        audio: np.ndarray,
        score: float,
        journal=None,
        wake_model: str = "",
        decided: tuple[str, str] | None = None,
        again: bool = True,
    ) -> str:
        """The double-check of a wake the model scored `score` on `audio` (the check window that ends on it): ANSWER,
        ASK or IGNORE, kept in the journal. Not IGNORE: `last_audio` is `audio`, and on ANSWER `after_name` is being
        found. Also for a network body that ran only the wake model itself (bodylink.RemoteTrigger), which keeps the
        wake in its room's `journal`, under its own `wake_model`. `decided`: the check's (outcome, heard) on `audio`,
        when it's already been run. `again`: whether a wake turned down gets its second chance, which takes longer."""
        outcome, heard = decided or self._verifier.decide(audio)
        if outcome == ASK and not self._ask:
            outcome = IGNORE
        # `sure` is a score of the installed model's own: a body's wake was scored by its own model (wake_model), on a
        # scale of its own, so the words the check heard decide alone.
        own, why = not wake_model, ""
        if outcome == IGNORE and own and self._sure and self.pair.version == INSTALLED and score >= self._sure:
            outcome = ANSWER if heard_nothing(heard) else IGNORE
            why = "the wake model was sure" if outcome == ANSWER else ""
        if outcome == IGNORE and again and self._second_chance:
            outcome, heard = self._again(audio, heard)
        journal = journal or self._journal
        check, room = self._verifier.last_confidence, getattr(journal, "room", None)
        print(wake_line(outcome, heard, self.phrase, score, check, room, why))
        if journal:
            journal.wake(
                audio,
                score,
                outcome,
                heard,
                self._verifier.last_confidence,
                wake_model or self.pair.wake_model,
                self.pair.check_model,
            )
        if outcome == IGNORE:
            return outcome
        self.last_audio = audio
        self.after_name = self.find_after_name(audio) if outcome == ANSWER else None
        return outcome

    def _again(self, audio: np.ndarray, heard: str) -> tuple[str, str]:
        """The second chance: ANSWER if another version of `audio` passes the check, else IGNORE as it was. Never
        ASK: a close call in extracted audio isn't worth interrupting for."""
        try:
            for version in self._second_chance(audio):
                outcome, again = self._verifier.decide(version)
                if outcome == ANSWER:
                    return ANSWER, f"{again} (a voice taken out of the mix)"
        except Exception as e:  # noqa: BLE001 - the raw check's answer stands
            print(f"(the second chance failed: {e!r})")
        return IGNORE, heard

    def find_after_name(self, audio: np.ndarray) -> Future[np.ndarray]:
        """Where the name ends takes a recognizer pass (about 0.25 s on a Pi 4): made on the side, so the greeting
        doesn't wait for it. The mic keeps what's said meanwhile."""
        found: Future[np.ndarray] = Future()
        verifier = self._verifier

        def find() -> None:
            try:
                found.set_result(after_name(audio, verifier.name_end_s(audio)))
            except Exception as e:  # noqa: BLE001 - the request is heard from the mic alone
                found.set_exception(e)

        threading.Thread(target=find, daemon=True, name="after-name").start()
        return found

    def _follow_versions(self, quiet: bool = False) -> bool:
        """Switches to the pair in use if it changed; True if it did. A pair that won't load gives way to the
        installed one; only a broken installed pair (a mistake in config.toml) raises, and only at startup."""
        try:
            stamp = self._pairs.stamp()
            if stamp == self._stamp:
                return False
            self._stamp = stamp
            pair = self._pairs.in_use()
            if pair == self.pair:
                return False
            try:
                self._listen_with(pair)
            except Exception as e:  # whatever a damaged model file makes its loader raise
                installed = self._pairs.installed()
                if pair == installed:
                    raise
                print(f"(couldn't load the wake models {pair.version}, using the installed ones: {e!r})")
                if installed == self.pair:
                    return False
                self._listen_with(installed)
            if not quiet:
                print(f"(now listening with the wake models {self.pair.version})")
            return True
        except Exception as e:  # mid-run, nothing may stop TARS listening
            if self.pair is None:
                raise
            print(f"(couldn't switch the wake models, keeping {self.pair.version}: {e!r})")
            return False

    def _listen_with(self, pair: Pair) -> None:
        trigger = self._make_trigger(str(pair.model_path), pair.threshold)
        if self._verifier is None:
            self._verifier = self._make_verifier(trigger.phrase, self._models_dir)
        self._verifier.use_check(pair.check)
        self._trigger, self.pair = trigger, pair
