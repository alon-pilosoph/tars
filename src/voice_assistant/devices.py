"""The house's devices, kept in the event database and changed by talking to TARS: "I got a lamp for the hall, call it
the hall lamp", "call the boiler the water heater", "take the old fan out". The brain's `devices` tool and the web UI's
Devices page come here.

Each is what a [[home.devices]] entry is (docs/home.md#the-devices). They used to be read from config.local.toml; the
first time TARS starts with none kept, it takes in the ones listed there (Devices.current), and from then on the
database's are the house's. `voice-assistant --devices-import` takes in what's been added or changed in the file since.

Kept in code:
- Only TARS's maintainers ([household] maintainers) may change them; with none, nobody may. No change is made in a
  reply that read the web or in a turn a door's lock set off, and each waits for the turn to be over
  (toolbox.held_back).
- Each change takes two turns: the first says what it would do, and only a later message from the same person does it.
- What could open a door isn't added here, whoever asks: a lock, anything on a lock's device, a garage door or a gate
  (ha_tool.Doors). A lock isn't renamed or taken out here either, as its auto-lock would go with it. Those are done by
  hand, on the machine.
- Every change is logged with what it was before, so the last one can be undone.
"""

import dataclasses
import json
import re
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from . import toolbox
from .config import (
    CAMERA,
    DISPLAY,
    EVERYTHING,
    HOME_DOMAINS,
    HOME_SENSORS,
    SPOTIFY,
    Config,
    HomeConfig,
    device_problems,
)
from .events import person_key
from .ha_setup import SecondTurn
from .ha_tool import Doors
from .home import HomeError, Request
from .store import DB_FILE, Store

LIST, ADD, RENAME, REMOVE, UNDO = "list", "add", "rename", "remove", "undo"
ACTIONS = (LIST, ADD, RENAME, REMOVE, UNDO)
IMPORTED, ADDED, RENAMED, REMOVED, UNDID = "imported", "added", "renamed", "removed", "undid"
DOOR_COVERS = ("garage", "door", "gate")  # the device classes of cover that let someone in
NAME = re.compile(r"\w[\w '’&-]{0,39}")  # it's said aloud, and listed in the instructions: a few plain words
GONE = ("unavailable", "unknown")  # an entity's state when Home Assistant can't reach it
LATELY_S = 1800.0  # how long after a change TARS, restarted since, still knows what "undo that" is about
BY_HAND = "that's done by hand, on the machine TARS runs on (docs/home.md#by-hand)"

RULES = (
    "The devices the home tool works are yours to keep, with the devices tool: list them, add one, rename one, take "
    "one out, or undo the last change. When someone got something new: get it into Home Assistant first (the "
    "home_assistant tool's discovered and setup), find its entity there, then offer to add it here under a short name "
    "people would say, so it can be asked for by name and used in skills.\n"
    "For every change, call the tool as soon as you know what they want, without asking them to confirm first: it "
    "changes nothing the first time, and answers with what to tell them and ask. When they say yes, in a new message, "
    'call it again, with whatever they changed as they said it ("yes, call it the desk lamp": that name). '
    "Who may change the devices is the tool's to say, from who's asking this time: call "
    "it even if someone was refused before. Once it's done, say you'll be back in a moment and what they can then ask "
    "for, to try it."
)
CAN = "add, rename or take out the devices you work in the house, with the devices tool"
NEEDS = "adding a new device to the house, renaming one or taking one out"

TOOL = {
    "type": "function",
    "name": "devices",
    "description": "The list of devices TARS works by name: see it, add one that's in Home Assistant, rename one, take "
    "one out, or undo the last change.",
    "strict": True,
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["action", "name", "entity", "details", "new_name"],
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "name": {
                "type": ["string", "null"],
                "description": "add: what they'll call it, short, as \"hall lamp\"; rename, remove: the device's name "
                "now; null otherwise.",
            },
            "entity": {
                "type": ["string", "null"],
                "description": "add: its Home Assistant entity id, as light.hall; null otherwise.",
            },
            "details": {
                "type": ["array", "null"],
                "items": {"type": "string"},
                "description": "add: sensors to read out with it (entity ids), as its battery; null: none.",
            },
            "new_name": {"type": ["string", "null"], "description": "rename: the new name; null otherwise."},
        },
    },
}


