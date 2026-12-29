"""How TARS's parts are made from config.toml (the clients, the event log, who's home, the house, the brain and the
rest, each optional, each saying why when it's left out). entrypoints.py puts them together for each of
`voice-assistant`'s options, and check.py asks them whether they can be made. Heavy dependencies are imported lazily,
so each is loaded only by what uses it."""

import dataclasses
import functools
import hashlib
import json
import platform
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from dotenv import dotenv_values

from .audio import SAMPLE_RATE
from .config import (
    AWS_KEY_ID,
    AWS_SECRET,
    CARTESIA_KEY,
    DEEPGRAM_KEY,
    LOCAL_CONFIG,
    OPENAI_KEY,
    OPENAI_STT_MODEL,
    QUICK_PROVIDERS,
    TELEGRAM_KEY,
    Config,
    ConfigError,
    LLMConfig,
    QuickProvider,
    with_keys,
)
from .files import atomic_write
from .haconfig import BUNDLE as HA_BUNDLE
from .versions import pair_source
from .wake import PushToTalkTrigger, wake_word_trigger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from .backup import S3, Backup
    from .body import LocalBody
    from .events import EventLog
    from .health import Report
    from .llm import Brain, QuickService
    from .stt import Transcriber

OPENAI_TIMEOUT_S = 15.0
BACKGROUND_TIMEOUT_S = 120.0
BROWSER_TIMEOUT_S = 120.0  # a browser turn at high effort over a long errand's pages
QUICK_TIMEOUT_S = 4.0  # the quick brain's replies take well under a second
# A model at home loads on its first request after an idle spell: seconds, more on a CPU.
LOCAL_TIMEOUT_S = 60.0
UNLOCK_WAIT_S = 30 * 86400.0  # how long a Telegram button to unlock calls (phone.py) stays good
PHRASES = "voice_data/phrases"  # the short lines TARS makes ahead, kept across restarts
MUTED_FILE = "voice_data/muted"  # there while TARS is muted, so a restart keeps it muted


def api_key(env_path: Path, name: str) -> str:
    # Keys come from this project's .env only, never the shell environment, so the assistant can't silently pick up
    # a key meant for something else.
    key = dotenv_values(env_path).get(name)
    if not key:
        raise ConfigError(f"Put {name} in {env_path} (see .env.example).")
    return key


def env_keys(env_path: Path) -> set[str]:
    return {name for name, key in dotenv_values(env_path).items() if key} if env_path.exists() else set()


def keyed(cfg: Config, root: Path) -> Config:
    """config.toml's setup, cut down to the services .env has keys for, saying what runs differently."""
    cfg, notes = with_keys(cfg, env_keys(root / ".env"))
    for note in notes:
        print(f"({note})")
    return cfg


def make_openai_client(env_path: Path, timeout: float = OPENAI_TIMEOUT_S):
    from openai import OpenAI

    key = api_key(env_path, OPENAI_KEY)
    # The SDK default is 10 minutes per request plus 2 retries. A voice assistant should give up quickly, so a dropped
    # connection costs one "that didn't work" rather than a frozen assistant. Work nobody waits on (self-repair's
    # morning look, which writes every cause up) passes a longer `timeout`.
    return OpenAI(api_key=key, timeout=timeout, max_retries=1)


def make_browser_client(env_path: Path):
    """OpenAI's client for TARS's browser: a turn of an errand reasons over a long page history, which takes longer
    than a reply aloud may, and a passing failure is tried again rather than ending the errand."""
    from openai import OpenAI

    return OpenAI(api_key=api_key(env_path, OPENAI_KEY), timeout=BROWSER_TIMEOUT_S, max_retries=3)


HOME_STT_TIMEOUT_S = 10.0


def home_transcriber(cfg: Config, spoken: bool = True):
    """[stt] local_url's server at home, as a transcriber; None without one. `spoken`: a request said aloud, waited for
    briefly; a voice message, a few minutes of audio, longer."""
    if not cfg.stt.local_url:
        return None
    from openai import OpenAI, Timeout

    from .stt import FILE_TIMEOUT_S, OpenAITranscriber

    wait = HOME_STT_TIMEOUT_S if spoken else FILE_TIMEOUT_S
    client = OpenAI(base_url=cfg.stt.local_url, api_key="local", timeout=Timeout(wait, connect=2.0), max_retries=0)
    transcriber = OpenAITranscriber(client, cfg.stt, at_home=True)
    if spoken:  # such a server loads its model on the first request: half a second of silence, from the start
        threading.Thread(
            target=_quietly, args=(transcriber, cfg.stt.local_url), daemon=True, name="hearing-load"
        ).start()
    return transcriber


def _quietly(transcriber, url: str) -> None:
    session = transcriber.session()
    session.feed(bytes(16000))
    try:
        session.transcript()
    except Exception as e:  # noqa: BLE001 - said once here; a request that needs it says it again
        print(f"(speech to text at {url} didn't answer: {e})", flush=True)


def make_quick_client(env_path: Path, provider: QuickProvider, url: str = ""):
    """`url`: the server's, for a provider without its own ([llm] local_url)."""
    from openai import OpenAI, Timeout

    # No retries and a short wait: when one is slow or says "too many requests", the next one answers instead.
    return OpenAI(
        base_url=provider.url or url,
        # A local server takes any key: OpenAI's client only insists there is one.
        api_key=api_key(env_path, provider.key_name) if provider.key_name else "local",
        timeout=Timeout(QUICK_TIMEOUT_S if provider.key_name else LOCAL_TIMEOUT_S, connect=2.0),
        max_retries=0,
    )


def quick_services(llm: LLMConfig, env_path: Path) -> list[QuickService]:
    from .llm import QuickService

    return [
        QuickService(
            provider.name,
            make_quick_client(env_path, provider, llm.local_url),
            model,
            provider.max_tokens,
            at_home=not provider.key_name,
        )
        for provider in QUICK_PROVIDERS
        if (model := getattr(llm, provider.setting))
    ]


VOICE_PACKAGES = ("sounddevice", "openwakeword", "vosk", "onnxruntime", "kaldi_native_fbank", "ai_edge_litert")


def need_voice() -> None:
    """ConfigError, saying how to install them, if the voice's packages aren't (the optional extra "voice"): TARS's
    microphone, speaker, wake word and the models that hear. Looked for, not imported: PortAudio starts on import."""
    import importlib.util

    if missing := [name for name in VOICE_PACKAGES if importlib.util.find_spec(name) is None]:
        raise ConfigError(
            f'TARS\'s microphone and speaker need the optional extra "voice" ({", ".join(missing)} missing): run '
            "uv sync --all-extras (or --extra voice). A home without them is chat-only: [audio] enabled = false."
        )


def make_event_log(cfg: Config, root: Path) -> EventLog:
    """The event database, always there: reminders, conversations, Telegram's sends, the web UI and the backup are
    kept in it. [learning] log_events only says whether wakes and audio are recorded too."""
    from .events import EventLog

    return EventLog(
        root / cfg.learning.folder, record=cfg.learning.log_events, near_misses_an_hour=cfg.learning.near_misses_an_hour
    )


def start_metering(cfg: Config, events: EventLog) -> None:
    """What this process uses of the paid services, counted in the event log (usage.py), the oldest rows pruned, and
    [usage] monthly_cap_usd held to."""
    from . import usage
    from .maintainers import tell

    meter = usage.Meter(events.store)
    try:
        meter.prune()
    except Exception as e:  # noqa: BLE001 - counting goes on
        print(f"(usage: couldn't prune the oldest rows: {e!r})")
    usage.install(meter)
    if cfg.usage.monthly_cap_usd:

        def tell_maintainers(text: str) -> None:
            if not tell(cfg, events.store, text):
                print(f"(usage: no maintainer's chat to tell: {text})")

        usage.install_cap(usage.Cap(events.store, cfg.usage.monthly_cap_usd, tell_maintainers))


def start_heartbeat(events: EventLog, process: str, root: Path) -> None:
    """The heartbeat the web UI's Status page reads for this process (health.py), kept with the event log."""
    from .health import Heartbeat

    Heartbeat(events.folder, process, root).start()


def load_echo_canceller():
    try:
        from .echo import EchoCanceller

        return EchoCanceller(SAMPLE_RATE)
    except ImportError:
        raise RuntimeError('needs the optional extra "echo": run uv sync --all-extras') from None


def make_echo_canceller(cfg: Config):
    """Takes TARS's own sound out of what the mic hears ([audio] echo_cancel), or None: without it, the mic closes
    while TARS speaks, as it always did."""
    if not cfg.audio.echo_cancel:
        return None
    try:
        return load_echo_canceller()
    except Exception as e:  # noqa: BLE001 - TARS works without it
        print(f"(echo cancellation is on but couldn't start, so the mic closes while TARS speaks: {e})")
        return None


def brain_config(cfg: Config, typed: bool) -> LLMConfig:
    """Sent items live in the event log, which typed questions (--text) don't use: there, TARS mustn't say it sent
    anything."""
    return dataclasses.replace(cfg.llm, send=cfg.llm.send and not typed)


def make_trigger(cfg: Config, push_to_talk: bool, root: Path, journal=None):
    if push_to_talk or cfg.wake.mode == "push-to-talk":
        return PushToTalkTrigger(), "Press Enter to talk."
    try:
        if cfg.wake.verify:
            from .verify import VerifiedTrigger

            trigger = VerifiedTrigger(
                pair_source(cfg, root),
                root / "models",
                journal=journal,
                second_chance=second_chance(cfg, root),
                sure=cfg.wake.sure,
                ask=cfg.wake.ask,
            )
        else:
            trigger = wake_word_trigger(cfg.wake.model, cfg.wake.threshold)
    except (FileNotFoundError, ValueError) as e:  # a wake model or check that's missing or broken
        raise ConfigError(str(e)) from None
    return trigger, f"Say '{trigger.phrase}'..."


