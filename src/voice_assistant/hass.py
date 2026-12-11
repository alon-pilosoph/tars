"""Home Assistant: its REST API on the home network, and the devices TARS works through it, one class per kind of
entity (docs/home.md).

Every change is read back from what the entity reports afterwards, so the answer is "done" only when the device says
so. An entity whose state Home Assistant only assumes (an IR-controlled AC or TV, which can't report back) answers
"sent" instead: the request went out, and nothing can tell whether it worked."""

import copy
import json
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime
from urllib.parse import urlsplit

import httpx
from websockets import WebSocketException
from websockets.sync.client import connect

from . import history, places
from .config import CAMERA_WATCH_S
from .conversations import FILE, LINK, SentItem
from .home import (
    CLOSE,
    HISTORY,
    LOCK,
    OFF,
    ON,
    OPEN,
    PRESS,
    SET,
    SHOW,
    STATUS,
    TOKEN_KEY,
    UNLOCK,
    WATCH,
    Check,
    Device,
    HomeError,
    Request,
    button,
    presses,
)
from .homenet import LOOPBACK, address, reachable_host

HTTP_TIMEOUT_S = 5.0
# Home Assistant answers a service call once the device has done it (a lock's bolt turning), so it gets longer.
SERVICE_TIMEOUT_S = 30.0
POLL_S = 0.5
# A device with `refresh` asks for a fresh reading before its status: each step waits at most this long for something
# it reads to update, and a reading refreshed less than REFRESH_EVERY_S ago is read as it is.
REFRESH_WAIT_S = 30.0
REFRESH_EVERY_S = 60.0
UNKNOWN = ("unknown", "unavailable", "")
# Years of hourly statistics can take Home Assistant a few seconds to gather.
STATISTICS_TIMEOUT_S = 20.0
# AirVisual's (IQAir's) main pollutant, as its sensor's state codes it: Home Assistant's API gives the code, and only
# its own pages put it in words.
POLLUTANTS = {"p2": "PM2.5", "p1": "PM10", "o3": "ozone", "n2": "NO₂", "s2": "SO₂", "co": "CO"}


class NoAnswer(HomeError):
    """Home Assistant had the request, and didn't answer in time."""


