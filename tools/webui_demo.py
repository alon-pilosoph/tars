"""A throwaway demo of the self-learning web UI with every kind of event and voice.

    uv run python tools/webui_demo.py build /tmp/tars_demo       # the demo log: wakes, voices, conversations, items
    uv run python tools/webui_demo.py serve /tmp/tars_demo 8099  # serve it, with a trained pair to switch back from
    uv run python tools/webui_demo.py serve /tmp/tars_empty 8098 # an empty one, for the empty states
    uv run python tools/webui_demo.py serve /tmp/tars_demo 8099 --sign-in  # with [web] sign_in: passkeys only
    uv run python tools/webui_demo.py invite /tmp/tars_demo Stacey         # a one-time invite token for it

Its audio is tools/demo_audio/ (synthetic voices, committed), so it builds the same on any machine.
"""

import argparse
import functools
import json
import shutil
import struct
import time
import zlib
from pathlib import Path

import numpy as np
import soundfile as sf

from voice_assistant.check import FAIL, OK, SKIP, Check, Result
from voice_assistant.clustering import recluster
from voice_assistant.config import load_config
from voice_assistant.conversations import (
    FILE,
    HOUSEHOLD,
    LINK,
    LIST,
    NOTE,
    ConversationLog,
    SentItem,
)
from voice_assistant.events import (
    ASKED,
    NOT_FOR_US,
    NOT_PERSON,
    NOT_REAL,
    REAL,
    SAID_NOTHING,
    EventLog,
)
from voice_assistant.health import Health, Heartbeat, Services
from voice_assistant.llm import FALLBACK, LOOKED_UP, QUICK
from voice_assistant.reminders import MESSAGE, REMINDER, TIMER, VOICE, WEB, NewReminder, Reminders
from voice_assistant.signin import Accounts
from voice_assistant.speaker import SpeakerID
from voice_assistant.verify import ANSWER, ASK, IGNORE
from voice_assistant.versions import ABOUT, CHECK, MODEL, ModelVersions
from voice_assistant.webui import serve

REPO = Path(__file__).parents[1]
AUDIO = REPO / "tools" / "demo_audio"  # made by make_demo_audio.py: Alon, Stacey, a guest and the TV


def clip(speaker: str, kind: str, i: int) -> np.ndarray:
    audio, _sr = sf.read(AUDIO / speaker / f"{kind}_{i:02d}.flac", dtype="int16")
    return audio


