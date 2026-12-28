"""An Android TV box over ADB: what it says is read, its changes are checked on the box itself, and the agent works
it step by step, checking as it goes, then says how it went, after a chime."""

import json
import shlex
import threading
import time
import types

import pytest

import voice_assistant.assistant as assistant_module
from voice_assistant.androidtv import CONNECT_TIMEOUT_S, SLOW_READ_S, AndroidTV, TvAgent, TvDevice, same_goal, screen
from voice_assistant.assistant import Announcements
from voice_assistant.audio import chime
from voice_assistant.home import HomeError, Request

from .conftest import make_assistant, speech

# The box.

MEDIA = """MEDIA SESSION SERVICE (dumpsys media_session)
  Sessions Stack - have 2 sessions:
    com.amazon.tv.launcher/launcher (userId=0)
      package=com.amazon.tv.launcher
      active=false
      state=PlaybackState {state=1, position=0}
    Stremio/Stremio (userId=0)
      package=com.stremio.one
      active=true
      state=PlaybackState {state=3, position=81000, speed=1.0}
      metadata: size=4, description=Toy Story, 1995, null
"""
UI = """UI hierchary dumped to: /sdcard/tars_ui.xml
<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation="0">
<node text="" content-desc="" focused="false" bounds="[0,0][1920,1080]">
<node text="Search" focused="false" bounds="[10,10][200,60]" />
<node text="Toy Story" content-desc="" focused="true" bounds="[100,300][400,700]" />
<node text="" content-desc="Toy Story 4" focused="false" bounds="[420,300][720,700]" />
</node></hierarchy>"""


class Box(AndroidTV):
    """An Android TV box whose shell answers from a script, and remembers what it was asked."""

    def __init__(self, awake=True, front="com.amazon.tv.launcher", media="", ui=""):
        super().__init__("10.0.0.8", key_path=None)
        self.state = {"awake": awake, "front": front, "media": media, "ui": ui}
        self.commands: list[str] = []

    def _run(self, command, decode=True, timeout_s=10.0, repeatable=False, quiet_s=3.0):
        self.commands.append(command)
        s = self.state
        if command.startswith("dumpsys power"):
            return f"  mWakefulness={'Awake' if s['awake'] else 'Asleep'}"
        if command.startswith("dumpsys window windows"):  # as Fire OS 8 (Android 11) answers it
            return ""
        if command.startswith("dumpsys window"):
            return f"  mCurrentFocus=Window{{7e2 u0 {s['front']}/{s['front']}.MainActivity}}" if s["front"] else ""
        if command.startswith("dumpsys media_session"):
            return s["media"]
        if command.startswith("uiautomator"):
            return s["ui"]
        if command == "pm list packages":
            apps = ("com.amazon.tv.launcher", "com.stremio.one", "org.videolan.vlc")
            return "".join(f"package:{a}\n" for a in apps)
        if command == "screencap -p":
            return b"\x89PNG fake"
        if "KEYCODE_WAKEUP" in command:
            s["awake"] = True
        elif "KEYCODE_SLEEP" in command:
            s["awake"] = False
        elif command.startswith("monkey "):
            s["front"] = command.split()[4]
        elif command.startswith("am start "):
            s["front"] = command.split()[-1].split("/")[0]
        elif command == "input keyevent KEYCODE_DPAD_CENTER" and s["front"] == "com.stremio.one":
            s["media"] = f"  package={s['front']}\n  active=true\n  state=PlaybackState {{state=3}}\n"
        return ""


def test_what_the_stick_says_is_read():
    box = Box(front="com.stremio.one", media=MEDIA, ui=UI)
    assert box.awake() and box.app() == "com.stremio.one"
    assert box.media()[0] == ("com.stremio.one", "playing", "Toy Story")
    assert box.playing() == "playing: Toy Story (com.stremio.one)"
    assert box.ui().splitlines() == [
        "Search @[10,10][200,60]",
        "[focused] Toy Story @[100,300][400,700]",
        "Toy Story 4 @[420,300][720,700]",
    ]
    assert "app: com.stremio.one\nplaying: Toy Story" in screen(box)


SCREEN_BOMB = (
    'UI hierchary dumped to: /sdcard/tars_ui.xml\n<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaaaaaaaa">'
    '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]><hierarchy><node text="&b;" focused="true" /></hierarchy>'
)
SCREEN_EXTERNAL = (
    'UI hierchary dumped to: /sdcard/tars_ui.xml\n<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM '
    '"file:///etc/passwd">]><hierarchy><node text="&x;" focused="true" /></hierarchy>'
)