class HomeAssistant:
    """Home Assistant's REST API. Reading a state is short: a device that doesn't answer is reported, never waited on.
    A service call waits as long as Home Assistant does for the device, up to SERVICE_TIMEOUT_S."""

    def __init__(
        self,
        url: str,
        token: str,
        transport: httpx.BaseTransport | None = None,
        command: Callable[[dict], object] | None = None,
    ):
        self._url, self._token = url.rstrip("/"), token
        # The websocket API, for what the REST one can't do (a camera's live link, statistics); replaced in the tests.
        self._command = command or self._websocket
        self._http = httpx.Client(
            base_url=url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=HTTP_TIMEOUT_S,
            transport=transport,
        )

    def ping(self) -> str:
        return self._send("GET", "/api/").get("message", "")

    def running(self) -> bool:
        """Whether Home Assistant has finished starting: until then it answers, but its integrations, and so their
        entities, are still being set up."""
        return self._send("GET", "/api/config").get("state", "RUNNING") == "RUNNING"

    def close(self) -> None:
        self._http.close()

    def state(self, entity: str) -> dict:
        """{"state": ..., "attributes": {...}}; HomeError if there's no such entity."""
        return self._send("GET", f"/api/states/{entity}")

    def call(self, service: str, data: dict) -> bool:
        """Calls a service, "domain.service", with `data` (its entity_id and settings): whether Home Assistant
        answered. Not answering in time, once it has the call, isn't an error: it may well be doing it, so what the
        entity says next tells."""
        domain, _, name = service.partition(".")
        timeout = httpx.Timeout(HTTP_TIMEOUT_S, read=SERVICE_TIMEOUT_S)
        try:
            self._send("POST", f"/api/services/{domain}/{name}", data, timeout)
        except NoAnswer:
            print(f"(home: no answer to {service} after {SERVICE_TIMEOUT_S:.0f} s; reading back what it did)")
            return False
        return True

    def states(self) -> list[dict]:
        """Every entity Home Assistant has, as /api/states lists them."""
        found = self._send("GET", "/api/states").get("result")
        return found if isinstance(found, list) else []

    def areas(self) -> dict[str, str]:
        """Each entity's area, by entity id, for those in one: rendered by Home Assistant's own templates."""
        template = "{% for s in states %}{{ s.entity_id }}\t{{ area_name(s.entity_id) or '' }}\n{% endfor %}"
        text = self._text("POST", "/api/template", {"template": template})
        return {e: a for e, _, a in (line.partition("\t") for line in text.splitlines()) if a}

    def history(
        self, entities: list[str], start: datetime, end: datetime, attributes: bool = False
    ) -> list[list[dict]]:
        """Each entity's states from start to end (the one it was in at the start first): a list of
        {"state", "last_changed"} for each, as Home Assistant's history keeps them; with `attributes`, whole states
        (entity_id and attributes too)."""
        query = {"filter_entity_id": ",".join(entities), "end_time": end.isoformat()}
        if not attributes:
            query |= {"minimal_response": "", "no_attributes": ""}
        found = self._send("GET", f"/api/history/period/{start.isoformat()}", params=query).get("result")
        return found if isinstance(found, list) else []

    def logbook(self, start: datetime, end: datetime, entity: str | None = None) -> list[dict]:
        """What Home Assistant's logbook has from start to end, for one entity or all: who or what did what."""
        query = {"end_time": end.isoformat(), **({"entity": entity} if entity else {})}
        found = self._send("GET", f"/api/logbook/{start.isoformat()}", params=query).get("result")
        return found if isinstance(found, list) else []

    def services(self) -> list[dict]:
        """Every service Home Assistant offers, by domain, with each one's fields."""
        found = self._send("GET", "/api/services").get("result")
        return found if isinstance(found, list) else []

    # Its setup: integrations, what it found by itself, devices and areas.

    def entries(self) -> list[dict]:
        """Every integration set up (a config entry each): entry_id, domain, title, state."""
        found = self._send("GET", "/api/config/config_entries/entry").get("result")
        return found if isinstance(found, list) else []

    def discovered(self) -> list[dict]:
        """What Home Assistant found by itself on the network and waits to be told to add, and setups under way."""
        found = self._command({"type": "config_entries/flow/progress"})
        return found if isinstance(found, list) else []

    def start_setup(self, handler: str) -> dict:
        """Starts adding an integration by its domain ("dlna_dmr"): its first step."""
        return self._send(
            "POST", "/api/config/config_entries/flow", {"handler": handler, "show_advanced_options": False}
        )

    def answer_setup(self, flow_id: str, answers: dict) -> dict:
        """Answers a setup's step (a discovered device's "confirm" is {}): its next step, or how it ended."""
        return self._send("POST", f"/api/config/config_entries/flow/{flow_id}", answers)

    def remove_entry(self, entry_id: str) -> dict:
        return self._send("DELETE", f"/api/config/config_entries/entry/{entry_id}")

    def devices(self) -> list[dict]:
        found = self._command({"type": "config/device_registry/list"})
        return found if isinstance(found, list) else []

    def entity_entries(self) -> list[dict]:
        found = self._command({"type": "config/entity_registry/list"})
        return found if isinstance(found, list) else []

    def area_list(self) -> list[dict]:
        found = self._command({"type": "config/area_registry/list"})
        return found if isinstance(found, list) else []

    def update_device(self, device_id: str, **changes) -> dict:
        found = self._command({"type": "config/device_registry/update", "device_id": device_id, **changes})
        return found if isinstance(found, dict) else {}

    def config_of(self, kind: str, key: str) -> dict:
        """How an automation, script or scene is set up (kind: automation, script or scene), by its config id."""
        return self._send("GET", f"/api/config/{kind}/config/{key}")

    def call_service(self, service: str, data: dict) -> list[dict] | None:
        """Calls a service, "domain.service", with `data`: the states it changed, as Home Assistant answers them, or
        None if it didn't answer in time (it may still be doing it)."""
        domain, _, name = service.partition(".")
        timeout = httpx.Timeout(HTTP_TIMEOUT_S, read=SERVICE_TIMEOUT_S)
        try:
            found = self._send("POST", f"/api/services/{domain}/{name}", data, timeout).get("result")
        except NoAnswer:
            return None
        return found if isinstance(found, list) else []

    def snapshot(self, entity: str) -> bytes:
        """A still JPEG from a camera entity, as Home Assistant renders it now: its bytes, or a HomeError if the
        camera can't be reached or gives nothing back."""
        try:
            response = self._http.get(f"/api/camera_proxy/{entity}")
        except httpx.ReadTimeout as e:
            raise NoAnswer(f"Home Assistant didn't answer in time ({type(e).__name__})") from e
        except httpx.HTTPError as e:
            raise HomeError(f"Home Assistant didn't answer ({type(e).__name__})") from e
        if response.status_code == 401:
            raise HomeError(f"Home Assistant refused the token ({TOKEN_KEY} in .env)")
        if response.status_code == 404:
            raise HomeError(f"Home Assistant has no {entity}, or it has no picture")
        if response.status_code >= 400:
            raise HomeError(f"Home Assistant said HTTP {response.status_code} for {entity}")
        if not response.content:
            raise HomeError(f"{entity} gave no picture")
        return response.content

    def stream_link(self, entity: str, expires_s: int) -> str:
        """A link anyone can open to watch a camera entity live for about `expires_s` seconds, without signing in:
        Home Assistant signs the path over its websocket (auth/sign_path), and this joins it to an address the phone
        can reach. The signature is for the path, not the host, so [home] url being localhost (TARS reaching Home
        Assistant on the Pi itself) doesn't matter: the link goes to this machine's reachable name, on the same
        port. A Home Assistant on another machine keeps its own host."""
        result = self._command(
            {"type": "auth/sign_path", "path": f"/api/camera_proxy_stream/{entity}", "expires": expires_s}
        )
        path = result.get("path") if isinstance(result, dict) else None
        if not isinstance(path, str) or not path:
            raise HomeError(f"Home Assistant didn't sign a live link for {entity}")
        return self.link(path)

    def link(self, path: str) -> str:
        """Home Assistant's own page at `path`, at an address a phone at home can reach: [home] url, unless that's this
        machine (localhost), when it's this machine's reachable name on the same port."""
        split = urlsplit(self._url)
        port = f":{split.port}" if split.port else ""
        host = split.hostname or ""
        if host in LOOPBACK or (found := address(host)) is not None and found.is_loopback:
            host = reachable_host()  # on this machine: a phone reaches it by this machine's name
        elif ":" in host:
            host = f"[{host}]"
        return f"{split.scheme or 'http'}://{host}{port}{path}"

    def statistics(self, entities: list[str], start: datetime, end: datetime, period: str) -> dict[str, list[dict]]:
        """The entities' long-term statistics from start to end, a row a period ({start: ms, mean, min, max}): only
        its websocket API has them."""
        found = self._command(
            {
                "type": "recorder/statistics_during_period",
                "start_time": start.isoformat(),
                "end_time": end.isoformat(),
                "statistic_ids": entities,
                "period": period,
                "types": ["mean", "min", "max"],
            }
        )
        return found if isinstance(found, dict) else {}

    def _websocket(self, message: dict) -> object:
        """Sends one command over Home Assistant's websocket API, signed in with the token, and returns its result.
        The REST API can't do everything (a camera's live link, statistics); this covers the rest."""
        url = "ws" + self._url.removeprefix("http") + "/api/websocket"
        try:
            with connect(url, open_timeout=HTTP_TIMEOUT_S, close_timeout=1) as ws:
                ws.recv(timeout=HTTP_TIMEOUT_S)  # auth_required
                ws.send(json.dumps({"type": "auth", "access_token": self._token}))
                if json.loads(ws.recv(timeout=HTTP_TIMEOUT_S)).get("type") != "auth_ok":
                    raise HomeError(f"Home Assistant refused the token ({TOKEN_KEY} in .env)")
                ws.send(json.dumps({"id": 1, **message}))
                while (answer := json.loads(ws.recv(timeout=STATISTICS_TIMEOUT_S))).get("id") != 1:
                    pass
        except TimeoutError as e:
            raise NoAnswer("Home Assistant didn't answer in time") from e
        except (OSError, WebSocketException, ValueError) as e:
            raise HomeError(f"Home Assistant didn't answer ({type(e).__name__})") from e
        if not answer.get("success"):
            raise HomeError(f"Home Assistant said: {(answer.get('error') or {}).get('message', 'no')}")
        return answer.get("result")

    def _send(
        self,
        method: str,
        path: str,
        data: dict | None = None,
        timeout: httpx.Timeout | None = None,
        params: dict | None = None,
    ) -> dict:
        response = self._response(method, path, data, timeout, params)
        try:
            body = response.json()
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {"result": body}

    def _text(self, method: str, path: str, data: dict | None = None) -> str:
        return self._response(method, path, data).text

    def _response(
        self,
        method: str,
        path: str,
        data: dict | None = None,
        timeout: httpx.Timeout | None = None,
        params: dict | None = None,
    ) -> httpx.Response:
        try:
            response = self._http.request(
                method, path, json=data, params=params, timeout=timeout or httpx.USE_CLIENT_DEFAULT
            )
        except httpx.ReadTimeout as e:
            raise NoAnswer(f"Home Assistant didn't answer in time ({type(e).__name__})") from e
        except httpx.HTTPError as e:
            raise HomeError(f"Home Assistant didn't answer ({type(e).__name__})") from e
        if response.status_code == 401:
            raise HomeError(f"Home Assistant refused the token ({TOKEN_KEY} in .env)")
        if response.status_code == 404:
            raise HomeError(f"Home Assistant has no {path.rsplit('/', 1)[-1]}")
        if response.status_code >= 400:
            raise HomeError(f"Home Assistant said HTTP {response.status_code}: {response.text[:200]}")
        return response


