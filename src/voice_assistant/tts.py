"""Text to speech: OpenAI's voices over HTTP, Deepgram's and Cartesia's over websockets kept warm, or Piper's on this
machine."""

import base64
import json
import math
import queue
import re
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Protocol
from urllib.parse import urlencode

import numpy as np
from openai import OpenAI, Timeout

from . import usage
from .config import ConfigError, TTSConfig
from .errors import ServiceError, said, status_of
from .stt import deepgram_connect

# A reply's audio normally starts within a second. After this long with nothing, TARS gives up and says so in a
# pre-made clip instead of going quiet for the client's full timeout.
OWN_NAME = re.compile(r"\bTARS\b")
STALL_S = 4.0
LOAD_S = 60.0
CONNECT_S = 3.0
SPEAK_URL = "wss://{host}/{version}/speak"
CARTESIA_API = "https://api.cartesia.ai"
CARTESIA_URL = "wss://api.cartesia.ai/tts/websocket"
CARTESIA_VERSION = "2026-08-14"


class Voice(Protocol):
    sample_rate: int

    def stream(self, text: str) -> Iterator[bytes]:
        """Yields 16-bit mono PCM chunks as they're synthesized. A service that fails raises ServiceError (OpenAI's,
        OpenAIError)."""

    def warm(self) -> None:
        """Called when TARS wakes, so the reply doesn't wait to connect. May do nothing."""


class OpenAISpeech:
    # OpenAI's raw "pcm" format is 24 kHz, 16-bit, mono.
    sample_rate = 24_000

    def __init__(self, client: OpenAI, cfg: TTSConfig, at_home: bool = False):
        """`at_home`: a server at home that speaks OpenAI's API ([tts] provider = "local"), unmetered, and asked for a
        word from the start, in the background: such a server loads its model on the first request, which can take
        longer than a sentence may stall."""
        self._client = client.with_options(timeout=Timeout(STALL_S, connect=CONNECT_S), max_retries=0)
        self._cfg, self._at_home = cfg, at_home
        # Only gpt-4o-mini-tts and newer accept delivery instructions: leave them empty for older models.
        self._extra = {"instructions": cfg.instructions} if cfg.instructions and not at_home else {}
        if at_home:
            threading.Thread(target=self._load, args=(client,), daemon=True, name="voice-load").start()

    def _load(self, client: OpenAI) -> None:
        try:
            with client.with_options(timeout=LOAD_S, max_retries=0).audio.speech.with_streaming_response.create(
                model=self._cfg.model, voice=self._cfg.voice, input="Hi.", response_format="pcm"
            ) as response:
                response.read()
        except Exception as e:  # noqa: BLE001 - said once here; a sentence that fails says it again
            print(f"(the voice at {self._cfg.local_url} didn't answer: {e})", flush=True)

    def warm(self) -> None:
        pass  # shares the brain's OpenAI connection, which the brain warms

    def stream(self, text: str) -> Iterator[bytes]:
        if not self._at_home:
            usage.tts("openai", self._cfg.model, len(text))
        else:  # Kokoro spells a word in capitals out, as it should "AC" and "TV": not its own name
            text = OWN_NAME.sub("Tars", text)
        with self._client.audio.speech.with_streaming_response.create(
            model=self._cfg.model,
            voice=self._cfg.voice,
            input=text,
            response_format="pcm",
            **self._extra,
        ) as response:
            yield from response.iter_bytes(4096)


class InTurn:
    """Turns taken in the order they're asked for: take() a ticket, wait() for it, done() when finished."""

    def __init__(self):
        self._changed = threading.Condition()
        self._next = self._serving = 0
        self._finished: set[int] = set()

    def take(self) -> int:
        with self._changed:
            self._next += 1
            return self._next - 1

    def wait(self, ticket: int) -> None:
        with self._changed:
            self._changed.wait_for(lambda: self._serving == ticket)

    def done(self, ticket: int) -> None:
        with self._changed:
            if ticket < self._serving:
                return  # already given up: a turn can end both when it's done and when it's dropped
            self._finished.add(ticket)
            while self._serving in self._finished:
                self._finished.discard(self._serving)
                self._serving += 1
            self._changed.notify_all()