@pytest.mark.parametrize("dump", [SCREEN_BOMB, SCREEN_EXTERNAL])
def test_a_screen_dump_with_entities_is_read_as_nothing_not_expanded(dump):
    assert Box(front="com.stremio.one", ui=dump).ui() == ""


def test_typing_goes_as_one_word_with_quotes_kept():
    box = Box()
    box.type("it's toy story")
    clear, typed = box.commands[-1].split("; ")
    assert clear.startswith("input keyevent KEYCODE_MOVE_END KEYCODE_DEL")  # what an earlier search left is cleared
    assert shlex.split(typed) == ["input", "text", "it's%stoy%sstory"]


def test_a_link_and_its_extras_reach_the_box_as_they_are_never_as_commands():
    box = Box()
    box.open_link("stremio:///x'; reboot; '", "com.stremio.one", extras={"title": "Toy Story; reboot"})
    words = shlex.split(box.commands[-1])
    assert words[words.index("-d") + 1] == "stremio:///x'; reboot; '"
    assert words[-4:] == ["-e", "title", "Toy Story; reboot", "com.stremio.one"]


class Flaky(AndroidTV):
    """A box whose connection fails with each of `errors` in turn (None: it answers): what was run is kept, and the
    clock moves only when told."""

    def __init__(self, *errors: Exception | None):
        super().__init__("10.0.0.8", key_path=None, clock=lambda: self.now)
        self.errors, self.ran, self.now = list(errors), [], 0.0

    def _device(self):
        self._adb = self._adb or types.SimpleNamespace(shell=self._shell, close=lambda: None)
        return self._adb

    def _shell(self, command, **kw):
        self.ran.append(command)
        if self.errors and (error := self.errors.pop(0)):
            raise error
        return "  mWakefulness=Awake"


class Timed(Flaky):
    """Keeps how long each command may go without a word from the box."""

    def _shell(self, command, transport_timeout_s=None, **kw):
        self.quiet = getattr(self, "quiet", {}) | {command.split()[0]: transport_timeout_s}
        return super()._shell(command, **kw)


def test_reading_the_screen_or_starting_an_app_may_go_quiet_but_a_quick_read_may_not():
    # While live TV played, each screen read was cut off after 3 s of quiet: it takes 11 s to come back, so the
    # channel that was on was said to have failed.
    box = Timed()
    box.ui(), box.open_link("https://x", "com.app"), box.awake()
    assert box.quiet["uiautomator"] == box.quiet["am"] == SLOW_READ_S
    assert box.quiet["dumpsys"] == CONNECT_TIMEOUT_S  # a box gone quiet on a quick read has gone


def test_a_press_that_may_have_reached_the_box_is_never_sent_twice():
    box = Flaky(TimeoutError("read timed out"))
    with pytest.raises(HomeError, match="may have done it"):
        box.press("select", 2)
    assert box.ran == ["input keyevent KEYCODE_DPAD_CENTER KEYCODE_DPAD_CENTER"]


def test_a_read_waking_the_box_or_a_press_on_a_connection_already_gone_is_tried_again():
    assert Flaky(TimeoutError("read timed out")).awake()
    waking = Flaky(TimeoutError("read timed out"))
    waking.wake()
    assert len(waking.ran) == 2
    pressing = Flaky(ConnectionResetError("reset by peer"))
    pressing.press("select")
    assert len(pressing.ran) == 2


def test_a_connection_left_idle_is_checked_before_a_press_so_a_dead_one_costs_nothing():
    # The box slept, or moved, since the last command: its old connection only times out.
    box = Flaky()
    box.awake()
    box.now, box.errors = 60.0, [TimeoutError("read timed out")]
    box.press("select")
    assert box.ran[1:] == ["echo", "echo", "input keyevent KEYCODE_DPAD_CENTER"]


class Sleepy(Flaky):
    """A box whose first `refusals` connections fail, as a stick waking from sleep's do."""

    def __init__(self, refusals: int):
        super().__init__()
        self.refusals, self.tried = refusals, 0

    def _device(self):
        if self._adb is None:
            self.tried += 1
            if self.tried <= self.refusals:
                raise HomeError("the TV box didn't answer at 10.0.0.8")
        return super()._device()