class Entity(Device):
    """A Home Assistant entity: its status read from its state, and changes made through its domain's services, then
    read back until the entity reports them, for at most `settle_s`."""

    settle_s = 5.0
    # States that mean it's on its way to what was asked ("locking"): reported as such if time runs out.
    moving: tuple[str, ...] = ()

    def __init__(
        self,
        name: str,
        spec: dict,
        hass: HomeAssistant,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        super().__init__(name)
        self.entity = spec["entity"]
        self.domain = self.entity.partition(".")[0]
        self.details: list[str] = list(spec.get("details", []))
        # Services called, in order, to fetch a fresh reading before its status (a phone's location, then the drive
        # time from it): for things Home Assistant only updates when asked.
        self.refresh: list[dict] = [dict(step) for step in spec.get("refresh", [])]
        self._refreshed: float | None = None
        self._refreshing = threading.Lock()
        self._hass, self._clock, self._sleep = hass, clock, sleep
        self._hushed = False  # a media_player hush paused

    def sounding(self) -> bool | None:
        """A media_player's: on unless Home Assistant says it's off (tvwatch.py); None for anything else."""
        if self.domain != "media_player":
            return None
        state = self._hass.state(self.entity).get("state")
        return None if state in (None, "unavailable", "unknown") else state not in ("off", "standby")

    def hush(self) -> bool:
        self._hushed = self.domain == "media_player" and self._hass.state(self.entity).get("state") == "playing"
        if self._hushed:
            self._hass.call_service("media_player.media_pause", {"entity_id": self.entity})
        return self._hushed

    def unhush(self) -> None:
        hushed, self._hushed = self._hushed, False
        if hushed and self._hass.state(self.entity).get("state") == "paused":
            self._hass.call_service("media_player.media_play", {"entity_id": self.entity})

    def past(self, start: float, end: float) -> list[tuple[float, str]]:
        """Its status as it was after each change from start to end, from Home Assistant's history of its entities,
        worded as status() words it now: (when, status), each a change from the one before."""
        entities = [self.entity, *self._entities(), *self.details]
        found = self._hass.history(
            entities,
            datetime.fromtimestamp(start).astimezone(),
            datetime.fromtimestamp(end).astimezone(),
            attributes=True,
        )
        changes = sorted(
            (
                (datetime.fromisoformat(s.get("last_updated") or s["last_changed"]).timestamp(), s["entity_id"], s)
                for states in found
                for s in states
                if s.get("entity_id") in entities and (s.get("last_updated") or s.get("last_changed"))
            ),
            key=lambda change: change[:2],
        )
        then = _Then()
        replay = copy.copy(self)
        replay._hass, replay.refresh = then, []
        if hasattr(replay, "address"):
            replay.address = None  # the past is said by zone alone: no lookups for every point it passed
        statuses: list[tuple[float, str]] = []
        for at, entity, state in changes:
            then.states[entity] = state
            if self.entity not in then.states:
                continue
            said = replay.status()
            if not statuses or statuses[-1][1] != said:
                statuses.append((at, said))
        return statuses

    def status(self) -> str:
        failed = self._refresh()
        found = self._hass.state(self.entity)
        guess = " (Home Assistant's guess: it can't report back)" if _assumed(found) else ""
        # Only with a refresh: the others' statuses are also worded from Home Assistant's events alone (Live), and the
        # two must match.
        down = _down(self._hass, self.entity) if self.refresh and found.get("state") == "unavailable" else ""
        parts = [f"{self.name}: {f'no reading: {down}' if down else self._said(found) + guess}", *self._extra(found)]
        parts += [_reading(self._hass, e) for e in self.details]
        said = ", ".join(p for p in parts if p)
        if not self.refresh:
            return said
        when = _when(found.get("last_updated") or found.get("last_changed"))
        if found.get("state") == "unavailable":  # its stamp is when it went, not when it last reported
            trouble = f"couldn't refresh it ({failed}); " if failed and not down else ""
            return f"{said} ({trouble}unavailable since {when})"
        trouble = f"couldn't refresh it ({failed}); " if failed else ""
        return f"{said} ({trouble}as of {when})"

    def slow(self, action: str, args: dict) -> bool:
        return action == STATUS and bool(self.refresh)

    def _refresh(self) -> str:
        """Calls its refresh steps, each then waiting for something it reads to update, unless it was refreshed a
        moment ago: "" when done, or what went wrong (the reading is still given, with how old it is)."""
        if not self.refresh:
            return ""
        with self._refreshing:
            if self._refreshed is not None and self._clock() - self._refreshed < REFRESH_EVERY_S:
                return ""
            reads = [self.entity, *self.details]
            for step in self.refresh:
                before = {e: self._updated(e) for e in reads}
                data = dict(step.get("data") or {})
                if step["service"] == "homeassistant.update_entity":
                    data.setdefault("entity_id", self.entity)
                try:
                    self._hass.call(step["service"], data)
                except HomeError as e:
                    return f"{step['service']}: {e}"
                deadline = self._clock() + REFRESH_WAIT_S
                while all(self._updated(e) == before[e] for e in reads) and self._clock() < deadline:
                    self._sleep(POLL_S)
            self._refreshed = self._clock()
            return ""

    def _updated(self, entity: str) -> str | None:
        try:
            return self._hass.state(entity).get("last_updated")
        except HomeError:
            return None

    def glance(self) -> str:
        found = self._hass.state(self.entity)
        own = (found.get("attributes") or {}).get("friendly_name") or ""
        parts = [self._said(found), *self._extra(found), *_short_readings(self._hass, self.details, own)]
        return " · ".join(p for p in parts if p)

    def check(self) -> list[Check]:
        said, missing = [], []
        for entity in [self.entity, *self._entities(), *self.details]:
            try:
                said.append(f"{entity} {self._hass.state(entity).get('state')}")
            except HomeError:
                missing.append(entity)
        if missing:
            fix = "check the entity ids in Home Assistant (Settings, Devices & services, Entities) and config.toml"
            return [Check("fail", f"Home Assistant has no {', '.join(missing)}", fix)]
        if said[0].endswith(" unavailable"):
            if down := _down(self._hass, self.entity):
                return [Check("warn", said[0], down)]
            return [Check("warn", said[0], "Home Assistant knows it but can't reach it: is it online?")]
        return [Check("ok", ", ".join(said))]

    def _entities(self) -> list[str]:
        """Other entities this one reads (a lock's door sensor)."""
        return []

    def _said(self, found: dict) -> str:
        state = _worded(found)
        if state == "unavailable":
            return "not reachable (Home Assistant can't reach it)"
        return state or "unknown"

    def _extra(self, found: dict) -> list[str]:
        """More of its own status, after its state."""
        return []

    def _change(self, service: str, data: dict, done: Callable[[dict], bool], asked: str) -> str:
        """Calls `service` on the entity, then reads it back until `done(state)`: "done: ...", or "sent: ..." for an
        entity Home Assistant only assumes, or "not confirmed: ..." when time runs out."""
        before = self._hass.state(self.entity)
        self._hass.call(service, {"entity_id": self.entity, **data})
        if _assumed(before):
            return f"sent: asked the {self.name} to {asked}; it can't report back, so nothing can tell if it did"
        ended, found = self._settled(lambda f: done(f) or f.get("state") == "jammed", self.settle_s)
        state = found.get("state", "")
        if state == "jammed":
            return f"error: the {self.name} jammed; someone needs to check it"
        if ended and state in self.moving:
            return f"started: {self.name} reports {state}"
        if ended:
            return f"done: {self.name} reports {self._said(found)}"
        if state == "unavailable":
            return f"not confirmed: asked the {self.name} to {asked}, but Home Assistant can't reach it"
        if state in self.moving:
            return f"not confirmed: asked the {self.name} to {asked}, and it still says {state}"
        return f"not confirmed: asked the {self.name} to {asked}, but it still says {state or 'nothing'}"

    def _settled(self, done: Callable[[dict], bool], seconds: float) -> tuple[bool, dict]:
        """Reads the entity until `done(state)`, for at most `seconds`: (whether it came, what it said last)."""
        deadline = self._clock() + seconds
        while True:
            found = self._hass.state(self.entity)
            if done(found):
                return True, found
            if self._clock() >= deadline:
                return False, found
            self._sleep(POLL_S)


def _down(hass: HomeAssistant, entity: str) -> str:
    """Why an unavailable entity is so, when its integration is what's down (a sign-in that ended): nothing is known
    of the device itself then. "" when the integration is up, or Home Assistant doesn't say."""
    try:
        entry_id = next((e.get("config_entry_id") for e in hass.entity_entries() if e.get("entity_id") == entity), None)
        entry = next((e for e in hass.entries() if entry_id and e.get("entry_id") == entry_id), None)
    except HomeError:
        return ""
    state = (entry or {}).get("state") or "loaded"
    if entry is None or state in ("loaded", "setup_in_progress"):
        return ""
    return (
        f"Home Assistant's {entry.get('domain')} integration isn't working ({state.replace('_', ' ')}), which says "
        "nothing about the device itself; it needs fixing in Home Assistant (Settings, Devices & services), "
        "perhaps signing in again"
    )


class _Then:
    """Home Assistant as it was at one moment, for Entity.past: each entity's state as replayed so far. It answers
    only `state`: a status() that reads Home Assistant any other way can't be replayed (no dry run)."""

    def __init__(self):
        self.states: dict[str, dict] = {}

    def state(self, entity: str) -> dict:
        if entity not in self.states:
            raise HomeError(f"{entity} has no state then")
        return self.states[entity]


class Live:
    """Devices' statuses as Home Assistant's events change them (follow's on_new), each worded as status() words it
    and handed to `on_status(name, status)`, so one gone again at once is still seen. Nothing is read from Home
    Assistant for it but the states it starts from (seed, follow's on_subscribed). A device that can't be reached
    says nothing here: it's back where it was, or somewhere else, when it answers. One with `refresh`, or that looks
    up an address, isn't followed: its status costs more than a state."""

    def __init__(self, devices: dict[str, Device], hass: HomeAssistant, on_status: Callable[[str, str], None]):
        self._hass, self._on_status, self._then = hass, on_status, _Then()
        self._devices: dict[str, tuple[Entity, set[str]]] = {}
        for name, device in devices.items():
            if not isinstance(device, Entity) or device.refresh or getattr(device, "address", None) is not None:
                continue
            replay = copy.copy(device)
            replay._hass = self._then
            self._devices[name] = (replay, {device.entity, *device._entities(), *device.details})
        self.entities = sorted({e for _, entities in self._devices.values() for e in entities})

    def seed(self) -> None:
        wanted = set(self.entities)
        self._then.states.update({s["entity_id"]: s for s in self._hass.states() if s.get("entity_id") in wanted})

    def new(self, state: dict) -> None:
        entity = state["entity_id"]
        self._then.states[entity] = state
        if state.get("state") in UNKNOWN:
            return
        for name, (device, entities) in self._devices.items():
            if entity not in entities or self._then.states.get(device.entity, {}).get("state") in (None, *UNKNOWN):
                continue
            try:
                said = device.status()
            except HomeError:
                continue  # it reads Home Assistant some other way: the clock's own look has it
            self._on_status(name, said)


def _assumed(found: dict) -> bool:
    """Whether Home Assistant only assumes the entity's state (one worked by IR): it can't report back."""
    return bool((found.get("attributes") or {}).get("assumed_state"))


def _state_is(*states: str) -> Callable[[dict], bool]:
    return lambda found: found.get("state") in states


class Lock(Entity):
    actions = (STATUS, LOCK, UNLOCK)
    settle_s = 12.0  # a Nuki turns its bolt in a few seconds, then reports it
    moving = ("locking", "unlocking")

    def __init__(self, name: str, spec: dict, hass: HomeAssistant, **kw):
        super().__init__(name, spec, hass, **kw)
        self.door, self.battery = spec.get("door", ""), spec.get("battery", "")

    def what(self) -> str:
        return "a lock: status, lock, unlock"

    def call(self, action: str, args: dict, request) -> str:
        if action == LOCK:
            if self.door and self._door_open():
                return "error: the door sensor says the door is open; locking now would throw the bolt into the frame"
            return self._change("lock.lock", {}, _state_is("locked"), "lock")
        return self._change("lock.unlock", {}, _state_is("unlocked", "open"), "unlock")

    def slow(self, action: str, args: dict) -> bool:
        return action in (LOCK, UNLOCK) or super().slow(action, args)

    def _entities(self) -> list[str]:
        return [e for e in (self.door, self.battery) if e]

    def _extra(self, found: dict) -> list[str]:
        door = _reading(self._hass, self.door, lambda s: {"on": "door open", "off": "door closed"}.get(s))
        return [door, _reading(self._hass, self.battery, lambda s: f"battery {s}%")]

    def _door_open(self) -> bool:
        try:
            return self._hass.state(self.door).get("state") == "on"
        except HomeError:
            return False  # a door sensor that doesn't answer doesn't stop the lock


class Switch(Entity):
    """A switch, light, fan or input_boolean: on and off, and on for some minutes with its own timer if it has one
    (a Switcher water heater's switcher_kis.turn_on_with_timer), so it goes off even if TARS doesn't."""

    actions = (STATUS, ON, OFF)

    def __init__(self, name: str, spec: dict, hass: HomeAssistant, **kw):
        super().__init__(name, spec, hass, **kw)
        self.timer: dict | None = spec.get("timer")

    def what(self) -> str:
        timed = f", or on for some minutes (up to {self.timer['max']})" if self.timer else ""
        return f"{self.domain.replace('_', ' ')}: status, on, off{timed}"

    def call(self, action: str, args: dict, request) -> str:
        minutes = args.get("minutes")
        if action == ON and minutes is not None:
            if not self.timer:
                return f"error: the {self.name} has no timer; turn it on, and set a reminder to turn it off"
            try:
                minutes = round(float(minutes))
            except TypeError, ValueError:
                return "error: minutes must be a number"
            if not 1 <= minutes <= self.timer["max"]:
                return f"error: the {self.name}'s timer is 1 to {self.timer['max']} minutes"
            result = self._change(self.timer["service"], {self.timer["field"]: minutes}, _state_is("on"), "turn on")
            return f"{result}, for {minutes} minutes" if not result.startswith(("error", "not")) else result
        service = f"{'homeassistant' if self.domain == 'input_boolean' else self.domain}.turn_{action}"
        return self._change(service, {}, _state_is(action), f"turn {action}")


class Cover(Entity):
    """Blinds, shutters, a garage door: open and close. They take a while, so "opening" is enough to answer
    ("started"); a lock's "locking" isn't, so a lock waits for "locked"."""

    actions = (STATUS, OPEN, CLOSE)
    settle_s = 3.0
    moving = ("opening", "closing")

    def what(self) -> str:
        return "a cover (blinds, shutters or a garage door): status, open, close"

    def call(self, action: str, args: dict, request) -> str:
        want = ("open", "opening") if action == OPEN else ("closed", "closing")
        return self._change(f"cover.{action}_cover", {}, _state_is(*want), action)


class Climate(Entity):
    """A thermostat or an AC: on (in a mode), off, and its temperature, mode and fan speed, from those it lists."""

    actions = (STATUS, ON, OFF, SET)
    takes_temperature = True

    def what(self) -> str:
        found = self._attributes()
        modes = "/".join(m for m in found.get("hvac_modes", []) if m != "off") or "its modes"
        fans = "/".join(found.get("fan_modes", []))
        low, high = found.get("min_temp"), found.get("max_temp")
        degrees = f", {low:g} to {high:g} degrees" if low is not None and high is not None else ""
        return f"heating or cooling: status, on, off, set (mode {modes}{degrees}{f', fan {fans}' if fans else ''})"

    def power(self) -> bool | None:
        state = self._hass.state(self.entity).get("state", "")
        return None if state in UNKNOWN else state != "off"

    def modes(self) -> tuple[str, ...]:
        return tuple(m for m in self._attributes().get("hvac_modes", []) if m != "off")

    def _extra(self, found: dict) -> list[str]:
        a = found.get("attributes") or {}
        parts = []
        if a.get("temperature") is not None:
            parts.append(f"set to {a['temperature']:g} degrees")
        if a.get("fan_mode"):
            parts.append(f"fan {a['fan_mode']}")
        if a.get("current_temperature") is not None:
            parts.append(f"{a['current_temperature']:g} degrees in the room")
        return parts

    def call(self, action: str, args: dict, request) -> str:
        found = self._hass.state(self.entity)
        a = found.get("attributes") or {}
        if action == OFF:
            return self._change("climate.turn_off", {}, _state_is("off"), "turn off")
        mode, problem = _choose(args.get("mode"), a.get("hvac_modes", []), "modes", {"fan": "fan_only"})
        if not problem:
            fan, problem = _choose(args.get("fan"), a.get("fan_modes", []), "fan speeds", {})
        if problem:
            return f"error: the {self.name} has {problem}"
        temperature = args.get("temperature")
        if temperature is not None:
            try:
                temperature = float(temperature)
            except TypeError, ValueError:
                return "error: temperature must be a number of degrees"
            low, high = a.get("min_temp", 7), a.get("max_temp", 35)
            if not low <= temperature <= high:
                return f"error: the {self.name} goes from {low:g} to {high:g} degrees"
        # Asked to change the settings of one Home Assistant guesses is off: someone turned it on with its remote. It's
        # turned on first, since an IR one may send nothing while Home Assistant has it off (SmartIR's doesn't).
        turn_on = action == ON or (action == SET and found.get("state") == "off" and _assumed(found))
        if action == SET and found.get("state") == "off" and mode is None and not turn_on:
            return f"error: the {self.name} is off; to turn it on with these settings, use on"
        steps = []  # (service, data, what it should then say)
        if mode is not None or turn_on:
            if mode is None:
                steps.append(("climate.turn_on", {}, lambda f: f.get("state") not in ("off", *UNKNOWN)))
            else:
                steps.append(("climate.set_hvac_mode", {"hvac_mode": mode}, _state_is(mode)))
        if temperature is not None:
            near = max((a.get("target_temp_step") or 0) / 2, 0.5)
            steps.append(("climate.set_temperature", {"temperature": temperature}, _near(temperature, near)))
        if fan is not None:
            steps.append(("climate.set_fan_mode", {"fan_mode": fan}, _attribute_is("fan_mode", fan)))
        if not steps:
            return "error: set needs a mode, a temperature or a fan speed"
        results = [self._change(service, data, done, "change") for service, data, done in steps]
        bad = [r for r in results if not r.startswith(("done", "sent"))]
        if bad:
            return bad[0]
        if all(r.startswith("sent") for r in results):
            asked = _said_settings(ON if turn_on else action, mode, temperature, fan)
            return f"sent: asked the {self.name} to {asked}; it can't report back, so nothing can tell if it did"
        return f"done: {self.status()} (it says so itself)"

    def _attributes(self) -> dict:
        try:
            return self._hass.state(self.entity).get("attributes") or {}
        except HomeError:
            return {}


def _choose(asked, allowed: list[str], what: str, aliases: dict[str, str]) -> tuple[str | None, str]:
    """`asked`, as one of `allowed` (any case, or an alias); (None, "") when nothing was asked."""
    if asked is None:
        return None, ""
    wanted = str(asked).strip().lower()
    wanted = aliases.get(wanted, wanted)
    for value in allowed:
        if value.lower() == wanted:
            return value, ""
    return None, f"{what} {', '.join(allowed) or '(none listed)'}, not {asked!r}"


def _attribute_is(key: str, value) -> Callable[[dict], bool]:
    return lambda found: (found.get("attributes") or {}).get(key) == value


def _near(temperature: float, within: float) -> Callable[[dict], bool]:
    """Set to `temperature`, as near as the thermostat's own steps go: 21.3 asked of one in halves reads back 21.5."""

    def done(found: dict) -> bool:
        now = (found.get("attributes") or {}).get("temperature")
        return isinstance(now, int | float) and abs(now - temperature) <= within

    return done


def _said_settings(action: str, mode, temperature, fan) -> str:
    parts = [mode or "", f"{temperature:g} degrees" if temperature is not None else ""]
    parts += [f"fan {fan}" if fan else ""]
    settings = ", ".join(p for p in parts if p)
    return f"turn on{f' at {settings}' if settings else ''}" if action == ON else f"change to {settings}"


# A media player's buttons, as Home Assistant's services.
BUTTONS = {
    "volume_up": "media_player.volume_up",
    "volume_down": "media_player.volume_down",
    "mute": "media_player.volume_mute",
    "play_pause": "media_player.media_play_pause",
    "next": "media_player.media_next_track",
    "previous": "media_player.media_previous_track",
}
PRESS_SETTLE_S = 2.0  # how long what a press does gets to show in what the player reports


class MediaPlayer(Entity):
    """A TV, a soundbar or speakers: on and off, and its buttons (volume, mute, play and pause, next and previous)."""

    actions = (STATUS, ON, OFF, PRESS)

    def what(self) -> str:
        return f"a media player: status, on, off, press ({', '.join(BUTTONS)})"

    def rules(self) -> str:
        return "A media player a little louder or quieter is volume_up or volume_down pressed 3 times; a lot, 8."

    def _extra(self, found: dict) -> list[str]:
        a = found.get("attributes") or {}
        parts = []
        if a.get("media_title"):
            parts.append(f"playing {a['media_title']}")
        if a.get("source"):
            parts.append(f"on {a['source']}")
        if a.get("is_volume_muted"):
            parts.append("muted")
        elif a.get("volume_level") is not None:
            parts.append(f"volume {round(a['volume_level'] * 100)}%")
        return parts

    def call(self, action: str, args: dict, request) -> str:
        if action == ON:
            return self._change(
                "media_player.turn_on", {}, lambda f: f.get("state") not in ("off", *UNKNOWN), "turn on"
            )
        if action == OFF:
            return self._change("media_player.turn_off", {}, _state_is("off", "standby"), "turn off")
        pressed = button(args)
        if pressed not in BUTTONS:
            return f"error: the {self.name}'s buttons are {', '.join(BUTTONS)}"
        times = 1 if pressed == "mute" else presses(args)  # mute is set, not toggled: twice is once
        found = self._hass.state(self.entity)
        data = {"is_volume_muted": not (found.get("attributes") or {}).get("is_volume_muted")}
        sent = 0
        while sent < times:
            sent += 1
            if not self._hass.call(BUTTONS[pressed], {"entity_id": self.entity, **(data if pressed == "mute" else {})}):
                break
        said = f"{pressed}{f' {sent} times' if sent > 1 else ''}"
        if sent < times:
            said += f" (of {times}: Home Assistant stopped answering)"
        if _assumed(found):
            return f"sent: {said} to the {self.name}; it can't report back, so nothing can tell if it took"
        shown = READ_BACK[pressed]
        changed, _ = self._settled(lambda f: shown(f) != shown(found), PRESS_SETTLE_S)
        if changed:
            return f"done: pressed {said}; now {self.status()}"
        return f"sent: {said} to the {self.name}, and what it reports hasn't changed; now {self.status()}"


def _sound(found: dict) -> tuple:
    a = found.get("attributes") or {}
    return a.get("volume_level"), a.get("is_volume_muted")


def _track(found: dict) -> tuple:
    return found.get("state"), (found.get("attributes") or {}).get("media_title")


# Where each button's press shows in what the player reports.
READ_BACK: dict[str, Callable[[dict], tuple]] = {
    "volume_up": _sound,
    "volume_down": _sound,
    "mute": _sound,
    "play_pause": _track,
    "next": _track,
    "previous": _track,
}


class Sensor(Entity):
    """Something only read: a temperature, a door or window, a power meter. A sensor with numbers (not a binary
    sensor) has a history too: Home Assistant's statistics of it and its details (history.py)."""

    def __init__(self, name: str, spec: dict, hass: HomeAssistant, addresses: places.Addresses | None = None, **timing):
        super().__init__(name, spec, hass, **timing)
        self.actions = (STATUS, HISTORY) if self.domain == "sensor" else (STATUS,)
        # A tracker's nearest street address when it's at no zone: OpenStreetMap's, only when its spec asks.
        asked = spec.get("address") == places.OPENSTREETMAP and self.domain == "device_tracker"
        self.address: places.Addresses | None = (addresses or places.shared()) if asked else None

    def what(self) -> str:
        if self.domain == "device_tracker":
            return "where a person or their phone is (home, a named place, or away): status only"
        if HISTORY not in self.actions:
            return "a sensor: status only"
        return "a sensor: status, and history (its readings in the past, its details' too)"

    def rules(self) -> str:
        return SENSOR_HISTORY_RULES if HISTORY in self.actions else ""

    def history(self, args: dict) -> str:
        now = datetime.now().astimezone()
        try:
            start, end, period = history.span(args.get("since"), args.get("until"), args.get("every"), now)
        except history.WhenError as e:
            raise HomeError(str(e)) from None
        entities = [self.entity, *(e for e in self.details if e.startswith("sensor."))]
        rows = self._hass.statistics(entities, start, end, period)
        readings = []
        for entity in entities:
            try:
                a = self._hass.state(entity).get("attributes") or {}
            except HomeError:
                a = {}
            readings.append(
                history.Reading(
                    a.get("friendly_name") or entity, a.get("unit_of_measurement") or "", rows.get(entity) or []
                )
            )
        return history.table(self.name, readings, start, end, period)

    def _said(self, found: dict) -> str:
        state = super()._said(found)
        unit = (found.get("attributes") or {}).get("unit_of_measurement")
        if self.domain == "device_tracker":
            return _place(state)
        if self.domain == "binary_sensor":
            device_class = (found.get("attributes") or {}).get("device_class", "")
            return _binary(state, device_class)
        return f"{state} {unit}" if unit and state not in UNKNOWN else state

    def call(self, action: str, args: dict, request) -> str:
        return f"error: the {self.name} can only be read"

    def _extra(self, found: dict) -> list[str]:
        a = found.get("attributes") or {}
        if self.address is None or found.get("state") != "not_home":
            return []
        latitude, longitude = a.get("latitude"), a.get("longitude")
        if not (isinstance(latitude, int | float) and isinstance(longitude, int | float)):
            return []
        near = self.address.near(float(latitude), float(longitude))
        return [f"near {near} (OpenStreetMap's nearest address)"] if near else []


SENSOR_HISTORY_RULES = (
    "A sensor's history is Home Assistant's record of it: an average, low and high for each hour, day, week or month. "
    "Use it for anything about the past (last night, this week, last winter, since when), with since and until in "
    "local time; last night is 22:00 to 07:00. Say what it shows in a sentence or two, a trend, a peak and when, a "
    "comparison: never read the table out. It says where there are no readings; don't guess what they were."
)


def _binary(state: str, device_class: str) -> str:
    """A binary sensor's on and off in words: "open", "motion", "wet"."""
    words = {
        "door": ("open", "closed"),
        "window": ("open", "closed"),
        "opening": ("open", "closed"),
        "garage_door": ("open", "closed"),
        "motion": ("motion", "no motion"),
        "occupancy": ("someone there", "nobody there"),
        "moisture": ("wet", "dry"),
        "smoke": ("smoke!", "no smoke"),
        "lock": ("unlocked", "locked"),
    }.get(device_class, ("on", "off"))
    return {"on": words[0], "off": words[1]}.get(state, state)


def _place(state: str) -> str:
    """Where a phone or a person is, from a device tracker's state: home, a zone's name, or away."""
    if state == "home":
        return "at home"
    if state == "not_home":
        return "away, not at any place Home Assistant has a zone for"
    return state if state in UNKNOWN or state.startswith("not reachable") else f"at {state}"


def _when(stamp: str | None) -> str:
    """When Home Assistant last updated a reading, in local time: "10:25", or "Nov 21, 10:25" before today."""
    if not stamp:
        return "an unknown time"
    at = datetime.fromisoformat(stamp).astimezone()
    return at.strftime("%H:%M") if at.date() == datetime.now().astimezone().date() else at.strftime("%b %d, %H:%M")


def _reading(hass: HomeAssistant, entity: str, say: Callable[[str], str | None] | None = None) -> str:
    """Another entity's reading, as a few words, or "" if there's nothing to say: `say(state)`, or by default its
    name, state and unit ("Boiler time left: 25 min")."""
    if not entity:
        return ""
    try:
        found = hass.state(entity)
    except HomeError:
        return ""
    state = found.get("state", "")
    if state in UNKNOWN:
        return ""
    if say is not None:
        return say(state) or ""
    a = found.get("attributes") or {}
    unit = f" {a['unit_of_measurement']}" if a.get("unit_of_measurement") else ""
    return f"{a.get('friendly_name') or entity}: {_worded(found)}{unit}"


def _short_readings(hass: HomeAssistant, entities: list[str], own: str) -> list[str]:
    """Other entities' readings, for a person: "PM2.5 18 μg/m³", "Humidity 67%". The words their names share with
    each other and `own` (the device's own name, "airvisual pro - home") are dropped, and so are readings of
    nothing (0 W, 00:00:00 left): they say nothing at a glance."""
    found = []
    for entity in entities:
        try:
            state = hass.state(entity)
        except HomeError:
            continue
        value = state.get("state", "")
        if value in UNKNOWN or re.fullmatch(r"[0:.]+", value):
            continue
        a = state.get("attributes") or {}
        found.append((a.get("friendly_name") or entity, _worded(state), a.get("unit_of_measurement") or ""))
    theirs = [name.split() for name, _, _ in found]
    shared = _shared_words(theirs, own.split()) or _shared_words(theirs)
    said = []
    for name, value, unit in found:
        label = " ".join(name.split()[shared:])
        said.append(f"{label} {value}{unit if unit == '%' else f' {unit}' if unit else ''}")
    return said


def _worded(found: dict) -> str:
    """Its state, with a code an integration only words on its own pages put in words (AirVisual's "p2")."""
    state = found.get("state", "")
    options = (found.get("attributes") or {}).get("options")
    if isinstance(options, list) and options and set(options) <= set(POLLUTANTS):
        return POLLUTANTS.get(state, state)
    return state


def _shared_words(names: list[list[str]], own: list[str] | None = None) -> int:
    """How many words all of `names` start with, leaving each at least one of its own: with `own` (never shown, so
    it may be used up), the words they share with it; without, those they share among themselves (two or more)."""
    if not names or (own is None and len(names) < 2):
        return 0
    first = own if own is not None else names[0]
    shared = 0
    while shared < len(first) and all(len(n) > shared + 1 and n[shared] == first[shared] for n in names):
        shared += 1
    return shared


KINDS: dict[str, type[Entity]] = {
    "lock": Lock,
    "switch": Switch,
    "light": Switch,
    "fan": Switch,
    "input_boolean": Switch,
    "cover": Cover,
    "climate": Climate,
    "media_player": MediaPlayer,
    "sensor": Sensor,
    "binary_sensor": Sensor,
    "device_tracker": Sensor,
}


def entity_device(name: str, spec: dict, hass: HomeAssistant, **timing) -> Entity:
    """The device for a [[home.devices]] entry with an entity, by its domain (config.py checked it's one of these).
    `timing`: clock and sleep, for the tests and evals."""
    return KINDS[spec["entity"].partition(".")[0]](name, spec, hass, **timing)


class Camera(Device):
    """A Home Assistant camera ([[home.devices]] kind = "camera", entity = camera.*). It changes nothing in the
    house: "show" sends a still snapshot, and "watch" a link to see it live for a while. Both go to whoever asked,
    on their TARS page and chat, through the turn's Request.emit, like the send tool's own items. The live link is
    signed over Home Assistant's websocket, so it stops working if that can't be reached."""

    actions = (STATUS, SHOW, WATCH)

    def __init__(self, name: str, spec: dict, hass: HomeAssistant, **kw):
        super().__init__(name)
        self.entity = spec["entity"]
        self._hass = hass
        self._watch_s = int(spec.get("watch_seconds") or CAMERA_WATCH_S)

    def what(self) -> str:
        minutes = max(1, self._watch_s // 60)
        return (
            f'the {self.name}: "show" sends a snapshot to the TARS page and chat, "watch" a link to see it live '
            f"for about {minutes} minutes"
        )

    def status(self) -> str:
        found = self._hass.state(self.entity)
        state = found.get("state", "")
        if state in UNKNOWN:
            return f"{self.name}: Home Assistant can't reach it"
        return f"{self.name}: {state}; ask to show or watch it"

    def slow(self, action: str, args: dict) -> bool:
        return action in (SHOW, WATCH)  # a snapshot or a signed link takes a second or two: say "One moment." first

    def call(self, action: str, args: dict, request: Request) -> str:
        if request.emit is None:
            raise HomeError(f"there's nowhere to send the {self.name} to from here")
        if action == SHOW:
            data = self._hass.snapshot(self.entity)
            name = f"{self.name.lower().replace(' ', '-')}.jpg"
            request.emit(SentItem(FILE, self.name, file_name=name, file_bytes=data, mime="image/jpeg"))
            return f"sent: a snapshot of the {self.name} is on the TARS page"
        if action == WATCH:
            url = self._hass.stream_link(self.entity, self._watch_s)
            minutes = max(1, self._watch_s // 60)
            request.emit(SentItem(LINK, f"{self.name}, live", url=url, description=f"live for about {minutes} minutes"))
            return f"sent: a link to watch the {self.name} live is on the TARS page"
        raise HomeError(f"the {self.name} can't {action}")


def camera_device(name: str, spec: dict, hass: HomeAssistant, **timing) -> Camera:
    """The device for a [[home.devices]] camera entry. `timing` is ignored (a camera waits for nothing), taken only
    so it's made like the others."""
    return Camera(name, spec, hass)


FOLLOW_RETRY_S = (1.0, 5.0, 30.0, 60.0)  # waits between tries to follow Home Assistant again, the last kept


def follow(
    url: str,
    token: str,
    entities: list[str],
    on_state: Callable[[str, str], None],
    stop: Callable[[], bool] = lambda: False,
    clock: Callable[[], float] = time.monotonic,
    unknown_too: bool = False,
    moves_only: bool = False,
    on_subscribed: Callable[[], None] | None = None,
    on_new: Callable[[dict], None] | None = None,
) -> None:
    """Follows `entities` over Home Assistant's websocket API, calling on_state(entity, state) each time one's state
    changes ("on", "off"; never a change of attributes alone, and unknown or unavailable only with `unknown_too`),
    until `stop()`.
    `moves_only`: only a change from one known state to another; one from unknown or unavailable, or from nothing
    (Home Assistant starting, a Bluetooth sensor heard again), says where it is, not that it moved. Reconnects by
    itself: Home Assistant restarting is logged once, and back when it's back. Runs on the caller's thread.
    `on_subscribed()`: called each time Home Assistant has taken the subscription, the first and after every
    reconnect, so a caller can read what changed while nothing was followed (nothing here says it).
    `on_new(state)`: called first with each new state whole, as Home Assistant has it: a change of attributes alone,
    and unknown or unavailable, included."""
    wanted, address = set(entities), "ws" + url.rstrip("/").removeprefix("http") + "/api/websocket"
    tries, down = 0, ""
    while not stop():
        started = clock()
        try:
            with connect(address, open_timeout=HTTP_TIMEOUT_S, close_timeout=1) as ws:
                ws.recv(timeout=HTTP_TIMEOUT_S)  # auth_required
                ws.send(json.dumps({"type": "auth", "access_token": token}))
                if json.loads(ws.recv(timeout=HTTP_TIMEOUT_S)).get("type") != "auth_ok":
                    raise HomeError(f"Home Assistant refused the token ({TOKEN_KEY} in .env)")
                # Every state change, filtered here: subscribe_trigger, which filters in Home Assistant, needs an
                # administrator's token, and TARS's user shouldn't be one (docs/home.md); subscribe_entities is the
                # frontend's own compressed format.
                ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
                print(f"(home: {'following' if not down else 'following again'} {', '.join(sorted(wanted))})")
                down = ""
                while not stop():
                    try:
                        message = json.loads(ws.recv(timeout=HTTP_TIMEOUT_S))
                    except TimeoutError:
                        continue
                    if message.get("id") == 1 and message.get("type") == "result":
                        try:
                            if message.get("success") and on_subscribed:
                                on_subscribed()
                        except Exception as e:  # noqa: BLE001 - as for a change, it never stops the following
                            print(f"(home: couldn't act on following again: {e!r})")
                        continue
                    data = (message.get("event") or {}).get("data") or {}
                    if data.get("entity_id") not in wanted:
                        continue
                    new, old = (data.get("new_state") or {}).get("state"), (data.get("old_state") or {}).get("state")
                    if on_new and new is not None:
                        try:
                            on_new(data["new_state"])
                        except Exception as e:  # noqa: BLE001 - as below
                            print(f"(home: couldn't act on {data['entity_id']} {new}: {e!r})")
                    if new is None or new == old or (new in UNKNOWN and not unknown_too):
                        continue
                    if moves_only and (old is None or old in UNKNOWN):
                        continue
                    try:
                        on_state(data["entity_id"], new)
                    except Exception as e:  # noqa: BLE001 - one change's trouble never stops the following
                        print(f"(home: couldn't act on {data['entity_id']} {new}: {e!r})")
        except (OSError, WebSocketException, ValueError, HomeError) as e:
            why = str(e) if isinstance(e, HomeError) else f"Home Assistant didn't answer ({type(e).__name__})"
            if not down:  # once an outage, however its tries fail
                print(f"(home: can't follow {', '.join(sorted(wanted))}: {why}; trying again until it answers)")
            down = why
        if clock() - started > 60:
            tries = 0  # a connection that lasted starts the waits over
        time.sleep(FOLLOW_RETRY_S[min(tries, len(FOLLOW_RETRY_S) - 1)])
        tries += 1