class DevicesError(ValueError):
    """Said back to whoever asked: why the change can't be made."""


def by_hand(spec: dict) -> bool:
    """Whether a device is only changed by hand: a lock, with its door sensor and auto-lock."""
    return str(spec.get("entity", "")).startswith("lock.")


def key(name: str) -> str:
    return " ".join(str(name).split()).lower()


class Devices:
    """The devices, as the event database keeps them."""

    def __init__(self, store: Store, clock: Callable[[], float] = time.time):
        self.store, self._clock = store, clock

    def specs(self) -> list[dict]:
        """Each device as [[home.devices]] would list it, in the order they were added."""
        return [json.loads(r["spec"]) for r in self.store.rows("SELECT spec FROM devices ORDER BY id")]

    def rows(self) -> list[dict]:
        return [r | {"spec": json.loads(r["spec"])} for r in self.store.rows("SELECT * FROM devices ORDER BY id")]

    def get(self, name: str) -> dict | None:
        row = self.store.row("SELECT spec FROM devices WHERE name=?", (key(name),))
        return json.loads(row["spec"]) if row else None

    def current(self, listed: list[dict]) -> list[dict]:
        """The devices there are. The first time, with none ever kept, `listed` (config.toml's) are taken in. TARS's
        processes start together, so the look and the taking in are one transaction."""
        with self.store.transaction() as db:
            if listed and not db.execute("SELECT 1 FROM devices_log LIMIT 1").fetchone():
                for spec in listed:
                    self._put(db, spec, None, IMPORTED)
        return self.specs()

    def take_in(self, listed: list[dict]) -> list[str]:
        """--devices-import: each of `listed` added, or put in place of the one with its name; a line for each."""
        said = []
        with self.store.transaction() as db:
            for spec in listed:
                before = _in(db, spec["name"])
                if before == spec:
                    said.append(f"{spec['name']}: as it was")
                    continue
                self._put(db, spec, None, IMPORTED, before)
                said.append(f"{spec['name']}: {'changed' if before else 'added'}")
        return said

    def add(self, spec: dict, person: str | None) -> None:
        try:
            with self.store.transaction() as db:
                self._put(db, spec, person, ADDED)
        except sqlite3.IntegrityError:
            raise DevicesError(f"there's already a device called {spec['name']}") from None

    def rename(self, name: str, new: str, person: str | None) -> None:
        with self.store.transaction() as db:
            before = _in(db, name)
            if before is None:
                raise DevicesError(f"there's no device called {name}")
            # A label is how the old name was written for people.
            after = {k: v for k, v in before.items() if k != "label"} | {"name": new}
            try:
                self._replace(db, before, after)
            except sqlite3.IntegrityError:
                raise DevicesError(f"there's already a device called {new}") from None
            self._log(db, person, RENAMED, before, after)

    def remove(self, name: str, person: str | None) -> dict:
        with self.store.transaction() as db:
            before = _in(db, name)
            if before is None:
                raise DevicesError(f"there's no device called {name}")
            db.execute("DELETE FROM devices WHERE name=?", (key(name),))
            self._log(db, person, REMOVED, before, None)
        return before

    def last(self) -> dict | None:
        """The last change, with what it was before and after; None with none, or one only undone by hand: what the
        config listed, or a lock."""
        row = self.store.row("SELECT * FROM devices_log ORDER BY id DESC LIMIT 1")
        if row is None or row["what"] == IMPORTED:
            return None
        change = row | {k: json.loads(row[k]) if row[k] else None for k in ("before", "after")}
        return None if any(by_hand(change[k]) for k in ("before", "after") if change[k]) else change

    def undo(self, change: int, person: str | None) -> None:
        """The change with this id put back as it was before, if it's still the last."""
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM devices_log ORDER BY id DESC LIMIT 1").fetchone()
            if row is None or row["id"] != change:
                raise DevicesError("something else changed since: look at the devices again")
            before, after = (json.loads(row[k]) if row[k] else None for k in ("before", "after"))
            if after is None:
                self._insert(db, before, person)
            elif before is None:
                db.execute("DELETE FROM devices WHERE name=?", (key(after["name"]),))
            else:
                self._replace(db, after, before)
            self._log(db, person, UNDID, after, before)

    def used_by(self, name: str) -> list[str]:
        """The skills that run on this device, or whose instructions name it."""
        word = re.compile(rf"\b{re.escape(key(name))}\b", re.IGNORECASE)
        return [
            r["name"]
            for r in self.store.rows("SELECT name, instructions, trigger FROM skills ORDER BY id")
            if (r["trigger"] and json.loads(r["trigger"]).get("device") == key(name)) or word.search(r["instructions"])
        ]

    def _put(self, db, spec: dict, person: str | None, what: str, before: dict | None = None) -> None:
        if before is None:
            self._insert(db, spec, person)
        else:
            self._replace(db, before, spec)
        self._log(db, person, what, before, spec)

    def _insert(self, db, spec: dict, person: str | None) -> None:
        db.execute(
            "INSERT INTO devices (name, spec, added, person) VALUES (?, ?, ?, ?)",
            (key(spec["name"]), json.dumps(spec, ensure_ascii=False), self._clock(), person),
        )

    def _replace(self, db, before: dict, after: dict) -> None:
        """One device made another, in its place, and the skills that run on it told its name."""
        old, new = key(before["name"]), key(after["name"])
        db.execute("UPDATE devices SET name=?, spec=? WHERE name=?", (new, json.dumps(after, ensure_ascii=False), old))
        if old == new:
            return
        for r in db.execute("SELECT id, trigger FROM skills WHERE trigger IS NOT NULL").fetchall():
            trigger = json.loads(r["trigger"])
            if trigger.get("device") == old:
                db.execute("UPDATE skills SET trigger=? WHERE id=?", (json.dumps(trigger | {"device": new}), r["id"]))

    def _log(self, db, person: str | None, what: str, before: dict | None, after: dict | None) -> None:
        said = (json.dumps(d, ensure_ascii=False) if d else None for d in (before, after))
        db.execute(
            "INSERT INTO devices_log (at, person, what, before, after) VALUES (?, ?, ?, ?, ?)",
            (self._clock(), person, what, *said),
        )


