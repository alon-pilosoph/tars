"""A title being put on in the background, so TARS can answer at once and be told to stop: one at a time, and a new one,
a button pressed or anything else asked of the TV takes over."""

import threading
import time
from collections.abc import Callable

from voice_assistant.androidtv import STOP_WAIT_S, still_on_it
from voice_assistant.home import HomeError, cause


class PuttingOn:
    def __init__(self, announce: Callable[[str], None], clock: Callable[[], float] = time.monotonic):
        self._announce, self._clock = announce, clock
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._what, self._began = "", 0.0

    def working(self) -> tuple[str, float] | None:
        """As the TV agent's: what's being put on, and for how many seconds."""
        thread = self._thread
        if thread is None or not thread.is_alive() or self._stopped.is_set():
            return None
        return f"play {self._what}", self._clock() - self._began

    def start(self, what: str, work: Callable[[threading.Event], str]) -> str:
        """`work(stopped)`: puts it on, and gives what to say aloud; "" if it simply plays, which they can see."""
        if (busy := self.working()) and self._what == what:
            return still_on_it(busy[1])
        self.stop()
        self._stopped = stopped = threading.Event()
        self._what, self._began = what, self._clock()
        self._thread = threading.Thread(target=self._run, args=(what, work, stopped), daemon=True, name="tv-play")
        self._thread.start()
        return (
            f"started: putting {what} on, on Stremio; TARS speaks up only if something goes wrong, so say only that "
            f"{what} is coming"
        )

    def stop(self) -> None:
        self._stopped.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(STOP_WAIT_S)

    def wait(self, seconds: float) -> None:
        """Till what's being put on is on, or isn't going to be."""
        if self._thread is not None:
            self._thread.join(seconds)

    def _run(self, what: str, work: Callable[[threading.Event], str], stopped: threading.Event) -> None:
        try:
            say = work(stopped)
        except HomeError as e:
            print(f"(tv: {what} failed: {e}{cause(e)})")
            say = f"I couldn't put {what} on: {e}."
        except Exception as e:  # noqa: BLE001 - said, never raised: nobody is waiting on this thread
            print(f"(tv: {what} failed: {type(e).__name__})")
            say = f"I couldn't put {what} on."
        took = self._clock() - self._began
        if stopped.is_set():
            print(f"(tv: {what} stopped after {took:.0f} s)")
            return
        print(f"(tv: {what}: {say or 'it plays'}, after {took:.0f} s)")
        if say:
            self._announce(say)
