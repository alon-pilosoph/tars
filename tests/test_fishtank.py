"""The fish tank: the simulation, and the process that swims it on the panel, making way for words and pictures. Against
a pretend panel that takes one connection at a time, as the firmware does."""

import hashlib
import hmac
import socket
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from voice_assistant import display, fishtank
from voice_assistant.display import Display, Panel
from voice_assistant.fishtank import ANGEL, CLOWN, CRAB, FLOOR_Y, TANG, TETRA, N, Tank
from voice_assistant.home import HomeError, Request

KEY = "panel-key"


def run(tank: Tank, seconds: float, dt: float = 0.05) -> None:
    for _ in range(round(seconds / dt)):
        tank.step(dt)


# The simulation


@pytest.mark.parametrize("art", [CLOWN, TANG, ANGEL, TETRA, CRAB])
def test_a_sprites_two_frames_are_the_same_size(art):
    assert len({(len(frame), len(line)) for frame in art for line in frame}) == 1


def test_a_frame_is_what_the_panel_takes_and_the_tank_moves():
    tank = Tank(seed=1)
    before = tank.frame()
    run(tank, 1)
    after = tank.frame()
    assert before.shape == (N, N, 3) and before.dtype == np.uint8
    assert (before != after).any()


def test_no_two_tanks_are_the_same():
    one, other = Tank(seed=1), Tank(seed=2)
    run(one, 10), run(other, 10)
    assert (one.frame() != other.frame()).any()


def test_the_fish_stay_in_the_water():
    tank = Tank(seed=3)
    for _ in range(6000):  # ten minutes, in slow frames
        tank.step(0.1)
        for f in (*tank.fish, *tank.school):
            assert 0 <= f.x <= N and 0 < f.y - f.h / 2 and f.y + f.h / 2 <= FLOOR_Y + 1


def test_fed_fish_eat():
    tank = Tank(seed=4)
    run(tank, 5)
    assert not tank.food
    tank.feed()
    dropped = len(tank.food)
    eaten = 0
    for _ in range(400):
        full = [f.full for f in tank.fish]
        tank.step(0.05)
        eaten += sum(f.full > was for f, was in zip(tank.fish, full, strict=True))
    assert dropped and 0 < eaten <= dropped and not tank.food


def test_food_comes_only_when_they_are_fed():
    tank = Tank(seed=5)
    for _ in range(12000):  # twenty minutes, in slow frames
        tank.step(0.1)
        assert not tank.food


# On the panel


class Firmware:
    """The panel's side: one connection at a time, the key checked, and everything it was told, in order."""

    def __init__(self, level: int = 40):
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port, self.level, self.did, self.frame = self.server.getsockname()[1], level, [], None
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn, conn.makefile("rwb") as f:
                try:
                    self._talk(f)
                except OSError:
                    pass

    def _talk(self, f):
        def say(line):
            f.write(line.encode() + b"\n")
            f.flush()

        say("tars-panel 1 abc")
        assert f.readline().split()[1].decode() == hmac.new(KEY.encode(), b"abc", hashlib.sha256).hexdigest()
        say("ok")
        while command := f.readline().strip().decode():
            if command == "frame":
                self.frame = f.read(N * N * 3)
                self.level = self.level or 40
                self.did.append("frame")
                say("shown")
            elif command == "state":
                say(f"state {self.level}")
            elif command == "clear":
                self.did.append("clear")
                self.frame = None
                say("cleared")

    def frames(self) -> int:
        return self.did.count("frame")


