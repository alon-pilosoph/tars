"""Getting a household member's voice out of mixed audio (the TV, other people talking), for the wake's double-check.
Experimental and off by default ([extract] enabled).

The double-check always hears the raw audio first, so a guest's "hey TARS" is judged as it always is. Only when it
turns a wake down, and that wake was said over other speech (`mixed`), does each enrolled voice get taken out of the
same few seconds and checked again: one more chance, never a filter. The taking out runs on an extraction server
(tools/extract_server.py: WeSep's target speaker extraction, too slow for a Pi 4, about 0.2 s on a GPU), fed a few of
each person's ordinary requests (voice_data/enroll/<name>/*.wav) as the reference. Measured offline on the owner's
takes over a real TV hour (docs/wake-word.md): answered 70/44/20/12% at voice 10/5/0/-5 dB over the TV, 93/76/52/22%
with the second chance, and no extra false answers on the TV-only hours or on his own lookalikes.
"""

import io
from collections.abc import Callable, Iterator
from pathlib import Path

import numpy as np

from .audio import SAMPLE_RATE
from .config import FOCUS_WHEN

ENROLL_MAX_S = 15.0  # of each person's reference audio: enough for the speaker encoder, small to send
NAME_S = 1.2  # the end of a wake window that holds "hey TARS"; what's before it is what was around it
STEP = 512  # the speech detector's step
# When a conversation hears one voice alone ([extract] focus_when): with a TV on, after a wake said over other speech,
# or either.
OVER_TV, OVER_SPEECH, EITHER = FOCUS_WHEN


def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(x.astype(np.float64) ** 2))) + 1e-3


def mixed(audio: np.ndarray, speech: Callable[[np.ndarray], float], share: float, level_db: float) -> bool:
    """Whether a wake window was said over other speech: the speech detector (`speech`, fed STEP-sample steps in
    order) hears speech in at least `share` of what came before the name, and the name is at most `level_db` louder
    than it. Offline, this flags 83-92% of takes over a real TV and none in quiet."""
    cut = len(audio) - int(NAME_S * SAMPLE_RATE)
    before, name = audio[:cut], audio[cut:]
    steps = [before[i : i + STEP] for i in range(0, len(before) - STEP + 1, STEP)]
    if not steps:
        return False
    talking = np.mean([speech(s) >= 0.5 for s in steps])
    return bool(talking >= share and 20 * np.log10(_rms(name) / _rms(before)) <= level_db)


def kept_enough(voice: np.ndarray, audio: np.ndarray, least: float) -> bool:
    """Whether an extraction (`voice`, float, full scale 1) of `audio` (int16) can be trusted at all: one that kept
    almost nothing (a wrong reference, a failed pass) would be checked as silence, so it's dropped and the raw audio's
    answer stands."""
    if not np.isfinite(voice).all():
        return False
    level = float(np.sqrt(np.mean((audio.astype(np.float64) / 32768) ** 2)))
    return bool(level > 0 and np.sqrt(np.mean(voice.astype(np.float64) ** 2)) / level >= least)


def pack(**arrays: np.ndarray) -> bytes:
    buffer = io.BytesIO()
    np.savez(buffer, **arrays)
    return buffer.getvalue()


def unpack(data: bytes) -> dict[str, np.ndarray]:
    with np.load(io.BytesIO(data), allow_pickle=False) as z:
        return {k: z[k] for k in z.files}