def test_a_connection_that_couldnt_be_made_is_tried_once_more_even_for_a_press():
    # Nothing was sent on it, so a press can't go out twice; a sleeping stick often answers the second time.
    box = Sleepy(1)
    box.press("select")
    assert box.tried == 2
    assert box.ran == ["input keyevent KEYCODE_DPAD_CENTER"]
    with pytest.raises(HomeError, match="didn't answer at"):
        Sleepy(2).awake()


def test_apps_are_found_by_name_or_among_whats_installed():
    box = Box()
    assert box.find_app("Stremio") == "com.stremio.one"
    assert box.find_app("VLC") == "org.videolan.vlc"
    assert box.find_app("hbo") is None


def tv(box: Box, agent=None) -> TvDevice:
    clock = [0.0]

    def sleep(s):
        clock[0] += s

    return TvDevice("tv", box, agent, clock=lambda: clock[0], sleep=sleep)


def test_on_wakes_the_stick_and_waits_for_it_to_say_so():
    box = Box(awake=False)
    assert tv(box).call("on", {}, Request()).startswith("done: the tv is awake")
    assert "input keyevent KEYCODE_WAKEUP" in box.commands


def test_an_app_is_open_only_when_its_in_front_and_stays_there():
    box = Box()
    said = tv(box).call("open", {"app": "stremio"}, Request())
    assert said == "done: stremio is open and stayed open (the tv says so)"
    stuck = Box()
    stuck.open = lambda package: None  # it never comes to the front
    assert tv(stuck).call("open", {"app": "stremio"}, Request()).startswith("not confirmed: opened stremio 3 times")
    assert tv(Box()).call("open", {"app": "hbo"}, Request()).startswith("error: there's no app called 'hbo'")


class CrashesOnce(Box):
    """Stremio after the box boots: the first time, it comes up, then closes a moment later."""

    def __init__(self):
        super().__init__()
        self.opens, self.reads = 0, 0

    def app(self):
        front = super().app()
        if front == "com.stremio.one" and self.opens == 1:
            self.reads += 1
            if self.reads > 2:
                self.state["front"] = "com.amazon.tv.launcher"
        return super().app()

    def open(self, package):
        self.opens += 1
        super().open(package)


def test_an_app_that_crashes_right_after_opening_is_opened_again():
    box = CrashesOnce()
    said = tv(box).call("open", {"app": "stremio"}, Request())
    assert said.startswith("done: stremio is open and stayed open") and "on try 2" in said
    assert box.opens == 2 and "am force-stop com.stremio.one" in box.commands


def test_the_agent_opens_apps_the_same_way():
    box = CrashesOnce()
    client = calls(("open_app", {"app": "Stremio"}), ("done", {"success": True, "say": "Stremio is open."}))
    agent = TvAgent(box, client, "gpt", lambda line: None, sleep=lambda s: None)
    assert agent.work("open stremio") == (True, "Stremio is open.")
    assert box.opens == 2 and "on try 2" in agent.log[1]


def test_a_button_press_says_what_is_playing_after_it():
    box = Box(media=MEDIA)
    said = tv(box).call("press", {"button": "play_pause"}, Request())
    assert said == "done: pressed play_pause; playing: Toy Story (com.stremio.one)"
    assert tv(box).call("press", {"button": "eject"}, Request()).startswith("error: the tv's buttons are")


def test_do_hands_the_goal_to_the_agent_and_answers_at_once():
    agent = types.SimpleNamespace(goals=[], stop=lambda: None, working=lambda: None)
    agent.start = agent.goals.append
    said = tv(Box(), agent).call("do", {"goal": "play Toy Story on Stremio"}, Request("alon"))
    assert said.startswith("started") and agent.goals == ["play Toy Story on Stremio"]


def test_without_openai_do_says_what_else_it_can_do():
    assert "needs OPENAI_API_KEY" in tv(Box()).call("do", {"goal": "play Toy Story"}, Request())


def test_a_stick_that_doesnt_answer_is_an_error_not_a_crash():
    box = Box()

    def down(*args, **kwargs):
        raise HomeError("the TV box didn't answer at 10.0.0.8")

    box._run = down
    with pytest.raises(HomeError):
        tv(box).status()


# The agent.


def calls(*steps):
    """An OpenAI client whose every request answers with the next step's tool call: (name, arguments)."""
    requests, script = [], iter(steps)

    def create(**kw):
        requests.append(kw)
        name, args = next(script)
        call = types.SimpleNamespace(
            type="function_call", name=name, arguments=json.dumps(args), call_id=f"c{len(requests)}"
        )
        return types.SimpleNamespace(output=[call], output_text="")

    client = types.SimpleNamespace(responses=types.SimpleNamespace(create=create))
    client.requests = requests
    return client