def build(folder: Path) -> None:
    cfg = load_config(REPO / "config.toml")
    # Its own voiceprints, of the demo's Alon: speaker ID gives the same guesses on any machine.
    sid = SpeakerID(REPO / cfg.speaker.model, folder / "voiceprints.npz", cfg.speaker.threshold)
    sid.enroll("alon", [clip("alon", "say", i) for i in range(6, 12)])
    log = EventLog(folder / "events")
    now = time.time()
    trained_pair(cfg, folder)

    def wake(audio, score, outcome, heard, conf, minutes_ago):
        return log.add_wake(
            audio, score, outcome, heard, conf, cfg.wake.model, cfg.wake.check_model, ts=now - minutes_ago * 60
        )

    def request(e, audio, text, follow):
        name, score, emb = sid.describe(audio.tobytes())
        log.add_request(e, audio, text, name, score, emb)
        log.set_follow(e, follow)

    alon_requests = [
        "What's the weather going to be like tomorrow?",
        "Set a timer for ten minutes.",
        "Remind me to call my mom after dinner.",
        "How many tablespoons in a quarter cup?",
        "Turn the music down a little.",
        "Tell me something about black holes.",
    ]
    for i, text in enumerate(alon_requests):
        request(
            wake(clip("alon", "wake", i), 0.92, ANSWER, "hey tars", 0.97, 400 - i * 45),
            clip("alon", "say", i),
            text,
            ASKED,
        )
    stacey = [clip("stacey", "say", i) for i in range(4)]
    for i, audio in enumerate(stacey[:3]):
        request(
            wake(clip("stacey", "wake", i), 0.88, ANSWER, "hey tars", 0.9, 330 - i * 50),
            audio,
            ["Play some jazz.", "What's on my calendar today?", "Add milk to the shopping list."][i],
            ASKED,
        )
    guest = [clip("guest", "say", i) for i in range(2)]
    for i, audio in enumerate(guest):
        request(
            wake(clip("guest", "wake", i), 0.81, ANSWER, "hey darts", 0.74, 250 - i * 30),
            audio,
            ["Is it going to rain?", "What time is it in Tokyo?"][i],
            ASKED,
        )
    tv = [clip("tv", "say", i) for i in range(2)]
    for i, audio in enumerate(tv):  # the TV: woke it, and the "request" was TV audio
        request(
            wake(audio[:48000], 0.63, ANSWER, "hey tars", 0.41, 200 - i * 20),
            audio[48000:112000],
            ["and in tonight's top story the storm is moving east", "you won't believe what happened next"][i],
            NOT_FOR_US,
        )
    # "Yes Alon", then silence
    log.set_follow(wake(clip("alon", "wake", 6), 0.86, ANSWER, "hey tars", 0.93, 150), SAID_NOTHING)
    request(
        wake(clip("alon", "lookalike", 0), 0.71, ASK, "hey cars", 0.18, 120),
        clip("alon", "say", 7),
        "Yes, set an alarm for seven.",
        ASKED,
    )  # asked "did you call me?" and they answered
    log.set_follow(wake(clip("alon", "lookalike", 1), 0.66, ASK, "hey bars", 0.12, 100), SAID_NOTHING)
    request(
        wake(clip("alon", "lookalike", 2), 0.64, ASK, "hey mars", 0.1, 90), clip("alon", "say", 8), "No.", NOT_FOR_US
    )
    # Turned down with the name in them: the wakes Review asks a person about.
    wake(clip("alon", "lookalike", 4), 0.61, IGNORE, "guitars", 0.08, 125)
    wake(tv[1][:48000], 0.62, IGNORE, "[unk] hey tars", 0.21, 115)
    wake(clip("alon", "wake", 5), 0.6, IGNORE, "hey darts", 0.3, 105)
    wake(clip("alon", "lookalike", 3), 0.58, IGNORE, "hey stars", 0.04, 80)
    wake(tv[0][:48000], 0.55, IGNORE, "[unk] stars", 0.02, 70)
    relabeled = wake(clip("alon", "wake", 9), 0.73, IGNORE, "bars", 0.16, 60)  # it WAS hey TARS: the check got it wrong
    log.add_near_miss(clip("alon", "wake", 7), 0.41, cfg.wake.model, ts=now - 40 * 60)
    request(
        wake(clip("alon", "wake", 8), 0.9, ANSWER, "hey tars", 0.95, 40 - 0.05),
        clip("alon", "say", 6),
        "Turn off the lights.",
        ASKED,
    )  # said it again, louder: the near-miss above was a missed wake
    log.add_near_miss(clip("alon", "lookalike", 4), 0.36, cfg.wake.model, ts=now - 20 * 60)
    recluster(log)
    rows = sorted(log.events(), key=lambda r: r["ts"])
    by_text = {r["transcript"]: r for r in rows if r["transcript"]}
    alon = by_text[alon_requests[0]]["cluster_id"]
    log.rename_cluster(alon, "Alon")
    log.rename_cluster(by_text["Play some jazz."]["cluster_id"], "Stacey")
    tv_cluster = by_text["and in tonight's top story the storm is moving east"]["cluster_id"]
    log.rename_cluster(tv_cluster, None, kind=NOT_PERSON)
    log.assign(by_text["Turn off the lights."]["id"], alon, pinned=True)
    for r in rows[:8]:  # the older ones are reviewed; the recent ones are waiting
        log.set_label(r["id"], REAL if r["auto_label"] != NOT_REAL else NOT_REAL)
    log.set_label(relabeled, REAL)
    n = add_conversations(log, by_text, stacey)
    add_reminders(Reminders(log.store), now)
    print(f"demo: {len(log.events())} events, {len(log.clusters())} voices, {n} conversations in {folder}")