class PiperSpeech:
    """Piper's voices on this machine ([tts] provider = "piper"): no key, and a sentence's audio about twenty times
    faster than it plays, on a laptop. The voice is downloaded into `folder` the first time, then loaded once, at
    startup. Piper yields a sentence at a time, so a long reply starts as soon as its first sentence is ready."""

    # The Atom's firmware plays 24 kHz whatever it's told.
    sample_rate = 24_000
    # On a Pi 4 a sentence takes about a second to make, a clause a fraction: a reply starts on its first clause.
    first_clause = 4

    def __init__(self, cfg: TTSConfig, folder: Path, load: Callable[[Path], object] | None = None):
        self._voice = (load or _piper)(piper_voice(cfg.piper_voice, folder))
        self._rate = self._voice.config.sample_rate
        self._turns = InTurn()

    def warm(self) -> None:
        pass  # nothing to connect to

    def stream(self, text: str) -> Iterator[bytes]:
        """One piece at a time, in the order asked: a reply's sentences are all asked for at once, and made side by
        side they share the CPU, so the first, the one being waited for, took three times as long on a Pi 4. The turn
        is taken now, when asked, and given up when the audio is done, closed, or dropped without being started."""
        ticket = self._turns.take()
        audio = self._made(text, ticket)
        weakref.finalize(audio, self._turns.done, ticket)
        return audio

    def _made(self, text: str, ticket: int) -> Iterator[bytes]:
        try:
            self._turns.wait(ticket)
            for chunk in self._voice.synthesize(text):
                yield self._to_24k(np.frombuffer(chunk.audio_int16_bytes, np.int16))
        except Exception as e:
            raise ServiceError(f"Piper failed: {e}") from e
        finally:
            self._turns.done(ticket)

    def _to_24k(self, sentence: np.ndarray) -> bytes:
        """A whole sentence at a time (each starts and ends in silence), with SciPy's compiled resampler."""
        if self._rate == self.sample_rate:
            return sentence.tobytes()
        from scipy.signal import resample_poly

        divisor = math.gcd(self._rate, self.sample_rate)
        out = resample_poly(sentence.astype(np.float32), self.sample_rate // divisor, self._rate // divisor)
        return np.clip(np.round(out), -32768, 32767).astype(np.int16).tobytes()


PIPER_VOICES = "https://huggingface.co/rhasspy/piper-voices"
PIPER_FOLDER = "models/piper"
PIPER_VOICE = re.compile(
    r"(?P<family>[a-z]{2,3})_(?P<region>[A-Z]{2})-(?P<name>[a-z0-9_]+)-(?P<quality>x_low|low|medium|high)"
)
PIPER_DOWNLOAD_S = 30.0


def piper_voice(name: str, folder: Path, http=None) -> Path:
    """The voice's model file in `folder`, downloaded from Piper's voices on Hugging Face if it isn't there yet. A
    download that fails is a ConfigError saying what to do, never a half-written file."""
    path = folder / f"{name}.onnx"
    files = (path, path.with_suffix(".onnx.json"))
    if all(f.exists() for f in files):
        return path
    import httpx

    v = PIPER_VOICE.fullmatch(name)
    if v is None:
        raise ConfigError(f"[tts] piper_voice {name!r} isn't a Piper voice's name, like en_US-joe-medium")
    where = f"{PIPER_VOICES}/resolve/main/{v['family']}/{v['family']}_{v['region']}/{v['name']}/{v['quality']}/{name}"
    folder.mkdir(parents=True, exist_ok=True)
    print(f"Downloading the voice {name} to {folder}...", flush=True)
    client = http or httpx.Client(timeout=PIPER_DOWNLOAD_S, follow_redirects=True)
    try:
        for file in files:
            partial = file.with_suffix(file.suffix + ".part")
            with client.stream("GET", f"{where}{''.join(file.suffixes)}") as response:
                if response.status_code == 404:
                    raise ConfigError(f"[tts] piper_voice: there's no Piper voice {name} (the list: {PIPER_VOICES})")
                response.raise_for_status()
                with partial.open("wb") as out:
                    for block in response.iter_bytes():
                        out.write(block)
            partial.replace(file)
    except httpx.HTTPError as e:
        raise ConfigError(
            f"Couldn't download the voice {name} ({type(e).__name__}): check the network, or put {path.name} and "
            f"{path.name}.json from {PIPER_VOICES} in {folder}"
        ) from None
    finally:
        if http is None:
            client.close()
    return path


def _piper(path: Path):
    from piper_tts import PiperVoice

    return PiperVoice.load(path)


class WarmSockets:
    """A streaming voice over websockets, kept warm between sentences.

    Opening a connection takes about 0.7 s and a warm one starts speaking in about 0.27 s (measured on Deepgram), so
    connections are opened ahead in warm() and reused: each sentence takes one and hands it back when done. Idle ones
    stay usable for minutes; past MAX_IDLE_S one is replaced. Connections are closed off the caller's thread, because
    closing one that has gone quiet waits for a handshake that never comes. At most AT_ONCE sentences synthesize at
    once, so a long reply never needs more connections than the service allows (Flux TTS in the EU: 5); the rest wait
    their turn, which costs nothing, since playing a sentence takes longer than making it. A subclass says how to
    connect, send a sentence and read its audio.
    """

    model = ""  # the voice, as what it says is counted (usage.py): set by each

    sample_rate = 24_000
    READY = 2  # connections open before the reply: its first sentence, and the one after
    KEEP = 3  # the most kept idle (a long reply synthesizes several sentences at once)
    AT_ONCE = 3
    MAX_IDLE_S = 100.0
    name = "voice"  # for its threads
    title = "Voice"  # for its errors

    def __init__(self):
        self._idle: queue.LifoQueue = queue.LifoQueue()
        self._turns = threading.BoundedSemaphore(self.AT_ONCE)

    def warm(self) -> None:
        threading.Thread(target=self._top_up, daemon=True, name=f"{self.name}-voice").start()

    def stream(self, text: str) -> Iterator[bytes]:
        from websockets.exceptions import WebSocketException

        usage.tts(self.name, self.model, len(text))  # billed by what's sent to be said
        with self._turns:
            try:
                yield from self._stream(text)
            except (WebSocketException, OSError, ValueError, KeyError) as e:  # ValueError, KeyError: a garbled message
                raise ServiceError(f"{self.title}: {said(e)}", status_of(e)) from e

    def _stream(self, text: str) -> Iterator[bytes]:
        from websockets.exceptions import ConnectionClosed

        for attempt in (1, 2):
            ws = self._take() if attempt == 1 else self._connect()
            started = done = False
            try:
                self._send(ws, text)
                for chunk in self._audio(ws):
                    started = True
                    yield chunk
                done = True
                return
            except (ConnectionClosed, OSError) as e:
                # A warm connection that died while idle fails before any audio, so it gets one fresh try. Never after
                # a stall (TimeoutError), which already cost STALL_S.
                if started or attempt == 2 or isinstance(e, TimeoutError):
                    raise
            finally:
                # A sentence cut short leaves its audio in flight on the connection; only a finished one is reused.
                self._keep(ws) if done else self._discard(ws)

    def _send(self, ws, text: str) -> None:
        raise NotImplementedError

    def _audio(self, ws) -> Iterator[bytes]:
        raise NotImplementedError

    def _connect(self):
        raise NotImplementedError

    def _take(self):
        fresh = self._fresh()
        for entry in reversed(fresh[1:]):  # the rest go back, newest on top
            self._idle.put(entry)
        return fresh[0][1] if fresh else self._connect()

    def _keep(self, ws) -> None:
        if self._idle.qsize() >= self.KEEP:
            self._discard(ws)
        else:
            self._idle.put((time.monotonic(), ws))

    def _top_up(self) -> None:
        fresh = self._fresh()
        for entry in reversed(fresh):
            self._idle.put(entry)
        try:
            for _ in range(self.READY - len(fresh)):
                self._idle.put((time.monotonic(), self._connect()))
        except Exception as e:  # noqa: BLE001 - only a head start; stream() connects on its own
            print(f"(couldn't open a connection to the voice ahead of time: {e!r})")

    def _fresh(self) -> list:
        """Takes out every idle connection young enough to use, newest first, and closes the older ones."""
        fresh = []
        while True:
            try:
                opened, ws = self._idle.get_nowait()
            except queue.Empty:
                return fresh
            if time.monotonic() - opened < self.MAX_IDLE_S:
                fresh.append((opened, ws))
            else:
                self._discard(ws)

    def _discard(self, ws) -> None:
        threading.Thread(target=ws.close, daemon=True, name=f"{self.name}-voice-close").start()


class DeepgramSpeech(WarmSockets):
    """Deepgram's streaming voices, Flux TTS (flux-*) and Aura-2 (aura-2-*)."""

    name, title = "deepgram", "Deepgram voice"

    def __init__(self, api_key: str, cfg: TTSConfig):
        super().__init__()
        self.model = cfg.model
        version = "v2" if cfg.model.startswith("flux-") else "v1"
        params = {"model": cfg.model, "encoding": "linear16", "sample_rate": self.sample_rate}
        self._url = f"{SPEAK_URL.format(host=cfg.deepgram_host, version=version)}?{urlencode(params)}"
        # Aura-2 sends a sentence's audio, then Flushed; Flux sends Flushed, the audio, then SpeechMetadata.
        self._last = "SpeechMetadata" if version == "v2" else "Flushed"
        self._key = api_key

    def _send(self, ws, text: str) -> None:
        ws.send(json.dumps({"type": "Speak", "text": text}))
        ws.send(json.dumps({"type": "Flush"}))

    def _audio(self, ws) -> Iterator[bytes]:
        while True:
            message = ws.recv(timeout=STALL_S)
            if isinstance(message, bytes):
                yield message
                continue
            event = json.loads(message)
            if event.get("type") == "Error":
                raise ServiceError(f"{self.title}: {event.get('description') or event}")
            if event.get("type") == self._last:
                return

    def _connect(self):
        return deepgram_connect(self._url, self._key, open_timeout=CONNECT_S, close_timeout=1)


class CartesiaSpeech(WarmSockets):
    """Cartesia's Sonic voices: each sentence is its own context, its audio base64 chunks until "done"."""

    name, title = "cartesia", "Cartesia voice"
    AT_ONCE = 2  # the free plan's limit on sentences being made at once

    def __init__(self, api_key: str, cfg: TTSConfig):
        super().__init__()
        self.model = cfg.model
        self._url = f"{CARTESIA_URL}?{urlencode({'cartesia_version': CARTESIA_VERSION})}"
        self._key = api_key
        self._request = {
            "model_id": cfg.model,
            "voice": cfg.cartesia_voice,
            "language": "en",
            "output_format": {"container": "raw", "encoding": "pcm_s16le", "sample_rate": self.sample_rate},
        }

    def _send(self, ws, text: str) -> None:
        ws.send(json.dumps({**self._request, "transcript": text, "context_id": uuid.uuid4().hex, "continue": False}))

    def along(self, first: str, more: Callable[[], str | None]) -> Iterator[bytes | list[tuple[str, float]]]:
        """Several sentences in one breath: `first`, then each `more()` gives, until it gives None. Yields the audio,
        and now and then the words in it with when each ends, in seconds from the start."""
        from websockets.exceptions import WebSocketException

        with self._turns:
            ws, done, failed = None, False, []
            try:
                ws = self._take()
                context = {**self._request, "context_id": uuid.uuid4().hex, "add_timestamps": True,
                           "max_buffer_delay_ms": 0}  # fmt: skip
                usage.tts(self.name, self.model, len(first))
                ws.send(json.dumps({**context, "transcript": first, "continue": True}))

                def rest() -> None:
                    try:
                        while (sentence := more()) is not None:
                            usage.tts(self.name, self.model, len(sentence))
                            ws.send(json.dumps({**context, "transcript": f" {sentence}", "continue": True}))
                        ws.send(json.dumps({**context, "transcript": "", "continue": False}))
                    except Exception as e:  # noqa: BLE001 - raised where the audio is read
                        failed.append(e)

                sending = threading.Thread(target=usage.carried(rest), daemon=True, name="cartesia-along")
                sending.start()
                while True:
                    event = json.loads(ws.recv(timeout=STALL_S))
                    if event.get("context_id") not in (None, context["context_id"]):
                        continue
                    kind = event.get("type")
                    if kind == "chunk":
                        yield base64.b64decode(event["data"])
                    elif kind == "timestamps":
                        at = event["word_timestamps"]
                        yield list(zip(at["words"], at["end"], strict=True))
                    elif kind == "error":
                        raise ServiceError(f"{self.title}: {event.get('message') or event.get('title') or event}")
                    elif kind == "done":
                        break
                sending.join(STALL_S)
                done = not failed and not sending.is_alive()
            except (WebSocketException, OSError, ValueError, KeyError) as e:
                raise ServiceError(f"{self.title}: {said(e)}", status_of(e)) from e
            finally:
                if ws is not None:
                    self._keep(ws) if done else self._discard(ws)

    def _audio(self, ws) -> Iterator[bytes]:
        while True:
            event = json.loads(ws.recv(timeout=STALL_S))
            kind = event.get("type")
            if kind == "chunk":
                yield base64.b64decode(event["data"])
            elif kind == "error":
                raise ServiceError(f"{self.title}: {event.get('message') or event.get('title') or event}")
            elif kind == "done" or event.get("done"):
                return

    def _connect(self):
        from websockets.sync.client import connect

        return connect(self._url, additional_headers={"X-API-Key": self._key}, open_timeout=CONNECT_S, close_timeout=1)