def second_chance(cfg: Config, root: Path):
    """The wake's second chance over the TV ([extract], extract.py), or None when it's off or nobody's enrolled."""
    x = cfg.extract
    if not (x.enabled and x.url and x.second_chance):
        return None
    from .extract import Extractor, SecondChance
    from .vad import SileroVAD

    extractor = Extractor(x.url, root / x.enroll, x.timeout_s, x.kept_least)
    if not extractor.voices:
        print(f"([extract] is on, but nobody's enrolled in {x.enroll}: no second chance)")
        return None
    print(f"(a second chance over the TV for {', '.join(extractor.voices)})")
    from .speaker import SpeakerID

    voices = SpeakerID(root / cfg.speaker.model, root / cfg.speaker.voiceprints, cfg.speaker.threshold)
    vad = SileroVAD(root / cfg.recorder.vad_model)
    return SecondChance(extractor, vad, x.mixed_share, x.mixed_level_db, voices.embed, x.again_same_voice)


def request_focus(cfg: Config, root: Path):
    """With a TV on, or after a wake said over other speech by someone enrolled ([extract] focus_when): their voice
    alone for the conversation ([extract], extract.RequestFocus), or None."""
    x = cfg.extract
    if not (x.enabled and x.url):
        return None
    from .extract import Extractor, RequestFocus
    from .stt import transcribe_recording
    from .vad import SileroVAD

    extractor = Extractor(x.url, root / x.enroll, x.timeout_s, x.kept_least)
    if not extractor.voices:
        return None
    env = root / ".env"
    keys = env_keys(env)
    cfg, _ = with_keys(cfg, keys)
    client = make_openai_client(env) if OPENAI_KEY in keys else None
    whole = make_recording_transcriber(cfg, env, client, spoken=True)
    from .speaker import SpeakerID

    voices = SpeakerID(root / cfg.speaker.model, root / cfg.speaker.voiceprints, cfg.speaker.threshold)
    return RequestFocus(
        extractor,
        SileroVAD(root / cfg.recorder.vad_model),
        lambda pcm: transcribe_recording(whole, pcm),
        x.mixed_share,
        x.mixed_level_db,
        voices.embed,
        x.same_voice,
        x.focus_when,
        SileroVAD(root / cfg.recorder.vad_model),  # the raw audio's, while a focus over the TV is tentative
    )


@contextmanager
def local_body(
    cfg: Config, root: Path, sample_rate: int, push_to_talk: bool, journal
) -> Iterator[tuple[LocalBody, str]]:
    """The Pi's body (body.py) for the assistant, open while it's in use: the mic and the speaker, with the echo
    canceller between them, the wake word, or Enter with `push_to_talk`, and the recorder; and what to show while it
    waits for its name. `sample_rate`: the voice's, which the speaker plays at."""
    from .audio import Microphone, Speaker, find_device
    from .body import LocalBody
    from .recorder import make_recorder

    recorder = make_recorder(cfg, root)
    echo = make_echo_canceller(cfg)
    speaker = Speaker(find_device(cfg.audio.output_device, "output"), sample_rate, cfg.audio.playback_prebuffer_s, echo)
    with Microphone(find_device(cfg.audio.input_device, "input"), echo) as mic, speaker:
        if echo:
            echo.set_delay(mic.latency + speaker.latency)
        trigger, idle_message = make_trigger(cfg, push_to_talk, root, journal)
        yield LocalBody(mic, speaker, trigger, recorder), idle_message


def serve_rooms(cfg: Config, root: Path, store, sample_rate: int, rooms, assistant_for, run, call=None) -> None:
    """[bodies]: each paired body as a room of its own (docs/bodies.md#rooms), on a thread of its own, from the first
    time it connects: `assistant_for(body, room)` makes its assistant (once; it keeps its conversation's state across
    reconnections), and `run(assistant, idle_message)` runs its wake loop. A body that goes ends its room's
    conversation, never TARS: the room waits for it to come back, and meanwhile the desk (`rooms`) says nothing there.
    A body paired while TARS runs is picked up within BODIES_RECHECK_S. `sample_rate`: the voice's.

    A web page let in by a ticket (the Talk page) is a room only while it's open: `assistant_for(body, room, page)`
    makes it a fresh assistant each time, for the person signed in on it (`page`, the body's Hello), and the desk
    gives it nothing to say. A phone call is let in the same way, and `call(assistant, link)` holds it (calls.py)."""
    import traceback

    from .body import BodyGone
    from .bodykeys import BodyKeys, Tickets
    from .bodylink import BodyListener, RemoteBody, welcome
    from .homenet import address
    from .recorder import make_recorder

    keys = BodyKeys(store)
    tickets = Tickets(store)

    def at_home(peer: str) -> bool:
        found = address(peer)
        return found is not None and not found.is_global

    def room_of(hello) -> str:
        return page_room(hello) if hello.web else keys.room_of(hello.device) or ""

    listener = BodyListener(
        keys.public_key,
        lambda hello: welcome(room_of(hello), sample_rate),
        allowed=at_home if cfg.bodies.plain_from_home else (lambda peer: False),
        host=cfg.bodies.host,
        port=cfg.bodies.port,
        seen=lambda device: None if device.startswith("web-") else keys.seen(device),
        redeem=tickets.redeem,
        ssl=_ssl_context(cfg, root),
        ssl_port=cfg.bodies.secure_port,
    ).start()
    print(f"(bodies: listening on port {listener.port} for {len(keys.listed())} paired)", flush=True)
    # The double-check for a body that runs only the wake word, on this machine's models, shared by every room: each
    # room's trigger hands it the room's own journal, so its wakes are kept there.
    checker, _ = make_trigger(cfg, False, root, None)
    here = BodiesHere(Path(store.folder))

    def tell_gone(text: str) -> None:
        from .maintainers import tell

        if not tell(cfg, store, text):
            print(f"(bodies: no maintainer's chat to tell: {text})", flush=True)

    absence = BodyAbsence(tell_gone, cfg.bodies.gone_tell_minutes * 60)

    def room(device: str) -> None:
        assistant = None
        while True:
            link = listener.connected(device)
            name = keys.room_of(device) or device
            # A recorder of its own: its speech detector and end-of-turn model keep state through an utterance.
            body = RemoteBody(link, sample_rate, make_recorder(cfg, root), checker)
            rooms.connected(name, True)
            here.mark(device, name, True)
            absence.connected(name)
            try:
                if assistant is None:
                    assistant = assistant_for(body, name, None)
                else:
                    assistant.body = body
                body.trigger.journal = assistant.journal  # its wakes kept with its room's
                run(assistant, f"Waiting for its name in the {name}...")
            except BodyGone as e:
                print(f"(the {name}'s body went: {e}; waiting for it to come back)", flush=True)
            except Exception:  # noqa: BLE001 - one room's failure is never another's, nor TARS's
                traceback.print_exc()
                time.sleep(3)
            finally:
                rooms.connected(name, False)
                here.mark(device, name, False)
                absence.gone(name)

    def watch() -> None:
        served: set[str] = set()
        while True:
            try:
                listed = keys.listed()
                for row in listed:
                    if row["device"] not in served:
                        served.add(row["device"])
                        absence.gone(row["room"])  # not here until it connects
                        threading.Thread(
                            target=room, args=(row["device"],), daemon=True, name=f"room {row['room']}"
                        ).start()
                absence.check({row["room"] for row in listed})
            except Exception as e:  # noqa: BLE001 - tried again
                print(f"(bodies: couldn't read the paired bodies: {e!r})", flush=True)
            time.sleep(BODIES_RECHECK_S)

    def page(hello) -> None:
        """A web page's room: from its arrival until it goes. Never waited for again: a new page is a new ticket."""
        name = page_room(hello)
        link = listener.connected(hello.device, timeout=5)
        if link is None:
            return
        rooms.page(name)
        try:
            # A call takes its turns by Flux (calls.py): it needs none of the recorder's models.
            recorder = None if hello.kind == "phone" else make_recorder(cfg, root)
            body = RemoteBody(link, sample_rate, recorder, checker)
            assistant = assistant_for(body, name, hello)
            body.trigger.journal = assistant.journal
            if hello.kind == "phone":
                if call is not None:
                    call(assistant, link)
                else:
                    print("(a phone call needs [stt] provider = flux, and its key)", flush=True)
                return
            run(assistant, f"Waiting for a tap on {name}...")
        except BodyGone:
            print(f"({name} closed)", flush=True)
        except Exception:  # noqa: BLE001 - a page's failure is never a room's, nor TARS's
            traceback.print_exc()
        finally:
            link.close()
            rooms.remove(name)

    def pages() -> None:
        while True:
            hello = listener.pages.get()
            threading.Thread(target=page, args=(hello,), daemon=True, name=f"page {hello.device}").start()

    threading.Thread(target=watch, daemon=True, name="bodies").start()
    threading.Thread(target=pages, daemon=True, name="pages").start()
    if listener.ssl_port:
        print(f"(bodies: the Talk page's wss:// on port {listener.ssl_port})", flush=True)


def page_room(hello) -> str:
    """A web page's room: its person's, told apart from any other page ("Stacey on the web 3f9a", "the web 3f9a")."""
    from .signin import shown

    if hello.kind == "phone":
        return f"{shown(hello.person)} on the phone" if hello.person else "the phone"
    who = f"{shown(hello.person)} on the web" if hello.person else "the web"
    return f"{who} {hello.device.removeprefix('web-')[:4]}"


def _ssl_context(cfg: Config, root: Path):
    """The web UI's certificate, for the Talk page's wss://; None without one (a page over http may use ws://)."""
    if not cfg.web.tls_cert:
        return None
    import ssl

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(root / cfg.web.tls_cert, root / cfg.web.tls_key)
    return context


BODIES_RECHECK_S = 30.0
BODIES_FILE = "bodies.json"  # in the event log's folder: which bodies are connected, for the Status page


class BodiesHere:
    """Which bodies are connected now, and since when, written for the web UI (another process) to show: the voice
    process alone knows. Rewritten whole on each change."""

    def __init__(self, folder: Path):
        self._path, self._lock, self._now = folder / BODIES_FILE, threading.Lock(), {}

    def mark(self, device: str, room: str, connected: bool) -> None:
        with self._lock:
            self._now[device] = {"room": room, "connected": connected, "since": time.time()}
            data = json.dumps(self._now).encode()
        try:
            atomic_write(self._path, data)
        except OSError as e:  # only the Status page's view of it
            print(f"(bodies: couldn't note who's connected: {e!r})", flush=True)