def test_the_agent_works_step_by_step_and_finishes_with_what_to_say():
    box = Box(awake=False)
    client = calls(
        ("open_app", {"app": "Stremio"}),
        ("look", {}),
        ("type_text", {"text": "toy story"}),
        ("screenshot", {}),
        ("press", {"button": "select", "times": 1}),
        ("done", {"success": True, "say": "Toy Story is playing."}),
    )
    agent = TvAgent(box, client, "gpt", lambda line: None, sleep=lambda s: None)
    assert agent.work("play Toy Story on Stremio") == (True, "Toy Story is playing.")
    assert "input keyevent KEYCODE_WAKEUP" in box.commands  # it woke the TV first
    assert box.state["front"] == "com.stremio.one"
    assert any(c.endswith("input text toy%sstory") for c in box.commands)
    assert client.requests[-1]["reasoning"] == {"effort": "medium"}
    pressed = next(i["output"] for i in client.requests[-1]["input"] if str(i.get("output", "")).startswith("pressed"))
    assert "the screen now:\napp: " in pressed  # no extra round trip to look
    last = client.requests[-1]["input"]
    assert any(isinstance(i.get("content"), list) and i["content"][0]["type"] == "input_image" for i in last)
    assert "play Toy Story on Stremio" in client.requests[0]["instructions"]


def test_the_agent_gives_up_when_its_out_of_steps():
    client = calls(*[("look", {})] * 5)
    agent = TvAgent(Box(), client, "gpt", lambda line: None, steps=3, sleep=lambda s: None)
    success, said = agent.work("Play the news")
    assert not success and said == "I ran out of time trying to play the news."


def test_the_agent_says_how_it_went():
    said = []
    client = calls(("done", {"success": False, "say": "Stremio found no streams for Toy Story."}))
    agent = TvAgent(Box(), client, "gpt", said.append, sleep=lambda s: None)
    agent.start("play Toy Story on Stremio", wait=True)
    assert said == ["Stremio found no streams for Toy Story."]


def test_stopping_the_agent_ends_the_step_its_on_before_anything_else_is_done():
    # Someone pressing a button while the agent waits for an app to open: the agent mustn't force-stop that app, or
    # anything else, after they've taken over.
    box, opening, said = Box(), threading.Event(), []
    box.open = lambda package: opening.set()  # it never comes to the front
    client = calls(("open_app", {"app": "Stremio"}), ("done", {"success": True, "say": "Stremio is open."}))
    agent = TvAgent(box, client, "gpt", said.append, sleep=lambda s: time.sleep(0.01))
    agent.start("open stremio")
    assert opening.wait(5)
    tv(box, agent).call("press", {"button": "home"}, Request())
    assert not agent._thread.is_alive() and said == []
    assert box.commands[-2:] == ["input keyevent KEYCODE_HOME", "dumpsys media_session"]  # the last, nothing after
    assert not any("force-stop" in c for c in box.commands)


def test_the_agent_carries_a_households_own_rules_and_none_of_its_own():
    client = calls(("done", {"success": True, "say": "Done."}))
    agent = TvAgent(Box(), client, "gpt", lambda line: None, sleep=lambda s: None, extra_rules="Stremio: the first.")
    agent.work("play Toy Story")
    assert client.requests[0]["instructions"].endswith("\n\nStremio: the first.")


def test_a_stopped_agent_says_nothing():
    said, started = [], threading.Event()

    def create(**kw):
        started.set()
        agent.stop()
        return types.SimpleNamespace(output=[], output_text="")

    client = types.SimpleNamespace(responses=types.SimpleNamespace(create=create))
    agent = TvAgent(Box(), client, "gpt", said.append, sleep=lambda s: None)
    agent.start("play Toy Story", wait=True)
    assert started.is_set() and said == []


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("play Toy Story on netflix", "play toy story on Netflix", True),
        ("play Toy Story on netflix", "find and play a new episode of Toy Story", True),
        ("play Toy Story on HBO Max", "play Toy Story on netflix", False),
        ("play Toy Story", "play Toy Story 4", False),
        ("play Wednesday", "play Wednesday S1E3", False),
        ("play Toy Story", "close Toy Story", False),
        ("play Toy Story", "play Toy Story from the beginning", False),
        ("play Dancing with the Stars on hulu", "play Dancing with the Stars", True),
        ("play Up", "play It", False),  # nothing left to tell them by: taken as something else
    ],
)
def test_what_is_the_same_thing_asked_for_again(one, other, same):
    assert same_goal(one, other) is same_goal(other, one) is same