def add_reminders(reminders: Reminders, now: float) -> None:
    """One of each: waiting for a got it, coming up, acknowledged, missed."""
    plumber = NewReminder(MESSAGE, "the plumber is coming at four", "stacey", "alon", due=now - 180)
    waiting = reminders.add(plumber, VOICE, now=now - 600)
    reminders.said(waiting, now=now - 60)
    reminders.add(NewReminder(TIMER, "pasta", due=now + 1200), VOICE, now=now)
    acked = reminders.add(NewReminder(REMINDER, "take the pills", "alon", due=now - 3600), WEB, now=now - 7200)
    reminders.said(acked, now=now - 3600)
    reminders.ack(acked, "alon", VOICE, now=now - 3500)
    bins = NewReminder(REMINDER, "take the bins out", due=now - 9000, max_tries=1)
    missed = reminders.add(bins, WEB, now=now - 10_000)
    reminders.said(missed, now=now - 9000)
    reminders.due(now)  # said once, never acknowledged: missed


def png(w: int, h: int) -> bytes:
    """A gradient PNG for the image preview."""
    y, x = np.mgrid[0:h, 0:w]
    rgb = np.stack([200 + 55 * y / h, 120 + 80 * (1 - y / h), 90 + 60 * x / w], -1).astype(np.uint8)
    raw = b"".join(b"\0" + rgb[r].tobytes() for r in range(h))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def add_conversations(log: EventLog, by_text: dict, stacey: list) -> int:
    convos = ConversationLog(log)
    speech = [clip("alon", "say", i) for i in range(12)]

    def talk(request: str, turns: list, speaker: str | None, before: str | None = None) -> int:
        """`turns`: after the first request, (role, text, extra) in order: TARS's reply, then person / tars pairs."""
        ev = by_text[request]
        c = convos.start(ev["id"], ts=ev["ts"])
        t = ev["ts"]
        if before:
            convos.add_tars_turn(c, before, ts=t)
            t += 2
        convos.add_person_turn(c, request, speaker=speaker, audio=ev["utterance_audio"], ts=t)
        for i, (role, text, extra) in enumerate(turns):
            t += 4
            if role == "person":
                audio = extra.get("audio", speech[(i + 30) % len(speech)])
                tid = convos.add_person_turn(c, text, audio, extra.get("speaker", speaker), ts=t)
                if extra.get("aside"):
                    convos.mark_not_for_tars(tid)
                if extra.get("corrected"):
                    convos.correct(tid, extra["corrected"])
            else:
                took = extra.get("took")
                timings = {"end_of_speech": 0.25, "stt": 0.06, "total": took} if took else None
                failed = extra.get("failed", (None, None))
                tid = convos.add_tars_turn(
                    c, text, ts=t, timings=timings, answered_by=extra.get("by"), failed_at=failed[0], error=failed[1]
                )
                if extra.get("rating"):
                    convos.rate(tid, extra["rating"])
                for sent in extra.get("items", []):
                    sent = dict(sent)
                    seen, for_name = sent.pop("seen", True), sent.pop("for_name", None)
                    convos.mark_seen(convos.add_item(c, tid, SentItem(**sent), for_name=for_name, ts=t), seen)
        convos.end(c, ts=t + 4)
        return c

    def tars(text, **extra):
        return "tars", text, extra

    def person(text, **extra):
        return "person", text, extra

    talk(
        "What's the weather going to be like tomorrow?",
        [tars("Sunny, 24 degrees. Sunglasses advised. Irony optional.", rating="good", took=2.8, by=LOOKED_UP)],
        "alon",
    )
    talk(
        "Set a timer for ten minutes.",
        [
            tars("Ten minutes. Starting now.", took=2.4, by=LOOKED_UP),  # set with the remind tool
            person("Actually, make it fifteen."),
            tars("Fifteen minutes. I've adjusted my expectations too.", took=2.2, by=LOOKED_UP),
            person("And remind me to take the pasta out when it's done."),
            tars("I'll remind you. The pasta has no say in it.", took=2.3, by=LOOKED_UP),
        ],
        "alon",
    )
    talk(
        "Remind me to call my mom after dinner.",
        [tars("Reminder set for eight. I'll be subtle. I won't.", rating="bad", took=2.6, by=LOOKED_UP)],
        "alon",
    )
    talk(
        "Add milk to the shopping list.",
        [
            tars(
                "Added. The list is on the TARS page.",
                items=[
                    {
                        "kind": LIST,
                        "title": "Shopping",
                        "scope": HOUSEHOLD,
                        "entries": ["Milk", "Eggs", "Sourdough", "Tomatoes", "Basil"],
                        "seen": False,
                    }
                ],
            ),
            person("Did you feed the cat?", aside=True, speaker="alon"),
            person("Yes, twice. She's lying.", aside=True, audio=stacey[3]),
        ],
        "stacey",
    )
    talk(
        "Play some jazz.",
        [tars("I can't play music yet. I could send you a jazz playlist instead.", took=2.1, by=FALLBACK)],
        "stacey",
    )
    talk(
        "Is it going to rain?",
        [
            tars("No. Ten percent. I'd leave the umbrella.", took=2.9, by=LOOKED_UP),
            person("And in Tokyo?"),
            tars(
                "Looking it up.",
                took=0.9,
                by=LOOKED_UP,
                failed=("llm", "APITimeoutError: Request timed out."),
            ),
        ],
        None,
    )
    talk(
        "Yes, set an alarm for seven.",
        [tars("Alarm set for seven. I'll be the loud one.")],
        "alon",
        before="Did you call me?",
    )
    no = talk("No.", [], "alon", before="Did you call me?")
    convos.mark_not_for_tars(convos.get(no)["turns"][1]["id"])
    talk(
        "Tell me something about black holes.",
        [
            tars("Nothing escapes them, not even light. Or a good excuse."),
            person("Send me something good to read about them."),
            tars(
                "Sent you two. They're on the TARS page.",
                items=[
                    {
                        "kind": LINK,
                        "title": "Black holes, explained",
                        "for_name": "alon",
                        "site": "NASA Science",
                        "url": "https://science.nasa.gov/universe/black-holes/",
                        "description": "What they are, how they form, and how we find them.",
                        "seen": False,
                    },
                    {
                        "kind": NOTE,
                        "title": "Black holes: the short version",
                        "for_name": "alon",
                        "seen": False,
                        "body": "**Event horizon**: the point of no return.\n\n- Stellar: 5–100 suns\n- Supermassive: "
                        "millions of suns, at the centre of most galaxies\n\n"
                        "Nearest known: *Gaia BH1*, 1,560 light years.",
                    },
                ],
            ),
        ],
        "alon",
    )
    talk(
        "How many tablespoons in a quarter cup?",
        [
            tars("Four.", took=1.1, by=QUICK),
            person(
                "Great, and send me the pasta recipe from last Wednesday.",
                corrected="Great, and send me the pasta recipe from last week.",
            ),
            tars(
                "Sent. It's on the TARS page.",
                items=[
                    {
                        "kind": LINK,
                        "title": "Pasta pomodoro",
                        "for_name": "alon",
                        "site": "Weeknight Kitchen",
                        "url": "https://example.com/recipes/pasta-pomodoro",
                        "description": "Twenty minutes, five ingredients.",
                    }
                ],
            ),
        ],
        "alon",
    )
    talk(
        "Turn off the lights.",
        [
            tars("Lights off. Darkness suits me."),
            person("Make me a packing list for the beach this weekend and send it."),
            tars(
                "Done. It's on the TARS page.",
                items=[
                    {
                        "kind": LIST,
                        "title": "Beach weekend",
                        "for_name": "alon",
                        "entries": ["Swimsuits", "Towels", "Sunscreen", "Hats", "Chargers", "Snacks", "Book"],
                        "seen": False,
                    }
                ],
            ),
            person("And the plan for Saturday as a file."),
            tars(
                "Sent the plan. Also on the TARS page.",
                items=[
                    {
                        "kind": FILE,
                        "title": "Saturday plan",
                        "for_name": "alon",
                        "file_name": "saturday-plan.md",
                        "mime": "text/markdown",
                        "file_bytes": (
                            b"# Saturday\n\n- 9:00 leave\n- 10:30 beach\n- 13:00 lunch at the kiosk\n- 17:00 home\n"
                        ),
                        "seen": False,
                    },
                    {
                        "kind": FILE,
                        "title": "Beach, last summer",
                        "for_name": "alon",
                        "file_name": "beach.png",
                        "mime": "image/png",
                        "file_bytes": png(480, 320),
                        "seen": False,
                    },
                ],
            ),
        ],
        "alon",
    )
    lst = next(i for i in convos.items() if i["title"] == "Beach weekend")
    for k in (0, 2, 4):
        convos.tick(lst["id"], k, True)
    convos.mark_seen(lst["id"], False)  # ticked on another phone, still new here
    return len(convos.conversations())