class BodyAbsence:
    """Which paired bodies' rooms TARS can't hear in, and for how long: one gone `after_s` (or not back that long
    after TARS starts) is told once through `tell`, and its coming back is told too, only then. `check` is called
    now and then (the bodies' watch)."""

    def __init__(self, tell, after_s: float, clock=time.monotonic):
        self._tell, self._after, self._clock = tell, after_s, clock
        self._lock, self._gone, self._told = threading.Lock(), {}, set()

    def gone(self, room: str) -> None:
        with self._lock:
            self._gone.setdefault(room, self._clock())

    def connected(self, room: str) -> None:
        with self._lock:
            self._gone.pop(room, None)
            told = room in self._told
            self._told.discard(room)
        if told:
            self._tell(f"The {room}'s speaker is back on the network: I can hear the {room} again.")

    def check(self, paired: set[str]) -> None:
        """Tells what's due, of the rooms still `paired` (one unpaired is forgotten)."""
        now = self._clock()
        with self._lock:
            for room in set(self._gone) - paired:
                del self._gone[room]
            self._told &= paired
            if self._after <= 0:
                return
            due = [room for room, since in self._gone.items() if room not in self._told and now - since >= self._after]
            self._told.update(due)
        for room in due:
            minutes = max(1, round(self._after / 60))
            self._tell(
                f"I can't hear the {room}: its speaker has been off the network for {minutes} "
                f"minute{'s' if minutes > 1 else ''}. "
                "Unplugging it and plugging it back in usually brings it back."
            )


def bodies_here(folder: Path) -> dict:
    """What BodiesHere last wrote: device: {room, connected, since}; {} if nothing has (no rooms, or not yet)."""
    try:
        data = json.loads((folder / BODIES_FILE).read_text())
    except OSError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def main_room(cfg: Config, store) -> str:
    """The main room ([bodies] main_room): where what's for nobody in particular is said."""
    if cfg.bodies.main_room.strip():
        return cfg.bodies.main_room.strip()
    if cfg.audio.enabled or not cfg.bodies.enabled:
        return cfg.bodies.room
    from .bodykeys import BodyKeys

    paired = BodyKeys(store).listed()
    return paired[0]["room"] if paired else cfg.bodies.room


def make_speaker_id(cfg: Config, root: Path):
    from .speaker import SpeakerID

    return SpeakerID(root / cfg.speaker.model, root / cfg.speaker.voiceprints, cfg.speaker.threshold)


def make_health(cfg: Config, root: Path, log: EventLog) -> Callable[[], Report]:
    """What the web UI's Status page shows, as it is when asked (health.py)."""
    from .check import service_checks, systemd_state
    from .health import Health, Services, expected

    services = Services(lambda: service_checks(cfg, root).listed())
    cap = cfg.usage.monthly_cap_usd
    return Health(log, expected(cfg), services, systemd_state, backup_enabled=cfg.backup.enabled, cap_usd=cap).report


def make_reminders(cfg: Config, household: Household, push_to_talk: bool):
    """The voice's reminder tools, over the household's reminders, which need the event log to keep them in; and the
    wake loop to say them: not with push-to-talk, which waits on Enter instead. Waiting until someone's back needs
    their voiceprint, or their phone (the household's presence)."""
    if push_to_talk or cfg.wake.mode == "push-to-talk" or household.reminders is None:
        return None
    voices = household.speaker_id.names if household.speaker_id else list
    return reminder_tools(household.reminders, voices, household.presence, callable_people(cfg, household.root))


def callable_people(cfg: Config, root: Path) -> list[str]:
    """Whom TARS can call on the phone (docs/phone.md#tars-calling-you): TARS_PHONE_PERSON, then TARS_PHONE_OTHERS,
    once .env has what placing a call needs."""
    from .ringing import others

    env = dotenv_values(root / ".env")
    needed = ("TARS_PHONE_URL", "TWILIO_ACCOUNT_SID", "TARS_PHONE_NUMBER", "TARS_PHONE_PERSON")
    if not cfg.bodies.enabled or not all((env.get(n) or "").strip() for n in needed):
        return []
    try:
        more = others(env)
    except ValueError as e:  # and voice-assistant-phone doesn't start with it
        print(f"(phone: {e})", flush=True)
        return []
    return [env["TARS_PHONE_PERSON"].strip(), *more]


def reminder_tools(reminders, voices, presence=None, calls=()):
    """The brain's reminder tools, knowing people by `voices` (a callable) and, with `presence`, by their phone.
    `calls`: whom TARS can call (callable_people)."""
    from .reminders import ReminderTools

    if presence is None:
        return ReminderTools(reminders, voices=voices, calls=calls)
    phones, is_home = (lambda: presence.phones), presence.board.is_home
    return ReminderTools(reminders, voices=voices, phones=phones, is_home=is_home, calls=calls)


def house_commands(cfg: Config, root: Path, home):
    """[home] commands_on_pi: the house's devices as phrases, their replies, and Vosk to hear them offline; None when
    it's off or there's nothing to command."""
    if not (cfg.home.commands_on_pi and home and home.devices):
        return None
    from .commands import WITTY_FROM_HUMOR, Commands, HouseCommands, Replies, device_words, vosk_hearing

    commands = Commands(device_words(home.devices))
    replies = Replies({name: d.display for name, d in home.devices.items()}, cfg.llm.humor >= WITTY_FROM_HUMOR)
    hear = None
    if cfg.home.commands_offline:
        try:
            hear = vosk_hearing(commands.grammar(), root / "models")
        except Exception as e:  # noqa: BLE001 - commands still work from the cloud's transcript
            print(f"(house commands: no listening on the Pi without the cloud: {e!r})")
    print(f"(house commands: {sum(c is not None for c in commands.phrases.values())} phrases, handled on the Pi)")
    return HouseCommands(commands, replies, home.call, hear)


def local_first(cfg: Config, root: Path, commands):
    """[home] local_first: speech to text that hears a house command on the Pi before sending anything to the cloud;
    the cloud's endpoint for whole recordings takes the rest. Without Vosk, there's nothing to hear it with first."""
    from .commands import LocalFirstTranscriber

    if commands.hear is None:
        raise ConfigError("[home] local_first needs Vosk on this machine to hear house commands (see the log above).")
    env = root / ".env"
    keys = env_keys(env)
    cfg, _ = with_keys(cfg, keys)
    client = make_openai_client(env) if OPENAI_KEY in keys else None
    whole = make_recording_transcriber(cfg, env, client, spoken=True)
    commands.local_first = True
    print("(house commands: heard on the Pi first; the cloud hears only what isn't one)")
    return LocalFirstTranscriber(commands.hear, commands.commands.match, whole)


def make_presence(cfg: Config, root: Path, events):
    """[presence] (presence.Presence) when it's on, who's home kept in the event log; None otherwise. It only reads
    the board until the assistant's watch() asks the routers."""
    if not cfg.presence.enabled:
        return None
    from .presence import make_presence as presence_from

    env = root / ".env"
    return presence_from(cfg.presence, events.store, lambda name: dotenv_values(env).get(name) or None)


def start_presence(cfg: Config, root: Path, presence, reminders=None, came_in=None) -> None:
    """The assistant's: asks the routers from now on, listens to the doors' locks and sensors, and says waiting
    messages once their person is home, or as they come in by a door. `came_in(names, door)`: told then too (the
    skills' clock, so a "welcome home" runs at once)."""
    if presence is None:
        return
    from .hub import HubEvents
    from .reminders import came_in as messages_on_coming_in
    from .reminders import on_arrival

    for line in presence.left_out:
        print(f"(presence: leaving out {line}; until it's back nobody is marked out; see docs/presence.md)")
    # The brain's side: what it does when someone comes home, or in by a door.
    events = HubEvents()
    if reminders:
        events.on("came_in", messages_on_coming_in(reminders.reminders, cfg.presence.quiet))
        events.on("home", on_arrival(reminders.reminders, quiet=cfg.presence.quiet))
    events.on("came_in", came_in)
    # The hub's side: the routers and the doors, which tell the brain through `events`.
    doors = make_doors(cfg, presence, lambda names, door: events.emit("came_in", names, door))

    def changed(person: str, home: bool) -> None:
        if doors:
            doors.phone_came_home(person, home)
        events.emit("home", person, home)

    watcher = presence.watch(changed if doors or events.wanted("home") else None)
    if watcher:
        print(f"(presence: asking {len(presence.routers)} router(s) every {presence.every_s:.0f} s)")
    if doors:
        doors.watcher = watcher
        if watcher is None:
            print("(doors: no router to watch, so the doors are only recorded: nobody is marked home by them)")
        listen_to_doors(cfg, root, doors)
        follow_door_sensors(cfg, root, doors)


def make_doors(cfg: Config, presence, came_in=None):
    """[[presence.doors]]: what their locks say is kept, and learned from; None without any."""
    if not cfg.presence.doors:
        return None
    from . import maintainers
    from .doors import DoorLog, Doors

    store = presence.board.store
    return Doors(
        DoorLog(store, presence.people),
        None,
        lambda text: maintainers.tell(cfg, store, text),
        came_in=came_in,
    )


def follow_door_sensors(cfg: Config, root: Path, doors) -> None:
    """Each [[presence.doors]] sensor, followed in Home Assistant from now on (doors.Doors.sensed)."""
    sensors = {d["sensor"]: d["name"] for d in cfg.presence.doors if d.get("sensor")}
    if not sensors:
        return
    from .hass import follow
    from .home import TOKEN_KEY

    token = dotenv_values(root / ".env").get(TOKEN_KEY)
    if not (cfg.home.url and token):
        print(f"(doors: the door sensors are read from Home Assistant: set [home] url, and {TOKEN_KEY} in .env)")
        return

    def changed(entity: str, state: str) -> None:
        if state in ("on", "off"):
            doors.sensed(sensors[entity], state == "on")

    doors.sensors = set(sensors.values())  # a lock letting someone in, and its sensor silent: doors.check_sensors
    # moves_only: Home Assistant restarting, or the sensor heard again after a while, isn't the door moving.
    run = functools.partial(follow, cfg.home.url, token, list(sensors), changed, moves_only=True)
    threading.Thread(target=run, daemon=True, name="door-sensors").start()


