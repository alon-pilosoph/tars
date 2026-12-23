"""Speech to text: streamed to Deepgram while you talk, with OpenAI transcribing the same recording if that fails.
With Flux, Deepgram also decides when you've finished talking. Or on this machine, with faster-whisper.

A session starts when TARS starts listening, before anyone speaks, so a streaming service can connect ahead. It's fed
the audio as it's recorded, asked for the words so far (at a pause, and at the end), and closed.

A recording that's already finished (a voice message on Telegram) goes the same way, to Deepgram and then OpenAI, but
to Deepgram's endpoint for whole recordings: Flux would end the turn at the first long pause.
"""

import json
import queue
import threading
from collections.abc import Callable
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlencode

import numpy as np

from . import usage
from .audio import SAMPLE_RATE, wav_bytes
from .config import DEEPGRAM_STT_MODEL, STTConfig
from .errors import ServiceError, said, status_of

if TYPE_CHECKING:
    import httpx
    from openai import OpenAI

DEEPGRAM_URL = "wss://{host}/v1/listen"
DEEPGRAM_FILE_URL = "https://{host}/v1/listen"
# A whole recording takes Deepgram about a tenth of its length; this is for a few minutes of it, with room.
FILE_TIMEOUT_S = 30.0
# A request said aloud ([home] local_first, a voice picked out over the TV): seconds of audio, back in well under one.
SPOKEN_FILE_TIMEOUT_S = 10.0
# With someone waiting for that, the backup is asked too once the first service has taken this long.
BACKUP_AFTER_S = 1.5
FLUX_URL = "wss://{host}/v2/listen"
FLUX_MODEL = "flux-general-en"


def audio_seconds(size: int) -> float:
    """How long `size` bytes of TARS's audio (16 kHz mono, 16-bit) last: what speech to text is billed by."""
    return size / 2 / SAMPLE_RATE


CONNECT_S = 5.0
MAX_KEYTERMS = 100  # Flux's most
# How sure Flux must be that the turn is over, and how sure for an early "maybe" (where a draft starts).
FLUX_EOT, FLUX_EAGER_EOT = 0.7, 0.5
# Flux ends a turn after this much silence whatever it thinks; the recorder's backstop is a little sooner.
FLUX_TIMEOUT_MS = 3000
# Once the recording is over, Flux sends the words it has and closes within about a quarter second.
FLUX_LAST_WORDS_S = 1.0
FINAL_TIMEOUT_S = 5.0
# Deepgram closes a stream that gets no audio for 10 s; while nobody speaks, this keeps it open.
KEEPALIVE_S = 4.0


class TurnState(StrEnum):
    LISTENING = "listening"
    MAYBE_DONE = "maybe_done"  # worth starting an answer
    DONE = "done"
    FAILED = "failed"  # the service is gone: the recorder's own rules take over


class Session(Protocol):
    # Where the turn stands, for a service that decides when the speaker is done; None for one that doesn't.
    turn_state: Callable[[], TurnState] | None

    def feed(self, pcm: bytes) -> None:
        """16 kHz mono int16 audio, as it's recorded."""

    def transcript(self) -> str:
        """The words in everything fed so far. More audio may follow until finish(). A streaming service that fails
        raises ServiceError (OpenAI's, OpenAIError)."""

    def finish(self) -> None:
        """The recording is over. May do nothing."""

    def close(self) -> None: ...


class Transcriber(Protocol):
    def session(self, expect: tuple[str, ...] = ()) -> Session:
        """`expect`: words the speaker will likely say (the choices TARS just offered), for a service that can lean
        towards them."""
        ...


def with_keyterms(url: str, expect: tuple[str, ...]) -> str:
    """Deepgram's keyterm prompting: each word to expect, as its own `keyterm` (Nova-3 and Flux)."""
    return url + "".join(f"&{urlencode({'keyterm': term})}" for term in expect)


def deepgram_connect(url: str, key: str, open_timeout: float = CONNECT_S, **kwargs):
    from websockets.sync.client import connect

    return connect(url, additional_headers={"Authorization": f"Token {key}"}, open_timeout=open_timeout, **kwargs)


