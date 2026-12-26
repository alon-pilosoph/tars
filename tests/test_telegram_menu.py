"""The Telegram bot's menu (telegram_menu.py): cards of buttons, done by code through the home tool, with no model."""

import time
import types
from datetime import datetime, timedelta

import pytest

from voice_assistant.config import HomeConfig
from voice_assistant.conversations import FILE, SentItem
from voice_assistant.home import Device, HomeError, HomeTools
from voice_assistant.hub import behind_hub
from voice_assistant.mic_mute import DEVICE as MIC
from voice_assistant.presence import DEVICE as WHO
from voice_assistant.reminders import REMINDER, TIMER, VOICE, NewReminder, Reminders
from voice_assistant.skills import CHAT, Skills
from voice_assistant.store import Store
from voice_assistant.telegram import LATE_TAP
from voice_assistant.telegram_menu import (
    DRAW_HOW,
    GONE,
    NO_AC,
    NO_FISH,
    NO_PANEL,
    NO_TANK,
    NOT_YOURS,
    NOTHING_SET,
    PANEL_HOW,
    TAP,
    WHERE_TO,
    Menu,
    outcome,
)

from .test_telegram import ALON, STACEY, FakeBot, ScriptedBrain, message, tars


class Fake(Device):
    """A device that's on or off, and does what it's asked."""

    actions = ("status", "on", "off")

    def __init__(self, name, on=False, says="done: it did", actions=None):
        super().__init__(name)
        self.on, self.says, self.asked = on, says, []
        self.actions = actions or self.actions

    def what(self):
        return "a device"

    def status(self):
        return f"{self.name}: {'on' if self.on else 'off'}"

    def power(self):
        return self.on

    def call(self, action, args, request):
        self.asked.append((action, {k: v for k, v in args.items() if k not in ("device", "action")}, request))
        if action in ("on", "off", "is_on", "is_off"):
            self.on = action.endswith("on")
        return self.says


class FakeAC(Fake):
    """One that can't be seen, whose power is a toggle, like an IR one's."""

    actions = ("status", "on", "off", "set", "is_on", "is_off")
    takes_temperature = True

    doing = "heat"

    def modes(self):
        return ("cool", "heat", "dry")

    def mode(self):
        return self.doing

    def call(self, action, args, request):
        self.doing = args.get("mode") or self.doing
        return super().call(action, args, request)

    def glance(self):
        return "on · heat 25, fan low" if self.on else "off (as TARS last set it)"


class FakeMic(Fake):
    def glance(self):
        return "listening" if self.on else "muted"


def house(*devices) -> HomeTools:
    """The devices behind the hub, as a chat's are."""
    tools = HomeTools(HomeConfig(), {d.name: d for d in devices})
    behind_hub(tools)
    return tools


def labels(card) -> list[list[str]]:
    return [[label for label, _ in row] for row in card.rows]


def press(menu: Menu, card, label: str, person="Alon"):
    return menu.tap(person, next(data for row in card.rows for text, data in row if text == label))


def did(device) -> list[tuple]:
    return [(action, args) for action, args, _ in device.asked]


# /ac


ALL = [["Cool", "Heat", "Off"]]


def test_the_acs_card_has_how_it_is_and_cool_heat_and_off():
    menu = Menu(house(FakeAC("AC", on=True), Fake("boiler")))
    (card,) = menu.run("Alon", "/ac")
    assert card.text == "AC\nOn\nHeat 25, fan low"
    assert labels(card) == ALL


def test_heat_turns_an_ac_thats_off_on_and_only_changes_one_thats_on():
    """An IR AC's power is a toggle: "on" sent to one that's on would turn it off."""
    ac = FakeAC("AC", says="sent: turn on")
    menu = Menu(house(ac))
    (card,) = menu.run("Alon", "/ac")
    assert [press(menu, card, b) for b in ("Heat", "Cool", "Off")] == [
        f"AC: {b} sent. I can't see whether it worked." for b in ("Heat", "Cool", "Off")
    ]
    assert did(ac) == [("on", {"mode": "heat"}), ("set", {"mode": "cool"}), ("off", {})]
    assert all(request.by_chat and request.speaker == "Alon" for _, _, request in ac.asked)