def listen_to_doors(cfg: Config, root: Path, doors) -> None:
    """Listens to the locks on the broker, from now on: the log says when it's listening, and the maintainers are
    told if it can't for long (doors.Link)."""
    from .doors import Link, listen

    mqtt = cfg.presence.mqtt
    password = None
    if mqtt.get("secret"):
        password = dotenv_values(root / ".env").get(mqtt["secret"]) or None
        if password is None:
            print(f"(doors: leaving out the MQTT broker at {mqtt['address']}: no {mqtt['secret']} in .env)")
            return
    try:
        import paho.mqtt.client  # noqa: F401 - the door extra
    except ImportError:
        print("(doors: off: listening to the locks needs the door extra: uv sync --extra door)")
        return
    names = ", ".join(d["name"] for d in cfg.presence.doors)
    print(f"(doors: connecting to the MQTT broker at {mqtt['address']}, for the {names})")
    doors.link = Link(mqtt["address"], names, doors.tell)
    listen(mqtt, password, cfg.presence.doors, doors.heard, doors.link)
    doors.start()


def make_chat_when_out(cfg: Config, presence, reminders):
    """With [presence] and [telegram]: a reminder due aloud for someone who's out goes to their chat instead."""
    if not (presence and reminders and cfg.telegram.enabled and cfg.telegram.people):
        return None
    from .reminders import ChatWhenOut

    return ChatWhenOut(reminders.reminders, presence.board.is_out, cfg.telegram.people)


def make_home(
    cfg: Config, root: Path, announce=None, presence=None, speaker=None, mic=None, events=None, background=False,
    store=None,
):  # fmt: skip
    """The devices in the house, as [home] lists them, with "who's home" given `presence`, TARS's own speaker given
    `speaker` (own_speaker's) and its microphone given `mic` (a chat's), as a HomeTools, or None. Like every service,
    optional: one that can't be made (no token, a missing extra, a plugin's own problem) is left out with a line saying
    why. `announce(line)`: how TARS says something on its own, later (how a task on the TV went). `store`: the event
    database's, to add, rename and take out devices by asking (devices.py); None: the devices are as they are."""
    if not (cfg.home.devices or cfg.home.url or presence or speaker or mic):
        return None
    from .androidtv import make_tv_agent
    from .home import Context, build, plain

    if announce is not None:
        say = announce

        def announce(line: str) -> None:
            say(plain(line))

    env = root / ".env"
    context = Context(root, lambda name: dotenv_values(env).get(name) or None, announce=announce)
    context.maintainers = list(cfg.household.maintainers)
    # `background`: this process (the voice assistant's) watches devices, and tells the maintainers through `events`.
    context.background = background
    if events is not None:  # None: a house that tells the maintainers nothing (a chat's, a typed question's)
        from .maintainers import tell

        def tell_maintainers(text: str) -> None:
            if not tell(cfg, events.store, text):
                print(f"(no maintainer's chat to tell: {text})")

        context.tell = tell_maintainers
    context.tv_agent = functools.partial(make_tv_agent, cfg, env, announce) if announce else None
    extra = {}
    if presence:
        from .presence import DEVICE, WhoIsHome

        extra[DEVICE] = WhoIsHome(presence.board, presence.away_after_min)
    for own in (speaker, mic):
        if own:
            extra[own.name] = own
    for device in auto_lock_devices(cfg, root):
        extra[device.name] = device
    built = build(cfg.home, context, extra)
    if built.tools:
        from .hub import HubHomeAssistant, behind_hub

        hub = behind_hub(built.tools, context.hass)  # the house reached through the hub (docs/house-hub.md)
        if store is not None and cfg.household.maintainers:
            tools = built.tools
            from .devices import DevicesTool

            hass = HubHomeAssistant(hub) if context.hass is not None else None
            tools.keep(DevicesTool(device_keeper(cfg, store), hass, hub.look, lambda: set(tools.devices)))
    if built.tools and (asked := {d["entity"]: a for d, _, _, a in auto_locks(cfg, root)}):
        built.tools.unlock_asked = lambda entity: asked[entity].mark() if entity in asked else None
    for name, why in built.unavailable.items():
        print(f"(home: the {name} isn't connected: {why}; see docs/home.md)")
    if built.tools and built.tools.devices:
        print(f"(home: the house has {', '.join(built.tools.devices)})")
    if built.tools and built.tools.ha:
        print("(home: and all of Home Assistant, with the home_assistant tool)")
    return built.tools


def device_keeper(cfg: Config, store):
    """Changes to the devices TARS keeps (devices.Keeper), each used once TARS has restarted."""
    from .devices import Devices, Keeper
    from .settings import restart_soon

    return Keeper(Devices(store), cfg.home, cfg.household.maintainers, restart_soon)


def tv_watch(cfg: Config, home):
    """The TVs in earshot of this machine's microphone ([home] tvs), watched in the background, or None."""
    names = [n.strip().lower() for n in cfg.home.tvs]
    if not (names and home):
        return None
    missing = [n for n in names if n not in home.devices]
    if missing:
        print(f"(home: tvs names {', '.join(missing)}, not in the house; see docs/home.md#tvs)")
    from .tvwatch import TvWatch

    watch = TvWatch(lambda: [home.devices[n] for n in names if n in home.devices], cfg.home.pause_tvs).start()
    print(f"(home: watching the {', '.join(n for n in names if n not in missing)}: a wake over them is greeted at once"
          + (", and they're paused while we talk)" if cfg.home.pause_tvs else ")"))  # fmt: skip
    return watch


def auto_locks(cfg: Config, root: Path) -> list[tuple[dict, object, object, object]]:
    """Each lock in [home] with auto_lock and its door sensor: (its [[home.devices]], autolock.Settings,
    autolock.Off, autolock.Asked)."""
    from .autolock import Asked, Off, Settings

    found = []
    for d in cfg.home.devices:
        settings = Settings.of(d.get("auto_lock"))
        if settings and d.get("door") and str(d.get("entity", "")).startswith("lock."):
            folder = root / cfg.learning.folder
            found.append((d, settings, Off(folder, d["entity"]), Asked(folder, d["entity"])))
    return found


def auto_lock_devices(cfg: Config, root: Path) -> list:
    """The home tool's "<door> auto-lock" for each lock with one: on, or off for a while."""
    from .autolock import AutoLockDevice

    return [AutoLockDevice(d["name"].strip(), settings, off) for d, settings, off, _ in auto_locks(cfg, root)]


def start_auto_locks(cfg: Config, root: Path, say, presence=None, events=None, home=None) -> None:
    """The assistant's: locks each lock with auto_lock once its door is shut (autolock.py). `say(text)`: aloud at
    home. `home`: the house's tools (HomeTools), whose lock it holds to lock, as they do to change anything."""
    locks = auto_locks(cfg, root)
    if not locks:
        return
    from .autolock import AutoLock
    from .hass import HomeAssistant, follow
    from .home import TOKEN_KEY
    from .maintainers import tell
    from .reminders import MESSAGE, TELEGRAM, VOICE, NewReminder, Reminders

    token = dotenv_values(root / ".env").get(TOKEN_KEY)
    if not (cfg.home.url and token):
        print(f"(auto-lock: off: it works the lock through Home Assistant: set [home] url, and {TOKEN_KEY} in .env)")
        return
    store = events.store

    def post(text: str) -> None:
        """To everyone's Telegram chat."""
        for name in cfg.telegram.people if cfg.telegram.enabled else []:
            try:
                Reminders(store).add(
                    NewReminder(MESSAGE, text, for_name=name, due=time.time(), needs_ack=False, max_tries=1),
                    set_via=VOICE,
                    channel=TELEGRAM,
                    phones=[name],
                )
            except ValueError as e:
                print(f"(auto-lock: couldn't post to {name}: {e})")
        if not (cfg.telegram.enabled and store):
            say(text)

    def tell_maintainers(text: str) -> None:
        if not (store and tell(cfg, store, text)):
            print(f"(auto-lock: no maintainer's chat to tell: {text})")

    def anyone_home() -> bool | None:
        if not presence:
            return None
        states = [s.home for s in presence.board.states().values()]
        return True if any(states) else False if states and all(h is False for h in states) else None

    # The brain's side says, posts and tells; auto-lock, on the hub's, emits.
    from .hub import HubEvents

    events = HubEvents()
    events.on("said", say)
    events.on("posted", post)
    events.on("maintainers", tell_maintainers)

    def emit(kind: str):
        return lambda text: events.emit(kind, text)

    changing = home.changing if home else None
    for d, settings, off, asked in locks:
        hass = HomeAssistant(cfg.home.url, token)
        entity = d["entity"]

        def read(e: str, hass=hass) -> str:
            return str(hass.state(e).get("state", ""))

        def lock(hass=hass, entity=entity) -> bool:
            return hass.call("lock.lock", {"entity_id": entity})

        auto = AutoLock(
            d["name"].strip(), entity, d["door"], settings, off, read, lock, emit("said"), emit("posted"),
            emit("maintainers"), anyone_home,
            asked=asked, changing=changing,
        )  # fmt: skip
        auto.start(
            lambda entities, changed, subscribed: follow(
                cfg.home.url, token, entities, changed, unknown_too=True, on_subscribed=subscribed
            )
        )


def make_skills(events):
    """What TARS is taught to do (skills.py), in the event database."""
    from .skills import make

    return make(events)


def follow_devices(cfg: Config, root: Path, home, clock) -> None:
    """The house's devices, followed in Home Assistant from now on, for the skills that wait on one (Clock.saw). With
    no Home Assistant, the clock's own looks are all there is."""
    from .hass import follow
    from .home import TOKEN_KEY

    token = dotenv_values(root / ".env").get(TOKEN_KEY)
    if not (home and cfg.home.url and token):
        return
    live = home.hub.live(clock.saw) if home.hub else None
    if live is None:
        return
    run = functools.partial(
        follow, cfg.home.url, token, live.entities, lambda entity, state: None, on_subscribed=live.seed, on_new=live.new
    )
    threading.Thread(target=run, daemon=True, name=f"skill devices ({clock.say})").start()


