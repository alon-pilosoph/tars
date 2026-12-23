"""The house's devices as TARS keeps them (devices.py): taken in from the config once, then added, renamed, taken out
and undone by asking, each on a second message, only for the maintainers, and never what could open a door."""

import json
import time
import types

import pytest
from fastapi.testclient import TestClient

from voice_assistant.config import ConfigError, HomeConfig, load_config
from voice_assistant.devices import Devices, DevicesTool, Keeper, with_devices
from voice_assistant.entrypoints import devices_command
from voice_assistant.events import EventLog
from voice_assistant.home import HomeError, HomeTools, Request
from voice_assistant.hub import LocalHub
from voice_assistant.store import Store
from voice_assistant.webui import create_app

LAMP = {"name": "hall lamp", "entity": "light.hall"}
LOCK = {"name": "front door", "entity": "lock.front_door", "door": "binary_sensor.front_door", "auto_lock": True}
BOILER = {"name": "boiler", "entity": "switch.boiler", "details": ["sensor.boiler_left"]}
PLAYER = {"name": "music", "kind": "spotify", "play_on": "Kitchen", "wake": "tv"}
TV = {"name": "tv", "kind": "androidtv", "address": "192.168.1.60", "label": "TV"}


class FakeHA:
    """Home Assistant as adding a device asks of it."""

    STATES = types.MappingProxyType(
        {
            "light.hall": ("off", {"friendly_name": "Hall"}),
            "light.desk": ("on", {}),
            "sensor.desk_power": ("7", {"unit_of_measurement": "W"}),
            "lock.front_door": ("locked", {}),
            "switch.front_door_latch": ("off", {}),
            "cover.garage": ("closed", {"device_class": "garage"}),
            "cover.blinds": ("closed", {"device_class": "blind"}),
            "binary_sensor.front_door": ("off", {"device_class": "door"}),
            "camera.nursery": ("idle", {}),
            "sensor.nursery": ("unavailable", {"friendly_name": "Nursery"}),
            "sensor.nursery_2": ("21.5", {"friendly_name": "Nursery"}),
            "button.bell": ("unknown", {}),
        }
    )

    def __init__(self):
        self.down = False

    def state(self, entity):
        if self.down or entity not in self.STATES:
            raise HomeError(f"Home Assistant has no {entity}")
        state, attributes = self.STATES[entity]
        return {"entity_id": entity, "state": state, "attributes": attributes}

    def states(self):
        if self.down:
            raise HomeError("Home Assistant doesn't answer")
        return [self.state(e) for e in self.STATES]

    def entity_entries(self):
        return [
            {"entity_id": "lock.front_door", "device_id": "d1"},
            {"entity_id": "switch.front_door_latch", "device_id": "d1"},
            {"entity_id": "light.hall", "device_id": "d2"},
        ]


class House:
    def __init__(self, folder, listed=(), tvs=(), people=("Dana",)):
        self.store = Store(folder)
        self.devices = Devices(self.store)
        self.devices.current(list(listed))
        self.restarts = 0
        self.ha = FakeHA()
        home = HomeConfig(url="http://127.0.0.1:8123", tvs=list(tvs))
        self.keeper = Keeper(self.devices, home, list(people), self.restart)
        self.tool = DevicesTool(self.keeper, self.ha, LocalHub({}, self.ha).look, lambda: {"who's home"})
        self.said = 0

    def restart(self):
        self.restarts += 1
        return "TARS restarts in 8 seconds"

    def ask(self, action, speaker="Dana", heard=None, **args):
        self.said += 1
        request = Request(speaker=speaker, by_chat=True, heard=heard or f"message {self.said}")
        return self.tool.call({"action": action, **args}, request)

    def names(self):
        return [d["name"] for d in self.devices.specs()]


@pytest.fixture
def house(tmp_path):
    return House(tmp_path, [LOCK, BOILER])


def root_with(tmp_path, text):
    (tmp_path / "config.toml").write_text("")
    (tmp_path / "config.local.toml").write_text('[home]\nurl = "http://127.0.0.1:8123"\n' + text)
    return load_config(tmp_path / "config.toml")


ENTRY = '[[home.devices]]\nname = "hall lamp"\nentity = "light.hall"\n'
BLINDS = '[[home.devices]]\nname = "blinds"\nentity = "cover.blinds"\n'