def wait_for(cond, seconds=15.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def firmware():
    fw = Firmware()
    yield fw
    fw.server.close()


@pytest.fixture
def d(tmp_path, firmware):
    """A display whose tank swims in a thread here, not a process of its own (the last test has a real one)."""
    d = Display(
        "display", SimpleNamespace(what="free", name="nobody"), tmp_path, Panel("127.0.0.1", KEY, firmware.port)
    )
    threads = []

    def spawn() -> str:
        said, first = [], threading.Event()

        def say(line):
            said.append(line)
            first.set()

        def swim():
            with fishtank._lock(tmp_path):
                fishtank.swim(d.panel, tmp_path, say=say)

        threads.append(threading.Thread(target=swim, daemon=True))
        threads[-1].start()
        first.wait(5)
        return said[0] if said else ""

    d.tank._spawn = spawn
    yield d
    d.tank.stop()
    for t in threads:
        t.join(5)
        assert not t.is_alive()


def call(d, action, heard="", **args):
    return d.call(action, args, Request(heard=heard))


def test_the_tank_goes_on_swims_and_goes_off(d, firmware):
    assert "fish tank" not in d.status()
    assert call(d, "fish_tank") == "done: the fish tank is on the panel until turned off"
    assert "its fish tank is on" in d.status()
    assert wait_for(lambda: firmware.frames() > 5)
    assert call(d, "off").startswith("done")
    assert not d.tank.on() or wait_for(lambda: not d.tank.on(), 1)
    time.sleep(0.2)
    assert firmware.did[-1] == "clear" and firmware.did.count("clear") == 1  # no frame after it went dark


def test_words_go_up_over_the_fish_who_are_back_after(d, firmware):
    call(d, "fish_tank")
    call(d, "write", goal="Hi", minutes=0.01)
    words, shown = firmware.frame, firmware.frames()
    time.sleep(0.3)
    assert firmware.frame == words and firmware.frames() == shown  # held off, not fighting over it
    assert wait_for(lambda: firmware.frames() > shown + 3)
    assert "clear" not in firmware.did  # back to the fish, not dark


def test_something_shown_from_the_tars_page_has_the_fish_make_way_too(d, firmware, tmp_path):
    """The page is another process, with a Display of its own."""
    call(d, "fish_tank")
    page = Display("display", d.painter, tmp_path, d.panel)
    page.draw_live(np.full((N, N, 3), 200, np.uint8))
    drawing, shown = firmware.frame, firmware.frames()
    time.sleep(0.2)
    assert firmware.frame == drawing and firmware.frames() == shown
    page.turn_off()
    assert not d.tank.on() or wait_for(lambda: not d.tank.on(), 1)
    assert firmware.did[-1] == "clear"


def test_asked_for_again_the_fish_are_back_at_once(d, firmware):
    call(d, "fish_tank")
    call(d, "write", heard="write hi and leave it up", goal="Hi", minutes=0)
    shown = firmware.frames()
    call(d, "fish_tank")
    assert wait_for(lambda: firmware.frames() > shown + 3)


def test_the_tank_stays_as_long_as_they_said_then_dark(d, firmware):
    said = call(d, "fish_tank", heard="the fish tank for a minute", minutes=0.01)
    assert said.endswith("for 0.01 minutes")
    assert wait_for(lambda: firmware.did[-1] == "clear")
    assert not d.tank.on() or wait_for(lambda: not d.tank.on(), 1)


def test_how_long_is_theirs_to_say_not_the_models(d):
    assert call(d, "fish_tank", heard="show the fish tank", minutes=15).endswith("until turned off")


def test_feeding_reaches_the_tank(d, monkeypatch):
    fed = threading.Event()
    monkeypatch.setattr(Tank, "feed", lambda self: fed.set())
    with pytest.raises(HomeError, match="isn't on"):
        call(d, "feed_fish")
    call(d, "fish_tank")
    assert not fed.is_set()
    assert call(d, "feed_fish") == "done: the fish are fed"
    assert fed.wait(5)


def test_turned_off_with_its_buttons_it_stays_off_until_turned_up(d, firmware):
    call(d, "fish_tank")
    assert wait_for(lambda: firmware.frames() > 3)
    firmware.level = 0
    time.sleep(0.2)  # one frame may have been on its way
    firmware.level = 0
    time.sleep(1.2)
    shown = firmware.frames()
    time.sleep(1.2)
    assert firmware.level == 0 and firmware.frames() == shown and d.tank.on()
    firmware.level = 40
    assert wait_for(lambda: firmware.frames() > shown)


def test_thanks_leaves_the_fish_on(d, firmware, monkeypatch, capsys):
    call(d, "fish_tank")
    goodbye = display.lights_out(SimpleNamespace(devices={"display": d}))
    goodbye()
    said = ""

    def heard():
        nonlocal said
        said += capsys.readouterr().out
        return "the fish tank stays on" in said

    assert wait_for(heard)
    assert d.tank.on() and "clear" not in firmware.did


def test_a_panel_that_does_not_answer_is_said_and_no_tank_is_left(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]  # closed again before the call: nothing listens there
    d = Display("display", SimpleNamespace(what="", name=""), tmp_path, Panel("127.0.0.1", KEY, port, timeout=1))
    with pytest.raises(HomeError, match="didn't answer"):
        call(d, "fish_tank")
    assert not d.tank.on() and not (tmp_path / fishtank.RUN_FILE).exists()


def test_without_a_panel_there_is_no_tank(tmp_path):
    d = Display("display", SimpleNamespace(what="", name=""), tmp_path)
    assert "fish_tank" not in d.actions and "fish_tank" not in d.what()
    with pytest.raises(HomeError, match="nowhere for a fish tank"):
        call(d, "fish_tank")


def test_the_real_process_swims_makes_way_and_ends(tmp_path, firmware):
    d = Display("display", SimpleNamespace(what="", name=""), tmp_path, Panel("127.0.0.1", KEY, firmware.port))
    assert call(d, "fish_tank").startswith("done")
    try:
        assert wait_for(lambda: firmware.frames() > 5)
        call(d, "write", goal="Hi", minutes=0.005)
        shown = firmware.frames()
        assert wait_for(lambda: firmware.frames() > shown + 3)
    finally:
        call(d, "off")
    assert wait_for(lambda: (lock := fishtank._lock(tmp_path)) is not None and lock.close() is None)  # it's gone
    time.sleep(0.2)
    assert firmware.did[-1] == "clear"
