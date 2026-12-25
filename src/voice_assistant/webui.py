"""The self-learning web UI: conversations and what TARS sent, the wakes to check, the voices, and the models.

    voice-assistant --web                 # http://127.0.0.1:8080, this machine only
    voice-assistant --web --host 0.0.0.0  # reachable from the home network (e.g. on the Pi)

No cloud: everything it shows and edits lives in voice_data/events/. Only requests addressed to this machine by a
home-network name are answered (see allowed_host), so a page elsewhere can't read or change anything through the
browser of someone at home; with [web] sign_in, only to someone signed in with a passkey (signin.py).
"""

import base64
import functools
import struct
import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool

from . import control
from .audio import decode_recording
from .clustering import MIN_REQUESTS_TO_ENROLL
from .conversations import FILE, LIST, ROLE_TARS, ConversationLog
from .events import NOT_PERSON, NOT_REAL, PERSON, REAL, REVIEW_SHOWN, UNKNOWN, EventLog
from .health import Report
from .homenet import address, home_name
from .listeners import listeners
from .memory import Memory
from .people import People
from .recording import ON_DEVICE, STOPPED, Sessions, public_take
from .reminders import MESSAGE, REMINDER, TIMER, WEB, NewReminder, Reminders, line
from .skills import Skills
from .versions import INSTALLED, FixedPair, ModelVersions

STATIC = Path(__file__).with_name("webui_static")  # the React app in webui/, built with `npm run build`
# What the browser gets for a reminder (types.ts Reminder): not `reported`, what a chat was last told.
REMINDER_FIELDS = (
    "id",
    "created",
    "kind",
    "text",
    "for_name",
    "from_name",
    "set_via",
    "conversation_id",
    "due",
    "repeat_every_s",
    "max_tries",
    "status",
    "tries",
    "next_at",
    "last_said",
    "acked_at",
    "acked_by",
    "acked_via",
    "channel",
)


class PromptRef(BaseModel):
    prompt: str = Field(max_length=40)


# What the recording page says when the assistant can't record a take (control.py, takes.py).
REFUSALS = {
    "busy": (409, "TARS is in the middle of a conversation. Try again in a moment."),
    "muted": (409, "TARS's speakerphone is muted. Unmute it, then try again."),
    "gone": (410, "That recording was lost. Record it again."),
}
NOT_RUNNING = "TARS isn't running right now, so nothing can be recorded. Try again in a minute."
MOST_TAKES = 64  # the takes the recording API remembers, by the assistant's id: enough for a few pages at once
# A take recorded on the page's own device, uploaded as a WAV: a minute of the room at 48 kHz with room to spare.
MOST_UPLOAD_BYTES = 12_000_000
# A photo framed on the Panel page: the page sends a small square of it, well under this.
MOST_PHOTO_BYTES = 4_000_000
LINK_GONE = "It was used up, or it expired: links last a day."


class Label(BaseModel):
    label: Literal[REAL, NOT_REAL] | None  # None clears it


class Assignment(BaseModel):
    cluster_id: int | None


class Answer(BaseModel):
    event_id: int
    to: int | Literal["tv", "unsure"]  # a person's id, the TV, or nobody's (not sure)