def skill_clock(
    skills, say: str, home=None, presence=None, myself=None, cfg: Config | None = None, root: Path | None = None
):
    """The clock for the skills that run by themselves and say what they have to `say` ("aloud": the voice's TARS;
    "chat": the Telegram service's, skills.ALOUD and CHAT), or None without skills. They're read again on every
    tick, so one taught a minute ago is kept to. With `home` (a HomeTools) and `presence`, it also watches the
    devices and who's home for the skills that run on something happening, and a trigger saved is checked against
    the devices and people there are. With `myself` (myself.py), the skills that run on TARS being updated are told
    when it is, and what changed. The one-offs are shared between the two: each is run by the process that answers
    where it was asked while that one's heartbeat says it's running, and otherwise by this one (skills.OneOffs)."""
    from .events import person_key
    from .health import running
    from .home import Request
    from .skills import Clock, OneOffs

    if not skills:
        return None
    folder = skills.store.folder
    one_offs = OneOffs(skills, say, lambda process: running(folder, process))
    people = status = came_by = None
    if presence:
        names = presence.board.people.names  # by person_key: as they're written

        def people() -> dict[str, bool | None]:
            return {names[key]: state.home for key, state in presence.board.states().items()}

        def came_by(name: str) -> str | None:
            state = presence.board.states().get(person_key(name))
            return state.via if state and state.home else None

        skills.people = lambda: set(names)
    if home:

        def status(device: str) -> str:
            return home.call({"device": device, "action": "status"}, Request())

        skills.devices, skills.status = (lambda: set(home.devices)), status
        skills.past = lambda device, start, end: home.devices[device].past(start, end)
    came_in = {}
    if presence:
        from .doors import DoorLog

        log = DoorLog(presence.board.store, presence.people)

        def since(after_id: int) -> list[dict]:
            return [r | {"person": names.get(r["person"], r["person"])} for r in log.came_in_since(after_id)]

        came_in = {"came_in": since, "last_came_in": log.last_id}
    updates = {}
    if myself:
        updates = {"version": myself.version, "between": myself.between}
        updates |= {"seen": skills.seen_version, "see": skills.see_version}
    clock = Clock(
        skills.all,
        say,
        people=people,
        came_by=came_by,
        status=status,
        record=skills.ran,
        one_offs=one_offs,
        **updates,
        **came_in,
    )
    if cfg and root:
        follow_devices(cfg, root, home, clock)
    return clock.start()


def own_speaker(cfg: Config):
    """With [home] own_speaker, TARS's own speaker as a device of the voice's (volume.py), or None, saying why, when
    its volume can't be read or set."""
    if not cfg.home.own_speaker:
        return None
    from .home import HomeError
    from .volume import DEVICE, OwnVolume, speaker_mixer

    try:
        return OwnVolume(speaker_mixer(cfg.audio.output_device))
    except HomeError as e:
        print(f"(home: {DEVICE} isn't connected: {e}; see docs/home.md)")
        return None


def chat_home(cfg: Config, root: Path, presence=None, events=None, announce=None):
    """The house as a Telegram chat has it: all the voice's, worked the same way, with who's home given `presence`
    and TARS's own speaker; unlocking only for [home] unlock_chats (home.py). `announce(line)`: how a task on the TV
    tells the chat that asked how it went. With `events`, the event log the assistant's socket is beside, TARS's
    microphone too, to mute and unmute it from afar: in a chat, "mute yourself" is about it, not the speaker."""
    mic = None
    if events:
        from .mic_mute import MicMute

        mic = MicMute(events.store.folder)
    store = events.store if events else None
    return make_home(cfg, root, announce, presence, own_speaker(cfg), mic, store=store)


def ask_to_say(folder: Path, text: str) -> None:
    """Has the assistant say `text` aloud at home, word for word (its "say" op, over control.py)."""
    from .control import ask

    ask(folder, "say", text=text)


def brains(cfg: Config, root: Path, typed: bool = False, reminders=None, home=None, browser=None, feeds=None,
           skills=None, myself=None, pages=None, memory=None, connect=None) -> Callable[[], Brain]:  # fmt: skip
    """What makes the brain make_pipeline makes, with the same tools: one for each room (rooms.py), whose
    conversations are their own."""
    env = root / ".env"
    keys = env_keys(env)
    cfg, _ = with_keys(cfg, keys)
    client = make_openai_client(env) if OPENAI_KEY in keys else None
    from .attached import ask_for_a_photo

    chats = list(cfg.telegram.people) if cfg.telegram.enabled and client is not None else []
    rules = ask_for_a_photo(chats)  # what it can't see from here, it asks to be sent in a chat
    return lambda channel="": make_brain(
        client,
        brain_config(cfg, typed=typed),
        env,
        reminders,
        channel_rules="\n\n".join(r for r in (rules, channel) if r),
        home=home,
        browser=browser,
        feeds=feeds,
        skills=skills,
        myself=myself,
        tools=[t for t in (pages, connect) if t],
        memory=memory,
    )


def make_approvals(cfg: Config, root: Path, folder: Path):
    """What asks in the caller's Telegram chat before a call does anything that needs it (approvals.py); None without
    [telegram], or its token."""
    from .approvals import Approvals
    from .config import TELEGRAM_KEY
    from .telegram import Bot

    token = dotenv_values(root / ".env").get(TELEGRAM_KEY)
    if not (cfg.telegram.enabled and token):
        return None
    bot = Bot(token)
    chats = {name.strip().lower(): chat for name, chat in cfg.telegram.people.items()}

    def post(chat: int, text: str, buttons: list[tuple[str, str]]) -> None:
        if buttons:
            bot.send_buttons(chat, text, buttons, preview=False)
        else:
            bot.send(chat, text)

    return Approvals(folder, lambda person: chats.get((person or "").strip().lower()), post)


def phone_telegram(cfg: Config, root: Path, folder: Path, person: str | None):
    """For phone.py: (tell(text), ask(what, do)) in `person`'s Telegram chat, the second with Approve and Cancel (as
    approvals.py asks, its taps coming back through the Telegram service); (None, None) without a chat for them."""
    from .approvals import Approvals
    from .config import TELEGRAM_KEY
    from .telegram import Bot

    token = dotenv_values(root / ".env").get(TELEGRAM_KEY)
    chats = {name.strip().lower(): chat for name, chat in cfg.telegram.people.items()}
    chat = chats.get((person or "").strip().lower())
    if not (cfg.telegram.enabled and token and chat):
        return None, None
    bot = Bot(token)

    def post(to: int, text: str, buttons: list[tuple[str, str]]) -> None:
        if buttons:
            bot.send_buttons(to, text, buttons, preview=False)
        else:
            bot.send(to, text)

    approvals = Approvals(folder, lambda _: chat, post, wait_s=UNLOCK_WAIT_S, clear=False)
    return (lambda text: bot.send(chat, text)), (lambda what, do: approvals.ask(person, "", what, do))


def make_calls(
    cfg: Config, root: Path, folder: Path, new_brain=None, keyterms: Callable[[], list[str]] = list
) -> Callable | None:
    """What holds a phone call (calls.py): (assistant, link). None without Flux, which hears it. `new_brain()`: another
    brain like a call's. `keyterms()`: the household's own words (people, devices), for Flux to lean towards.
    `folder`: the event log's, where taps that approve something come back."""
    env = root / ".env"
    keys = env_keys(env)
    cfg, _ = with_keys(cfg, keys)
    if cfg.stt.provider != "flux" or DEEPGRAM_KEY not in keys:
        return None
    from .calls import CallConversation
    from .stt import FluxCall

    key = api_key(env, DEEPGRAM_KEY)

    approvals = make_approvals(cfg, root, folder)

    def hold(assistant, link) -> None:
        def listen(event) -> FluxCall:
            return FluxCall(key, cfg.stt, event, tuple(keyterms()))

        CallConversation(assistant, link, listen, new_brain, approvals).hold()

    return hold


def make_pipeline(
    cfg: Config,
    root: Path,
    typed: bool = False,
    reminders=None,
    home=None,
    browser=None,
    feeds=None,
    skills=None,
    myself=None,
    pages=None,
    memory=None,
    connect=None,
):
    """The cloud stages, as config.toml picks them: (transcriber, brain, voice); no transcriber for typed questions.
    With `reminders` (a ReminderTools), the brain can set them and knows what's set; with `home` (a HomeTools), it
    can work the devices in the house; with `browser` (browser/errands.py's BrowseTool), it can send TARS on errands;
    with `feeds` (feeds.py), it reads and manages the RSS feeds people follow; with `skills` (skills.py), it's taught
    skills and preferences, and knows them; with `myself` (myself.py), it knows itself; with `pages` (pages.py), it
    reads the page a link goes to; with `memory` (memory.py), it knows each person and the household;
    with `connect` (connecting.py), it puts people through to each other on the phone."""
    from .stt import (
        PARAKEET_FOLDER,
        DeepgramTranscriber,
        FallbackTranscriber,
        FluxTranscriber,
        LocalTranscriber,
        OpenAITranscriber,
    )

    env = root / ".env"
    keys = env_keys(env)
    cfg, _ = with_keys(cfg, keys)
    client = make_openai_client(env) if OPENAI_KEY in keys else None
    brain = brains(cfg, root, typed, reminders, home, browser, feeds, skills, myself, pages, memory, connect)()
    voice = make_voice(cfg, env, client, root)
    if typed:
        return None, brain, voice
    if cfg.stt.provider == "local":
        return home_transcriber(cfg) or LocalTranscriber(cfg.stt, folder=root / PARAKEET_FOLDER), brain, voice
    if cfg.stt.provider == "openai":
        return OpenAITranscriber(client, cfg.stt), brain, voice
    key = api_key(env, DEEPGRAM_KEY)
    if cfg.stt.provider == "flux":
        streaming = FluxTranscriber(key, cfg.stt, has_backup=client is not None)
    else:
        streaming = DeepgramTranscriber(key, cfg.stt)
    if client is None:
        return streaming, brain, voice
    backup = OpenAITranscriber(client, dataclasses.replace(cfg.stt, model=OPENAI_STT_MODEL))
    return FallbackTranscriber(streaming, backup), brain, voice