def test_the_configs_devices_are_taken_in_once_and_the_database_is_the_house_from_then_on(tmp_path):
    cfg, notes = with_devices(root_with(tmp_path, ENTRY), tmp_path)
    assert cfg.home.devices == [LAMP] and notes == []
    Devices(Store(tmp_path / cfg.learning.folder)).rename("hall lamp", "lamp", "Dana")
    cfg, notes = with_devices(load_config(tmp_path / "config.toml"), tmp_path)
    assert [d["name"] for d in cfg.home.devices] == ["lamp"]  # not taken in a second time
    assert len(notes) == 1 and "hall lamp" in notes[0] and "--devices-import" in notes[0]


def test_a_house_with_no_devices_and_no_database_gets_none_made(tmp_path):
    cfg, notes = with_devices(root_with(tmp_path, ""), tmp_path)
    assert cfg.home.devices == [] and notes == [] and not (tmp_path / cfg.learning.folder).exists()


def test_a_device_this_machine_can_no_longer_use_is_left_out_and_said_so(tmp_path):
    cfg = root_with(tmp_path, ENTRY)
    folder = tmp_path / cfg.learning.folder
    Devices(Store(folder)).current([LAMP, {"name": "ac", "kind": "gone.ac"}])
    cfg, notes = with_devices(cfg, tmp_path)
    assert cfg.home.devices == [LAMP]
    assert len(notes) == 1 and notes[0].startswith("the ac is left out")


def test_import_adds_whats_new_and_changes_whats_there_by_hand(tmp_path, capsys):
    cfg = root_with(tmp_path, ENTRY)
    with_devices(cfg, tmp_path)
    cfg = root_with(
        tmp_path, ENTRY + 'label = "The Lamp"\n[[home.devices]]\nname = "blinds"\nentity = "cover.blinds"\n'
    )
    devices_command(cfg, tmp_path, take_in=True)
    said = capsys.readouterr().out
    assert "hall lamp: changed" in said and "blinds: added" in said and "Restart TARS" in said
    cfg, notes = with_devices(cfg, tmp_path)
    assert [d["name"] for d in cfg.home.devices] == ["hall lamp", "blinds"] and notes == []
    devices_command(cfg, tmp_path, remove="Blinds")
    assert "blinds: taken out" in capsys.readouterr().out
    with pytest.raises(ConfigError):
        devices_command(cfg, tmp_path, remove="blinds")


def test_a_device_is_added_on_a_second_message_told_first_how_it_is_now(house):
    asked = house.ask("add", name="hall lamp", entity="light.hall")
    assert asked.startswith("not yet") and "off" in asked and "on, off" in asked
    assert house.names() == ["front door", "boiler"] and house.restarts == 0
    assert house.ask("add", name="hall lamp", entity="light.hall").startswith("done: added hall lamp, light; TARS")
    assert house.devices.get("Hall Lamp") == LAMP and house.restarts == 1


def test_the_yes_may_change_its_name(house):
    details = ["sensor.desk_power", "light.desk"]  # the model may list the device itself
    house.ask("add", name="desk", entity="light.desk", details=details)
    assert house.ask("add", name="desk lamp", entity="light.desk", details=details).startswith("done")
    assert house.devices.get("desk lamp")["details"] == ["sensor.desk_power"]


def test_one_out_of_reach_is_told_of_its_twin_that_answers_once(house):
    said = house.ask("add", name="nursery", entity="sensor.nursery")
    assert said.startswith("not added") and "sensor.nursery_2 (21.5)" in said
    assert house.ask("add", name="nursery", entity="sensor.nursery").startswith("not yet")  # it's what they mean
    assert house.ask("add", name="nursery", entity="sensor.nursery_2").startswith("not yet")


def test_a_change_is_known_for_a_while_after_the_restart_so_undo_that_means_it(house):
    assert house.tool.note() == ""
    for _ in range(2):
        house.ask("rename", name="boiler", new_name="water heater")
    restarted = DevicesTool(house.keeper, house.ha)
    assert "the boiler was renamed water heater" in restarted.note()
    later = DevicesTool(house.keeper, house.ha, clock=lambda: time.time() + 3600)
    assert later.note() == ""
    tools = HomeTools(HomeConfig(), {})
    tools.keep(restarted)
    assert "Undo that" in tools.note()


def test_a_camera_is_added_as_one(house):
    for _ in range(2):
        said = house.ask("add", name="nursery", entity="camera.nursery")
    assert said.startswith("done")
    assert house.devices.get("nursery") == {"name": "nursery", "kind": "camera", "entity": "camera.nursery"}


@pytest.mark.parametrize("entity", ["lock.front_door", "switch.front_door_latch", "cover.garage"])
def test_what_could_open_a_door_is_never_added_by_asking(tmp_path, entity):
    house = House(tmp_path, [BOILER])
    for _ in range(2):
        assert "can open a door" in house.ask("add", name="side way", entity=entity)
    assert "side way" not in house.names()


