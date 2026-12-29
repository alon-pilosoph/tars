"""A phone call on TARS's own speaker at home, hands-free (docs/phone.md#on-the-speaker): "call Sam".

The phone's service (phone.py) has the call, and the voice process the microphone and speaker, so their audio crosses
a socket between them: connecting.py's, kept open for as long as the call is (Wire). On the voice's side, the connect
tool leaves the call on a Desk, and the assistant takes it once its reply has been said (Assistant._on_speaker), then
holds it here: the room's sound goes to the phone, and the phone's to the room, until either hangs up.

TARS listens only for its name, on this machine, which hangs up. No audio of it is kept.
"""

import json
import queue
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .audio import Resampler
from .connecting import FAILED, ROOM, SOCKET, UNREACHED
from .control import Refused, Unavailable
from .journal import Journal

ROOM_RATE, PHONE_RATE = 16000, 8000  # the audio each way on the wire: the room's up, the phone's down
RINGING, TALKING, OVER = "ringing", "talking", "over"
AUDIO, STATE = b"A", b"S"
HEAD = struct.Struct(">cI")
MOST_BYTES = 256 * 1024  # a frame bigger than this isn't one
BEHIND = 25  # frames waiting: past it the oldest is dropped, so a hiccup never leaves the call seconds late
ANSWER_S = 10.0  # the service says whether it's ringing within this
RING_MAX_S = 180.0  # ringing, or asking, for longer than this isn't going anywhere
PREBUFFER_S = 0.12  # how much of their voice is kept in hand: every bit of it is delay
GAP_S = 0.1
RINGBACK_HZ, RINGBACK_ON_S, RINGBACK_OFF_S = 425.0, 1.0, 3.0


class Wire:
    """One end of the call between the two processes: frames of audio (16-bit mono) and of state. `heard`: the audio
    from the other end. Reading is on a thread of its own (`start`); sending never waits on the other end."""

    def __init__(self, sock: socket.socket, said: Callable[[str], None] = lambda state: None):
        self._sock, self._said = sock, said
        self.heard: queue.Queue[bytes] = queue.Queue(BEHIND)
        self.gone = threading.Event()
        self._out: queue.Queue[bytes | None] = queue.Queue(BEHIND * 2)

    def start(self, ended: Callable[[], None] = lambda: None) -> None:
        self._ended = ended
        self._sock.settimeout(None)
        for work in (self._read, self._write):
            threading.Thread(target=work, daemon=True, name="speaker-call").start()

    def audio(self, pcm: bytes) -> None:
        _put(self._out, HEAD.pack(AUDIO, len(pcm)) + pcm)

    def state(self, state: str) -> None:
        _put(self._out, HEAD.pack(STATE, len(state)) + state.encode())

    def close(self) -> None:
        """What was sent goes first."""
        _put(self._out, None)

    def _write(self) -> None:
        try:
            while (frame := self._out.get()) is not None and not self.gone.is_set():
                self._sock.sendall(frame)
            self._sock.shutdown(socket.SHUT_RDWR)  # its reader, here and there, sees the end
        except OSError:
            pass

    def _read(self) -> None:
        try:
            with self._sock.makefile("rb") as f:
                while len(head := f.read(HEAD.size)) == HEAD.size:
                    kind, size = HEAD.unpack(head)
                    if size > MOST_BYTES or len(data := f.read(size)) != size:
                        break
                    if kind == AUDIO:
                        _put(self.heard, data)
                    elif kind == STATE:
                        self._said(data.decode())
        except OSError, ValueError:
            pass
        finally:
            self.gone.set()
            _put(self._out, None)
            self._ended()


def _put(q: queue.Queue, item) -> None:
    """Puts it, in place of the oldest when it's full."""
    while True:
        try:
            q.put_nowait(item)
            return
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass


@dataclass(frozen=True)
class Asked:
    to: str
    caller: str | None  # None: it isn't known who asked