def test_an_ac_that_can_be_seen_says_how_it_is_now():
    menu = Menu(house(FakeAC("AC")))
    (card,) = menu.run("Alon", "/ac")
    assert [press(menu, card, b) for b in ("Heat", "Off")] == ["AC: it's on heat.", "AC: it's off."]


class ToggleAC(FakeAC):
    """As the real one: `really` is the AC, `on` what TARS has, and its power only ever switches over."""

    def __init__(self, really, on):
        super().__init__("AC", on=on, says="sent: it")
        self.really = really

    def call(self, action, args, request):
        if action in ("on", "off"):
            self.really = not self.really
        return super().call(action, args, request)


@pytest.mark.parametrize("button, tars_has", [("Heat", True), ("Off", False)])
def test_asked_for_what_tars_thinks_its_doing_it_believes_the_person(button, tars_has):
    """They can see the AC: they'd not tap Heat on one that's heating."""
    ac = ToggleAC(really=not tars_has, on=tars_has)
    menu = Menu(house(ac))
    press(menu, menu.run("Alon", "/ac")[0], button)
    assert ac.really == ac.on == tars_has


def test_another_mode_on_one_thats_on_leaves_its_power_alone():
    ac = ToggleAC(really=True, on=True)
    menu = Menu(house(ac))
    press(menu, menu.run("Alon", "/ac")[0], "Cool")
    assert ac.really and did(ac) == [("set", {"mode": "cool"})]


@pytest.mark.parametrize("button", ["Cool", "Heat", "Off"])
@pytest.mark.parametrize("really", [True, False])
@pytest.mark.parametrize("on", [True, False])
def test_whatever_tars_had_wrong_the_same_button_again_does_it(button, really, on):
    ac, now = ToggleAC(really, on), [1000.0]
    menu = Menu(house(ac), clock=lambda: now[0])
    want = button != "Off"
    for _ in range(2):
        press(menu, menu.run("Alon", "/ac")[0], button)
        now[0] += 10
        if ac.really == want:
            break
    assert ac.really == ac.on == want


def test_the_same_button_tapped_twice_at_once_is_one_tap():
    ac, now = ToggleAC(False, False), [1000.0]
    menu = Menu(house(ac), clock=lambda: now[0])
    (card,) = menu.run("Alon", "/ac")
    press(menu, card, "Heat")
    now[0] += 1
    assert press(menu, card, "Heat").startswith("AC: I only just did that") and ac.really


def test_an_ac_that_cant_tell_how_it_is_says_so_and_keeps_every_button():
    ac = FakeAC("AC")
    ac.glance = ac.power = lambda: (_ for _ in ()).throw(HomeError("no answer"))
    (card,) = Menu(house(ac)).run("Alon", "/ac")
    assert card.text == "AC\nCan't tell (no answer)" and labels(card) == ALL


def test_with_no_ac_it_says_so():
    assert Menu(house(Fake("boiler"))).run("Alon", "/ac")[0].text == NO_AC


# /on and /off


def test_off_has_a_button_for_what_switches_but_no_lock_mic_auto_lock_nor_ac():
    lock = Fake("front door", actions=("status", "lock", "unlock"))
    menu = Menu(house(Fake("boiler"), Fake("TV"), lock, FakeMic(MIC), Fake("front door auto-lock"), FakeAC("AC")))
    (card,) = menu.run("Alon", "/off")
    assert card.text == "Turn off what?" and labels(card) == [["Boiler", "TV"]]


def test_a_tap_does_it_and_says_what_happened():
    boiler = Fake("boiler", on=True)
    menu = Menu(house(boiler, Fake("TV")))
    assert press(menu, menu.run("Stacey", "/off")[0], "Boiler", "Stacey") == "Boiler: it's off."
    assert did(boiler) == [("off", {})] and boiler.asked[0][2].speaker == "Stacey"


@pytest.mark.parametrize("name", ["boiler", "the Boiler", "boil"])
def test_one_named_after_the_command_is_done_at_once(name):
    boiler = Fake("boiler")
    (card,) = Menu(house(boiler, Fake("TV"))).run("Alon", "/on", name)
    assert card.text == "Boiler: it's on." and not card.rows and did(boiler) == [("on", {})]