def make_voice(cfg: Config, env: Path, client=None, root: Path | None = None):
    """TARS's voice, as config.toml picks it (already cut down to the keys in `env`), with its effect. `client`:
    OpenAI's, for its voices; `root`: where models/piper/ is, for Piper's (`env`'s folder if not given)."""
    from .effects import apply_effect
    from .tts import PIPER_FOLDER, CartesiaSpeech, DeepgramSpeech, OpenAISpeech, PiperSpeech

    if cfg.tts.provider == "piper":
        speech = PiperSpeech(cfg.tts, (root or env.parent) / PIPER_FOLDER)
    elif cfg.tts.provider == "local":
        from openai import OpenAI

        speech = OpenAISpeech(OpenAI(base_url=cfg.tts.local_url, api_key="local"), cfg.tts, at_home=True)
    elif cfg.tts.provider == "deepgram":
        speech = DeepgramSpeech(api_key(env, DEEPGRAM_KEY), cfg.tts)
    elif cfg.tts.provider == "cartesia":
        speech = CartesiaSpeech(api_key(env, CARTESIA_KEY), cfg.tts)
    else:
        speech = OpenAISpeech(client or make_openai_client(env), cfg.tts)
    return apply_effect(speech, cfg.tts.effect)


def make_recording_transcriber(cfg: Config, env: Path, client, spoken: bool = False) -> Transcriber:
    """Speech to text for a whole recording (a voice message), with the services make_pipeline picks for the voice at
    home: Deepgram's endpoint for whole recordings, with OpenAI's `client` as the backup, or whichever of the two
    there's a key for. `spoken`: a request said aloud ([home] local_first), with a spoken turn's waits rather than a
    voice message's, and the backup asked too when Deepgram is slow to answer. `cfg` has been through with_keys."""
    import httpx

    from .stt import (
        FILE_TIMEOUT_S,
        PARAKEET_FOLDER,
        SPOKEN_FILE_TIMEOUT_S,
        DeepgramFileTranscriber,
        FallbackTranscriber,
        HedgedTranscriber,
        LocalTranscriber,
        OpenAITranscriber,
    )

    if cfg.stt.provider == "local":
        return home_transcriber(cfg, spoken) or LocalTranscriber(
            cfg.stt, preload=spoken, folder=env.parent / PARAKEET_FOLDER
        )
    if client is not None:
        # A voice message is a few minutes of audio, not one request; spoken, someone is waiting, so no retry.
        spoken_wait = {"timeout": OPENAI_TIMEOUT_S, "max_retries": 0}
        client = client.with_options(**(spoken_wait if spoken else {"timeout": FILE_TIMEOUT_S}))
    if cfg.stt.provider == "openai":
        return OpenAITranscriber(client, cfg.stt)
    http = httpx.Client(timeout=SPOKEN_FILE_TIMEOUT_S) if spoken else None
    deepgram = DeepgramFileTranscriber(api_key(env, DEEPGRAM_KEY), cfg.stt, http)
    if client is None:
        return deepgram
    backup = OpenAITranscriber(client, dataclasses.replace(cfg.stt, model=OPENAI_STT_MODEL))
    return HedgedTranscriber(deepgram, backup) if spoken else FallbackTranscriber(deepgram, backup)


def make_myself(cfg: Config, root: Path, events, wishes=None):
    """TARS knowing itself (myself.py): its version, changes, docs, records and log. `wishes`: the process's own
    Wishes, if it has one; otherwise one is made for offering them."""
    from .myself import Myself

    wishes = wishes or make_wishes(cfg, root, events)
    return Myself(cfg, root, events, offer=wishes.offer if wishes else None)


def make_wishes(cfg: Config, root: Path, events):
    """The wish granter (wishes.py), with [wishes] on; None otherwise."""
    if not cfg.wishes.enabled:
        return None
    from .reminders import MESSAGE, TELEGRAM, VOICE, NewReminder, Reminders
    from .wishes import GitHub, GitHubError, Told, Wishes, running_has

    env = root / ".env"

    def github() -> GitHub:
        try:
            return GitHub(cfg.wishes.repo, api_key(env, cfg.wishes.secret))
        except ConfigError as e:
            raise GitHubError(str(e)) from None

    def person(name: str, via: str, text: str) -> None:
        # In their chat if they asked in one; otherwise the next time they're heard, never into an empty room.
        chat = via == "chat" and chat_of(cfg, name) is not None
        new = NewReminder(MESSAGE, text, for_name=name, due=time.time() if chat else None, needs_ack=False, max_tries=1)
        channel = TELEGRAM if chat else VOICE
        Reminders(events.store).add(new, set_via=channel, voices=[name], phones=[name], channel=channel)

    told = Told(lambda text, buttons: tell_maintainers(cfg, root, text, buttons), person)
    return Wishes(events.store, cfg.wishes, github, told, running_has(root))


def start_look_back(cfg: Config, root: Path, household) -> None:
    """TARS looking back on each conversation for what to remember (reflect.py), on a thread of its own, with
    [memory] look_back on and an OpenAI key; one process does it: the voice's, or a chat-only home's Telegram."""
    if not cfg.memory.look_back:
        return
    env = root / ".env"
    if OPENAI_KEY not in env_keys(env):
        print(
            f"(memory: without {OPENAI_KEY}, TARS doesn't learn from past conversations; what it already knows is "
            "still used)"
        )
        return
    from . import habits
    from .reflect import LookBack, openai_asker

    client, model, effort = make_openai_client(env), cfg.llm.model, cfg.llm.reasoning_effort
    ask, ask_habits = openai_asker(client, model, effort), openai_asker(client, model, effort, habits.SCHEMA, "habits")
    store, memory = household.events.store, household.memory
    looking = habits.Habits(household.skills, memory, ask_habits, time.time)
    LookBack(store, memory, ask, cfg.memory.look_back_minutes * 60, habits=looking).start()


def start_ideas(cfg: Config, root: Path, household) -> None:
    """TARS's own ideas (ideas.py), once a night on a thread of its own, with [wishes] ideas on and an OpenAI key; the
    same process as the look back. Offered with a Build it button when the wish granter is on, plainly when not."""
    if not cfg.wishes.ideas:
        return
    env = root / ".env"
    if OPENAI_KEY not in env_keys(env):
        print(f"(ideas: no {OPENAI_KEY}, so TARS doesn't look back on its day for ideas)")
        return
    from .ideas import SCHEMA, Ideas, docs_index
    from .reflect import openai_asker

    ask = openai_asker(make_openai_client(env), cfg.llm.model, cfg.llm.reasoning_effort, SCHEMA, "ideas")
    wishes = household.wishes
    readme = root / "README.md"

    def names() -> list[str]:
        return [*cfg.telegram.people, *cfg.presence.people, *cfg.household.maintainers]

    Ideas(
        household.events.store,
        ask,
        wishes.offer if wishes else None,
        lambda text: tell_maintainers(cfg, root, text),
        names,
        docs_index(readme.read_text()) if readme.exists() else "",
        cfg.wishes.ideas_a_night,
    ).start()


def make_repair(cfg: Config, root: Path, store):
    """Self-repair (repair.py), with [repair] notice on and an OpenAI key; None otherwise. Started by the process that
    looks back on conversations; the Telegram service only takes the taps."""
    if not cfg.repair.notice:
        return None
    env = root / ".env"
    if OPENAI_KEY not in env_keys(env):
        print(f"(repair: no {OPENAI_KEY}, so TARS doesn't go back over its conversations for what went wrong)")
        return None
    from .health import PROCESSES
    from .reflect import openai_asker
    from .repair import SCHEMA, TIDY_SCHEMA, Repair, git_changes, journal

    client = make_openai_client(env, BACKGROUND_TIMEOUT_S)
    ask = openai_asker(client, cfg.llm.model, cfg.llm.reasoning_effort, SCHEMA, "repair")
    tidy = openai_asker(client, cfg.llm.model, cfg.llm.reasoning_effort, TIDY_SCHEMA, "repair_tidy")
    log = journal([unit for _, unit in PROCESSES.values()])
    return Repair(
        store,
        ask,
        log,
        lambda text, rows: tell_maintainers(cfg, root, text, rows=rows),
        cfg.repair.morning_hour,
        tidy=tidy,
        changes=git_changes(root),
        readers=cfg.household.maintainers,
        most=cfg.repair.most_a_morning,
    )


def make_fixer(cfg: Config, root: Path, events, wishes=None):
    """The fixer (fixer.py), with [repair] fix on; None otherwise. Only the Telegram service has one: it takes the
    taps that queue fixes. `wishes`: the process's own, told when a wish the fixer built is installed or dropped."""
    if not cfg.repair.fix:
        return None
    from .fixer import INSTALLED, WISH, Fixer, private_words
    from .wishes import GitHub, GitHubError, running_has

    env = root / ".env"

    def github() -> GitHub:
        try:
            return GitHub(cfg.repair.repo, api_key(env, cfg.repair.secret))
        except ConfigError as e:
            raise GitHubError(str(e)) from None

    def secrets() -> tuple[str, str]:
        return api_key(env, cfg.repair.secret), api_key(env, cfg.repair.claude_secret)

    def private() -> tuple[list[str], list[str]]:
        local, shared = root / "config.local.toml", root / "config.toml"
        names = [*cfg.telegram.people, *cfg.presence.people, *cfg.household.maintainers]
        if cfg.speaker.enabled:
            from .speaker import voiceprint_names

            names += voiceprint_names(root / cfg.speaker.voiceprints)
        known = private_words(
            names, local.read_text() if local.exists() else "", shared.read_text() if shared.exists() else ""
        )
        return known, [word.strip() for word in cfg.repair.private_words if word.strip()]

    def done(fix: dict) -> None:
        if fix["kind"] == WISH and wishes is not None:
            wishes.built_at_home(int(fix["ref"]), fix["state"] == INSTALLED)

    return Fixer(
        events.store,
        cfg.repair,
        github,
        lambda text: tell_maintainers(cfg, root, text),
        secrets,
        private,
        running_has(root),
        Path.home() / ".local" / "share" / "tars-fixer",
        done,
    )