def demo_versions(cfg, folder: Path) -> ModelVersions:
    return ModelVersions(
        folder / "events", REPO, cfg.wake.model, cfg.wake.check_model, cfg.wake.threshold, cfg.wake.check_window_s
    )


def trained_pair(cfg, folder: Path) -> None:
    """A second version, as training.household would install it (the installed files, with made-up results), so
    the Models page has a history and something to switch back to."""
    pair = folder / "trained_pair"
    pair.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO / cfg.wake.model, pair / MODEL)
    shutil.copyfile(REPO / cfg.wake.check_model, pair / CHECK)
    low = {"lower_is_better": True}
    (pair / ABOUT).write_text(
        json.dumps(
            {
                "threshold": cfg.wake.threshold,
                "check_window_s": cfg.wake.check_window_s,
                "note": "Trained on 41 of your wakes (34 real, 7 not) and 6 missed ones.",
                "results": [
                    {"name": "Your held-out hey TARS", "current": "9 of 12", "candidate": "11 of 12"},
                    {
                        "name": "Your held-out wakes that weren't for TARS, let through",
                        "current": "1 of 3",
                        "candidate": "0 of 3",
                        **low,
                    },
                    {"name": "Other voices, quiet", "current": "94.4%", "candidate": "95.6%"},
                    {"name": "Other voices, TV and chatter", "current": "80.6%", "candidate": "80.2%"},
                    {"name": "Lookalikes let through", "current": "1.8%", "candidate": "1.8%", **low},
                    {"name": "False answers per hour, TV", "current": "0.0", "candidate": "0.0", **low},
                    {"name": "False answers per hour, audiobooks", "current": "0.0", "candidate": "0.0", **low},
                ],
            }
        )
    )
    demo_versions(cfg, folder).install(pair)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build", help="make a demo log").add_argument("folder", type=Path)
    serve_it = commands.add_parser("serve", help="serve a demo log")
    serve_it.add_argument("folder", type=Path)
    serve_it.add_argument("port", type=int)
    serve_it.add_argument("--sign-in", action="store_true", help="every route needs a passkey's session")
    serve_it.add_argument("--talk", type=int, metavar="PORT", help="the Talk page, against a scripted brain there")
    invite = commands.add_parser("invite", help="print a one-time invite token, for --sign-in")
    invite.add_argument("folder", type=Path)
    invite.add_argument("person")
    args = parser.parse_args()
    if args.command == "build":
        build(args.folder)
        return
    log = EventLog(args.folder / "events")
    if args.command == "invite":
        print(Accounts(log.store).invite(args.person))
        return
    cfg = load_config(REPO / "config.toml")
    if args.talk:
        scripted_brain(log, args.talk)
    Heartbeat(log.folder, "web", REPO).start()  # the assistant's is never seen: it isn't running
    serve(
        log,
        "127.0.0.1",
        args.port,
        recluster=lambda: recluster(log),
        pairs=demo_versions(cfg, args.folder),
        reminders=Reminders(log.store),
        voice_names=lambda: ["alon"],  # the demo's voiceprints
        health=Health(log, ["assistant", "web"], Services(demo_services, demo_page), lambda unit: None).report,
        accounts=Accounts(log.store) if args.sign_in else None,
        talk=(args.talk, args.talk) if args.talk else None,
        panel=functools.cache(lambda: demo_panel(args.folder)),
    )