class NewPerson(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class Agree(BaseModel):
    ids: list[int] = Field(max_length=REVIEW_SHOWN)  # Review shows at most this many waiting


class ClusterName(BaseModel):
    name: str | None = None
    kind: Literal[PERSON, NOT_PERSON, UNKNOWN] | None = None  # None: what the name implies

    @field_validator("name")
    @classmethod
    def _tidy(cls, name: str | None) -> str | None:
        name = " ".join(name.split()) if name else ""
        if len(name) > 60:
            raise ValueError("a name can be at most 60 characters")
        return name or None


class Merge(BaseModel):
    keep: int
    absorb: int


class Rating(BaseModel):
    rating: Literal["good", "bad"] | None  # None clears it


class Correction(BaseModel):
    text: str | None  # None or "" clears it


class Tick(BaseModel):
    done: bool


class DeviceName(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class DeviceRename(DeviceName):
    new_name: str = Field(min_length=1, max_length=100)


class UseVersion(BaseModel):
    version: str


class TankBody(BaseModel):
    place: str | None = None  # None: a surprise


class ReminderBody(BaseModel):
    kind: Literal[TIMER, REMINDER, MESSAGE]
    text: str | None = None
    for_name: str | None = None
    from_name: str | None = None
    due: float | None = None  # Unix time; None with when_back
    when_back: bool = False
    needs_ack: bool = True
    repeat_every_min: float | None = None  # None: [reminders]'s
    max_tries: int | None = None


class Snooze(BaseModel):
    minutes: float


class MemoryText(BaseModel):
    text: str


class Paused(BaseModel):
    paused: bool


def allowed_host(host: str, extra: frozenset[str] = frozenset()) -> bool:
    """A name this machine is reached by at home: an IP address, localhost, a .local name, a single-label name
    (the Pi's hostname, a Tailscale MagicDNS name), *.ts.net, or one listed in [web] allowed_hosts. Anything else
    is a page elsewhere trying its luck through DNS rebinding."""
    name = (urlsplit(f"//{host}").hostname or "").lower()
    if not name:
        return False
    return address(name) is not None or home_name(name, extra)


def same_site(origin: str, host: str, extra: frozenset[str] = frozenset()) -> bool:
    """A change may only come from this page itself, or one reached by a name in [web] allowed_hosts. The dev server
    passes its own Host on, so its page counts as this one; another page on localhost doesn't."""
    parts = urlsplit(origin)
    return parts.netloc == host or (parts.hostname or "") in extra


def ranged(data: bytes, media_type: str, asked: str | None) -> Response:
    """The bytes, or the one range of them a `Range: bytes=...` header asks for: Safari plays audio only from a server
    that answers ranges. Several ranges at once, or a header that isn't one, gets the whole."""
    whole = Response(data, media_type=media_type, headers={"Accept-Ranges": "bytes"})
    if not asked or not asked.startswith("bytes=") or "," in asked:
        return whole
    first, _, last = asked.removeprefix("bytes=").strip().partition("-")
    try:
        if first:
            start, end = int(first), min(int(last) if last else len(data) - 1, len(data) - 1)
        else:
            start, end = max(len(data) - int(last), 0), len(data) - 1
    except ValueError:
        return whole
    if start > end or start >= len(data):
        return Response(status_code=416, headers={"Content-Range": f"bytes */{len(data)}"})
    return Response(
        data[start : end + 1],
        status_code=206,
        media_type=media_type,
        headers={"Accept-Ranges": "bytes", "Content-Range": f"bytes {start}-{end}/{len(data)}"},
    )


def _number(v: object) -> object:
    """A score SQLite kept as the bytes of a NumPy float (a wake logged before events.add_wake made it a float), read
    back as the number it was; anything else as it is."""
    if isinstance(v, bytes) and len(v) in (4, 8):
        return struct.unpack("<f" if len(v) == 4 else "<d", v)[0]
    return v


def event(e: dict) -> dict:
    """What the browser gets for an event: whether it has audio, not where it's stored."""
    out = {
        k: e[k]
        for k in (
            "id",
            "ts",
            "kind",
            "outcome",
            "wake_score",
            "heard",
            "confidence",
            "transcript",
            "follow",
            "cluster_id",
            "label",
            "auto_label",
            "auto_reason",
        )
    }
    out.update(
        wake_score=_number(e["wake_score"]),
        confidence=_number(e["confidence"]),
        cluster_pinned=bool(e["cluster_pinned"]),
        has_wake_audio=bool(e["audio"]),
        has_request_audio=bool(e["utterance_audio"]),
    )
    return out


def create_app(
    log: EventLog,
    recluster: Callable[[], dict] | None = None,
    pairs: ModelVersions | FixedPair | None = None,
    allowed_hosts: frozenset[str] = frozenset(),
    reminders: Reminders | None = None,
    voice_names: Callable[[], list[str]] = list,
    health: Callable[[], Report] | None = None,
    bucket: Callable[[str], bytes | None] | None = None,
    ask: Callable[..., dict] | None = None,
    finished: Callable[[dict], None] | None = None,
    accounts=None,
    aloud: bool = True,
    talk: tuple[int, int] | None = None,
    relearn: Callable[[], object] | None = None,
    panel: Callable[[], object | None] | None = None,
    talk_path: str = "",
    room: str = "home",
    devices=None,
) -> FastAPI:
    """`aloud`: this home has TARS's microphone and speaker ([audio] enabled); without, the page hides what's about
    hearing (Review, Voices, Models). `recluster` regroups the voices (see clustering.regroup); None hides the
    button.
    `pairs`: the wake models TARS listens with, for the Models page (versions.pair_source).
    `allowed_hosts`: more names this machine is reached by, besides the ones allowed_host always accepts.
    `reminders`: TARS's timers, reminders and messages; None when they're off. `voice_names`: the names TARS knows
    by voice (speaker ID's voiceprints), which a message waiting until someone is back needs. `health`: what the
    Status page shows (health.py); None hides it. `bucket`: a recording that's only in the backup's bucket now, by
    its path ([backup], Backup.read); None if it isn't there either. `ask` asks the assistant for something over
    control.py (by default, at the event log's folder): recording sessions' takes. `finished(session)` is called, in a
    thread of its own, once a recording session's last prompt is done (to enroll a voice from it). `accounts`
    (signin.Accounts): with [web] sign_in, everything but the sign-in pages needs a session; None: no sign-in.
    `talk`: the body listener's ports (ws://, wss://) for the Talk page ([bodies] on); None: no Talk page.
    `talk_path`: where a Talk page opened by a name in `allowed_hosts` finds the body link on its own address, for a
    tunnel that carries only that name ([web] talk_path); "": on the listener's port, always.
    `relearn()`: the voiceprints made again from the people's requests (clustering.enroll_named), the night after the
    Voices page changes whose a request is (people.People.relearn); None with speaker ID off. `panel()`: the LED
    panel's display (display.Display, made on first use), for the Panel page; None: no panel, no Panel page.
    `room`: this machine's own microphone's room ([bodies] room), for the Models page's list of what listens.
    `devices` (devices.Keeper): the house's devices, for the Devices page; None: none to show or change."""
    app = FastAPI(title="TARS")
    if accounts is not None:
        from .signin import add_sign_in

        add_sign_in(app, accounts)  # first, so the check below runs before it
    convos = ConversationLog(log)
    skills = Skills(log.store)
    memory = Memory(log.store)
    voices = threading.Lock()  # one change to the voices at a time: re-clustering mustn't undo a move made meanwhile
    people = People(log, relearn)
    extra = frozenset(h.lower() for h in allowed_hosts)

    @app.middleware("http")
    async def only_from_home(request: Request, call_next):
        host = request.headers.get("host", "")
        if not allowed_host(host, extra):
            return JSONResponse(
                {
                    "detail": f"{host!r} isn't a name this machine answers to; add it to [web] "
                    "allowed_hosts in config.toml if it should be"
                },
                status_code=421,
            )
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            cross = request.headers.get("sec-fetch-site") == "cross-site"
            if (origin is not None and not same_site(origin, host, extra)) or (origin is None and cross):
                return JSONResponse({"detail": "changes can only come from the TARS page itself"}, status_code=403)
        return await call_next(request)

    def event_or_404(event_id: int) -> dict:
        event = log.get(event_id)
        if not event:
            raise HTTPException(404, "no such event")
        return event

    def cluster_or_404(cluster_id: int) -> dict:
        cluster = log.cluster(cluster_id)
        if not cluster:
            raise HTTPException(404, "no such voice")
        return cluster

    def turn_or_404(turn_id: int) -> dict:
        turn = convos.turn(turn_id)
        if not turn:
            raise HTTPException(404, "no such turn")
        return turn

    def item_or_404(item_id: int) -> dict:
        item = convos.item_row(item_id)
        if not item:
            raise HTTPException(404, "no such item")
        return item

    def reminders_or_501() -> Reminders:
        if reminders is None:
            raise HTTPException(501, "reminders are off ([reminders] enabled in config.toml)")
        return reminders

    def reminder_or_404(reminder_id: int) -> dict:
        r = reminders_or_501().get(reminder_id)
        if not r:
            raise HTTPException(404, "no such reminder")
        return r

    def public_reminder(r: dict) -> dict:
        return {
            **{k: r[k] for k in REMINDER_FIELDS},
            "needs_ack": bool(r["needs_ack"]),
            "says": line(r),
        }

    def inside(rel: str | None) -> Path:
        """Where a stored file is, by the path its row keeps; 404 for none, or one outside the data folder."""
        path = (log.folder / rel).resolve() if rel else None
        if not (path and path.is_relative_to(log.folder.resolve())):
            raise HTTPException(404, "no file")
        return path

    def file_or_404(rel: str | None) -> Path:
        path = inside(rel)
        if not path.exists():
            raise HTTPException(404, "no file")
        return path

    def public(item: dict) -> dict:
        """What the browser gets for an item: a sent file's URL (where it's stored stays on the server)."""
        if item["kind"] != FILE:
            return item
        url = f"/api/items/{item['id']}/file"
        return {**item, "url": url, "preview": url if (item["mime"] or "").startswith("image/") else None}

    def public_conversation(conv: dict) -> dict:
        return {
            **conv,
            "turns": [{**t, "items": [public(i) for i in t["items"]]} if "items" in t else t for t in conv["turns"]],
        }

    if (STATIC / "index.html").exists():

        @app.get("/")
        def page():
            return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

        app.mount("/assets", StaticFiles(directory=STATIC / "assets", check_dir=False), name="assets")
    else:

        @app.get("/")
        def page():
            return HTMLResponse(
                "<p>The TARS page isn't built. In webui/, run <code>npm ci && npm run build</code>. "
                "The API under /api works without it.</p>",
                status_code=503,
            )

    @app.get("/api/events")
    def list_events(limit: int | None = Query(None, ge=1)):
        """Without a `limit`: every event still waiting for an answer, and the newest answered ones."""
        return [event(e) for e in (log.events(limit) if limit else log.for_review())]

    def recording(rel: str | None, request: Request) -> Response:
        """A recording, from this machine, or from the backup's bucket once it's been moved there. Read whole (they're
        seconds long), so one the backup removes meanwhile is fetched from the bucket instead."""
        path = inside(rel)
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            data = None
        if data is None and bucket:
            try:
                data = bucket(rel)
            except Exception as e:  # noqa: BLE001 - the bucket not answering is a recording that can't be played
                print(f"(web UI: couldn't fetch {rel} from the backup: {e!r})")
        if data is None:
            raise HTTPException(404, "not on this machine, nor in the backup's bucket (or archived there)")
        return ranged(data, "audio/wav", request.headers.get("range"))

    # Before /api/audio/{event_id}/{which}, or "turn" would be taken for an event id.
    @app.get("/api/audio/turn/{turn_id}")
    def turn_audio(turn_id: int, request: Request):
        return recording(turn_or_404(turn_id)["audio"], request)

    @app.get("/api/audio/{event_id}/{which}")
    def audio(event_id: int, which: Literal["wake", "request"], request: Request):
        column = {"wake": "audio", "request": "utterance_audio"}[which]
        return recording(event_or_404(event_id)[column], request)

    @app.post("/api/events/{event_id}/label")
    def label(event_id: int, body: Label):
        event_or_404(event_id)
        log.set_label(event_id, body.label)
        return {"ok": True}

    @app.post("/api/talk/ticket")
    def talk_ticket(request: Request):
        """A one-time ticket for this page to open the body link with (docs/bodies.md#the-web-page), for whoever's
        signed in, and where to open it: wss:// on the secure port for a page over HTTPS, else ws://."""
        if talk is None:
            raise HTTPException(409, "the Talk page needs [bodies] enabled on the Pi")
        from .bodykeys import Tickets
        from .signin import COOKIE

        person = accounts.session(request.cookies.get(COOKIE)) if accounts is not None else None
        secure = request.url.scheme == "https"
        ticket = Tickets(log.store).issue(person)
        name = request.headers.get("host", "").rsplit(":", 1)[0].lower()
        if talk_path and secure and name in extra:  # through the tunnel: its own name, at the path it carries on
            return {"ticket": ticket, "scheme": "wss", "port": None, "path": talk_path, "person": person}
        return {
            "ticket": ticket,
            "scheme": "wss" if secure else "ws",
            "port": talk[1] if secure else talk[0],
            "path": None,
            "person": person,
        }

    @app.post("/api/events/agree")
    def agree(body: Agree):
        """Review's "agree with all": TARS's guess becomes the answer for each of these nobody has answered. Says
        how many took each answer: what was saved, whatever the page thought."""
        return log.agree(body.ids)

    @app.post("/api/events/{event_id}/cluster")
    def retag(event_id: int, body: Assignment):
        event_or_404(event_id)
        with voices:
            if body.cluster_id is not None:
                cluster_or_404(body.cluster_id)
            log.assign(event_id, body.cluster_id, pinned=True)
        return {"ok": True}

    @app.delete("/api/events/{event_id}")
    def delete(event_id: int):
        event_or_404(event_id)
        log.delete(event_id)
        return {"ok": True}

    @app.get("/api/conversations")
    def conversations():
        return [public_conversation(c) for c in convos.conversations()]

    @app.get("/api/conversations/{conversation_id}")
    def conversation(conversation_id: int):
        conv = convos.get(conversation_id)
        if not conv:
            raise HTTPException(404, "no such conversation")
        return public_conversation(conv)

    @app.delete("/api/conversations/{conversation_id}")
    def delete_conversation(conversation_id: int):
        if not convos.exists(conversation_id):
            raise HTTPException(404, "no such conversation")
        convos.delete(conversation_id)
        return {"ok": True}

    @app.post("/api/turns/{turn_id}/rating")
    def rate(turn_id: int, body: Rating):
        if turn_or_404(turn_id)["role"] != ROLE_TARS:
            raise HTTPException(400, "only TARS's replies can be rated")
        convos.rate(turn_id, body.rating)
        return {"ok": True}

    @app.post("/api/turns/{turn_id}/correction")
    def correct(turn_id: int, body: Correction):
        if turn_or_404(turn_id)["role"] == ROLE_TARS:
            raise HTTPException(400, "only what a person said can be corrected")
        convos.correct(turn_id, (body.text or "").strip() or None)
        return {"ok": True}

    @app.get("/api/items")
    def items():
        return [public(i) for i in convos.items()]

    @app.post("/api/items/{item_id}/seen")
    def seen(item_id: int):
        item_or_404(item_id)
        convos.mark_seen(item_id)
        return {"ok": True}

    @app.post("/api/items/{item_id}/entries/{index}")
    def tick(item_id: int, index: int, body: Tick):
        if item_or_404(item_id)["kind"] != LIST:
            raise HTTPException(400, "only lists have entries")
        try:
            convos.tick(item_id, index, body.done)
        except IndexError:
            raise HTTPException(404, "no such entry") from None
        return {"ok": True}

    @app.delete("/api/items/{item_id}")
    def delete_item(item_id: int):
        item_or_404(item_id)
        convos.delete_item(item_id)
        return {"ok": True}

    @app.get("/api/items/{item_id}/file")
    def item_file(item_id: int):
        item = item_or_404(item_id)
        # Always a download (never rendered as a page on this origin); images still preview in an <img>.
        return FileResponse(
            file_or_404(item["file"]),
            filename=item["file_name"],
            media_type=item["mime"] or "application/octet-stream",
            headers={"X-Content-Type-Options": "nosniff"},
        )

    @app.get("/api/clusters")
    def clusters():
        samples = log.samples()
        return [{**c, "samples": samples.get(c["id"], [])} for c in log.clusters()]

    @app.post("/api/clusters")
    def new_cluster(body: ClusterName):
        with voices:
            return {"id": log.new_cluster(body.name, body.kind or (PERSON if body.name else UNKNOWN))}

    # Before /api/clusters/{cluster_id}, or "merge" would be taken for a cluster id.
    @app.post("/api/clusters/merge")
    def merge(body: Merge):
        if body.keep == body.absorb:
            raise HTTPException(400, "pick two different voices")
        with voices:
            cluster_or_404(body.keep)
            cluster_or_404(body.absorb)
            log.merge_clusters(body.keep, body.absorb)
        return {"ok": True}

    @app.post("/api/clusters/{cluster_id}")
    def rename(cluster_id: int, body: ClusterName):
        with voices:
            current = cluster_or_404(cluster_id)["kind"]
            # Naming the TV "TV" keeps it "not a person" unless the page says otherwise.
            kind = body.kind or (NOT_PERSON if current == NOT_PERSON else PERSON if body.name else UNKNOWN)
            log.rename_cluster(cluster_id, body.name, kind)
        return {"ok": True}

    @app.post("/api/recluster")
    def run_recluster():
        if recluster is None:
            raise HTTPException(501, "clustering isn't set up")
        with voices:
            return recluster()

    @app.get("/api/models")
    def models():
        own_room = room if aloud else None
        if pairs is None:
            return {
                "active": None,
                "results": None,
                "history": [],
                "problem": None,
                "learning": log.learning(),
                "listeners": listeners(log.store, own_room, ""),
            }
        pair, history, problem = pairs.overview() if isinstance(pairs, ModelVersions) else (pairs.in_use(), [], None)
        return {
            "active": {
                "version": pair.version,
                "wake_model": pair.wake_model,
                "threshold": pair.threshold,
                "check_model": pair.check_model or None,
                "check_window_s": pair.check_window_s,
                "replaced": pair.replaced,
            },
            "results": pair.results,
            "history": history,
            "problem": problem,
            "learning": log.learning(since=None if pair.version == INSTALLED else pair.ts),
            "listeners": listeners(log.store, own_room, pair.wake_model),
        }

    @app.post("/api/models/use")
    def use_version(body: UseVersion):
        if not isinstance(pairs, ModelVersions):
            raise HTTPException(501, "this setup has no versions to switch between: config.toml's pair is the one")
        try:
            pairs.use(body.version)
        except KeyError:
            raise HTTPException(404, "no such version, or it can't be loaded") from None
        except OSError as e:
            raise HTTPException(503, f"the installed models couldn't be read ({e}), so nothing was changed") from None
        return {"ok": True}

    @app.get("/api/reminders")
    def list_reminders():
        if reminders is None:
            return {"enabled": False, "reminders": [], "voices": [], "defaults": None}
        return {
            "enabled": True,
            "reminders": [public_reminder(r) for r in reminders.all()],
            "voices": voice_names(),
            "defaults": {
                "repeat_every_min": reminders.repeat_every_s / 60,
                "max_tries": reminders.max_tries,
                "timer_ring_min": reminders.timer_ring_s / 60,
            },
        }

    @app.post("/api/reminders")
    def new_reminder(body: ReminderBody):
        if body.when_back == (body.due is not None):
            raise HTTPException(400, "give a time, or wait until they're back, not both")
        repeat = body.repeat_every_min * 60 if body.repeat_every_min is not None else None
        new = NewReminder(
            body.kind, body.text, body.for_name, body.from_name, body.due, body.needs_ack, repeat, body.max_tries
        )
        try:
            return {"id": reminders_or_501().add(new, WEB, voices=voice_names())}
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/reminders/{reminder_id}/ack")
    def ack_reminder(reminder_id: int):
        reminder_or_404(reminder_id)
        if not reminders_or_501().dismiss(reminder_id, None, WEB):
            raise HTTPException(409, "it's over already")
        return {"ok": True}

    @app.post("/api/reminders/{reminder_id}/snooze")
    def snooze_reminder(reminder_id: int, body: Snooze):
        reminder_or_404(reminder_id)
        try:
            snoozed = reminders_or_501().snooze(reminder_id, body.minutes)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        if not snoozed:
            raise HTTPException(409, "it's over already")
        return {"ok": True}

    @app.post("/api/reminders/{reminder_id}/cancel")
    def cancel_reminder(reminder_id: int):
        reminder_or_404(reminder_id)
        if not reminders_or_501().cancel(reminder_id):
            raise HTTPException(409, "it's over already")
        return {"ok": True}

    @app.get("/api/skills")
    def list_skills():
        """The Skills page: what TARS was taught by talking and what skills did by themselves.
        Taught and changed by talking to TARS; here, only paused, deleted, and put back as it was taught."""
        return skills.page()

    @app.post("/api/skills/{skill_id}/pause")
    def pause_skill(skill_id: int, body: Paused):
        if not skills.set_paused(skill_id, body.paused):
            raise HTTPException(404, "no such skill")
        return {"ok": True}

    @app.post("/api/skills/{skill_id}/put-back")
    def put_skill_back(skill_id: int):
        """As it was taught, before TARS dropped a question from it (habits.py), and never changed by itself again."""
        if not skills.put_back(skill_id):
            raise HTTPException(404, "it's as it was taught")
        return {"ok": True}

    @app.delete("/api/skills/{skill_id}")
    def delete_skill(skill_id: int):
        if not skills.delete(skill_id):
            raise HTTPException(404, "no such skill")
        return {"ok": True}

    def signed_in(request: Request) -> str | None:
        """Who's signed in on the page; None with sign-in off."""
        from .signin import COOKIE

        return accounts.session(request.cookies.get(COOKIE)) if accounts is not None else None

    def change_device(request: Request, change: Callable[[str | None], str]):
        """A change to the devices, for whoever may make it: with sign-in, only TARS's maintainers."""
        from .devices import DevicesError

        if devices is None:
            raise HTTPException(404, "no devices here")
        person = signed_in(request)
        if accounts is not None and (refused := devices.refused(person)):
            raise HTTPException(403, refused)
        try:
            change(person)
        except DevicesError as e:
            raise HTTPException(409, str(e)) from None
        return {"ok": True}

    @app.get("/api/devices")
    def list_devices(request: Request):
        """The Devices page: what TARS works in the house, by name. Added by talking to TARS; here, only renamed and
        taken out."""
        if devices is None:
            return {"devices": [], "can_change": False}
        return devices.page(signed_in(request), accounts is not None)

    @app.post("/api/devices/rename")
    def rename_device(body: DeviceRename, request: Request):
        return change_device(request, lambda person: devices.rename(body.name, body.new_name, person))

    @app.post("/api/devices/remove")
    def remove_device(body: DeviceName, request: Request):
        return change_device(request, lambda person: devices.remove(body.name, person))

    @app.get("/api/memories")
    def list_memories():
        """The Memory page: what TARS knows about each person and the household, but for the private."""
        return memory.page()

    def known(found: bool):
        if not found:
            raise HTTPException(404, "TARS doesn't know that any more")
        return {"ok": True}

    @app.post("/api/memories/{memory_id}")
    def edit_memory(memory_id: int, body: MemoryText):
        try:
            return known(memory.edit(memory_id, body.text))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.delete("/api/memories/{memory_id}")
    def forget_memory(memory_id: int):
        return known(memory.drop(memory_id))

    @app.post("/api/memories/{memory_id}/never")
    def never_learn(memory_id: int):
        return known(memory.drop(memory_id, never=True))

    @app.delete("/api/never/{never_id}")
    def allow_again(never_id: int):
        return known(memory.allow(never_id))

    def finished_with_voices(session: dict) -> None:  # enrolling changes the voices: not while they're regrouped
        with voices:
            finished(session)

    _recording_sessions(
        app, log, recording, ask or functools.partial(control.ask, log.folder), finished and finished_with_voices
    )

    @app.get("/api/people")
    def people_page():
        """The Voices page: the people TARS knows by voice, and what it asks ("Who said this?")."""
        with voices:
            return people.page()

    @app.post("/api/people")
    def add_person(body: NewPerson):
        with voices:
            try:
                return {"id": people.add(body.name)}
            except ValueError as e:
                raise HTTPException(400, str(e)) from None

    @app.post("/api/people/answer")
    def answer_who(body: Answer):
        with voices:
            try:
                people.answer(body.event_id, body.to)
            except ValueError as e:
                raise HTTPException(404, str(e)) from None
        return {"ok": True}

    @app.post("/api/people/clean-start")
    def clean_start():
        with voices:
            return {"set_aside": people.clean_start()}

    @app.get("/api/status")
    def status():
        return {
            "aloud": aloud,
            "clustering": recluster is not None,
            "enroll_at": MIN_REQUESTS_TO_ENROLL,
            "health": health is not None,
            "talk": talk is not None,
            "panel": panel is not None,
        }

    def the_panel():
        found = panel() if panel else None
        if found is None:
            raise HTTPException(501, "there's no LED panel set up")
        return found

    async def photo_frame(request: Request):
        from . import display

        data = await request.body()
        if not data:
            raise HTTPException(422, "Choose a photo first.")
        if len(data) > MOST_PHOTO_BYTES:
            raise HTTPException(413, "That photo is too big.")
        try:
            return await run_in_threadpool(display.pictures.photo, data)
        except ValueError as e:
            raise HTTPException(422, f"{str(e)[:1].upper()}{str(e)[1:]}.") from None

    @app.post("/api/panel/look")
    async def panel_look(request: Request):
        """The photo framed on the page, as the panel would show it (64x64 RGB, base64), shown nowhere."""
        frame = await photo_frame(request)
        return {"frame": base64.b64encode(frame.tobytes()).decode()}

    @app.post("/api/panel/show")
    async def panel_show(request: Request):
        """The photo framed on the page, on the panel until something else is."""
        from .home import HomeError

        device = the_panel()
        frame = await photo_frame(request)
        try:
            await run_in_threadpool(device.show_photo, frame)
        except HomeError as e:
            raise HTTPException(502, f"The panel didn't show it: {e}.") from None
        return {"frame": base64.b64encode(frame.tobytes()).decode()}

    @app.post("/api/panel/draw")
    async def panel_draw(request: Request, done: bool = False):
        """A drawing from the page's Draw, as it's drawn: 64x64 RGB, 3 bytes a pixel, row by row. `done`: they've
        paused, so it stays up like any picture and can be saved by voice."""
        import numpy as np

        from . import display
        from .home import HomeError

        device = the_panel()
        data = await request.body()
        if len(data) != display.SIZE * display.SIZE * 3:
            raise HTTPException(422, "A drawing is 64x64 pixels, 3 bytes each.")
        frame = np.frombuffer(data, np.uint8).reshape(display.SIZE, display.SIZE, 3)
        try:
            await run_in_threadpool(device.draw_live, frame, done)
        except HomeError as e:
            raise HTTPException(502, f"The panel didn't show it: {e}.") from None
        return {"ok": True}

    @app.get("/api/panel")
    def panel_now():
        """The panel now, for the Panel page: its brightness (0-255; 0, turned off with its buttons; None, not known),
        whether it answered, and its fish tank: the place (None, off) and who's in it."""
        return the_panel().state()

    @app.get("/api/panel/frame")
    def panel_frame():
        """What the panel shows now (64x64 RGB, base64)."""
        from .home import HomeError

        try:
            return {"frame": base64.b64encode(the_panel().now_shown().tobytes()).decode()}
        except HomeError as e:
            raise HTTPException(502, f"The panel didn't answer: {e}.") from None

    @app.get("/api/panel/places")
    def panel_places():
        """Where the fish tank can be, in the order they're shown: each place's name and its title."""
        from . import display

        the_panel()
        return [{"name": name, "title": title} for name, title in display.PLACES.items()]

    @app.get("/api/panel/places/{name}/picture")
    def panel_place_picture(name: str, moving: bool = True):
        """What one looks like, 64x64: a GIF, or a PNG for someone who'd rather nothing moved."""
        from . import display

        the_panel()
        if name not in display.PLACES:
            raise HTTPException(404, "There's no such place.")
        kept = {"Cache-Control": "private, max-age=604800"}
        return Response(
            display.place_picture(name, moving), media_type=f"image/{'gif' if moving else 'png'}", headers=kept
        )

    @app.post("/api/panel/tank")
    def panel_tank(body: TankBody):
        """The fish tank on the panel, in a place or as a surprise: where it is, and who's in it."""
        from . import display
        from .home import HomeError

        device = the_panel()
        if body.place is not None and body.place not in display.PLACES:
            raise HTTPException(422, "There's no such place.")
        try:
            return device.tank_on(body.place)
        except HomeError as e:
            raise HTTPException(502, f"The panel didn't show it: {e}.") from None

    @app.post("/api/panel/feed")
    def panel_feed():
        from .home import HomeError

        try:
            the_panel().feed()
        except HomeError as e:
            raise HTTPException(409, "The fish tank isn't on." if "isn't on" in str(e) else f"{e}.") from None
        return {"ok": True}

    @app.post("/api/panel/off")
    def panel_off():
        from .home import HomeError

        try:
            the_panel().turn_off()
        except HomeError as e:
            raise HTTPException(502, f"The panel didn't answer: {e}.") from None
        return {"ok": True}

    @app.get("/api/health")
    def health_now():
        """The Status page: TARS's processes, today, the services it uses and the machine. Asking the services takes
        a few seconds the first time in a minute, ten at most."""
        if health is None:
            raise HTTPException(501, "the Status page isn't set up")
        return health()

    return app


def _recording_sessions(
    app: FastAPI,
    log: EventLog,
    recording: Callable[[str | None, Request], Response],
    ask: Callable[..., dict],
    finished: Callable[[dict], None] | None,
) -> None:
    """The recording page's API (recording.py; webui/src/record/): its link's token is its only key. Takes are
    recorded by the assistant (takes.py), asked over control.py, and kept here once they've ended."""
    sessions = Sessions(log.store)
    lock = threading.Lock()
    # By the assistant's id for each take, the most recent MOST_TAKES of them:
    asked: OrderedDict[int, tuple[int, str]] = OrderedDict()  # what it's recording: its session and prompt
    kept: OrderedDict[int, dict] = OrderedDict()  # what's been kept, so asking twice is harmless

    def remember(where: OrderedDict, take_id: int, value) -> None:
        where[take_id] = value
        where.move_to_end(take_id)
        while len(where) > MOST_TAKES:
            where.popitem(last=False)

    def open_or_404(token: str) -> dict:
        session = sessions.open(token)
        if not session:
            raise HTTPException(404, LINK_GONE)
        return session

    def assistant(op: str, **args) -> dict:
        try:
            return ask(op, **args)
        except control.Unavailable:
            raise HTTPException(503, NOT_RUNNING) from None
        except control.Refused as e:
            status, why = REFUSALS.get(e.why, (500, "TARS couldn't record that. Try again."))
            raise HTTPException(status, why) from None

    def recorded(answer: dict, take: dict | None) -> dict:
        return {
            "id": answer["id"],
            "state": answer["state"],
            "seconds": answer["seconds"],
            "level": answer.get("level", 0.0),
            "take": public_take(take) if take else None,
        }

    def asked_or_404(session: dict, take_id: int) -> str:
        with lock:
            where = asked.get(take_id)
        if not where or where[0] != session["id"]:
            raise HTTPException(404, "no such recording")
        return where[1]

    def keep(session: dict, take_id: int) -> dict:
        """Stops the take if it's still going, and keeps it: once, however often it's asked."""
        prompt_id = asked_or_404(session, take_id)
        with lock:
            if take_id in kept:
                return kept[take_id]
            answer = assistant("stop", id=take_id)
            pcm = base64.b64decode(answer["pcm"]) if answer.get("pcm") else None
            take = sessions.add_take(session, sessions.prompt(session, prompt_id), pcm, answer["stopped"])
            remember(kept, take_id, recorded(answer, take))
            return kept[take_id]

    @app.get("/api/session/{token}")
    def session(token: str):
        return sessions.public(open_or_404(token))

    @app.post("/api/session/{token}/begin")
    def begin(token: str):
        return assistant("hold", session=open_or_404(token)["id"])

    @app.post("/api/session/{token}/leave")
    def leave(token: str):
        if session := sessions.open(token):
            try:
                ask("release", session=session["id"])
            except control.Unavailable, control.Refused:
                pass  # nothing to let go of
        return {"ok": True}

    @app.post("/api/session/{token}/record")
    def record(token: str, body: PromptRef):
        session = open_or_404(token)
        if not sessions.prompt(session, body.prompt):
            raise HTTPException(404, "no such prompt")
        if session["mic"] == ON_DEVICE:
            raise HTTPException(409, "this session's takes are recorded on the device its page is open on")
        answer = assistant("record", session=session["id"])
        with lock:
            kept.pop(answer["id"], None)  # not that an id comes round again, but a stale one mustn't stand in for it
            remember(asked, answer["id"], (session["id"], body.prompt))
        return recorded(answer, None)

    @app.get("/api/session/{token}/record/{take_id}")
    def recording_now(token: str, take_id: int):
        session = open_or_404(token)
        asked_or_404(session, take_id)
        with lock:
            if take_id in kept:
                return kept[take_id]
        answer = assistant("status", id=take_id)
        return keep(session, take_id) if answer["state"] == "done" else recorded(answer, None)

    @app.post("/api/session/{token}/record/{take_id}/stop")
    def stop(token: str, take_id: int):
        return keep(open_or_404(token), take_id)

    @app.post("/api/session/{token}/upload")
    async def upload(
        token: str,
        request: Request,
        prompt: str = Query(max_length=40),
        stopped: str = Query(max_length=10),
    ):
        """A take the page recorded on its own device: a WAV at the device's rate, kept at TARS's like any other.
        TARS stays held while the page uploads, as it does while the speakerphone records."""
        session = open_or_404(token)
        if session["mic"] != ON_DEVICE:
            raise HTTPException(409, "this session's takes are recorded on TARS's speakerphone")
        said = sessions.prompt(session, prompt)
        if not said:
            raise HTTPException(404, "no such prompt")
        if stopped not in STOPPED:
            raise HTTPException(422, "stopped: silence, tap or nobody")
        data = await request.body()
        if len(data) > MOST_UPLOAD_BYTES:
            raise HTTPException(413, "That recording is too long.")
        try:
            pcm = decode_recording(data).tobytes() if data else None
        except ValueError:
            raise HTTPException(422, "That recording couldn't be read. Record it again.") from None
        try:
            ask("hold", session=session["id"])
        except control.Unavailable, control.Refused:
            pass  # TARS isn't running: nothing to keep from waking
        take = sessions.add_take(session, said, pcm, stopped)
        return {"take": public_take(take)}

    @app.post("/api/session/{token}/skip")
    def skip(token: str, body: PromptRef):
        session = open_or_404(token)
        if not sessions.prompt(session, body.prompt):
            raise HTTPException(404, "no such prompt")
        sessions.skip(session, body.prompt)
        return {"ok": True}

    @app.post("/api/session/{token}/finish")
    def finish(token: str):
        session = open_or_404(token)
        if not sessions.done(session):
            raise HTTPException(409, "some prompts haven't been recorded or skipped yet")
        if sessions.finish(session):
            try:
                ask("release", session=session["id"])
            except control.Unavailable, control.Refused:
                pass
            if finished:
                threading.Thread(target=finished, args=(session,), name="session-finished", daemon=True).start()
        return {"ok": True}

    @app.get("/api/session/{token}/takes/{take_id}/audio")
    def take_audio(token: str, take_id: int, request: Request):
        take = sessions.take(open_or_404(token)["id"], take_id)
        if not take:
            raise HTTPException(404, "no such take")
        return recording(take["audio"], request)


def serve(log: EventLog, host: str, port: int, tls: tuple[Path, Path] | None = None, **options) -> None:
    """`tls`: the certificate and its key, to serve over HTTPS."""
    import uvicorn

    scheme = "https" if tls else "http"
    print(f"TARS web UI on {scheme}://{host}:{port}  (Ctrl+C to stop)")
    certs = {"ssl_certfile": str(tls[0]), "ssl_keyfile": str(tls[1])} if tls else {}
    uvicorn.run(create_app(log, **options), host=host, port=port, log_level="warning", **certs)