class Slow:
    """An agent's client whose model takes as long as the test likes over its one step."""

    def __init__(self):
        self.asked, self.answer = threading.Event(), threading.Event()
        self.starts = 0
        self.responses = types.SimpleNamespace(create=self.create)

    def create(self, **kw):
        self.starts += 1
        self.asked.set()
        assert self.answer.wait(5)
        done = {"success": True, "say": "Toy Story is playing."}
        call = types.SimpleNamespace(type="function_call", name="done", arguments=json.dumps(done), call_id="c")
        return types.SimpleNamespace(output=[call], output_text="")


def test_asked_again_for_what_its_working_on_it_goes_on_and_says_so():
    client, said = Slow(), []
    agent = TvAgent(Box(), client, "gpt", said.append, sleep=lambda s: None)
    device = tv(Box(), agent)
    device.call("play", {"title": "Toy Story", "app": "netflix"}, Request())
    assert client.asked.wait(5)
    assert "still working on it: play Toy Story on netflix, 0 s so far" in device.status()
    again = device.call("play", {"title": "toy story", "app": "netflix"}, Request())
    other_words = device.call("do", {"goal": "find and play Toy Story"}, Request())
    assert again == other_words and "goes on, nothing started over" in again
    client.answer.set()
    agent._thread.join(5)
    assert client.starts == 1 and said == ["Toy Story is playing."]
    assert "still working" not in device.status()


def test_asked_for_something_else_it_lets_go_of_the_first():
    client, said = Slow(), []
    agent = TvAgent(Box(), client, "gpt", said.append, sleep=lambda s: None)
    device = tv(Box(), agent)
    device.call("play", {"title": "Toy Story"}, Request())
    assert client.asked.wait(5)
    threading.Timer(0.1, client.answer.set).start()
    assert "goes on" not in device.call("play", {"title": "Ratatouille"}, Request())
    agent._thread.join(5)
    assert client.starts == 2 and len(said) == 1  # the first says nothing


def test_one_that_takes_long_says_once_that_its_still_trying(monkeypatch, capsys):
    monkeypatch.setattr("voice_assistant.androidtv.SLOW_S", -1.0)
    said = []
    steps = [("look", {}), ("type_text", {"text": "toy story"}), ("done", {"success": True, "say": "It's on."})]
    agent = TvAgent(Box(), calls(*steps), "gpt", said.append, sleep=lambda s: None)
    agent.start("Play Toy Story", wait=True)
    assert said == ["Still trying to play Toy Story.", "It's on."]
    log = capsys.readouterr().out
    assert (
        "s in, look: app: " in log and "s in, type_text: typed" in log and "toy story" not in log.split("type_text")[1]
    )


# Saying it.


def test_what_tars_announces_is_said_after_a_chime_and_joins_the_conversation():
    assistant, brain = make_assistant([None], [])
    played = assistant.body.played
    assistant.voice.stream = lambda text: iter([text.encode()])
    assistant.announcements = Announcements()
    assistant.announcements.add("Toy Story is playing.")
    assert assistant._due()
    assistant.say_announcements(follow_up_s=4.0)
    assert played[-1] == b"Toy Story is playing." and brain.remembered == ["Toy Story is playing."]
    assert not assistant._due()


def announcing(down):
    """An assistant whose voice can't make the lines in `down`, and what it played; the clock moves by now[0]."""
    now = [1000.0]
    assistant, brain = make_assistant([], [])
    played = assistant.body.played

    def voice(text):
        if text in down:
            raise ConnectionError("no voice")
        return iter([text.encode()])

    assistant.voice.stream = voice
    assistant.announcements = Announcements(clock=lambda: now[0])
    return assistant, brain, played, now


def test_what_the_voice_couldnt_say_waits_silently_and_is_said_once_it_can():
    down = {"Toy Story is playing."}
    assistant, brain, played, now = announcing(down)
    assistant.announcements.add("Toy Story is playing.")
    assistant.say_announcements()
    assert played == [] and brain.remembered == []  # not even the chime
    assert not assistant._due()  # not tried again at once: the wake loop would do nothing else
    down.clear()
    now[0] += assistant_module.VOICE_RETRY_S
    assert assistant._due()
    assistant.say_announcements()
    assert played == [chime(24_000), b"Toy Story is playing."] and brain.remembered == ["Toy Story is playing."]