class BufferedSession:
    """For services that take a finished recording: keeps the audio and sends it all when asked."""

    turn_state = None

    def __init__(self, transcribe: Callable[[bytes], str]):
        self._transcribe = transcribe
        self._audio = bytearray()

    def feed(self, pcm: bytes) -> None:
        self._audio += pcm

    def transcript(self) -> str:
        return self._transcribe(bytes(self._audio))

    def finish(self) -> None:
        pass

    def close(self) -> None:
        self._audio.clear()


class OpenAITranscriber:
    """OpenAI's speech to text, or (`at_home`) any server at home that speaks its API ([stt] local_url: whisper.cpp's
    server, for one), with [stt] local_model, unmetered."""

    def __init__(self, client: OpenAI, cfg: STTConfig, at_home: bool = False):
        self._client = client
        self._cfg = cfg
        self._model, self._at_home = (cfg.local_model, True) if at_home else (cfg.model, False)

    def session(self, expect: tuple[str, ...] = ()) -> Session:
        return BufferedSession(self._transcribe)

    def _transcribe(self, pcm: bytes) -> str:
        result = self._client.audio.transcriptions.create(
            model=self._model,
            file=("speech.wav", wav_bytes(pcm), "audio/wav"),
            language=self._cfg.language or None,
        )
        if not self._at_home:
            usage.stt("openai", self._model, audio_seconds(len(pcm)))
        return result.text.strip()


# [stt] local_model's Parakeet names: sherpa-onnx's int8 exports of NVIDIA's English models (CC-BY-4.0), each one
# archive among sherpa-onnx's releases. The small one is the one a Pi 4 hears in about half a second.
PARAKEET = {
    "parakeet-110m": "sherpa-onnx-nemo-parakeet_tdt_transducer_110m-en-36000-int8",
    "parakeet-0.6b": "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8",
}
PARAKEET_FOLDER = "models/parakeet"
PARAKEET_RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models"
PARAKEET_FILES = ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt")
PARAKEET_DOWNLOAD_S = 60.0

# Whisper writes "You" or "Thank you" over a cough, the TV or a hum: a segment it rates likelier silence is dropped.
NO_SPEECH = 0.6


class LocalTranscriber:
    """Speech to text on this machine ([stt] provider = "local"): no key and nothing sent anywhere. NVIDIA's Parakeet
    (a [stt] local_model in PARAKEET, through sherpa-onnx) or faster-whisper (any other). The recording is written
    down once you've stopped, like OpenAI's. The model is downloaded the first time (Parakeet's into `folder`), then
    loaded once per process and shared (`preload`: from the start, in the background, so the first request doesn't
    wait for it)."""

    def __init__(
        self,
        cfg: STTConfig,
        load: Callable[[str], object] | None = None,
        preload: bool = True,
        folder: Path = Path(PARAKEET_FOLDER),
    ):
        self._cfg = cfg
        self._load = load or (partial(_parakeet, folder=folder) if cfg.local_model in PARAKEET else _whisper)
        if preload:
            threading.Thread(target=self._quiet_load, daemon=True, name="whisper-load").start()

    def session(self, expect: tuple[str, ...] = ()) -> Session:
        """`expect`: the household's words and the choices just offered, given to Whisper as hotwords."""
        return BufferedSession(lambda pcm: self._transcribe(pcm, expect))

    def _quiet_load(self) -> None:
        try:
            self._loaded()
        except Exception as e:  # noqa: BLE001 - said once here; the request that needs it says it again, briefly
            print(f"(speech to text's {self._cfg.local_model} didn't load: {said_briefly(e)})", flush=True)

    def _loaded(self):
        return _shared_model(self._cfg.local_model, self._load)

    def _transcribe(self, pcm: bytes, expect: tuple[str, ...] = ()) -> str:
        audio = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768
        if not audio.size:
            return ""
        try:
            segments, _ = self._loaded().transcribe(
                audio,
                language=self._cfg.language or None,
                beam_size=5,
                vad_filter=True,
                condition_on_previous_text=False,
                hotwords=" ".join(expect) or None,
            )
            heard = [s.text.strip() for s in segments if getattr(s, "no_speech_prob", 0.0) < NO_SPEECH]
            return " ".join(heard).strip()
        except Exception as e:
            raise ServiceError(f"local speech to text failed: {said_briefly(e)}") from e