def _in(db, name: str) -> dict | None:
    row = db.execute("SELECT spec FROM devices WHERE name=?", (key(name),)).fetchone()
    return json.loads(row["spec"]) if row else None


def with_devices(cfg: Config, root: Path) -> tuple[Config, list[str]]:
    """`cfg` with the house's devices as TARS keeps them, and a line for each thing about them someone should see to:
    one that can't be used as this machine is set up now (its plugin is gone), which is left out, and one in the
    config that isn't TARS's."""
    folder = root / cfg.learning.folder
    if not cfg.home.devices and not (folder / DB_FILE).exists():
        return cfg, []
    listed = cfg.home.devices
    kept = Devices(Store(folder)).current(listed)
    notes, good = [], []
    for spec in kept:
        if problems := device_problems(cfg.home, [spec]):
            notes.append(f"the {spec.get('name')} is left out: {'; '.join(problems)}")
        else:
            good.append(spec)
    names = {key(s["name"]): s for s in kept}
    for spec in listed:
        if names.get(key(spec["name"])) != spec:
            notes.append(
                f"config.local.toml has a {spec['name']} that isn't as TARS keeps it, and isn't used: voice-assistant "
                "--devices-import takes in what the file says, or delete it from the file"
            )
    return dataclasses.replace(cfg, home=dataclasses.replace(cfg.home, devices=good)), notes