def test_what_couldnt_be_said_keeps_its_place_and_a_new_line_is_tried_at_once():
    down = {"Netflix is open."}
    assistant, _, played, _ = announcing(down)
    assistant.announcements.add("Netflix is open.")
    assistant.announcements.add("Toy Story is playing.")
    assistant.say_announcements()
    assert played[1:] == [b"Toy Story is playing."]
    down.clear()
    assistant.announcements.add("The volume is at 20.")
    assert assistant._due()  # the voice may be back: no need to wait out the minute
    played.clear()
    assistant.say_announcements()
    assert played[1:] == [b"Netflix is open.", b"The volume is at 20."]


def test_a_line_that_waited_too_long_is_old_news_and_dropped():
    down = {"Toy Story is playing."}
    assistant, _, played, now = announcing(down)
    assistant.announcements.add("Toy Story is playing.")
    assistant.say_announcements()
    down.clear()
    now[0] += assistant_module.ANNOUNCEMENT_KEEP_S
    assistant.say_announcements()
    assert played == [] and not assistant.announcements.waiting()


def test_a_reply_to_an_announcement_is_heard_without_the_wake_word():
    assistant, brain = make_assistant([speech(), None], ["the first one"], replies=["Playing Toy Story."])
    assistant.announcements = Announcements()
    assistant.announcements.add("Toy Story, or Toy Story 4?")
    assistant.say_announcements(follow_up_s=4.0)
    assert brain.asked == ["[Follow-up, no wake word] the first one"]


def test_an_answer_to_an_announcements_question_that_came_out_as_no_words_is_asked_for_again():
    assistant, brain = make_assistant([speech(), speech(), None], ["", "twelve"], replies=["On it."])
    said = []
    assistant.say = lambda text, **kw: said.append(text) or True
    assistant.announcements = Announcements()
    assistant.announcements.add("Which channel, 11 or 12?")
    assistant.say_announcements(follow_up_s=4.0)
    assert said == [assistant_module.PARDON]
    assert brain.asked == ["[Follow-up, no wake word] twelve"]


def test_news_that_asks_nothing_doesnt_listen_after_it():
    # "Channel 12 is on.", then the news itself saying "eight hours." was once taken for a timer.
    assistant, brain = make_assistant([speech(), None], ["eight hours."], replies=["Timer set."])
    assistant.announcements = Announcements()
    assistant.announcements.add("Channel 12 is on.")
    assistant.say_announcements(follow_up_s=4.0)
    assert brain.asked == [] and brain.remembered == ["Channel 12 is on."]


def test_play_hands_the_title_to_the_agent():
    agent = types.SimpleNamespace(goals=[], stop=lambda: None, working=lambda: None)
    agent.start = agent.goals.append
    said = tv(Box(), agent).call("play", {"title": "Toy Story (1995)", "app": "Stremio"}, Request("alon"))
    assert said.startswith("started") and agent.goals == ["play Toy Story (1995) on Stremio"]
    assert tv(Box(), agent).call("play", {"title": ""}, Request()).startswith("error: play needs the title")


def test_asking_for_anything_else_stops_the_agent():
    stopped = []
    agent = types.SimpleNamespace(start=lambda goal: None, stop=lambda: stopped.append(True), working=lambda: None)
    tv(Box(media=MEDIA), agent).call("press", {"button": "pause"}, Request())
    assert stopped == [True]


def test_check_says_whether_the_box_answers_and_whether_it_can_do_tasks():
    (no_agent,) = tv(Box()).check()
    assert no_agent.status == "warn" and "OPENAI_API_KEY" in no_agent.fix
    agent = types.SimpleNamespace(model="gpt-5.5", stop=lambda: None)
    (ready,) = tv(Box(awake=False), agent).check()
    assert ready.status == "ok" and ready.detail == "answers (asleep); it does tasks with gpt-5.5"
    down = Box()
    down._run = lambda *a, **kw: (_ for _ in ()).throw(HomeError("the TV box didn't answer"))
    (failed,) = tv(down).check()
    assert failed.status == "fail"


def test_the_box_is_slow_to_wake_and_open_but_not_to_press():
    device = tv(Box())
    assert device.slow("on", {}) and device.slow("open", {}) and not device.slow("press", {})