_models: dict[str, object] = {}
_models_lock = threading.Lock()


def _shared_model(name: str, load: Callable[[str], object]):
    """One copy of each faster-whisper model in the process, whoever asks: the voice, the house's commands and a
    Telegram voice message share it (small.en is hundreds of MB, on a Pi)."""
    with _models_lock:
        if name not in _models:
            _models[name] = load(name)
        return _models[name]


def said_briefly(e: Exception) -> str:
    """An exception's message, on one line and short: a download's failure comes with a page of detail."""
    text = " ".join(str(e).split()) or type(e).__name__
    return text if len(text) <= 160 else f"{text[:157]}..."


def _whisper(model: str):
    """faster-whisper's `model` (a name, downloaded once into Hugging Face's cache, or a folder), on the CPU in int8:
    the fastest there is on a Pi, and on a Mac within a few tens of milliseconds of anything else."""
    import logging

    import ctranslate2
    from faster_whisper import WhisperModel

    ctranslate2.set_log_level(logging.ERROR)
    try:  # online first otherwise: a network that's down costs over a minute
        return WhisperModel(model, device="cpu", compute_type="int8", local_files_only=True)
    except Exception:  # noqa: BLE001 - not here yet, whatever the library calls that: downloaded once, now
        return WhisperModel(model, device="cpu", compute_type="int8")


class _Heard:
    text: str
    no_speech_prob = 0.0

    def __init__(self, text: str):
        self.text = text


class _Parakeet:
    """sherpa-onnx's recognizer, answering like faster-whisper's model, so LocalTranscriber treats both alike.
    Parakeet takes no hints: `expect` goes unused."""

    def __init__(self, recognizer):
        self._recognizer = recognizer
        self._lock = threading.Lock()

    def transcribe(self, audio: np.ndarray, **_) -> tuple[list[_Heard], None]:
        with self._lock:
            stream = self._recognizer.create_stream()
            stream.accept_waveform(SAMPLE_RATE, audio)
            self._recognizer.decode_stream(stream)
            text = stream.result.text.strip()
        return ([_Heard(text)] if text else []), None


def _parakeet(name: str, folder: Path, http=None) -> _Parakeet:
    import os

    import sherpa_onnx

    where = parakeet_model(name, folder, http)
    recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=str(where / "encoder.int8.onnx"),
        decoder=str(where / "decoder.int8.onnx"),
        joiner=str(where / "joiner.int8.onnx"),
        tokens=str(where / "tokens.txt"),
        num_threads=min(4, os.cpu_count() or 1),
        model_type="nemo_transducer",
    )
    return _Parakeet(recognizer)