def demo_panel(folder: Path):
    """The demo's LED panel, for the Panel page: a real one's Display, with nothing lit at the other end."""
    from tars_panel import Output, Panel

    from voice_assistant.display import Display

    class Unlit(Output):
        def show(self, frame) -> None:
            pass

        def clear(self) -> None:
            pass

        def brightness(self) -> int:
            return 40

    return Display("panel", None, folder, Panel(Unlit()))


def scripted_brain(log: EventLog, port: int) -> None:
    """--talk: the body link on `port`, as the voice process would listen, with a brain that holds one scripted turn
    with each page: after the tap it hears a second and a half, says how much sound came and how loud, plays half a
    second of tone and waits for the page to say it played, then says so and sends it back to sleep. For the Talk
    page's browser check (checks/talk.spec.ts), with Chromium's fake microphone."""
    import threading

    from voice_assistant.bodykeys import Tickets
    from voice_assistant.bodylink import BodyListener, RemoteSpeaker, welcome

    listener = BodyListener(
        lambda device: None,
        lambda hello: welcome("Alon on the web", 24000),
        host="127.0.0.1",
        port=port,
        redeem=Tickets(log.store).redeem,
    ).start()

    def turn(device: str) -> None:
        link = listener.connected(device, timeout=5)
        try:
            link.sleep()
            link.wakes.get(timeout=120)
            heard, until = [], time.monotonic() + 1.5
            while time.monotonic() < until:
                try:
                    heard.append(link.blocks.get(timeout=0.5))
                except Exception:  # noqa: BLE001, S112 - none yet
                    continue
            loudest = int(max((abs(b).max() for b in heard), default=0))
            link.send({"type": "listen", "on": False})
            link.send({"type": "text", "who": "you", "text": f"{len(heard) * 80} ms of sound, loudest {loudest}"})
            tone = (np.sin(np.arange(12000) * 2 * np.pi * 440 / 24000) * 6000).astype(np.int16).tobytes()
            cut = RemoteSpeaker(link, 24000).play_pcm_stream(iter([tone]), 24000)
            link.send({"type": "text", "who": "tars", "text": "Cut short." if cut else "Played it all."})
            link.sleep()
        except Exception as e:  # noqa: BLE001 - the page went: its turn is over
            print(f"(talk: {e!r})", flush=True)

    def pages() -> None:
        while True:
            hello = listener.pages.get()
            threading.Thread(target=turn, args=(hello.device,), daemon=True).start()

    threading.Thread(target=pages, daemon=True).start()


def demo_services() -> list[tuple[str, Check]]:
    """The services, as if asked with keys: no key or network is used."""
    return [
        ("OpenAI", lambda: Result("OpenAI", OK, "answers (0.4 s)")),
        ("Deepgram", lambda: Result("Deepgram", FAIL, "HTTP 401", "check DEEPGRAM_API_KEY in .env")),
        ("Telegram", lambda: Result("Telegram", SKIP, "not used")),
    ]


def demo_page(url: str) -> dict:
    return {"status": {"indicator": "none", "description": "All Systems Operational"}}


if __name__ == "__main__":
    main()