def test_its_status_names_the_app_and_claims_nothing_about_what_it_cant_hear():
    playing = MEDIA.replace("com.stremio.one", "com.netflix.ninja")
    said = TvDevice("tv", Box(front="com.netflix.ninja", media=playing), None).status()
    assert said == "tv: on, in Netflix; playing: Toy Story (Netflix)"
    # An app with no media session (live TV) may well be playing: the status doesn't say it isn't.
    assert TvDevice("tv", Box(front="com.netflix.ninja", media=""), None).status() == "tv: on, in Netflix"
    assert TvDevice("tv", Box(front="com.example.other", media=""), None).status() == "tv: on, in com.example.other"


def test_at_a_glance_the_app_in_front_by_name_and_what_it_plays():
    hbo = MEDIA.replace("com.stremio.one", "com.hbo.hbonow").replace("Stremio/Stremio", "HBO/HBO")
    assert TvDevice("tv", Box(front="com.hbo.hbonow", media=hbo), None).glance() == "on · HBO Max · playing Toy Story"
    # YouTube's session, paused behind it with no title ("null"), isn't what's in front: not said.
    youtube = "    package=com.amazon.firetv.youtube\n      active=true\n      state=PlaybackState {state=2}\n"
    youtube += "      metadata: size=0, description=null\n"
    assert TvDevice("tv", Box(front="com.hbo.hbonow", media=youtube), None).glance() == "on · HBO Max"
    assert Box(media=youtube).media() == [("com.amazon.firetv.youtube", "paused", "")]
    assert TvDevice("tv", Box(awake=False), None).glance() == "asleep"


def test_opening_an_app_asks_monkey_for_no_system_keys_or_a_fire_tv_opens_nothing():
    box = AndroidTV("10.0.0.8", key_path=None)
    sent = []
    box._run = lambda command, **kw: sent.append(command) or ""
    box.open("com.example.app")
    assert sent[0].startswith("monkey --pct-syskeys 0 -p com.example.app ")


def muted_with_a_button(assistant):
    switched = []

    def button(muted):  # the speakerphone's mute, as start_buttons hands it over
        switched.append(muted)
        assistant.mute(muted)

    assistant.body.set_muted = button
    assistant.mute(True)
    return switched


def test_muted_a_question_it_announces_unmutes_it_just_for_the_answer():
    assistant, brain = make_assistant([speech(), None], ["the first one"], replies=["Playing Toy Story."])
    switched = muted_with_a_button(assistant)
    assistant.announcements = Announcements()
    assistant.announcements.add("Toy Story, or Toy Story 4?")
    assistant.say_announcements(follow_up_s=4.0)
    assert brain.asked == ["[Follow-up, no wake word] the first one"]
    assert switched == [False, True] and assistant.muted
    assert assistant.body.longest == [assistant_module.ANSWER_ONLY_S]


def test_muted_news_that_asks_nothing_leaves_it_muted():
    assistant, _ = make_assistant([None], [])
    assistant.body.set_muted = lambda muted: pytest.fail("nothing to listen for")
    assistant.mute(True)
    assistant.announcements = Announcements()
    assistant.announcements.add("Toy Story is playing.")
    assistant.say_announcements(follow_up_s=4.0)
    assert assistant.muted


def test_a_box_that_doesnt_answer_is_said_without_its_address(monkeypatch, tmp_path):
    import adb_shell.adb_device

    def refuse(self, **kwargs):
        raise TimeoutError("Reading from 10.0.0.8:5555 timed out (3.0 seconds)")

    monkeypatch.setattr(adb_shell.adb_device.AdbDeviceTcp, "connect", refuse)
    with pytest.raises(HomeError) as failed:
        AndroidTV("10.0.0.8", tmp_path / "key").awake()
    assert str(failed.value) == "the TV isn't answering"
    assert "10.0.0.8" in repr(failed.value.__cause__)  # still there for the log


class Keyed:
    """An ADB connection to a box that accepts TARS's key only while `trusts`: it asks on its screen (`asked`) unless
    the callback stops it, as adb_shell's connect does."""

    trusts, asked, tried = False, 0, 0

    def __init__(self, host, port, default_transport_timeout_s):
        pass

    def connect(self, rsa_keys, auth_timeout_s, auth_callback=None):
        Keyed.tried += 1
        if not Keyed.trusts:
            if auth_callback is not None:
                auth_callback(self)
            Keyed.asked += 1
            raise TimeoutError("nobody accepted it")

    def shell(self, command, **kwargs):
        return "mWakefulness=Awake"

    def close(self):
        pass