def parakeet_model(name: str, folder: Path, http=None) -> Path:
    """The model's folder in `folder`, downloaded and unpacked from sherpa-onnx's releases if it isn't there yet. A
    download that fails is a ServiceError saying what to do (it happens on first use, not at startup, so it fails that
    request rather than TARS), never a half-unpacked model."""
    import tarfile
    import tempfile

    import httpx

    archive = PARAKEET[name]
    where = folder / name
    if all((where / f).exists() for f in PARAKEET_FILES):
        return where
    folder.mkdir(parents=True, exist_ok=True)
    print(f"Downloading speech to text's {name} to {folder}...", flush=True)
    client = http or httpx.Client(timeout=PARAKEET_DOWNLOAD_S, follow_redirects=True)
    try:
        with tempfile.TemporaryDirectory(dir=folder) as scratch:
            packed = Path(scratch) / f"{archive}.tar.bz2"
            with client.stream("GET", f"{PARAKEET_RELEASES}/{archive}.tar.bz2") as response:
                response.raise_for_status()
                with packed.open("wb") as out:
                    for block in response.iter_bytes():
                        out.write(block)
            with tarfile.open(packed) as tar:
                tar.extractall(scratch, filter="data")
            unpacked = Path(scratch) / archive
            if not all((unpacked / f).exists() for f in PARAKEET_FILES):
                raise ServiceError(f"{archive}.tar.bz2 from {PARAKEET_RELEASES} isn't the model it should be")
            where.mkdir(exist_ok=True)
            for f in PARAKEET_FILES:
                (unpacked / f).replace(where / f)
    except (httpx.HTTPError, tarfile.TarError, OSError, EOFError) as e:
        raise ServiceError(
            f"Couldn't download speech to text's {name} ({type(e).__name__}): check the network, or unpack "
            f"{PARAKEET_RELEASES}/{archive}.tar.bz2 and put its {', '.join(PARAKEET_FILES)} in {where}"
        ) from None
    finally:
        if http is None:
            client.close()
    return where


class DeepgramTranscriber:
    """Deepgram's streaming speech to text, recognized while you talk, so the transcript is ready a moment after
    you stop."""

    def __init__(self, api_key: str, cfg: STTConfig):
        self._key, self._model = api_key, cfg.model
        params = {
            "model": cfg.model,
            "encoding": "linear16",
            "sample_rate": SAMPLE_RATE,
            "channels": 1,
            "smart_format": "true",
            "punctuate": "true",
        }
        if cfg.language:
            params["language"] = cfg.language
        self._url = f"{DEEPGRAM_URL.format(host=cfg.deepgram_host)}?{urlencode(params)}"
        self._keyterms = cfg.model.startswith("nova-3")  # the only Nova that takes them

    def session(self, expect: tuple[str, ...] = ()) -> Session:
        return DeepgramSession(with_keyterms(self._url, expect if self._keyterms else ()), self._key, self._model)


class DeepgramFileTranscriber:
    """Deepgram's speech to text for a recording that's already finished: the whole of it, sent at once, pauses and
    all."""

    def __init__(self, api_key: str, cfg: STTConfig, http: httpx.Client | None = None):
        import httpx

        self._key = api_key
        model = cfg.model if cfg.provider == "deepgram" else DEEPGRAM_STT_MODEL  # Flux has no file endpoint
        self._model = model
        params = {"model": model, "smart_format": "true", "punctuate": "true"}
        if cfg.language:
            params["language"] = cfg.language
        self._url = f"{DEEPGRAM_FILE_URL.format(host=cfg.deepgram_host)}?{urlencode(params)}"
        self._keyterms = model.startswith("nova-3")
        self._http = http or httpx.Client(timeout=FILE_TIMEOUT_S)

    def session(self, expect: tuple[str, ...] = ()) -> Session:
        return BufferedSession(lambda pcm: self._transcribe(pcm, expect))

    def _transcribe(self, pcm: bytes, expect: tuple[str, ...] = ()) -> str:
        import httpx

        if not pcm:
            return ""
        try:
            response = self._http.post(
                with_keyterms(self._url, expect if self._keyterms else ()),
                content=wav_bytes(pcm),
                headers={"Authorization": f"Token {self._key}", "Content-Type": "audio/wav"},
            )
            response.raise_for_status()
            usage.stt("deepgram", self._model, audio_seconds(len(pcm)))
            channels = response.json()["results"]["channels"]
            return channels[0]["alternatives"][0]["transcript"].strip() if channels else ""
        except (httpx.HTTPError, ValueError, KeyError, IndexError) as e:  # the last three: an answer garbled
            raise ServiceError(f"Deepgram speech to text: {said(e)}", status_of(e)) from e


def transcribe_recording(transcriber: Transcriber, pcm: bytes | np.ndarray) -> str:
    session = transcriber.session()
    try:
        session.feed(pcm.tobytes() if isinstance(pcm, np.ndarray) else pcm)
        session.finish()
        return session.transcript()
    finally:
        session.close()