class Desk:
    """A call asked for (the connect tool, on the brain's thread) and taken by the assistant of `room`, the one whose
    microphone and speaker can hold it."""

    def __init__(self, room: str):
        self.room, self._lock, self._asked = room, threading.Lock(), None

    def ask(self, asked: Asked) -> None:
        with self._lock:
            self._asked = asked

    def take(self) -> Asked | None:
        with self._lock:
            asked, self._asked = self._asked, None
            return asked


def dial(folder: Path, asked: Asked, said: Callable[[str], None]) -> Wire:
    """Has the phone's service ring them: the call's wire, already being rung on. Raises control.Unavailable or
    Refused."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(ANSWER_S)
        sock.connect(str(folder / SOCKET))
        sock.sendall(json.dumps({"op": ROOM, "caller": asked.caller, "to": asked.to}).encode() + b"\n")
        line = b""
        while not line.endswith(b"\n"):  # a byte at a time: what follows the answer is the call's
            if not (more := sock.recv(1)):
                raise Unavailable("the phone's service said nothing")
            line += more
        answer = json.loads(line)
        if not answer.get("ok"):
            raise Refused(answer.get("why", "error"))
    except OSError as e:
        sock.close()
        raise e if isinstance(e, Unavailable) else Unavailable(str(e)) from e
    except Refused, ValueError:
        sock.close()
        raise
    return Wire(sock, said)


def hold(
    body,
    rate: int,
    asked: Asked,
    folder: Path,
    stopped: Callable[[], bool],
    muted: Callable[[], bool] = lambda: False,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """The whole call on `body` (body.LocalBody), from the ringing to its end: OVER, or UNREACHED or FAILED when there
    was none. `rate`: its speaker's. `stopped()`: the stop button; `muted()`: the microphone's off."""
    state, news = [RINGING], threading.Event()

    def said(what: str) -> None:
        state[0] = what
        news.set()

    wire = dial(folder, asked, said)
    wire.start(news.set)
    watch = body.watch_name(Journal())  # one that keeps nothing: no part of a call is

    def ends() -> bool:
        return wire.gone.is_set() or stopped() or bool(watch and watch.called.is_set())

    broken: list[Exception] = []

    def listen() -> None:
        try:
            body.clear()
            while not ends():
                block = body.mic.read()
                if watch:
                    watch.feed(block.tobytes())
                if state[0] == TALKING:
                    wire.audio((np.zeros_like(block) if muted() else block).tobytes())
        except Exception as e:  # noqa: BLE001 - the microphone's gone: raised once the call is over
            broken.append(e)
            wire.close()

    def sound() -> Iterator[bytes]:
        up = Resampler(PHONE_RATE, rate)
        began, ring = clock(), ringback(rate)
        while state[0] == RINGING and not ends() and clock() - began < RING_MAX_S:
            yield ring
            until = clock() + RINGBACK_ON_S + RINGBACK_OFF_S
            while state[0] == RINGING and not ends() and clock() < until:
                news.wait(GAP_S)
        while state[0] == TALKING and not ends():
            try:
                pcm = wire.heard.get(timeout=GAP_S)
            except queue.Empty:
                continue
            yield up(np.frombuffer(pcm, np.int16)).tobytes()

    listening = threading.Thread(target=listen, daemon=True, name="speaker-call-mic")
    listening.start()
    try:
        body.speaker.play_pcm_stream(sound(), rate, prebuffer_s=PREBUFFER_S)
    finally:
        talked = state[0] in (TALKING, OVER)
        wire.close()
        listening.join(timeout=2)
        if watch:
            watch.close()
        body.clear()
    if broken:
        raise broken[0]
    if talked or stopped() or (watch and watch.called.is_set()):  # one they called off themselves is no news
        return OVER
    return state[0] if state[0] in (UNREACHED, FAILED) else FAILED


def ringback(rate: int) -> bytes:
    t = np.arange(int(RINGBACK_ON_S * rate)) / rate
    return (np.sin(2 * np.pi * RINGBACK_HZ * t) * 1500).astype(np.int16).tobytes()