@pytest.fixture
def keyed(monkeypatch):
    import adb_shell.adb_device

    from voice_assistant import androidtv

    monkeypatch.setattr(adb_shell.adb_device, "AdbDeviceTcp", Keyed)
    monkeypatch.setattr(androidtv, "mac_of", lambda ip: None)
    monkeypatch.setattr(Keyed, "trusts", False)
    monkeypatch.setattr(Keyed, "asked", 0)
    monkeypatch.setattr(Keyed, "tried", 0)
    return Keyed


def test_a_box_that_turns_the_key_down_is_never_made_to_ask_and_the_maintainers_are_told_once(keyed, tmp_path):
    from voice_assistant.found import Seen

    told = []

    def box():
        return AndroidTV("10.0.0.8", tmp_path / "key", seen=Seen(tmp_path / "found.json"), tell=told.append)

    first = box()
    for _ in range(3):
        with pytest.raises(HomeError, match="has to be paired again"):
            first.awake()
    assert keyed.asked == 0 and keyed.tried == 3  # not tried twice each time
    with pytest.raises(HomeError):
        box().awake()  # after a restart
    assert len(told) == 1 and "pair the TV" in told[0]
    keyed.trusts = True
    assert first.awake()
    first.close()
    keyed.trusts = False
    with pytest.raises(HomeError):
        first.awake()
    assert len(told) == 2  # it was accepted in between: news again


def test_only_pairing_makes_the_box_ask(keyed, tmp_path):
    with pytest.raises(HomeError, match="has to be paired again"):
        AndroidTV("10.0.0.8", tmp_path / "key").awake()
    assert keyed.asked == 0
    with pytest.raises(HomeError, match="nobody accepted it"):
        AndroidTV("10.0.0.8", tmp_path / "key").pair()
    assert keyed.asked == 1  # once: a box shows every question it's sent


def paired_tv(tmp_path, **kwargs) -> TvDevice:
    return TvDevice("fire tv", AndroidTV("10.0.0.8", tmp_path / "key"), **kwargs)


def test_asked_to_pair_the_box_asks_once_and_tars_says_when_its_let_in(keyed, tmp_path, monkeypatch):
    accept, said, heard = threading.Event(), [], threading.Event()

    def connect(self, rsa_keys, auth_timeout_s, auth_callback=None):
        auth_callback(self)
        Keyed.asked += 1
        assert accept.wait(5) and auth_timeout_s == 60.0

    monkeypatch.setattr(Keyed, "connect", connect)
    device = paired_tv(tmp_path, announce=lambda line: (said.append(line), heard.set()))
    assert device.call("pair", {}, Request()).startswith("started: the fire tv is asking on its screen")
    assert device.call("pair", {}, Request()).startswith("already: the question is on")
    assert said == []
    accept.set()
    assert heard.wait(5) and said == ["Fire tv let me in."] and keyed.asked == 1


def test_with_nowhere_to_say_it_later_pair_waits_and_answers(keyed, tmp_path, monkeypatch):
    def nobody(self, rsa_keys, auth_timeout_s, auth_callback=None):
        auth_callback(self)
        raise TimeoutError("nobody accepted it")

    keyed.trusts = True
    assert paired_tv(tmp_path).call("pair", {}, Request()) == "done: Fire tv already lets me in."
    monkeypatch.setattr(Keyed, "connect", nobody)
    assert paired_tv(tmp_path).call("pair", {}, Request()).startswith("not confirmed: nobody accepted it on the TV")

    def off(self, **kwargs):
        raise TimeoutError("no route")

    monkeypatch.setattr(Keyed, "connect", off)
    assert paired_tv(tmp_path).call("pair", {}, Request()).startswith("error: the TV isn't answering")


def test_a_lost_pairing_warns_and_a_box_that_doesnt_answer_fails(keyed, tmp_path, monkeypatch):
    (check,) = paired_tv(tmp_path).check()
    assert check[0] == "warn" and "pair the TV" in check[2] and keyed.asked == 0

    def off(self, **kwargs):
        raise TimeoutError("no route")

    monkeypatch.setattr(Keyed, "connect", off)
    assert paired_tv(tmp_path).check()[0][0] == "fail"


def test_not_being_able_to_tell_still_answers_what_was_asked(keyed, tmp_path):
    def broken(text):
        raise OSError("no chat")

    with pytest.raises(HomeError, match="has to be paired again"):
        AndroidTV("10.0.0.8", tmp_path / "key", tell=broken).awake()