class DeepgramSession:
    """Connects in the background as soon as it's made; audio fed before the connection is up waits in a queue.

    Asking for the transcript sends Finalize, which flushes what Deepgram has heard; each Finalize is answered by a
    result marked from_finalize, so transcript() waits for the answer to its own. Anything that goes wrong (the
    connection, a timeout) raises there, so the caller can fall back.
    """

    turn_state = None

    def __init__(self, url: str, key: str, model: str = ""):
        """`model`: what the audio sent is counted as (usage.py), once it's closed."""
        self._model, self._sent = model, 0
        self._outbox: queue.Queue[bytes | str | None] = queue.Queue()
        self._final: list[str] = []
        self._answered = threading.Condition()
        self._asked = self._got = 0
        self._closed = False
        self._error: Exception | None = None
        self._fed = False
        threading.Thread(target=self._run, args=(url, key), daemon=True, name="deepgram").start()

    def feed(self, pcm: bytes) -> None:
        self._fed = True
        self._sent += len(pcm)
        self._outbox.put(pcm)

    def transcript(self) -> str:
        if not self._fed:
            return ""
        with self._answered:
            self._asked += 1
            wanted = self._asked
        self._outbox.put(json.dumps({"type": "Finalize"}))
        with self._answered:
            self._answered.wait_for(lambda: self._got >= wanted or self._closed, FINAL_TIMEOUT_S)
            if self._got < wanted:
                if error := self._error:
                    raise ServiceError(f"Deepgram speech to text: {said(error)}", status_of(error)) from error
                raise ServiceError("Deepgram speech to text: no transcript in time")
            return " ".join(self._final).strip()

    def finish(self) -> None:
        pass  # each transcript() flushes what Deepgram has heard

    def close(self) -> None:
        self._outbox.put(None)
        if self._sent:  # what Deepgram bills: the audio it was sent
            usage.stt("deepgram", self._model, audio_seconds(self._sent))
            self._sent = 0

    def _run(self, url: str, key: str) -> None:
        try:
            with deepgram_connect(url, key) as ws:
                threading.Thread(target=self._receive, args=(ws,), daemon=True, name="deepgram-receive").start()
                while True:
                    try:
                        item = self._outbox.get(timeout=KEEPALIVE_S)
                    except queue.Empty:
                        item = json.dumps({"type": "KeepAlive"})
                    if item is None:
                        break
                    ws.send(item)
                ws.send(json.dumps({"type": "CloseStream"}))
        except Exception as e:  # noqa: BLE001 - reported by transcript(), which the fallback catches
            self._close(e)

    def _receive(self, ws) -> None:
        try:
            for message in ws:
                data = json.loads(message)
                if data.get("type") != "Results":
                    continue
                text = data["channel"]["alternatives"][0]["transcript"] if data.get("is_final") else ""
                with self._answered:
                    if text:
                        self._final.append(text)
                    if data.get("from_finalize"):
                        self._got += 1
                        self._answered.notify_all()
            self._close(None)
        except Exception as e:  # noqa: BLE001 - reported by transcript(), which the fallback catches
            self._close(e)

    def _close(self, error: Exception | None) -> None:
        with self._answered:
            self._error = self._error or error or ConnectionError("Deepgram closed the stream")
            self._closed = True
            self._answered.notify_all()


class FluxTranscriber:
    """Deepgram's Flux: transcribes while you talk and also decides when you're done, from how you sound and what
    you've said. `has_backup`: another transcriber has the whole recording (FallbackTranscriber), so a turn whose last
    words never came raises for it rather than returning the words so far."""

    def __init__(self, api_key: str, cfg: STTConfig, has_backup: bool = False):
        self._key, self._has_backup = api_key, has_backup
        params = {
            "model": FLUX_MODEL,
            "encoding": "linear16",
            "sample_rate": SAMPLE_RATE,
            "eot_threshold": FLUX_EOT,
            "eager_eot_threshold": FLUX_EAGER_EOT,
            "eot_timeout_ms": FLUX_TIMEOUT_MS,
        }
        self._url = f"{FLUX_URL.format(host=cfg.deepgram_host)}?{urlencode(params)}"

    def session(self, expect: tuple[str, ...] = ()) -> Session:
        return FluxSession(with_keyterms(self._url, expect), self._key, self._has_backup)


