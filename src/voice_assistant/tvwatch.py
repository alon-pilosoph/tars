"""The TVs in earshot of TARS's own microphone ([home] tvs): whether one is on, and what they play paused while someone
talks to TARS.

A wake said over a TV is the hard case. The speakerphone cuts quiet to digital silence, so the audio alone often can't
tell a TV is on: a shout comes out of silence even with the TV talking a moment before. The devices can tell, whoever
turned them on. While one is on, TARS says "Yes?" at once instead of waiting for a silence that won't come (a TV kept
talking was taken for the request starting, so no "Yes?", and the TV's lines became the request), and pauses what
plays, so the request and the reply are heard without it. It plays again when the conversation is over, unless it
was asked for something meanwhile ("pause the TV" stays paused).

Asking a device takes a moment (a Fire TV over ADB, a TV over the network), too long to wait on at a wake, so it's
asked every `every_s` in the background, and the last answer is used.
"""

import threading
import time
from collections.abc import Callable

from .home import Device, cause

EVERY_S = 15.0
STALE_S = 60.0  # an answer older than this is no answer: a device that stopped answering isn't taken as on


class TvWatch:
    def __init__(
        self,
        devices: Callable[[], list[Device]],
        pause: bool = False,
        every_s: float = EVERY_S,
        clock: Callable[[], float] = time.monotonic,
    ):
        """`devices()`: the TVs, read each time (a plugin's are made after this). `pause`: whether to pause them."""
        self._devices, self.pause, self._every, self._clock = devices, pause, every_s, clock
        self._on, self._at = False, None
        self._stop = threading.Event()

    def start(self) -> TvWatch:
        threading.Thread(target=self._run, daemon=True, name="tv-watch").start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            self.read()
            self._stop.wait(self._every)

    def read(self) -> bool:
        """Asks each device now; any one on is enough."""
        on = False
        for device in self._devices():
            try:
                on = on or bool(device.sounding())
            except Exception as e:  # noqa: BLE001 - one that can't say isn't on
                print(f"(tv watch: the {device.name} didn't say whether it's on: {e!r}{cause(e)})")
        was, self._on, self._at = self._on, on, self._clock()
        if on != was:
            print(f"(tv watch: {'a TV is on' if on else 'the TVs are off'})")
        return on

    def on(self) -> bool:
        """Whether a TV was on when last asked; never waits for one."""
        return self._on and self._at is not None and self._clock() - self._at <= STALE_S

    def hush(self) -> Callable[[], None]:
        """Pauses what the TVs play, in the background so the greeting doesn't wait, and returns what plays it again
        once the conversation is over. Does nothing when no TV is on, or pausing is off."""
        if not (self.pause and self.on()):
            return lambda: None
        started = self._clock()
        hushed: list[Device] = []

        def pause() -> None:
            for device in self._devices():
                try:
                    if device.hush():
                        hushed.append(device)
                        print(f"(tv watch: paused the {device.name} while we talk)")
                except Exception as e:  # noqa: BLE001 - heard over it, as before
                    print(f"(tv watch: couldn't pause the {device.name}: {e!r})")

        pausing = threading.Thread(target=pause, daemon=True, name="tv-hush")
        pausing.start()

        def play_again() -> None:
            pausing.join()
            if not hushed:
                return
            touched = [d.name for d in self._devices() if d.changed_at is not None and d.changed_at >= started]
            if touched:
                print(f"(tv watch: left it paused: asked to change the {', '.join(touched)} meanwhile)")
                return
            for device in hushed:
                try:
                    device.unhush()
                except Exception as e:  # noqa: BLE001 - it stays paused; they have the remote
                    print(f"(tv watch: couldn't play the {device.name} again: {e!r})")

        return play_again