def test_one_it_cant_place_is_asked_about_and_nothing_is_done():
    fans = Fake("bedroom fan"), Fake("kitchen fan")
    menu = Menu(house(*fans))
    assert menu.run("Alon", "/on", "fan")[0].text == "Which fan?\n\nTurn on what?"
    assert menu.run("Alon", "/on", "oven")[0].text == "I don't have 'oven' to turn on.\n\nTurn on what?"
    assert did(fans[0]) == did(fans[1]) == []


def test_on_ac_asks_in_which_mode_and_off_ac_turns_it_off():
    ac = FakeAC("AC", on=True)
    menu = Menu(house(ac))
    assert labels(menu.run("Alon", "/on", "ac")[0])[0] == ["Cool", "Heat", "Off"] and did(ac) == []
    menu.run("Alon", "/off", "ac")
    assert did(ac) == [("off", {})]


def test_an_old_cards_button_never_works_another_device():
    (card,) = Menu(house(Fake("boiler"))).run("Alon", "/on")
    heater = Fake("heater")
    assert press(Menu(house(heater)), card, "Boiler") == GONE and did(heater) == []


def test_a_made_up_tap_never_unlocks():
    door = Fake("front door", actions=("status", "lock", "unlock"))
    menu = Menu(house(door, Fake("boiler")))
    about = menu.run("Alon", "/on")[0].rows[0][0][1].rpartition(":")[2]
    for data in (f"{TAP}unlock:{about}", f"{TAP}unlock:front door", f"{TAP}", "x"):
        assert menu.tap("Alon", data) == GONE
    assert did(door) == []


def test_every_button_fits_in_what_telegram_takes():
    menu = Menu(house(Fake("the very long name of a heater in the room upstairs, by the window, à gauche")))
    assert all(len(data.encode()) <= 64 for row in menu.run("Alon", "/on")[0].rows for _, data in row)


def test_something_with_only_a_power_button_is_there_and_says_it_switches_either_way():
    bar = Fake("soundbar", says="sent: power to the soundbar", actions=("status", "press"))
    bar.power_button = lambda: "power"
    remote = Fake("projector", actions=("status", "press"))  # buttons, but none for its power
    menu = Menu(house(bar, remote))
    (card,) = menu.run("Alon", "/on")
    assert labels(card) == [["Soundbar"]]
    said = press(menu, card, "Soundbar")
    assert said == "Soundbar: I pressed its power button, which turns it on or off."
    assert did(bar) == [("press", {"button": "power"})]


# /reminders


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "db")


def test_reminders_lists_whats_coming_up_soonest_first_each_with_its_cancel(store):
    noon = datetime(2026, 11, 11, 12, 0).astimezone()
    reminders, skills = Reminders(store), Skills(store, clock=noon.timestamp)
    now = noon.timestamp()
    reminders.add(NewReminder(REMINDER, "call mum", "Stacey", due=now + 3 * 3600), VOICE, now=now)
    timer = reminders.add(NewReminder(TIMER, "pasta", due=now + 600), VOICE, now=now)
    for who, name in (("Alon", "AC back on"), ("Stacey", "her own")):
        skills.call(
            {"action": "save", "name": name, "instructions": "Do it.", "at": "5:00",
             "once": {"day": "tomorrow", "in_minutes": None}},
            types.SimpleNamespace(speaker=who, by_chat=True),
        )  # fmt: skip
    assert {s.say for s in skills.all()} == {CHAT}
    menu = Menu(None, reminders, skills, clock=lambda: now)
    (card,) = menu.run("Alon", "/reminders")
    name = next(s.name for s in skills.visible("Alon"))
    assert card.text == (
        f"1. Pasta timer\n12:10 PM\n\n2. Call mum (for Stacey)\n3:00 PM\n\n3. {name}\ntomorrow at 5:00 AM"
    )
    assert labels(card) == [["Cancel 1", "Cancel 2", "Cancel 3"]]
    assert press(menu, card, "Cancel 1") == "Cancelled: Pasta timer"
    assert reminders.get(timer)["status"] == "cancelled"
    press(menu, card, "Cancel 3")
    assert [s.owner for s in skills.all()] == ["Stacey"]
    assert press(menu, card, "Cancel 1") == "That one's not coming up any more."