def test_what_reads_a_door_or_covers_a_window_may_be_added(house):
    assert house.ask("add", name="door sensor", entity="binary_sensor.front_door").startswith("not yet")
    assert house.ask("add", name="blinds", entity="cover.blinds").startswith("not yet")


def test_a_door_cant_be_told_from_a_light_while_home_assistant_is_down(house):
    house.ha.down = True
    assert house.ask("add", name="hall lamp", entity="light.hall").startswith("error")
    assert house.restarts == 0


@pytest.mark.parametrize(
    ("name", "entity", "why"),
    [
        ("boiler", "light.hall", "already a device"),
        ("who's home", "light.hall", "already a who's home"),
        ("everything", "light.hall", "every device at once"),
        ("a: b", "light.hall", "plain words"),
        ("second boiler", "switch.boiler", "it's the boiler"),
        ("bell", "button.bell", "home tool works"),
        ("ghost", "light.ghost", "has no light.ghost"),
    ],
)
def test_what_cant_be_added_says_why(house, name, entity, why):
    said = house.ask("add", name=name, entity=entity)
    assert why in said
    assert not said.startswith(("not yet", "done")) and house.names() == ["front door", "boiler"]


def test_only_a_maintainer_changes_them_and_only_who_asked_confirms(house, tmp_path):
    assert house.ask("remove", speaker="Noa", name="boiler").startswith("refused")
    assert house.ask("remove", speaker=None, name="boiler").startswith("refused")
    assert "boiler" in house.ask("list", speaker=None)  # looking is for anyone
    two = House(tmp_path / "two", [BOILER], people=("Dana", "Noa"))
    assert two.ask("remove", speaker="Dana", name="boiler").startswith("not yet")
    assert two.ask("remove", speaker="Noa", name="boiler").startswith("not yet")
    nobody = House(tmp_path / "nobody", [BOILER], people=())
    assert "maintainers is empty" in nobody.ask("remove", name="boiler")


def test_the_same_message_never_confirms_itself(house):
    for _ in range(3):
        assert house.ask("remove", heard="take the boiler out", name="boiler").startswith("not yet")


@pytest.mark.parametrize(
    "held", [{"read_the_web": True}, {"by_door": "front door"}, {"may_act": lambda timeout: False}]
)
def test_no_change_in_a_reply_off_the_web_a_doors_turn_or_a_draft_thrown_away(house, held):
    for heard in ("take it out", "yes"):
        said = house.tool.call({"action": "remove", "name": "boiler"}, Request(speaker="Dana", heard=heard, **held))
        assert said.startswith(("refused", "error"))
    assert "boiler" in house.names()


def test_a_rename_takes_the_skills_that_run_on_it_along(house):
    house.store.write(
        "INSERT INTO skills (owner, name, instructions, trigger, created, updated, updated_by) "
        "VALUES ('household', 'hot water', 'say it is on', ?, 0, 0, 'Dana')",
        (json.dumps({"event": "device", "device": "boiler", "says": "on"}),),
    )
    assert "hot water" in house.ask("rename", name="boiler", new_name="water heater")
    assert house.ask("rename", name="boiler", new_name="water heater").startswith("done")
    assert house.names() == ["front door", "water heater"]  # in its place
    trigger = json.loads(house.store.row("SELECT trigger FROM skills")["trigger"])
    assert trigger["device"] == "water heater"
    house.ask("undo")
    assert house.ask("undo").startswith("done")
    assert house.names() == ["front door", "boiler"]
    assert json.loads(house.store.row("SELECT trigger FROM skills")["trigger"])["device"] == "boiler"


def test_a_lock_a_plugins_device_and_one_others_go_by_arent_renamed(tmp_path):
    house = House(tmp_path, [LOCK, TV, PLAYER, {"name": "ac", "kind": "my_house.ac"}])
    assert "is a lock" in house.ask("rename", name="front door", new_name="main door")
    assert "is a lock" in house.ask("remove", name="front door")
    assert "plugin's" in house.ask("rename", name="ac", new_name="air")
    assert "the music" in house.ask("rename", name="tv", new_name="telly")
    assert "the music" in house.ask("remove", name="tv")  # said first, and still theirs to do
    assert House(tmp_path / "b", [TV], tvs=["TV"]).ask("rename", name="tv", new_name="telly").startswith("refused")