class Keeper:
    """Changes to the devices, checked and applied, for the tool and the web page alike. `home`: [home], as it is.
    `restart()`: has TARS start using them (settings.restart_soon), answering what to say of it. `people`:
    [household] maintainers."""

    def __init__(self, devices: Devices, home: HomeConfig, people: list[str], restart: Callable[[], str]):
        self.devices, self._home, self._restart = devices, home, restart
        self._people = {person_key(p) for p in people if p.strip()}

    def refused(self, person: str | None) -> str:
        """Why `person` may not change the devices; "" if they may."""
        if not self._people:
            return "nobody may change the devices through TARS ([household] maintainers is empty)"
        if not person or person_key(person) not in self._people:
            return "changing the devices is only for TARS's maintainers"
        return ""

    def named(self, name: str) -> dict:
        found = self.devices.get(name)
        if found is None:
            there = ", ".join(s["name"] for s in self.devices.specs()) or "none"
            raise DevicesError(f"there's no device called {name!r}; there are: {there}")
        return found

    def new_name(self, name: str, besides: str = "") -> str:
        """`name`, tidied, if a device may be called that; `besides`: the one being renamed."""
        name = " ".join(str(name).split())
        if not NAME.fullmatch(name):
            raise DevicesError("a name is a few plain words, up to 40 letters")
        if key(name) == EVERYTHING:
            raise DevicesError(f"{EVERYTHING!r} means every device at once")
        if key(name) != key(besides) and self.devices.get(name) is not None:
            raise DevicesError(f"there's already a device called {name}")
        return name

    def may_change(self, spec: dict) -> None:
        if by_hand(spec):
            raise DevicesError(f"the {spec['name']} is a lock, and a lock isn't changed from here: {BY_HAND}")

    def leaning(self, name: str) -> list[str]:
        """What goes by this device's name besides the skills: [home] tvs, and other devices' settings."""
        found = ["[home] tvs in config.local.toml"] * (key(name) in {key(t) for t in self._home.tvs})
        for spec in self.devices.specs():
            if key(spec["name"]) != key(name) and any(
                isinstance(v, str) and key(v) == key(name)
                for k, v in spec.items()
                if k not in ("name", "label", "kind")
            ):
                found.append(f"the {spec['name']}")
        return found

    def check_rename(self, name: str, new: str) -> tuple[dict, str]:
        """The device and its new name, if it can have it."""
        spec = self.named(name)
        self.may_change(spec)
        if "." in str(spec.get("kind", "")):
            raise DevicesError(
                f"the {spec['name']} is a plugin's, which may keep what it learned under that name: {BY_HAND}"
            )
        if leaning := self.leaning(name):
            raise DevicesError(f"{' and '.join(leaning)} go by the name {spec['name']}: {BY_HAND}")
        new = self.new_name(new, besides=name)
        if new == spec["name"]:
            raise DevicesError(f"it's already called {new}")
        return spec, new

    def rename(self, name: str, new: str, person: str | None) -> str:
        spec, new = self.check_rename(name, new)
        self.devices.rename(name, new, person)
        print(f"(devices: the {spec['name']} is now the {new}, for {person or 'someone'})")
        return self._restart()

    def remove(self, name: str, person: str | None) -> str:
        spec = self.named(name)
        self.may_change(spec)
        self.devices.remove(name, person)
        print(f"(devices: the {spec['name']} was taken out, for {person or 'someone'})")
        return self._restart()

    def add(self, spec: dict, person: str | None) -> str:
        if problems := device_problems(self._home, [spec]):
            raise DevicesError("; ".join(problems))
        self.devices.add(spec, person)
        print(f"(devices: the {spec['name']} was added, {spec['entity']}, for {person or 'someone'})")
        return self._restart()

    def undo(self, change: int, person: str | None) -> str:
        self.devices.undo(change, person)
        print(f"(devices: change {change} was undone, for {person or 'someone'})")
        return self._restart()

    def page(self, person: str | None, signed_in: bool) -> dict:
        """The Devices page. `signed_in`: the web UI has sign-in, so only a maintainer may change them there; without,
        whoever reaches the page may, as with everything else on it."""
        rows = [
            {
                "id": r["id"],
                "name": r["spec"]["name"],
                "label": r["spec"].get("label"),
                "what": what_it_is(r["spec"]),
                "entity": r["spec"].get("entity"),
                "added": r["added"],
                "person": r["person"],
                "by_hand": by_hand(r["spec"]),
                "renames": not by_hand(r["spec"])
                and "." not in str(r["spec"].get("kind", ""))
                and not self.leaning(r["spec"]["name"]),
                "skills": self.devices.used_by(r["spec"]["name"]),
            }
            for r in self.devices.rows()
        ]
        return {"devices": rows, "can_change": not signed_in or not self.refused(person)}


KINDS = {
    "input_boolean": "switch",
    "climate": "AC or heating",
    "media_player": "player",
    "binary_sensor": "sensor",
    "device_tracker": "whereabouts",
}


def what_it_is(spec: dict) -> str:
    """A device's kind, for a person: "light", "AC or heating"."""
    kind = str(spec.get("kind") or "")
    if kind == DISPLAY:
        return "LED panel"
    if kind == SPOTIFY:
        return "Spotify"
    if kind == CAMERA:
        return "camera"
    if "." in kind:
        return f"{kind.partition('.')[2]}, from the {kind.partition('.')[0]} plugin"
    if kind:
        return "TV box"
    domain = str(spec.get("entity", "")).partition(".")[0]
    return KINDS.get(domain, domain)