class FluxSession:
    """Connects in the background as soon as it's made, like DeepgramSession, and follows the turn as Flux calls it
    (turn_state()). Flux closes a connection that's sent a KeepAlive, so none is sent; it keeps an idle one open
    well past the few seconds TARS waits for a follow-up."""

    def __init__(self, url: str, key: str, has_backup: bool = False):
        self._has_backup = has_backup
        self._model, self._sent = FLUX_MODEL, 0
        self._outbox: queue.Queue[bytes | None] = queue.Queue()
        self._changed = threading.Condition()
        self._state, self._text = TurnState.LISTENING, ""
        self._error: Exception | None = None
        self._fed = self._finished = self._closed = False
        threading.Thread(target=self._run, args=(url, key), daemon=True, name="flux").start()

    def feed(self, pcm: bytes) -> None:
        self._fed = True
        self._sent += len(pcm)
        self._outbox.put(pcm)

    def turn_state(self) -> TurnState:
        with self._changed:
            return TurnState.FAILED if self._failed() else self._state

    def so_far(self) -> str:
        """The words heard so far, at once, whatever state the stream is in."""
        with self._changed:
            return self._text.strip()

    def finish(self) -> None:
        """The recording is over, whoever decided it: Flux gets no more audio, sends what it heard and closes."""
        with self._changed:
            self._finished = True
        self._outbox.put(None)

    def transcript(self) -> str:
        """The words so far, at once, until the recording is finished; then the turn's last words, which Flux sends
        within a moment. "" if nobody said anything. Raises if Flux failed before the turn was over, even with some
        words in: they may be only the start, and the backup has the whole recording. If it never sent the last
        words, raises when there's a backup, and otherwise returns the words so far."""
        if not self._fed:
            return ""
        with self._changed:
            if self._finished and self._state != TurnState.DONE:
                self._changed.wait_for(
                    lambda: self._state == TurnState.DONE or self._closed or self._error is not None, FLUX_LAST_WORDS_S
                )
            if self._failed():
                raise ServiceError(f"Flux: {said(self._error)}", status_of(self._error)) from self._error
            if self._finished and self._state != TurnState.DONE and not self._closed and self._has_backup:
                raise ServiceError("Flux: no last words in time")
            return self._text.strip()

    def _failed(self) -> bool:
        return self._error is not None and self._state != TurnState.DONE

    def close(self) -> None:
        self._outbox.put(None)
        if self._sent:  # what Deepgram bills: the audio it was sent
            usage.stt("deepgram", self._model, audio_seconds(self._sent))
            self._sent = 0

    def _run(self, url: str, key: str) -> None:
        try:
            with deepgram_connect(url, key) as ws:
                threading.Thread(target=self._receive, args=(ws,), daemon=True, name="flux-receive").start()
                while (item := self._outbox.get()) is not None:
                    ws.send(item)
                ws.send(json.dumps({"type": "CloseStream"}))
        except Exception as e:  # noqa: BLE001 - FAILED for the recorder; transcript() raises for the fallback
            self._fail(e)

    def _receive(self, ws) -> None:
        try:
            for message in ws:
                event = json.loads(message)
                if event.get("type") != "TurnInfo":
                    continue
                with self._changed:
                    if self._state == TurnState.DONE:
                        continue  # the turn is over: whatever comes next belongs to someone else's turn
                    self._text = event.get("transcript") or self._text
                    kind = event.get("event")
                    if kind == "EagerEndOfTurn":
                        self._state = TurnState.MAYBE_DONE
                    elif kind == "TurnResumed":
                        self._state = TurnState.LISTENING
                    elif kind == "EndOfTurn":
                        self._state = TurnState.DONE
                    self._changed.notify_all()
            with self._changed:
                self._closed = True
                self._changed.notify_all()
        except Exception as e:  # noqa: BLE001 - FAILED for the recorder; transcript() raises for the fallback
            self._fail(e)

    def _fail(self, error: Exception) -> None:
        with self._changed:
            self._error = self._error or error
            self._changed.notify_all()