def start_repair(cfg: Config, root: Path, household) -> None:
    """Self-repair (repair.py) on a thread of its own: the same process as the look back."""
    if repair := make_repair(cfg, root, household.events.store):
        repair.start()


def own_mic(cfg: Config) -> str:
    """The room of this machine's own microphone (TARS's speakerphone), as speaker ID's voiceprints name mics."""
    from .rooms import MAIN

    return cfg.bodies.room if cfg.bodies.enabled else MAIN


def make_feeds(cfg: Config, events):
    """The feeds tool (feeds.py), in the event database."""
    from .feeds import make

    return make(cfg.feeds, events)


def make_pages(cfg: Config, events, browse=None):
    """The read_page tool (pages.py), in the event database, or None without one. `browse`: the brain's browse tool,
    for the pages the quick way can't read; never the house's own names (homenet.py)."""
    from .homenet import configured
    from .pages import make

    return make(events, browse, configured(cfg.web.allowed_hosts, cfg.home.url))


def make_connect(cfg: Config, root: Path, folder: Path | None, desk=None):
    """The connect tool (connecting.py): two people put through to each other, by the phone's service. None unless
    there are two TARS can call. `folder`: the event log's. `desk`: speakercall.Desk, for calls on the speaker here."""
    from functools import partial

    from . import control
    from .connecting import SOCKET, Connect

    people = callable_people(cfg, root)
    if folder is None or not cfg.reminders.enabled or len(people) < 2:
        return None
    return Connect(people, partial(control.ask, folder, socket_name=SOCKET), desk)


def make_brain(client, llm: LLMConfig, env: Path, reminders=None, **channel):
    """Qwen first, handing over to OpenAI's `client`, or OpenAI alone when no quick service is set up. `channel`:
    a chat's channel_rules and remind_tools, or the house's home (see OpenAIChat)."""
    from .llm import OpenAIChat, QuickChat

    quick = quick_services(llm, env)
    if quick:
        return QuickChat(client, llm, quick, reminders, **channel)
    return OpenAIChat(client, llm, reminders, **channel)


def chat_brain_config(cfg: Config, has_openai: bool) -> LLMConfig:
    """The brain's settings for a Telegram chat: [telegram]'s memory, and OpenAI's model alone, at [telegram]'s tier
    and reasoning effort, unless [telegram] brain is "quick" or there's no OpenAI key."""
    # The chat decides when its conversation ends (TelegramTars: memory_minutes, then keep_days with a check), so the
    # brain keeps it as long as that may be.
    memory = max(cfg.telegram.memory_minutes, cfg.telegram.keep_days * 24 * 60)
    llm = dataclasses.replace(brain_config(cfg, typed=False), memory_minutes=memory)
    if cfg.telegram.brain != "openai" or not has_openai:
        return llm
    quick_off = {provider.setting: "" for provider in QUICK_PROVIDERS}
    tg = cfg.telegram
    return dataclasses.replace(llm, service_tier=tg.service_tier, reasoning_effort=tg.reasoning_effort, **quick_off)


CONTINUITY_MAX_TOKENS = 400  # one word, with room for the quick model's reasoning before it
OPENAI_CONTINUITY_MAX_TOKENS = 4000  # and for OpenAI's, which thinks for longer at its reasoning effort


def make_continuity(cfg: Config, env_path: Path, client):
    """The check of whether a chat message carries its conversation on ([telegram] keep_days): the quick model, in
    [llm]'s order, else OpenAI's; None with neither, or keep_days 0."""
    if not cfg.telegram.keep_days:
        return None
    from . import usage
    from .threads import Continuity

    services = quick_services(cfg.llm, env_path)
    effort = cfg.llm.quick_reasoning_effort or cfg.llm.reasoning_effort
    if services:

        def ask(messages: list[dict]) -> str:
            failed: Exception | None = None
            for service in services:
                try:
                    reply = service.client.chat.completions.create(
                        model=service.model,
                        messages=messages,
                        max_completion_tokens=CONTINUITY_MAX_TOKENS,
                        **({"reasoning_effort": effort} if effort else {}),
                    )
                    usage.chat_reply(service.name, service.model, reply)
                    return reply.choices[0].message.content or ""
                except Exception as e:  # noqa: BLE001 - the next one is asked
                    failed = e
            raise failed or RuntimeError("no quick service")

        return Continuity(ask)
    if client is None:
        return None
    reasoning = {"reasoning": {"effort": cfg.llm.reasoning_effort}} if cfg.llm.reasoning_effort else {}

    def ask_openai(messages: list[dict]) -> str:
        system, *rest = messages
        reply = client.responses.create(
            model=cfg.llm.model,
            instructions=system["content"],
            input=rest,
            max_output_tokens=OPENAI_CONTINUITY_MAX_TOKENS,
            **reasoning,
        )
        usage.response("openai", cfg.llm.model, reply)
        return reply.output_text

    return Continuity(ask_openai)


def listen_for_update_taps(cfg: Config, root: Path, tars) -> None:
    """A maintainer's tap on an update's Install button installs it at once (updater.py)."""
    import subprocess

    from .updater import Updater, tap_listener

    maintainers = list(maintainer_chats(cfg).values())

    def start() -> None:
        # Its own unit, so the update outlives this service, which it restarts.
        subprocess.run(
            ["systemctl", "--user", "start", "--no-block", "voice-assistant-update.service"], check=False, timeout=10
        )

    updater = Updater(root, cfg, lambda text, buttons: tell_maintainers(cfg, root, text, buttons))
    tars.listen_first(tap_listener(updater, maintainers, tars.bot, start))


def spotify_login(cfg: Config, root: Path, env: Path):
    """How /spotify signs in, on the browser's one-time page and port; None without SPOTIFY_CLIENT_ID."""
    from dotenv import dotenv_values

    from .spotify import CLIENT_KEY, TOKEN_FILE, page_login

    client = dotenv_values(env).get(CLIENT_KEY) if env.exists() else None
    if not client:
        return None
    from .browser.login_page import reachable_address

    host = cfg.browser.login_host or reachable_address()
    return functools.partial(page_login, client, root / TOKEN_FILE, host, cfg.browser.login_port)


def errand_queue(cfg: Config, events, has_openai: bool):
    """[browser]'s queue of errands (browser/errands.py), in the event database, or None with it off. ConfigError
    if the browser can't run here."""
    if not cfg.browser.enabled:
        return None
    if not has_openai:
        raise ConfigError(f"[browser] needs {OPENAI_KEY} in .env: an OpenAI model works the browser.")
    try:
        import cryptography  # noqa: F401 - only whether they're there
        import playwright  # noqa: F401

        from .browser.errands import Queue
    except ImportError:
        raise ConfigError('[browser] needs the optional extra "browser": run uv sync --all-extras') from None
    return Queue(events.store)


def browse_tool(cfg: Config, queue, via: str):
    """The brain's browse tool, for errands asked for this way ("telegram" or "voice"), or None without a queue."""
    if queue is None:
        return None
    from .browser.errands import BrowseTool

    return BrowseTool(queue, list(cfg.telegram.people), via)


def make_errands(cfg: Config, root: Path, client, queue, tars, reminders=None, presence=None):
    """[browser]'s errands, run by the Telegram service with OpenAI's `client` from `queue`, reaching the person in
    their chat (`tars`); with `reminders` (a ReminderTools), the answer to one asked aloud is said aloud."""
    from .browser.errands import ERRANDS, Errands
    from .homenet import configured
    from .telegram_errands import TelegramErrands

    orders = "orders placed once approved" if cfg.browser.really_order else "approved orders a dry run"
    print(f"(errands in the browser, by {cfg.browser.model} at {cfg.browser.effort} effort; {orders})")
    chats = TelegramErrands(tars, cfg.browser.login_host, cfg.browser.login_port)
    say = errand_said_aloud(reminders.reminders, presence) if reminders else None
    home = configured(cfg.web.allowed_hosts, cfg.home.url)  # the house's own names: never opened either
    return Errands(cfg.browser, chats, list(cfg.telegram.people), queue=queue, say_aloud=say, folder=root / ERRANDS,
                   openai=client, home=home)  # fmt: skip


def errand_said_aloud(reminders, presence=None):
    """How an errand asked for aloud has its answer said aloud at home: as a message for its person, said once, as a
    reminder is. Not for someone known to be out: it's in their chat."""
    from .reminders import MESSAGE, VOICE, NewReminder

    def say(person: str, text: str) -> None:
        if presence is not None and presence.board.is_out(person):
            return
        reminders.add(NewReminder(MESSAGE, text, for_name=person, due=time.time(), needs_ack=False, max_tries=1), VOICE)

    return say


def voice_errands(cfg: Config, events):
    """The browse tool for the voice (browser/errands.py), with [browser] on: an errand asked for aloud goes into
    the queue in the event database, for the Telegram service to run. None without the browser or Telegram."""
    if not (cfg.browser.enabled and cfg.telegram.enabled and cfg.telegram.people):
        return None
    from .browser.errands import Queue

    return browse_tool(cfg, Queue(events.store), "voice")


def make_s3(cfg: Config, root: Path) -> S3:
    """[backup]'s bucket, with the key in .env. ConfigError if the backup is off, or can't be."""
    from .backup import make_s3 as connect

    if not cfg.backup.enabled:
        raise ConfigError("Set enabled = true, bucket and region under [backup] (docs/backup.md).")
    env = root / ".env"
    try:
        return connect(cfg.backup, api_key(env, AWS_KEY_ID), api_key(env, AWS_SECRET))
    except ValueError as e:
        raise ConfigError(f"The backup {e}.") from None