def test_a_rename_drops_the_label_the_old_name_had(tmp_path):
    house = House(tmp_path, [TV])
    for _ in range(2):
        house.ask("rename", name="tv", new_name="telly")
    assert house.devices.get("telly") == {k: v for k, v in TV.items() if k != "label"} | {"name": "telly"}


def test_undo_puts_back_the_last_change_and_never_one_made_by_hand(house):
    assert "made by hand" in house.ask("undo")  # only the config's, taken in
    for _ in range(2):
        house.ask("remove", name="boiler")
    assert "put back the boiler" in house.ask("undo")
    assert house.ask("undo").startswith("done") and house.devices.get("boiler") == BOILER
    for _ in range(2):
        house.ask("add", name="hall lamp", entity="light.hall")
    for _ in range(2):
        house.ask("undo")
    assert "hall lamp" not in house.names()
    house.devices.remove("front door", None)  # on the machine
    assert "made by hand" in house.ask("undo")


def test_an_undo_confirmed_after_something_else_changed_isnt_made(house):
    for _ in range(2):
        house.ask("remove", name="boiler")
    house.ask("undo")
    house.devices.add(LAMP, "Dana")
    assert house.ask("undo").startswith("not yet")  # it's another change now: asked again


def test_the_house_offers_the_tool_only_once_its_kept(house):
    tools = HomeTools(HomeConfig(), {})
    assert "devices" not in tools.names
    tools.keep(house.tool)
    assert "devices" in tools.names and "devices tool" in tools.rules()
    tool = next(t for t in tools.toolset().tools if t.name == "devices")
    assert set(tool.spec["parameters"]["required"]) == set(tool.spec["parameters"]["properties"])


# The Devices page.


def page(tmp_path, accounts=None, **house):
    log = EventLog(tmp_path)
    h = House(tmp_path, **house)
    return h, TestClient(create_app(log, devices=h.keeper, accounts=accounts), base_url="http://127.0.0.1")


def test_the_page_lists_renames_and_takes_out(tmp_path):
    h, client = page(tmp_path, listed=[LOCK, BOILER, TV, PLAYER])
    info = client.get("/api/devices").json()
    assert info["can_change"]
    rows = {d["name"]: d for d in info["devices"]}
    assert rows["front door"]["by_hand"] and not rows["front door"]["renames"]
    assert rows["boiler"]["what"] == "switch" and rows["boiler"]["renames"]
    assert not rows["tv"]["renames"]  # the music goes by its name
    assert client.post("/api/devices/rename", json={"name": "boiler", "new_name": "water heater"}).status_code == 200
    assert client.post("/api/devices/remove", json={"name": "water heater"}).status_code == 200
    assert h.names() == ["front door", "tv", "music"] and h.restarts == 2
    for path, body in (
        ("remove", {"name": "front door"}),
        ("remove", {"name": "nothing"}),
        ("rename", {"name": "music", "new_name": "a/b"}),
    ):
        assert client.post(f"/api/devices/{path}", json=body).status_code == 409
    assert h.restarts == 2


def test_with_sign_in_only_a_maintainer_changes_them_there(tmp_path):
    from voice_assistant.signin import COOKIE, Accounts

    accounts = Accounts(Store(tmp_path))
    h, client = page(tmp_path, accounts=accounts, listed=[BOILER])
    for person, may in (("noa", False), ("dana", True)):
        client.cookies.set(COOKIE, accounts.start_session(person))
        assert client.get("/api/devices").json()["can_change"] is may
        assert client.post("/api/devices/remove", json={"name": "boiler"}).status_code == (200 if may else 403)
        client.cookies.clear()
    assert h.names() == []


def test_without_a_house_the_page_is_empty(tmp_path):
    client = TestClient(create_app(EventLog(tmp_path)), base_url="http://127.0.0.1")
    assert client.get("/api/devices").json() == {"devices": [], "can_change": False}
    assert client.post("/api/devices/remove", json={"name": "boiler"}).status_code == 404


def test_the_house_as_its_made_offers_the_tool_to_a_home_with_maintainers(tmp_path):
    from voice_assistant.wiring import make_home

    cfg = root_with(tmp_path, '[household]\nmaintainers = ["Dana"]\n')
    (tmp_path / ".env").write_text("HOME_ASSISTANT_TOKEN=a\n")
    tools = make_home(cfg, tmp_path, store=Store(tmp_path / "db"))
    assert "devices" in tools.names
    assert "devices" not in make_home(cfg, tmp_path).names  # nowhere to keep them
    cfg.household.maintainers.clear()
    assert "devices" not in make_home(cfg, tmp_path, store=Store(tmp_path / "db")).names