class FluxCall:
    """A whole call on one Flux stream: `event(kind, transcript, sure)` for every turn event as it comes (StartOfTurn,
    Update, EagerEndOfTurn, TurnResumed, EndOfTurn), from the stream's own thread, and ("Failed", why, 0) once if it
    ends before it's closed. `sure`: how sure Flux is of its least sure word. `keyterms`: words to lean towards all
    call long."""

    def __init__(
        self,
        api_key: str,
        cfg: STTConfig,
        event: Callable[[str, str, float], None],
        keyterms: tuple[str, ...] = (),
    ):
        self._keyterms = keyterms[:MAX_KEYTERMS]
        # At the last event: how long ago its last word ended, in the audio sent; None if Flux didn't say.
        self.waited: float | None = None
        self._event, self._sent, self._closed = event, 0, False
        self._outbox: queue.Queue[bytes | str | None] = queue.Queue()
        self._failing = threading.Lock()
        self._failed = False
        url = with_keyterms(FluxTranscriber(api_key, cfg)._url, self._keyterms)
        threading.Thread(target=self._run, args=(url, api_key), daemon=True, name="flux-call").start()

    def feed(self, pcm: bytes) -> None:
        if not self._failed and not self._closed:
            self._sent += len(pcm)
            self._outbox.put(pcm)

    def expect(self, terms: tuple[str, ...]) -> None:
        """Words the next turn likely has (the choices TARS just offered), besides the call's own."""
        if not self._failed and not self._closed:
            keyterms = list(dict.fromkeys((*terms, *self._keyterms)))[:MAX_KEYTERMS]
            self._outbox.put(json.dumps({"type": "Configure", "keyterms": keyterms}))

    def close(self) -> None:
        self._closed = True
        self._outbox.put(None)
        if self._sent:  # what Deepgram bills: the audio it was sent
            usage.stt("deepgram", FLUX_MODEL, audio_seconds(self._sent))
            self._sent = 0

    def _run(self, url: str, key: str) -> None:
        try:
            with deepgram_connect(url, key) as ws:
                threading.Thread(target=self._receive, args=(ws,), daemon=True, name="flux-call-receive").start()
                while (item := self._outbox.get()) is not None:
                    ws.send(item)
                ws.send(json.dumps({"type": "CloseStream"}))
        except Exception as e:  # noqa: BLE001 - told as Failed
            self._fail(said(e))

    def _receive(self, ws) -> None:
        try:
            for message in ws:
                event = json.loads(message)
                if event.get("type") == "TurnInfo" and event.get("event"):
                    ends = [float(w["end"]) for w in event.get("words") or () if w.get("end") is not None]
                    self.waited = max(0.0, audio_seconds(self._sent) - ends[-1]) if ends else None
                    sure = min((float(w.get("confidence", 1)) for w in event.get("words") or ()), default=1.0)
                    self._event(event["event"], (event.get("transcript") or "").strip(), sure)
                elif event.get("type") == "Error":
                    self._fail(str(event.get("description") or event))
                    return
            self._fail("it closed")
        except Exception as e:  # noqa: BLE001 - told as Failed
            self._fail(said(e))

    def _fail(self, why: str) -> None:
        with self._failing:
            if self._failed or self._closed:
                return
            self._failed = True
        self._event("Failed", why, 0.0)


class HouseholdWords:
    """A transcriber told the household's own words on every request (the house's devices, its people, "TARS"), for
    speech to text to lean towards: "turn off the AC, please" was heard as "the AV", a device the house
    doesn't have. Words a question just offered come first, so they're never the ones cut at Flux's most."""

    def __init__(self, transcriber: Transcriber, words: Callable[[], list[str]]):
        self._transcriber, self._words = transcriber, words

    def session(self, expect: tuple[str, ...] = ()) -> Session:
        try:
            words = self._words()
        except Exception as e:  # noqa: BLE001 - the words only help: the request is still heard without them
            print(f"(couldn't list the household's words for speech to text: {e!r})")
            words = []
        return self._transcriber.session(tuple(dict.fromkeys((*expect, *words)))[:MAX_KEYTERMS])