class DevicesTool:
    """The brain's `devices` tool. `hass`: Home Assistant, for what's added; None without. `look(entry)`: how
    one is and what it could do (hub.LocalHub.look). `taken()`: the names the
    house has already, TARS's own (who's home, its speaker) included."""

    tool, rules, can, needs = TOOL, RULES, CAN, NEEDS

    def __init__(
        self,
        keeper: Keeper,
        hass=None,
        look: Callable[[dict], tuple[str, tuple[str, ...]]] | None = None,
        taken: Callable[[], set[str]] = set,
        clock: Callable[[], float] = time.time,
    ):
        self._keeper, self._hass, self._look, self._taken = keeper, hass, look, taken
        self._second_turn, self._clock = SecondTurn(clock), clock
        self._told_dead: set[str] = set()  # entities out of reach that TARS was told have a twin that answers

    def note(self) -> str:
        """The last change, for a while: TARS restarted to use it, so the conversation it was made in may be gone."""
        last = self._keeper.devices.last()
        if last is None or not 0 <= self._clock() - last["at"] < LATELY_S:
            return ""
        minutes = max(1, round((self._clock() - last["at"]) / 60))
        return (
            f'You changed your devices {minutes} min ago, then restarted: {_change(last)}. "Undo that", with nothing '
            "else it could mean, is about this: the devices tool's undo."
        )

    def toolset(self) -> toolbox.Toolset:
        return toolbox.one_tool(self, toolbox.ITS_OWN, "error: it failed ({e!r}); nothing is known to have changed")

    def call(self, args, request: Request) -> str:
        args = args if isinstance(args, dict) else {}
        action, name = args.get("action"), str(args.get("name") or "").strip()
        if action == LIST:
            return self.listing()
        if action not in ACTIONS:
            return f"error: action is one of {', '.join(ACTIONS)}"
        if refused := self._keeper.refused(request.speaker):
            return f"refused: {refused}"
        if held := toolbox.held_back(request):
            return held
        try:
            if action == ADD:
                return self.add(name, str(args.get("entity") or "").strip().lower(), args.get("details"), request)
            if action == RENAME:
                return self.rename(name, str(args.get("new_name") or ""), request)
            if action == REMOVE:
                return self.remove(name, request)
            return self.undo(request)
        except DevicesError as e:
            return f"refused: {e}"
        except HomeError as e:
            return f"error: {e}; nothing changed"

    def listing(self) -> str:
        lines = []
        for spec in self._keeper.devices.specs():
            entity = f" ({spec['entity']})" if spec.get("entity") else ""
            lines.append(f"{spec['name']}: {what_it_is(spec)}{entity}")
        return "\n".join(lines) or "no devices yet"

    def add(self, name: str, entity: str, details, request: Request) -> str:
        if not name or not entity:
            return "error: add needs name, what they'll call it, and entity, its id in Home Assistant"
        name = self._keeper.new_name(name)
        if key(name) in self._taken():
            raise DevicesError(f"there's already a {name} in the house")
        spec = self._spec(name, entity, details)
        now, could = self._look(spec)
        if twin := self._twin(entity):
            return (
                f"not added: {entity} doesn't answer ({now}), but {twin} has the same name and does: use that one, "
                "unless they mean the one that doesn't"
            )
        if not self._second_turn.confirms(ADD, entity, request):
            return (
                f"not yet: this would add {name}, a {what_it_is(spec)} (now: {now}); it could: {', '.join(could)}. "
                "Tell them, and add it only when they say yes, in a new message"
            )
        return f"done: added {name}, {what_it_is(spec)}; {self._keeper.add(spec, request.speaker)}"

    def _spec(self, name: str, entity: str, details) -> dict:
        """The device's entry, if it may be added from here."""
        domain = entity.partition(".")[0]
        if domain not in (*HOME_DOMAINS, *HOME_SENSORS, CAMERA):
            raise DevicesError(
                f"the home tool works {', '.join((*HOME_DOMAINS, *HOME_SENSORS, CAMERA))}; not {domain or 'that'}: the "
                "home_assistant tool can still work it"
            )
        if self._hass is None:
            raise DevicesError("a device is added from Home Assistant, which isn't set up here")
        for other in self._keeper.devices.specs():
            if other.get("entity") == entity:
                raise DevicesError(f"{entity} is there already: it's the {other['name']}")
        # Reading lets nobody in; working it might.
        if domain == "lock" or (domain in HOME_DOMAINS and entity in Doors(self._hass, DOOR_COVERS).entities()):
            raise DevicesError(f"{entity} can open a door, and that's never added from a conversation: {BY_HAND}")
        if domain == CAMERA:
            return {"name": name, "kind": CAMERA, "entity": entity}
        spec = {"name": name, "entity": entity}
        others = [str(d).strip().lower() for d in details or []]
        if others := [d for d in dict.fromkeys(others) if d and d != entity]:  # itself among them would be said twice
            spec["details"] = others
        if problems := device_problems(self._keeper._home, [spec]):
            raise DevicesError("; ".join(problems))
        return spec

    def _twin(self, entity: str) -> str:
        """With `entity` out of reach, another of its kind with its name that answers (an integration added twice
        leaves the old one behind, dead), and how it is; "" for none. Said once: asked for again, it's what they
        mean."""
        states = {s.get("entity_id"): s for s in self._hass.states()}
        this = states.get(entity)
        if this is None or this.get("state") not in GONE or entity in self._told_dead:
            return ""
        name, domain = _friendly(this), entity.partition(".")[0]
        for other, state in states.items():
            alike = name and other != entity and _friendly(state) == name and other.partition(".")[0] == domain
            if alike and state.get("state") not in GONE:
                self._told_dead.add(entity)
                return f"{other} ({state.get('state')})"
        return ""

    def rename(self, name: str, new: str, request: Request) -> str:
        spec, new = self._keeper.check_rename(name, new)
        if key(new) != key(name) and key(new) in self._taken():
            raise DevicesError(f"there's already a {new} in the house")
        if not self._second_turn.confirms(RENAME, key(name), request):
            skills = self._keeper.devices.used_by(name)
            also = (
                f" These skills use it, and their words may need its new name: {', '.join(skills)}." if skills else ""
            )
            return (
                f"not yet: this would call the {spec['name']} {new}.{also} Tell them, and do it only when they say "
                "yes, in a new message"
            )
        return f"done: the {spec['name']} is now {new}; {self._keeper.rename(name, new, request.speaker)}"

    def remove(self, name: str, request: Request) -> str:
        spec = self._keeper.named(name)
        self._keeper.may_change(spec)
        if not self._second_turn.confirms(REMOVE, key(name), request):
            leaning = [*self._keeper.leaning(name), *(f"the skill {s}" for s in self._keeper.devices.used_by(name))]
            breaks = f" These use it, and would stop working with it: {', '.join(leaning)}." if leaning else ""
            return (
                f"not yet: this would take the {spec['name']} out of what TARS works; it stays in Home Assistant, if "
                f"it's there.{breaks} It can be undone. Tell them, and do it only when they say yes, in a new message"
            )
        return f"done: the {spec['name']} is out; {self._keeper.remove(name, request.speaker)}"

    def undo(self, request: Request) -> str:
        last = self._keeper.devices.last()
        if last is None:
            raise DevicesError(f"there's no change made by talking to undo; one made by hand: {BY_HAND}")
        what = f"put back {_was(last)}"
        if not self._second_turn.confirms(UNDO, str(last["id"]), request):
            return f"not yet: this would {what}. Tell them, and do it only when they say yes, in a new message"
        return f"done: {what}; {self._keeper.undo(last['id'], request.speaker)}"


def _friendly(state: dict) -> str:
    return str((state.get("attributes") or {}).get("friendly_name") or "").strip().lower()


def _change(change: dict) -> str:
    """A change, in words."""
    before, after = change["before"], change["after"]
    if before is None:
        return f"the {after['name']} was added"
    if after is None:
        return f"the {before['name']} was taken out"
    return f"the {before['name']} was renamed {after['name']}"


def _was(change: dict) -> str:
    """What undoing `change` puts back, in words."""
    before, after = change["before"], change["after"]
    if before is None:
        return f"the house as it was before the {after['name']} was added"
    if after is None:
        return f"the {before['name']}, which was taken out"
    return f"the name {before['name']}, for what's now the {after['name']}"