class Extractor:
    """The client for the extraction server: each enrolled person's voice, taken out of a wake window."""

    def __init__(self, url: str, enroll: Path, timeout_s: float, least: float, http=None):
        import httpx

        self._url, self._timeout, self._least = url, timeout_s, least
        self._http = http or httpx.Client(timeout=timeout_s)
        self.voices = self._references(enroll)

    @staticmethod
    def _references(folder: Path) -> dict[str, np.ndarray]:
        """Each person's reference: their WAVs (16 kHz mono), joined, at most ENROLL_MAX_S."""
        import soundfile as sf

        voices = {}
        for person in sorted(p for p in folder.glob("*") if p.is_dir()) if folder.is_dir() else []:
            parts = []
            for wav in sorted(person.glob("*.wav")):
                x, rate = sf.read(str(wav), dtype="int16", always_2d=True)
                if rate == SAMPLE_RATE:
                    parts += [x.mean(axis=1).astype(np.int16), np.zeros(SAMPLE_RATE // 4, np.int16)]
            if parts:
                voices[person.name] = np.concatenate(parts)[: int(ENROLL_MAX_S * SAMPLE_RATE)]
        return voices

    def extract(self, audio: np.ndarray, reference: np.ndarray, whole: bool = True) -> np.ndarray | None:
        """`reference`'s voice out of `audio` (int16), or None if the server failed. `whole` (a wake window): also None
        if it kept too little, and raised to full scale for the check. Not `whole` (a piece of a recording, where
        they may well be quiet): at its own level, so the pieces join up."""
        try:
            reply = self._http.post(self._url, content=pack(mix=audio, enroll=reference), timeout=self._timeout)
            reply.raise_for_status()
            voice = unpack(reply.content)["voice"]
        except Exception as e:  # noqa: BLE001 - the raw check's answer stands
            print(f"(couldn't take a voice out of the mix: {e!r})")
            return None
        if not np.isfinite(voice).all():
            return None
        if not whole:
            return (np.clip(voice, -1, 1) * 32767).astype(np.int16)
        if not kept_enough(voice, audio, self._least):
            return None
        peak = float(np.abs(voice).max()) or 1.0
        return (np.clip(voice / peak * 0.9, -1, 1) * 32767).astype(np.int16)

    def each_voice(self, audio: np.ndarray) -> Iterator[np.ndarray]:
        """Each enrolled voice taken out of `audio`, one at a time, so the first that passes ends it."""
        for reference in self.voices.values():
            if (voice := self.extract(audio, reference)) is not None:
                yield voice


class SecondChance:
    """What VerifiedTrigger asks when the double-check turns a wake down: the enrolled voices taken out of that wake
    window, but only when it was said over other speech, and only a voice that, taken out, sounds like that person
    (`embed`, speaker similarity to their own reference, at least `same_voice`). Without that last test, a TV line
    with a "hey TARS"-ish sound in it came out of the extraction clean enough to pass the check: live, six of the
    seven wakes it answered were the TV's, at 0.08-0.41 like the owner's voice; his own one was 0.63."""

    def __init__(self, extractor: Extractor, speech_detector, share: float, level_db: float,
                 embed: Callable[[np.ndarray], np.ndarray] | None = None, same_voice: float = 0.0):  # fmt: skip
        self._extractor, self._detector = extractor, speech_detector
        self._share, self._level_db = share, level_db
        self._embed, self._same_voice = embed, same_voice
        self._prints: dict[str, np.ndarray] | None = None

    def _sounds_like(self, name: str, voice: np.ndarray) -> bool:
        if self._embed is None:
            return True
        if self._prints is None:
            self._prints = {n: _unit(self._embed(ref)) for n, ref in self._extractor.voices.items()}
        score = float(_unit(self._embed(voice)) @ self._prints[name])
        if score < self._same_voice:
            print(f"(a voice taken out of the mix, but only {score:.2f} like {name}'s: not them)")
            return False
        return True

    def __call__(self, audio: np.ndarray) -> Iterator[np.ndarray]:
        if not self._extractor.voices:
            return iter(())
        self._detector.reset()
        if not mixed(audio, self._detector, self._share, self._level_db):
            return iter(())
        return (
            voice
            for name, reference in self._extractor.voices.items()
            if (voice := self._extractor.extract(audio, reference)) is not None and self._sounds_like(name, voice)
        )


class FocusedSpeech:
    """A speech detector that hears one person: every STEP of the recording, the last CONTEXT is sent to the
    extraction server with their reference, and the detector (Silero) judges the newest STEP of what comes back. So the
    end of their turn is heard over a TV that never stops talking, and what they said, without the TV, is `pcm()`.
    If the server fails, it judges the raw audio from then on, as without it. Offline, on the owner's requests with
    real TV after them: turns still going 6 s after he stopped fell from 60-73% to 0-15%, ending 0.6-0.7 s after his
    last word as in quiet; about 0.2 s of GPU time per step."""

    STEP_S, CONTEXT_S = 0.48, 3.0
    HEARD = 0.5  # how sure the speech detector must be, of a step of their extracted voice, that they're talking

    def __init__(self, extractor: Extractor, reference: np.ndarray, detector, raw_detector=None):
        """`raw_detector`: a tentative focus, for when it isn't known that they're the one talking (a wake with the TV
        on): until their voice is heard in what comes back, the recording hears the raw audio through this detector,
        as without a focus, and `pcm()` is None. Someone else talking (a guest, someone not enrolled) is then heard
        as always rather than taken out with the TV."""
        self._extractor, self._reference, self._detector = extractor, reference, detector
        self._raw_detector = raw_detector
        self._step, self._context = int(self.STEP_S * SAMPLE_RATE), int(self.CONTEXT_S * SAMPLE_RATE)
        self.reset()

    def reset(self) -> None:
        self._raw: list[np.ndarray] = []
        self._voice: list[np.ndarray] = []
        self._pending = 0
        self._last = 0.0
        self.failed = False
        self.heard = self._raw_detector is None
        self._detector.reset()
        if self._raw_detector is not None:
            self._raw_detector.reset()

    def __call__(self, block: np.ndarray) -> float:
        self._raw.append(block)
        if self.failed:
            return self._as_raw(block)
        raw_p = None if self.heard else self._raw_detector(block)
        self._pending += len(block)
        if self._pending >= self._step:
            raw = np.concatenate(self._raw)
            voice = self._extractor.extract(raw[-self._context :], self._reference, whole=False)
            if voice is None:
                self.failed = True
                self._detector.reset()
                return self._as_raw(block) if raw_p is None else raw_p
            newest = voice[-self._pending :]
            self._voice.append(newest)
            self._last = max(self._detector(newest[i : i + STEP]) for i in range(0, len(newest) - STEP + 1, STEP))
            self._pending = 0
            if not self.heard and self._last >= self.HEARD:
                self.heard = True
                print("(their voice heard over the TV: listening to it alone)")
        return self._last if self.heard else raw_p

    def _as_raw(self, block: np.ndarray) -> float:
        """The raw audio's speech, once the server has failed: through the raw detector if there is one, else the
        focused one, which now hears raw audio."""
        return (self._raw_detector or self._detector)(block)

    def pcm(self) -> np.ndarray | None:
        """What they said, the TV taken out; None if the server failed or, tentative, their voice was never heard
        (then the raw recording is what there is)."""
        return None if self.failed or not self.heard or not self._voice else np.concatenate(self._voice)


class RequestFocus:
    """With a TV on, or after a wake by an enrolled person said over other speech: their voice alone, for the whole
    conversation. `for_conversation` decides; the recording then uses the FocusedSpeech it returns as its speech
    detector, and `transcribe` sends what they said, without the TV, as a finished recording (the streaming service
    would hear the TV). The brain isn't told: a note that the transcript may hold other voices' words made it find
    the right request less often (extracted voice, +5/0/-5 dB: 88/81/58% without the note, 79/81/50% with), the
    transcript is clean enough."""

    def __init__(self, extractor: Extractor, detector, transcribe: Callable[[bytes], str], share: float,
                 level_db: float, embed: Callable[[np.ndarray], np.ndarray], same_voice: float,
                 when: str = OVER_SPEECH, raw_detector=None):  # fmt: skip
        """`when`: which conversations get it (FOCUS_WHEN). `raw_detector`: another speech detector like `detector`,
        for the raw audio of a tentative focus (for_tv)."""
        self._extractor, self._detector, self._transcribe = extractor, detector, transcribe
        self._share, self._level_db = share, level_db
        self._embed, self._same_voice = embed, same_voice
        self._when, self._raw_detector = when, raw_detector
        self._prints: dict[str, np.ndarray] | None = None

    def for_conversation(self, audio: np.ndarray | None, tv_on: bool) -> FocusedSpeech | None:
        """The focus for a conversation from a wake: a tentative one with a TV on (for_tv), else one for a wake said
        over other speech by someone enrolled (for_wake), as `when` allows."""
        if tv_on and self._when in (OVER_TV, EITHER) and (focus := self.for_tv()):
            return focus
        return self.for_wake(audio) if self._when in (OVER_SPEECH, EITHER) else None

    def for_tv(self) -> FocusedSpeech | None:
        """With a TV on, a tentative focus on the one enrolled person: nothing is sent before "Yes?" (finding out
        who woke it took seconds live, with "Yes?" waiting), and the recording hears the raw audio as always until
        their voice comes out of the mix. The test for other speech before the wake isn't asked either: the
        speakerphone cuts the TV to silence when someone close speaks up, so live it rarely saw the TV that was on.
        None with nobody, or more than one person, enrolled: whose voice to listen for isn't known then."""
        if len(self._extractor.voices) != 1 or self._raw_detector is None:
            return None
        name, reference = next(iter(self._extractor.voices.items()))
        print(f"(a TV is on: listening for {name}'s voice over it)")
        return FocusedSpeech(self._extractor, reference, self._detector, self._raw_detector)

    def _voiceprints(self) -> dict[str, np.ndarray]:
        if self._prints is None:
            self._prints = {name: _unit(self._embed(ref)) for name, ref in self._extractor.voices.items()}
        return self._prints

    def for_wake(self, audio: np.ndarray | None) -> FocusedSpeech | None:
        """Their FocusedSpeech, or None: not said over other speech, or not someone enrolled. Who woke it is found
        from the wake itself: each enrolled voice is taken out of it, and the one whose extraction sounds like their
        own reference (speaker similarity >= same_voice) is them. Over a TV the raw wake is too mixed to tell (0.0 to
        0.36 against the owner's reference, offline); his extracted wakes scored 0.44 to 0.64, the same wakes taken
        out with a stranger's reference at most 0.34, and the TV alone at most 0.16. So a guest's voice, which comes
        out as nobody's, is never taken for theirs."""
        if audio is None:
            return None
        self._detector.reset()
        if not mixed(audio, self._detector, self._share, self._level_db):
            return None
        best, best_score = None, self._same_voice
        for name, ref in self._extractor.voices.items():
            voice = self._extractor.extract(audio, ref)
            if voice is None:
                continue
            score = float(_unit(self._embed(voice)) @ self._voiceprints()[name])
            if score >= best_score:
                best, best_score = name, score
        if best is None:
            return None
        print(f"({best}'s voice over other speech, {best_score:.2f} like their own)")
        return FocusedSpeech(self._extractor, self._extractor.voices[best], self._detector)

    def transcribe(self, focus: FocusedSpeech, raw: bytes) -> str:
        voice = focus.pcm()
        return self._transcribe(raw if voice is None else voice.tobytes())


def _unit(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float64).ravel()
    return v / (np.linalg.norm(v) or 1.0)