def snapshot_files(cfg: Config, root: Path) -> dict[str, Path]:
    """What a snapshot holds besides the database, by its name there, and where each is on this machine: the
    voiceprints, the wake models trained on the household (the self-learning pairs, and models/personal/) and this
    machine's own settings (config.local.toml; never .env, which holds the keys). And what the house has learned that
    can't be had again without someone there: the Android TV's ADB key (or every box asks again), the devices' found
    addresses, and each [home.plugins] module's BACKUP_FILES. A restore puts each back where this machine's config
    says, so the two machines' folders needn't match."""
    from .androidtv import KEY_FILE
    from .found import FOUND_FILE

    files = {
        **({HA_BUNDLE: ha_bundle_path(cfg, root)} if cfg.home.config_dir else {}),
        "voiceprints.npz": root / cfg.speaker.voiceprints,
        "wake_models": root / cfg.learning.folder / "wake_models",
        "models/personal": root / "models/personal",
        LOCAL_CONFIG: root / LOCAL_CONFIG,
        Path(KEY_FILE).parent.as_posix(): root / Path(KEY_FILE).parent,
        FOUND_FILE: root / FOUND_FILE,
    }
    return files | plugin_files(cfg, root)


def plugin_files(cfg: Config, root: Path) -> dict[str, Path]:
    """Each [home.plugins] module's BACKUP_FILES: its own files and folders under the project's folder, by that path
    (examples.my_house keeps what it learned of the AC and the remotes). A plugin that won't load, or names a path
    outside the project's folder, is left out with a line saying so: the backup goes on without it."""
    from .home import load_plugin

    files: dict[str, Path] = {}
    for name, plugin in cfg.home.plugins.items():
        try:
            listed = getattr(load_plugin(plugin["module"], root), "BACKUP_FILES", ())
        except Exception as e:  # noqa: BLE001 - a plugin that won't load costs its files, not the backup
            print(f"(backup: the plugin {name} didn't load, so its files aren't in the snapshot: {e})")
            continue
        for path in map(Path, listed):
            if path.is_absolute() or ".." in path.parts:
                print(f"(backup: the plugin {name}'s {path} is outside the project's folder, so it's left out)")
                continue
            files[path.as_posix()] = root / path
    return files


def make_backup(cfg: Config, root: Path, log: EventLog | None = None) -> Backup:  # None: made here
    """The backup to [backup]'s bucket, of `log` (made from config.toml if not given): the event log's files, and a
    snapshot of the database and snapshot_files every six hours. ConfigError if it's off, or can't be."""
    from .backup import Backup

    s3 = make_s3(cfg, root)
    log = log or make_event_log(cfg, root)
    return Backup(log, cfg.backup, s3, snapshot_files(cfg, root))


def make_ha_config(cfg: Config, root: Path):
    """Home Assistant's setup's history ([home] config_dir, haconfig.py); None if it isn't kept."""
    from .haconfig import HAConfig

    if not cfg.home.config_dir:
        return None
    return HAConfig(root / cfg.home.config_dir, cfg.home.container)


def ha_bundle_path(cfg: Config, root: Path) -> Path:
    """Where the latest bundle of Home Assistant's setup's history waits for the backup's next snapshot."""
    return root / cfg.learning.folder / HA_BUNDLE


def chat_of(cfg: Config, person: str) -> int | None:
    """`person`'s Telegram chat in [telegram] people, whatever the case of their name."""
    me = person.strip().lower()
    return next((chat for name, chat in cfg.telegram.people.items() if name.strip().lower() == me), None)


def maintainer_chats(cfg: Config) -> dict[str, int]:
    """Each [household] maintainer with a Telegram chat: their name, as [telegram] people has it, and the chat."""
    chats = {name.strip().lower(): (name, chat) for name, chat in cfg.telegram.people.items()}
    return dict(chats[m.strip().lower()] for m in cfg.household.maintainers if m.strip().lower() in chats)


def tell_maintainers(
    cfg: Config, root: Path, text: str, buttons: list[tuple[str, str]] = (), rows: list[list[tuple[str, str]]] = ()
) -> list[str]:
    """Posts `text` (with a row of `buttons`, or `rows` of them, if any) to each maintainer's Telegram chat, straight
    through Telegram's API: the Telegram service may be what's restarting. A chat that can't be reached costs a line.
    The maintainers reached."""
    from .telegram import Bot, TelegramError

    targets = maintainer_chats(cfg)
    if not cfg.telegram.enabled or not targets:
        print(f"(no maintainer's chat to tell: {text})")
        return []
    try:
        bot = Bot(api_key(root / ".env", TELEGRAM_KEY))
    except ConfigError as e:
        print(f"(can't tell the maintainers: {e})")
        return []
    reached = []
    for name, chat in targets.items():
        try:
            if rows:
                bot.send_rows(chat, text, [list(row) for row in rows])
            elif buttons:
                bot.send_buttons(chat, text, list(buttons))
            else:
                bot.send(chat, text)
        except TelegramError as e:
            print(f"(couldn't tell a maintainer on Telegram: {e})")
            continue
        reached.append(name)
    return reached


def phrase_folder(cfg: Config, root: Path) -> Path:
    """Where the short lines' audio is kept: one folder per [tts] setup, so a new voice makes them again."""
    tts = dataclasses.asdict(cfg.tts)
    if cfg.tts.provider != "piper":  # a setting the voice doesn't use: lines already made for it stay where they are
        del tts["piper_voice"]
    if cfg.tts.provider != "local":
        del tts["local_url"]
    setup = json.dumps(tts, sort_keys=True)
    return root / PHRASES / hashlib.sha256(setup.encode()).hexdigest()[:12]


def start_buttons(cfg: Config, volume, assistant, root: Path):
    """The buttons, from threads of their own (buttons.py): with TARS's own speaker (`volume`, own_speaker's), its
    volume keys and the remote's volume buttons turn it; the remote's talk and stop wake and stop `assistant`; and
    the speakerphone's own mute (speakerphone.py), which the remote's mute button works too, keeps it from waking.
    Muted when it last stopped (MUTED_FILE), it starts muted. Linux only: elsewhere there's no /dev/input or hidraw
    to read them from. Returns how to mute it as the mute button does (a chat's, over control.py), or None."""
    if platform.system() != "Linux":
        return None
    from .buttons import DOWN, MUTE, STOP, TALK, UP, Buttons, Listener
    from .speakerphone import find_mute, kept

    flag = root / MUTED_FILE
    was_muted = flag.exists()
    muted = kept(flag, assistant.mute)
    act = {TALK: assistant.talk, STOP: assistant.stop}
    if volume is not None:
        act |= {UP: lambda: volume.turn(True), DOWN: lambda: volume.turn(False)}
    mute = None
    if cfg.home.speakerphone_mute:
        mute, why = find_mute(cfg.audio.output_device, muted)
        if mute:
            mute.start()
            print("(buttons: the speakerphone's mute is TARS's: while it's muted, TARS doesn't listen)")
        else:
            print(f"(buttons: the speakerphone's mute isn't TARS's: {why}; docs/home.md#buttons)")

    def toggle() -> str:  # without the speakerphone's mute, TARS's own: it stops listening, the mic stays on
        muted(not assistant.muted)
        return "muted (TARS only)" if assistant.muted else "unmuted"

    act[MUTE] = mute.toggle if mute else toggle
    keys = cfg.home.volume_keys and volume is not None
    remote = {b: c for b, c in cfg.home.remote.items() if b in act}
    if was_muted:  # muted again, unless nothing could unmute it now: then the flag goes
        if mute:
            mute.set(True)
        elif MUTE in remote:
            muted(True)
        else:
            flag.unlink(missing_ok=True)
        if assistant.muted:
            print("(muted, as it was when TARS last stopped)")
    set_muted = mute.set if mute else muted
    if not (keys or remote):
        return set_muted
    Listener(Buttons(remote, keys), act).start()
    which = (["the volume keys"] if keys else []) + ([f"the remote's {', '.join(remote)}"] if remote else [])
    print(f"(buttons: {' and '.join(which)})")
    return set_muted


class Household:
    """The parts of TARS that the assistant, typed questions, the web UI and the Telegram service each make the same
    way from config.toml: the event log, who's home, the voiceprints, the reminders, the skills, what TARS knows of
    each person, the feeds, the wishes and TARS knowing itself. Each is made the first time it's asked for, and kept:
    a process pays only for what it asks for, in the order it asks. Nothing here starts a thread, listens or opens a
    device; starting is the process's own (start_heartbeat, start_presence, start_look_back). What a process makes
    its own way, the house, the doors, the errands, the brain, isn't here."""

    def __init__(self, cfg: Config, root: Path):
        self.cfg, self.root = cfg, root

    @functools.cached_property
    def events(self) -> EventLog:
        return make_event_log(self.cfg, self.root)

    @functools.cached_property
    def presence(self):
        """Who's home (make_presence), only read until the assistant's start_presence asks the routers."""
        return make_presence(self.cfg, self.root, self.events)

    @functools.cached_property
    def speaker_id(self):
        """The voiceprints (speaker.py), with [speaker] on in a home with TARS's microphone ([audio] enabled); None
        otherwise: a chat-only home hears no voices, and a chat already knows who's writing."""
        on = self.cfg.speaker.enabled and self.cfg.audio.enabled
        return make_speaker_id(self.cfg, self.root) if on else None

    @functools.cached_property
    def reminders(self):
        """The reminders' table (reminders.Reminders), with [reminders] on; None otherwise. Each process gives the brain
        its own tools over it (reminder_tools), knowing people its own way."""
        if not self.cfg.reminders.enabled:
            return None
        from .reminders import Reminders

        return Reminders.from_config(self.events.store, self.cfg.reminders)

    @functools.cached_property
    def skills(self):
        return make_skills(self.events)

    @functools.cached_property
    def memory(self):
        """What TARS knows about each person and the household (memory.py)."""
        from .memory import Memory

        return Memory(self.events.store)

    @functools.cached_property
    def feeds(self):
        return make_feeds(self.cfg, self.events)

    @functools.cached_property
    def wishes(self):
        return make_wishes(self.cfg, self.root, self.events)

    @functools.cached_property
    def myself(self):
        """TARS knowing itself, offering wishes through the household's own (wishes)."""
        return make_myself(self.cfg, self.root, self.events, self.wishes)