def test_someone_elses_one_off_cant_be_cancelled_by_its_number(store):
    skills = Skills(store)
    skills.call(
        {"action": "save", "name": "hers", "instructions": "Do it.", "once": {"day": None, "in_minutes": 60}},
        types.SimpleNamespace(speaker="Stacey", by_chat=True),
    )
    (hers,) = skills.all()
    Menu(None, Reminders(store), skills).tap("Alon", f"{TAP}once:{hers.id}")
    assert skills.all() == [hers]


def test_with_nothing_coming_up_it_says_so(store):
    (card,) = Menu(None, Reminders(store)).run("Alon", "/reminders")
    assert card.text == NOTHING_SET and not card.rows


# /panel and /mic


def test_panel_writes_the_words_darkens_and_says_how():
    panel = Fake("display", actions=("status", "write", "off"))
    menu = Menu(house(panel))
    said = [menu.run("Alon", "/panel", rest)[0].text for rest in ("dinner's ready", "off", "")]
    assert said == ["It's on the panel.", "The panel's dark.", PANEL_HOW]
    assert did(panel) == [("write", {"goal": "dinner's ready"}), ("off", {})]
    assert Menu(house(Fake("boiler"))).run("Alon", "/panel", "hi")[0].text == NO_PANEL


TANK = ("status", "write", "fish_tank", "feed_fish", "off")


def test_the_fish_tanks_card_turns_it_on_feeds_the_fish_and_turns_it_off():
    panel = Fake("display", actions=TANK)
    menu = Menu(house(Fake("boiler"), panel))
    (card,) = menu.run("Alon", "/fish")
    assert labels(card) == [["On", "Feed", "Off"], ["Places"]]
    said = [press(menu, card, b) for b in ("On", "Feed", "Off")]
    assert said == ["The fish tank's on.", "The fish are fed.", "The panel's dark."]
    assert did(panel) == [("fish_tank", {}), ("feed_fish", {}), ("off", {})]
    assert menu.run("Alon", "/fish", "feed")[0].text == "The fish are fed."
    assert did(panel)[-1] == ("feed_fish", {})


def test_the_fish_tanks_places_are_a_card_of_their_own_and_each_a_tap():
    panel = Fake(
        "display", actions=TANK, says="done: the fish tank is on the panel (koi pond, with koi, 4 minnow), until"
    )
    menu = Menu(house(panel))
    (card,) = menu.run("Alon", "/fish")
    places = press(menu, card, "Places")
    assert places.text == WHERE_TO and sum(map(len, places.rows)) == 24 and did(panel) == []
    assert places.rows[0][0][0] == "Home aquarium" and all(len(row) == 2 for row in places.rows)
    assert all(len(data.encode()) <= 64 for row in places.rows for _, data in row)  # Telegram's most for a button
    assert press(menu, places, "Koi pond") == "Koi pond: it's on the panel."
    assert did(panel) == [("fish_tank", {"goal": "koi pond"})]
    assert menu.run("Alon", "/fish", "places")[0].text == WHERE_TO


def test_a_place_can_be_said_after_fish_in_any_words(tmp_path):
    import io

    from tars_panel import Panel
    from tars_panel.outputs import Terminal

    from voice_assistant.display import Display

    menu = Menu(house(Display("display", None, tmp_path, Panel(Terminal(io.StringIO())))))
    assert menu.run("Alon", "/fish", "the deep sea")[0].text == "Deep sea: it's on the panel."
    assert "has no place like 'the moon'" in menu.run("Alon", "/fish", "the moon")[0].text


def test_feeding_a_real_display_with_no_tank_on_says_to_turn_it_on(tmp_path):
    import io

    from tars_panel import Panel
    from tars_panel.outputs import Terminal

    from voice_assistant.display import Display

    menu = Menu(house(Display("display", None, tmp_path, Panel(Terminal(io.StringIO())))))
    assert menu.run("Alon", "/fish", "feed")[0].text == NO_FISH