class FallbackTranscriber:
    """A transcriber whose audio is also kept, so a backup can transcribe the recording if the first one fails:
    Deepgram's stream, or its endpoint for whole recordings."""

    def __init__(self, transcriber: Transcriber, backup: Transcriber):
        self._transcriber, self._backup = transcriber, backup

    def session(self, expect: tuple[str, ...] = ()) -> Session:
        return _FallbackSession(self._transcriber.session(expect), self._backup.session(expect))


class _FallbackSession:
    def __init__(self, main: Session, backup: Session):
        self._main, self._backup = main, backup
        # A main session that decides when the turn is over keeps doing so; if it fails, the recorder's own
        # silence rule ends the turn and the backup transcribes.
        self.turn_state = main.turn_state
        self.so_far = getattr(main, "so_far", None)
        # Once the main session fails, the backup has every transcript after: a stream that's stalled would
        # otherwise make each one wait out its timeout first.
        self._main_failed = False

    def finish(self) -> None:
        self._main.finish()

    def feed(self, pcm: bytes) -> None:
        self._main.feed(pcm)
        self._backup.feed(pcm)

    def transcript(self) -> str:
        if not self._main_failed:
            try:
                return self._main.transcript()
            except Exception as e:  # noqa: BLE001 - whatever broke the stream, the recording is still here
                print(f"(speech to text failed: {e!r}; using the backup)")
                self._main_failed = True
        return self._backup.transcript()

    def close(self) -> None:
        self._main.close()
        self._backup.close()


class HedgedTranscriber:
    """For a finished recording someone's waiting on: `transcriber`'s words, and `backup` asked for them too once it
    has failed or taken `after_s`, whichever answers first. A service that hangs costs `after_s`, not its whole
    timeout. The slower one's answer is dropped when it comes."""

    def __init__(self, transcriber: Transcriber, backup: Transcriber, after_s: float = BACKUP_AFTER_S):
        self._transcriber, self._backup, self._after_s = transcriber, backup, after_s

    def session(self, expect: tuple[str, ...] = ()) -> Session:
        return BufferedSession(lambda pcm: self._transcribe(pcm, expect))

    def _transcribe(self, pcm: bytes, expect: tuple[str, ...]) -> str:
        answers: queue.Queue[tuple[bool, str | None, Exception | None]] = queue.Queue()

        def ask(transcriber: Transcriber, is_backup: bool) -> None:
            def run() -> None:
                try:
                    session = transcriber.session(expect)
                    try:
                        session.feed(pcm)
                        session.finish()
                        answers.put((is_backup, session.transcript(), None))
                    finally:
                        session.close()
                except Exception as e:  # noqa: BLE001 - raised below, if the other one has no answer either
                    answers.put((is_backup, None, e))

            # carried: what it costs is still counted for whoever's turn this is
            threading.Thread(target=usage.carried(run), daemon=True, name="stt-hedge").start()

        ask(self._transcriber, False)
        try:
            _, text, error = answers.get(timeout=self._after_s)
            if error is None:
                return text
            print(f"(speech to text failed: {error!r}; using the backup)")
            waiting = 1
        except queue.Empty:
            print(f"(speech to text: no answer in {self._after_s:g} s; asking the backup too)")
            waiting = 2
        ask(self._backup, True)
        failed: dict[bool, Exception] = {}
        for _ in range(waiting):
            is_backup, text, error = answers.get()  # each service has a timeout of its own
            if error is None:
                if waiting == 2:
                    print(f"(speech to text: {'the backup' if is_backup else 'the first one'} answered first)")
                return text
            print(f"(speech to text failed: {error!r})")
            failed[is_backup] = error
        raise failed[True]
