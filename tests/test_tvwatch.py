"""The TVs in earshot of TARS's mic: whether one is on, kept fresh in the background, and what they play paused while
someone talks to TARS, then played again unless they were asked for something meanwhile."""

import time

import pytest

from voice_assistant.assistant import ALWAYS, PAUSE
from voice_assistant.body import Wake
from voice_assistant.home import Device
from voice_assistant.tvwatch import STALE_S, TvWatch

from .conftest import Asleep, make_assistant
from .test_androidtv import MEDIA, Box


class Tv(Device):
    def __init__(self, name="tv", on=True, playing=True):
        super().__init__(name)
        self.on, self.playing, self.log = on, playing, []

    def sounding(self):
        if isinstance(self.on, Exception):
            raise self.on
        return self.on

    def hush(self):
        self.log.append("pause")
        return self.playing

    def unhush(self):
        self.log.append("play")


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def test_a_tv_on_is_known_without_asking_at_the_wake():
    tv, clock = Tv(), Clock()
    watch = TvWatch(lambda: [tv], clock=clock)
    assert not watch.on()  # never asked yet: not on
    watch.read()
    tv.on = False  # turned off since: still on until it's asked again
    assert watch.on()
    clock.now += STALE_S + 1  # an answer that old is no answer
    assert not watch.on()


def test_any_one_tv_on_is_enough_and_one_that_can_t_say_isn_t_on():
    assert TvWatch(lambda: [Tv("box", on=None), Tv("tv", on=True)]).read()
    assert not TvWatch(lambda: [Tv("box", on=ConnectionError("gone")), Tv("tv", on=False)]).read()


def test_what_plays_is_paused_and_played_again_when_the_conversation_is_over():
    tv = Tv()
    watch = TvWatch(lambda: [tv], pause=True)
    watch.read()
    play_again = watch.hush()
    play_again()
    assert tv.log == ["pause", "play"]


def test_a_tv_asked_for_something_meanwhile_stays_as_it_was_left():
    """Asked to "pause the TV" or "turn it off" during the conversation: not undone by playing it again."""
    tv = Tv()
    watch = TvWatch(lambda: [tv], pause=True)
    watch.read()
    play_again = watch.hush()
    tv.changed_at = time.monotonic()  # the home tool asked it for something
    play_again()
    assert tv.log == ["pause"]


def test_nothing_is_paused_with_the_tvs_off_or_pausing_off():
    off = Tv(on=False)
    watch = TvWatch(lambda: [off], pause=True)
    watch.read()
    watch.hush()()
    unpaused = Tv()
    no_pause = TvWatch(lambda: [unpaused])  # pausing is off by default
    no_pause.read()
    no_pause.hush()()
    assert off.log == [] and unpaused.log == []


def test_nothing_playing_is_nothing_to_play_again():
    tv = Tv(playing=False)
    watch = TvWatch(lambda: [tv], pause=True)
    watch.read()
    watch.hush()()
    assert tv.log == ["pause"]


# The Android TV box.


def test_the_box_pauses_what_plays_and_plays_it_again_only_if_it_s_still_paused():
    from voice_assistant.androidtv import TvDevice

    box = Box(front="com.stremio.one", media=MEDIA)
    tv = TvDevice("fire tv", box)
    assert tv.sounding() and tv.hush()
    assert box.commands[-1] == "input keyevent KEYCODE_MEDIA_PAUSE"
    box.state["media"] = MEDIA.replace("state=3,", "state=2,")  # paused
    tv.unhush()
    assert box.commands[-1] == "input keyevent KEYCODE_MEDIA_PLAY"


@pytest.mark.parametrize("then", ["asleep", "something else", "nothing playing"])
def test_the_box_isn_t_played_again_once_it_s_off_or_on_something_else(then):
    from voice_assistant.androidtv import TvDevice

    box = Box(front="com.stremio.one", media=MEDIA if then != "nothing playing" else "")
    tv = TvDevice("fire tv", box)
    hushed = tv.hush()
    if then == "asleep":
        box.state["awake"] = False
    elif then == "something else":
        box.state["media"] = MEDIA.replace("Toy Story", "Cars").replace("state=3,", "state=2,")
    tv.unhush()
    assert "input keyevent KEYCODE_MEDIA_PLAY" not in box.commands
    assert hushed == (then != "nothing playing")


# The assistant.


class Watch:
    def __init__(self, on):
        self._on, self.pause, self.log = on, True, []

    def on(self):
        return self._on

    def hush(self):
        self.log.append("hush")
        return lambda: self.log.append("play again")


@pytest.mark.parametrize("tv_on", [True, False])
def test_with_a_tv_on_a_wake_is_greeted_at_once_and_the_tv_paused_while_we_talk(monkeypatch, tv_on):
    assistant, _ = make_assistant([], [])
    assistant._tv = watch = Watch(tv_on)
    assistant.body.wakes = [Wake()]
    started = []
    monkeypatch.setattr(assistant, "converse", lambda follow_up_s, **kw: started.append(kw["greet"]))
    monkeypatch.setattr(assistant, "prepare_phrases", lambda: None)
    with pytest.raises(Asleep):
        assistant.run_forever("Say 'hey tars'...", greet=PAUSE)
    deadline = time.monotonic() + 2
    while tv_on and len(watch.log) < 2 and time.monotonic() < deadline:  # played again from its own thread
        time.sleep(0.01)
    assert started == [ALWAYS if tv_on else PAUSE]
    assert watch.log == (["hush", "play again"] if tv_on else [])


def test_a_tv_behind_the_house_hub_is_watched_and_paused_through_it():
    from voice_assistant.hub import HubDevice, LocalHub

    tv = Tv("fire tv")
    hub = LocalHub({"fire tv": tv})
    seen = HubDevice(hub, hub.describe()["fire tv"])
    assert seen.sounding() and seen.hush()
    seen.unhush()
    assert tv.log == ["pause", "play"]


class Hass:
    def __init__(self, state):
        self.states, self.calls = {"media_player.living_room": {"state": state}}, []

    def state(self, entity):
        return self.states[entity]

    def call_service(self, service, data):
        self.calls.append(service)
        self.states[data["entity_id"]]["state"] = "paused" if service.endswith("pause") else "playing"


@pytest.mark.parametrize(("state", "on"), [("playing", True), ("idle", True), ("off", False), ("unavailable", None)])
def test_a_home_assistant_media_player_says_whether_it_s_on(state, on):
    from voice_assistant.hass import Entity

    assert Entity("tv", {"entity": "media_player.living_room"}, Hass(state)).sounding() == on
    assert Entity("lamp", {"entity": "light.lamp"}, Hass(state)).sounding() is None


def test_a_home_assistant_media_player_is_paused_and_played_again():
    from voice_assistant.hass import Entity

    hass = Hass("playing")
    tv = Entity("tv", {"entity": "media_player.living_room"}, hass)
    assert tv.hush()
    tv.unhush()
    assert hass.calls == ["media_player.media_pause", "media_player.media_play"]
    hass.states["media_player.living_room"]["state"] = "off"
    assert not tv.hush()