def test_a_home_without_a_panel_has_no_fish():
    menu = Menu(house(Fake("boiler")))
    assert menu.run("Alon", "/fish")[0].text == NO_TANK
    assert "fish" not in [c["command"] for c in menu.commands("Alon")]
    assert "fish" in [c["command"] for c in Menu(house(Fake("display", actions=TANK))).commands("Alon")]


class Easel(Fake):
    """A display: it paints what it's asked, and hands over the picture."""

    actions = ("status", "write", "draw", "off")

    def call(self, action, args, request):
        if action == "draw" and not self.says.startswith("error"):
            request.emit(SentItem(FILE, args["goal"], file_name="p.png", file_bytes=b"png", mime="image/png"))
        return super().call(action, args, request)


def drawing(says):
    bot, easel, brain = FakeBot(), Easel("display", says=says), ScriptedBrain()
    bot.photos = []
    bot.send_photo = lambda chat, data, caption="": bot.photos.append((chat, data, caption))
    return bot, easel, brain, tars(bot, [brain], home=house(easel))


@pytest.mark.parametrize(
    "says, said",
    [
        ("done: the panel shows it, and a picture of it is sent", "It's on the panel."),
        ("sent: a picture of it", "Here it is."),
        ("not confirmed: the panel didn't show it", "Here it is, but the panel didn't show it."),
    ],
)
def test_draw_posts_the_picture_and_is_part_of_the_conversation(says, said):
    bot, easel, brain, t = drawing(says)
    t.handle(message("/draw a fox in the snow"))
    assert bot.photos == [(ALON, b"png", "a fox in the snow")] and bot.said() == [said]
    assert did(easel) == [("draw", {"goal": "a fox in the snow"})] and brain.asked == []
    assert len(brain.remembered) == 1 and "a fox in the snow" in brain.remembered[0]


def test_a_drawing_that_failed_says_why_and_draw_alone_says_how():
    bot, easel, brain, t = drawing("error: this month's spending cap is reached")
    t.handle(message("/draw a fox"))
    t.handle(message("/draw"))
    assert bot.said() == ["Couldn't: this month's spending cap is reached.", DRAW_HOW]
    assert bot.photos == [] and brain.remembered == [] and len(easel.asked) == 1


def test_mic_says_whether_it_listens_and_its_buttons_turn_it_over():
    mic = FakeMic(MIC, on=True)
    menu = Menu(house(mic))
    (card,) = menu.run("Alon", "/mic")
    assert card.text == "I'm listening at home." and labels(card) == [["Mute", "Unmute"]]
    assert press(menu, card, "Mute") == menu.run("Alon", "/mic")[0].text == "I'm muted: not listening at home."
    assert press(menu, card, "Unmute") == "I'm listening at home."
    assert did(mic) == [("off", {}), ("on", {})]


# /status


def report(**changes) -> dict:
    return {
        "processes": [{"label": "The assistant", "running": True}],
        "services": [{"name": "Deepgram", "status": "ok", "detail": "fine"}],
        "backup": None,
        "bodies": [{"room": "Bedroom", "connected": True}],
        "machine": {"hot": False, "disk_low": False, "throttled": None},
        "usage": {"cost": 4.1, "cap": 20.0},
    } | changes


def test_status_is_one_line_when_alls_well_and_the_months_spend():
    menu = Menu(status=report, maintainers=["alon"])
    assert menu.run("Alon", "/status")[0].text == "Everything's running.\n\nSpent this month: $4.10 of $20.00"


def test_status_says_only_whats_wrong():
    broken = report(
        processes=[{"label": "The assistant", "running": False}],
        services=[{"name": "Deepgram", "status": "fail", "detail": "no answer"}],
        bodies=[{"room": "Bedroom", "connected": False}],
        usage=None,
    )
    said = Menu(status=lambda: broken, maintainers=["Alon"]).run("Alon", "/status")[0].text
    assert said.splitlines() == [
        "Not right:",
        "The assistant isn't running.",
        "Deepgram: no answer",
        "Bedroom: TARS's speaker there isn't connected.",
    ]


def test_status_is_only_for_the_maintainers():
    asked = []
    menu = Menu(status=lambda: asked.append(1), maintainers=["Alon"])
    assert menu.run("Stacey", "/status")[0].text == NOT_YOURS and not asked


# Whose menu has what


def test_a_home_sees_the_commands_it_has_something_for_and_a_maintainer_status(store):
    menu = Menu(house(FakeAC("AC"), Fake("boiler"), Easel("display")), Reminders(store), None, report, ["Alon"])
    everything = ["ac", "on", "off", "home", "reminders", "say", "panel", "draw", "volume", "mic", "new", "status"]
    assert [c["command"] for c in menu.commands("Alon")] == everything
    assert [c["command"] for c in menu.commands("Stacey")] == everything[:-1]
    assert [c["command"] for c in Menu().commands("Alon", aloud=False)] == ["new"]


def test_who_is_home_comes_first_in_the_house_at_a_glance():
    who = Fake(WHO)
    assert house(Fake("boiler"), who).glance() == f"{who.display}: off\nBoiler: off"


# What the house answered, for a person


@pytest.mark.parametrize(
    "said, heard",
    [
        ("started: blinds reports opening", "On its way."),
        ("not confirmed: it still says off", "Not confirmed: it still says off."),
        ("error: no answer", "Couldn't: no answer."),
        ("nothing sent: TARS turned the AC off 3 seconds ago", "I only just did that, so I sent nothing."),
        ("already off, its light says so", "Already off, its light says so"),
    ],
)
def test_what_the_house_answered_is_put_for_a_person(said, heard):
    assert outcome(said, "off") == heard


# In the chat


def tap(data, chat_id=ALON, sender=None):
    card = {"message_id": 7, "chat": {"id": chat_id, "type": "private"}}
    return {
        "update_id": 2,
        "callback_query": {"id": "t", "from": {"id": sender or chat_id}, "data": data, "message": card},
    }


def chatting(bot, *devices):
    home, brain = house(*devices), ScriptedBrain()
    return tars(bot, [brain], home=home), brain


def test_a_card_is_posted_and_a_tap_answered_in_plain_words_without_the_model():
    bot, boiler = FakeBot(), Fake("boiler")
    t, brain = chatting(bot, boiler)
    t.handle(message("/on"))
    first = bot.cards[0]
    t.handle(tap(first.rows[0][0][1]))
    assert did(boiler) == [("on", {})] and bot.answered == ["t"] and brain.asked == []
    assert bot.cards == [first] and bot.said()[-1] == "Boiler: it's on."


def test_a_button_can_open_another_card_whose_taps_work_too():
    bot, panel = FakeBot(), Fake("display", actions=TANK, says="done: the fish tank is on the panel (lava, with squid)")
    t, brain = chatting(bot, panel)
    t.handle(message("/fish"))
    t.handle(tap(bot.cards[0].rows[1][0][1]))
    assert bot.cards[1].text == WHERE_TO and did(panel) == []
    t.handle(tap(next(data for row in bot.cards[1].rows for title, data in row if title == "Lava")))
    assert did(panel) == [("fish_tank", {"goal": "lava"})] and bot.said()[-1] == "Lava: it's on the panel."
    assert brain.asked == []


def test_a_tap_telegram_brought_too_late_does_nothing():
    bot, boiler = FakeBot(), Fake("boiler")
    t, _ = chatting(bot, boiler)
    t.handle(message("/on"))
    bot.late_tap = True
    t.handle(tap(bot.cards[0].rows[0][0][1]))
    assert did(boiler) == [] and bot.said()[-1] == LATE_TAP


def test_a_strangers_tap_or_one_from_another_chat_does_nothing():
    bot, boiler = FakeBot(), Fake("boiler")
    t, _ = chatting(bot, boiler)
    t.handle(message("/on"))
    data = bot.cards[0].rows[0][0][1]
    t.handle(tap(data, chat_id=999))
    t.handle(tap(data, chat_id=STACEY, sender=ALON))
    assert did(boiler) == [] and len(bot.cards) == 1


def test_a_command_written_while_tars_was_off_is_not_done():
    bot, boiler = FakeBot(), Fake("boiler")
    t, _ = chatting(bot, boiler)
    t.handle(message("/on boiler", sent_at=time.time() - timedelta(hours=1).total_seconds()))
    assert did(boiler) == []
