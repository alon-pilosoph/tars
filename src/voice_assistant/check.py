"""voice-assistant --check: everything TARS needs, checked in one go, each with what to do about it. For setting up a
new machine (the Pi), and for when something stops working: one command instead of reading the logs.

It says "TARS is ready." through the speaker and listens to the mic for a few seconds. With TARS running as a service
the mic is shared (PipeWire), so it works either way. `--check --silent` (as an update runs it, maybe at night) makes
the voice without playing it and doesn't listen.
"""

import functools
import ipaddress
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import traceback
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import numpy as np
from dotenv import dotenv_values

from .clustering import MIN_REQUESTS_TO_ENROLL
from .config import (
    CARTESIA_KEY,
    DEEPGRAM_KEY,
    OPENAI_KEY,
    QUICK_PROVIDERS,
    TELEGRAM_KEY,
    WEB_PORT,
    Config,
    ConfigError,
    QuickProvider,
    with_keys,
)
from .echo import MAX_DELAY_S
from .errors import SERVICE_FAILURES, ServiceError, said, status_of
from .plugins import TARS_KEYS, Loaded

if TYPE_CHECKING:
    from .backup import Backup
    from .backup import Status as BackupStatus
    from .haconfig import HAConfig
    from .volume import Mixer

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
MARKS = {OK: "✓", WARN: "!", FAIL: "✗", SKIP: "-"}
LISTEN_S = 3.0
QUIET_DBFS = -55.0  # a peak below this, with someone talking, is a mic that isn't the one in the room
LOW_DISK_BYTES = 2 * 1024**3
WEB_UNIT = Path.home() / ".config/systemd/user/voice-assistant-web.service"  # where deploy/install-pi.sh puts it
MODELS_S = 300.0  # long enough to download every local model on a slow line, the first time
READY = "TARS is ready."
STALE_BACKUP_S = 3600.0  # the timer runs a pass every 15 minutes: an hour without a good one is worth a look
BACKUP_CHECK_S = 20.0  # S3's client retries a bucket that doesn't answer; --check never waits longer than this
OVERDUE_S = 3 * 60.0  # a reminder Telegram should have posted this long ago is waiting for it
PRESENCE = "Who's home"
ROUTER_FIX = "check its address, user, and its password in .env (the name under secret); docs/presence.md"


@dataclass
class Result:
    name: str
    status: str
    detail: str
    fix: str = ""


Check = Callable[[], Result | Iterable[Result]]


@dataclass(frozen=True)
class ServiceChecks:
    """The services TARS uses, each asked with its own key (service_checks)."""

    keyed: list[tuple[str, Check]]  # the paid ones, by name; none when the keys can't run TARS
    keys: Check  # the keys themselves, which --check runs first
    telegram: Check
    telegram_reminders: Check
    home_assistant: Check
    presence: Check  # how the routers last answered the assistant: the Status page never signs into them itself

    def listed(self) -> list[tuple[str, Check]]:
        """The web UI's Status page's: the paid services, or the keys' failure in their place, then the others."""
        return [
            *(self.keyed or [("API keys", self.keys)]),
            ("Telegram", self.telegram),
            ("Telegram reminders", self.telegram_reminders),
            ("Home Assistant", self.home_assistant),
            (PRESENCE, self.presence),
        ]


def run(checks: list[tuple[str, Check]]) -> list[Result]:
    """Every check, in order, each printed as it's done."""
    results = []
    for name, check in checks:
        for r in outcome(name, check):
            print(line(r), flush=True)
            results.append(r)
    return results


def outcome(name: str, check: Check) -> list[Result]:
    """A check's results. One that raises is a failure with the error, never the end of a run (a bad setting exits)."""
    try:
        got = check()
    except (Exception, SystemExit) as e:  # noqa: BLE001 - reported, and the rest still run
        if isinstance(e, SERVICE_FAILURES):
            got = service_error(name, e)
        else:
            got = Result(name, FAIL, str(e) if isinstance(e, SystemExit) else f"{type(e).__name__}: {e}")
        if not isinstance(e, (OSError, RuntimeError, ValueError, SystemExit, *SERVICE_FAILURES)):
            traceback.print_exc()
    return [got] if isinstance(got, Result) else list(got)


def line(r: Result) -> str:
    text = f"{MARKS[r.status]} {r.name}: {r.detail}"
    return f"{text}\n    → {r.fix}" if r.fix else text


def exit_code(results: list[Result]) -> int:
    return 1 if any(r.status == FAIL for r in results) else 0


def summary(results: list[Result]) -> str:
    failed = sum(r.status == FAIL for r in results)
    warned = sum(r.status == WARN for r in results)
    look = f"{warned} thing{'s' if warned != 1 else ''} to look at"
    if failed:
        fix = f"{failed} problem{'s' if failed != 1 else ''} to fix"
        return f"{fix}, and {look}." if warned else f"{fix}."
    return f"Everything works, with {look}." if warned else "Everything works."


def keys(cfg: Config, env: Path) -> Result:
    from .wiring import env_keys

    have = env_keys(env)
    try:
        _, notes = with_keys(cfg, have)
    except ConfigError as e:
        return Result(
            "API keys",
            FAIL,
            str(e.code),
            f"put them in {env} (see .env.example); or none, with everything at home: docs/local.md, its settings "
            f"in {env.with_name('config.local.toml')}",
        )
    shared = [f"other users can read {env.name}"] if readable_by_others(env) else []
    if notes or shared:
        fix = [f"optional: the keys these lines name, in {env}, turn on what they say is off"] if notes else []
        fix += [f"chmod 600 {env}"] if shared else []
        return Result("API keys", WARN, "; ".join(notes + shared), "; ".join(fix))
    used = [OPENAI_KEY, DEEPGRAM_KEY, CARTESIA_KEY, *(p.key_name for p in QUICK_PROVIDERS if p.key_name)]
    return Result("API keys", OK, ", ".join(name for name in used if name in have))


def readable_by_others(path: Path) -> bool:
    """True if users other than its owner can read the file (always False where files have no such modes)."""
    return os.name == "posix" and path.exists() and bool(path.stat().st_mode & 0o077)


def device(kind: str, wanted: str, find: Callable[[str, str], int | None], names: list[str], default: int) -> Result:
    """`names`: every device's name, by index; `default`: the system's default for `kind`."""
    from .audio import NoDeviceError

    name = f"{kind.capitalize()} device"
    try:
        index = find(wanted, kind)
    except SystemExit, NoDeviceError:
        return Result(name, FAIL, f"nothing matches {wanted!r}", "run --list-devices and fix [audio] in config.toml")
    if index is None:
        return Result(
            name,
            OK,
            f"the system default, {names[default] if 0 <= default < len(names) else 'none'}",
            f"if that isn't the speakerphone, set [audio] {kind}_device (--list-devices)",
        )
    return Result(name, OK, names[index])


def mic_level(read: Callable[[], np.ndarray], blocks: int) -> Result:
    """`read` gives the mic's next block; `blocks` of them make LISTEN_S."""
    audio = np.concatenate([read() for _ in range(blocks)]).astype(np.float32)
    peak = float(np.abs(audio).max()) if audio.size else 0.0
    if peak == 0:
        return Result(
            "Microphone",
            WARN,
            "heard nothing at all",
            "a speakerphone sends pure silence in a quiet room, so say something during the check. Still nothing: "
            "it's muted, or this program isn't allowed to use it (macOS: System Settings → Privacy → Microphone)",
        )
    dbfs = 20 * np.log10(peak / 32768)
    if dbfs < QUIET_DBFS:
        return Result(
            "Microphone",
            WARN,
            f"very quiet (peak {dbfs:.0f} dBFS)",
            "if you were talking, it may be the wrong mic: check [audio] input_device; --mic-test shows it live",
        )
    return Result("Microphone", OK, f"hears the room (peak {dbfs:.0f} dBFS)")


def assistant_has_it(name: str, state: Callable[[str], str | None]) -> Result | None:
    """For a device that wouldn't open, or isn't even listed: whether the assistant's service is running, and so has
    it. On Linux, a device opened directly is one program's at a time (and others can't list it), and the service only
    stays up with its devices open, so then it's working. None if the service isn't running: the failure stands."""
    from .health import PROCESSES

    if state(PROCESSES["assistant"][1]) != "active":
        return None
    return Result(name, OK, "in use by the running assistant, which only runs with it open")


def within(
    seconds: float, name: str, check: Callable[[], Result | list[Result]], why: str, fix: str
) -> Result | list[Result]:
    """`check`, given `seconds` at most. Opening a device can block for good (a permission prompt that can't show,
    a driver that's stuck), and a check must never hang."""
    done: list[Result | list[Result] | BaseException] = []

    def go():
        try:
            done.append(check())
        except BaseException as e:  # noqa: BLE001 - handed back below
            done.append(e)

    worker = threading.Thread(target=go, daemon=True, name=f"check-{name}")
    worker.start()
    worker.join(seconds)
    if not done:
        return Result(name, FAIL, f"{why} ({seconds:.0f} s)", fix)
    if isinstance(done[0], BaseException):
        raise done[0]
    return done[0]


def voice(stream: Callable[[str], Iterable[bytes]], play: Callable[[list[bytes]], None] | None) -> list[Result]:
    """The voice made, and played through `play`; None: made only (a silent check)."""
    t = time.perf_counter()
    audio = list(stream(READY))
    took = time.perf_counter() - t
    results = [Result("Voice", OK, f'made "{READY}" in {took:.1f} s')]
    if play is None:
        return results
    play(audio)
    results.append(
        Result("Speaker", OK, f'played "{READY}": you should have heard it', "if not, check [audio] output_device")
    )
    return results


def timed(name: str, call: Callable[[], str | None]) -> Result:
    """A service answering: `call` returns a detail to add, or raises."""
    t = time.perf_counter()
    extra = call()
    took = time.perf_counter() - t
    return Result(name, OK, f"answers ({took:.1f} s){f', {extra}' if extra else ''}")


def service_error(name: str, e: Exception) -> Result:
    """A service's failure in a line, with what to do: never the whole response it came with."""
    status = status_of(e)
    what = str(e) if isinstance(e, ServiceError) else said(e)  # a ServiceError's says which service, briefly
    if status == 401:
        return Result(name, FAIL, "the API key was refused (401)", "check the key in .env")
    if status == 402:
        return Result(name, FAIL, f"out of credits: {what}", "top up, or raise the plan's limit, on the service's site")
    if status == 404:
        return Result(name, FAIL, "the model isn't available to this key (404)", "check the model in config.toml")
    if status == 429:
        return Result(name, FAIL, f"too many requests: {what}", "wait a minute; if it lasts, check the plan's limits")
    return Result(name, FAIL, what, "check the network, and the service's status page")


def home_stt_problem(cfg: Config) -> str:
    """Why [stt] local_url's server didn't write down half a second of silence; empty if it did."""
    from . import wiring

    try:
        session = wiring.home_transcriber(cfg).session()
        session.feed(bytes(16000))
        session.transcript()
        return ""
    except Exception as e:  # noqa: BLE001 - what went wrong is the result
        return said(e)


def whisper_cached(model: str) -> bool:
    """Whether faster-whisper's `model` is on this machine already (a name in Hugging Face's cache, or a folder)."""
    from faster_whisper.utils import download_model

    try:
        download_model(model, local_files_only=True)
        return True
    except Exception:  # noqa: BLE001 - not in the cache, whatever the library calls it
        return False


WHISPER_SIZES = {"tiny.en": "75 MB", "base.en": "145 MB", "small.en": "485 MB", "medium.en": "1.5 GB"}
PARAKEET_SIZES = {"parakeet-110m": "135 MB", "parakeet-0.6b": "630 MB"}


def local_parts(cfg: Config, root: Path, cached: Callable[[str], bool], ask: bool = False) -> Result:
    """What runs at home, and whether its models are here yet or come with the first start (a download that needs the
    network then). With `ask` (--check), a speech-to-text server at home ([stt] local_url) is sent half a second of
    silence, to see that it answers."""
    from .stt import PARAKEET, PARAKEET_FILES, PARAKEET_FOLDER
    from .tts import PIPER_FOLDER

    parts, coming = [], []
    if cfg.stt.provider == "local" and cfg.stt.local_url:
        parts.append(f"speech to text at {cfg.stt.local_url} ({cfg.stt.local_model})")
        if ask and (problem := home_stt_problem(cfg)):
            return Result(
                "On this machine",
                FAIL,
                f"nothing transcribing at {cfg.stt.local_url} ([stt] local_url): {problem}",
                "start the server (whisper.cpp: whisper-server --host 0.0.0.0 --inference-path "
                "/v1/audio/transcriptions, docs/local.md)",
            )
    elif cfg.stt.provider == "local" and cfg.stt.local_model in PARAKEET:
        parts.append(f"Parakeet {cfg.stt.local_model.removeprefix('parakeet-')}")
        here = all((root / PARAKEET_FOLDER / cfg.stt.local_model / f).exists() for f in PARAKEET_FILES)
        coming += [f"speech to text's {cfg.stt.local_model} (about {PARAKEET_SIZES[cfg.stt.local_model]})"] * (not here)
    elif cfg.stt.provider == "local":
        parts.append(f"faster-whisper {cfg.stt.local_model}")
        size = WHISPER_SIZES.get(cfg.stt.local_model)
        about = f" (about {size})" if size else ""
        coming += [f"faster-whisper's {cfg.stt.local_model}{about}"] * (not cached(cfg.stt.local_model))
    if cfg.tts.provider == "local":
        parts.append(f"a voice at {cfg.tts.local_url} ({cfg.tts.model}, {cfg.tts.voice})")
    if cfg.tts.provider == "piper":
        parts.append(f"Piper {cfg.tts.piper_voice}")
        voice = root / PIPER_FOLDER / f"{cfg.tts.piper_voice}.onnx"
        coming += [f"the voice {cfg.tts.piper_voice} (about 60 MB)"] * (not voice.exists())
    if coming:
        return Result("On this machine", OK, f"{', '.join(parts)}; downloaded on first use: {', '.join(coming)}")
    return Result("On this machine", OK, ", ".join(parts))


LOCAL_CHECK_S = 5.0


SLOW_FOR_A_VOICE_S = 3.0


def local_server(client, url: str, model: str, answer_timeout: float = 60.0, ask: bool = False) -> Result:
    """The model at home: its server answers and lists the model, and with `ask` (--check, not the Status page, which
    asks every minute while it's open), says one word, timed: loading the model counted, since a model that has to
    load before a quiet spell's first answer is slow for a voice. Asking costs the server what it kept of TARS's last
    request, and waits behind a turn being answered, so the Status page only looks at the list. llama.cpp's server
    lists its model file's name and answers to any, so a model it doesn't list is a warning, not a failure."""
    ids = [m.id for m in client.models.list()]
    if model not in ids:
        return Result(
            "Local model",
            WARN,
            f"{url} answers, but lists {', '.join(ids[:4]) or 'no models'}, not {model}",
            f"ollama pull {model}, or set [llm] local_model to one it lists (llama.cpp's server answers to any name)",
        )
    if not ask:
        return Result("Local model", OK, f"{url} serves {model}")
    t = time.perf_counter()
    try:
        client.with_options(timeout=answer_timeout).chat.completions.create(
            model=model, messages=[{"role": "user", "content": "Say OK."}], max_tokens=1, max_completion_tokens=1
        )
    except Exception as e:  # noqa: BLE001 - it listed the model, so it's there: too slow, or the model won't load
        return Result(
            "Local model",
            WARN,
            f"{url} lists {model}, but asked for one word: {said(e)}",
            "check the server's log; a model too big for its memory, or a CPU too slow, won't answer in time "
            "(docs/local.md#where-to-run-it)",
        )
    took = time.perf_counter() - t
    if took > SLOW_FOR_A_VOICE_S:
        return Result(
            "Local model",
            WARN,
            f"{model} took {took:.1f} s for one word at {url}",
            "a first answer includes loading the model: run --check again; if it's still slow, run the model on a "
            "machine with a GPU or Apple silicon (docs/local.md#where-to-run-it)",
        )
    return Result("Local model", OK, f"{model} answered in {took:.1f} s at {url}")


def local_server_error(url: str, model: str, e: Exception) -> Result:
    """The model at home failing --check: nothing answering at its address, or not serving the model."""
    if isinstance(e, ValueError):  # has_model's: it answers, without the model
        return Result("Local model", FAIL, str(e), f"ollama pull {model} (or load it in the server at {url})")
    return Result(
        "Local model",
        FAIL,
        f"nothing answering at {url} ([llm] local_url): {said(e)}",
        f"start the server (Ollama: open the app, or ollama serve), then ollama pull {model}",
    )


def has_model(models: Iterable, wanted: str) -> str:
    ids = [m.id for m in models]
    if wanted not in ids:
        raise ValueError(f"no model {wanted!r} here (it has: {', '.join(ids[:8])})")
    return wanted


def echo_delay(mic_s: float, speaker_s: float) -> Result:
    delay = mic_s + speaker_s
    room = "check it in the room: uv run python tools/echo_bench.py"
    if delay > MAX_DELAY_S:
        why = f"the devices' delay ({delay:.2f} s) is more than the canceller can take ({MAX_DELAY_S:.1f} s)"
        return Result("Echo cancellation", WARN, why, f"expect echo; {room}")
    return Result("Echo cancellation", OK, f"loaded, devices' delay {delay:.2f} s; {room}")


def disk(folder: Path, usage: Callable[[Path], tuple] = shutil.disk_usage) -> Result:
    folder.mkdir(parents=True, exist_ok=True)
    probe = folder / ".check"
    probe.write_text("ok")
    probe.unlink()
    free = usage(folder)[2]
    gb = free / 1024**3
    if free < LOW_DISK_BYTES:
        return Result("Storage", WARN, f"{folder} is writable, {gb:.1f} GB free", "free some space: audio goes there")
    return Result("Storage", OK, f"{folder} is writable, {gb:.0f} GB free")


def voiceprints(names: list[str]) -> Result:
    if not names:
        return Result(
            "Voiceprints",
            WARN,
            "none yet, so TARS can't tell who's asking",
            f"name your voice in the web UI's Voices tab after {MIN_REQUESTS_TO_ENROLL} requests, or --record-voice "
            "NAME then --enroll NAME",
        )
    return Result("Voiceprints", OK, ", ".join(names))


def web_port(exec_start: Callable[[str], str] | None = None, unit_file: Path = WEB_UNIT) -> int:
    """The port the web UI serves on: its unit's --port, as systemd runs it (drop-ins included) or else as installed;
    without either, the one --web uses by default."""
    try:
        installed = unit_file.read_text()
    except OSError:
        installed = ""
    for found in ((exec_start or unit_exec_start)("voice-assistant-web"), installed):
        if port := re.search(r"^ExecStart=.*?--port[= ](\d+)", found, re.MULTILINE):
            return int(port[1])
    return WEB_PORT


def unit_exec_start(unit: str) -> str:
    """The command systemd runs for a unit, as `systemctl show` says it ("ExecStart={ path=... argv[]=... }"); "" with
    no systemd to ask."""
    if not shutil.which("systemctl"):
        return ""
    try:
        command = ["systemctl", "--user", "show", "-p", "ExecStart", unit]
        return subprocess.run(command, capture_output=True, text=True, check=False, timeout=5).stdout
    except subprocess.TimeoutExpired:
        return ""


def web(
    get: Callable[[str], int], port: int = WEB_PORT, cfg: Config | None = None, installed: bool | None = None
) -> Result | list[Result]:
    """Whether the web UI answers, and, with `cfg`, whether it asks anyone to sign in ([web] sign_in). `installed`:
    whether it runs as a service here (deploy/install-pi.sh's): one that isn't answering is something to look at; on a
    machine where nobody set it up, it's only not running, and whether it asks for a sign-in doesn't matter yet."""
    installed = WEB_UNIT.exists() if installed is None else installed
    https = bool(cfg and cfg.web.tls_cert)
    try:
        status = get(f"{'https' if https else 'http'}://127.0.0.1:{port}/api/status")
    except Exception:  # noqa: BLE001 - refused, timed out, not HTTP: not running, as far as TARS can tell
        status = None
    running = status in (200, 401)  # 401: it's running, and asks for a session
    if cfg is not None:
        here = web(lambda url: status, port, installed=installed)
        return [here, sign_in(cfg, https)] if running or installed else [here]
    if running:
        return Result("Web UI", OK, f"running on port {port}")
    if not installed:
        return Result("Web UI", SKIP, f"not running (voice-assistant --web serves it on port {port})")
    return Result(
        "Web UI",
        WARN,
        f"not answering on port {port}",
        "systemctl --user start voice-assistant-web, or voice-assistant --web",
    )


def sign_in(cfg: Config, https: bool) -> Result:
    name = "Web UI sign-in"
    if not cfg.web.sign_in:
        return Result(
            name,
            WARN,
            "off: anyone on the home network can play the recordings and read the conversations",
            "[web] sign_in = true, with tls_cert and tls_key (docs/web-ui.md#signing-in)",
        )
    if not https:
        return Result(
            name,
            FAIL,
            "on, without HTTPS: browsers make and use passkeys only over HTTPS (or on localhost)",
            "[web] tls_cert and tls_key, from tailscale cert (docs/web-ui.md#signing-in)",
        )
    if problem := link_problem(cfg.web.link):
        return Result(name, FAIL, f"on, but {problem}", '[web] link = "https://<its name>.ts.net:8080"')
    return Result(name, OK, "a passkey and a session for every page")


def link_problem(link: str) -> str | None:
    """Why invite links made from [web] link can't make a passkey; None if they can."""
    if not link:
        return "[web] link is empty: invite links would use an address, and passkeys need a name"
    parts = urlsplit(link)
    if parts.scheme != "https":
        return "[web] link isn't https://: browsers make passkeys only over HTTPS"
    try:
        ipaddress.ip_address(parts.hostname or "")
    except ValueError:
        return None
    return "[web] link is an address: passkeys need a name"


def telegram(cfg: Config, token: str | None, me: Callable[[str], dict]) -> Result:
    """The bot's token works, and who may chat with it. `me`: the bot Telegram says the token is for."""
    if not cfg.telegram.enabled:
        return Result("Telegram", SKIP, "off ([telegram] enabled)")
    if not token:
        return Result("Telegram", FAIL, f"no {TELEGRAM_KEY}", "make a bot with @BotFather and put its token in .env")
    from .telegram import TelegramError

    t = time.perf_counter()
    try:
        bot = me(token)
    except TelegramError as e:
        if e.status in (401, 404):
            return Result("Telegram", FAIL, "the bot's token was refused", f"check {TELEGRAM_KEY} in .env")
        return Result("Telegram", FAIL, str(e), "check the network")
    people = ", ".join(cfg.telegram.people)
    return Result("Telegram", OK, f"@{bot.get('username')} answers ({time.perf_counter() - t:.1f} s), for {people}")


def telegram_waiting(cfg: Config, folder: Path, now: float | None = None) -> Result:
    """Reminders for a Telegram chat that are overdue while nothing posts them: they wait, and are posted late, with
    when they were due. `folder`: the event log's."""
    from .store import DB_FILE

    name = "Telegram reminders"
    if not (cfg.reminders.enabled and (folder / DB_FILE).exists()):
        return Result(name, SKIP, "no reminders")
    from .events import EventLog
    from .health import processes
    from .reminders import Reminders

    now = time.time() if now is None else now
    waiting = len(Reminders(EventLog(folder).store).overdue(now - OVERDUE_S))
    if not waiting:
        return Result(name, SKIP, "none waiting")
    said = f"{waiting} waiting to be posted"
    if not cfg.telegram.enabled:
        return Result(name, WARN, f"{said}, with [telegram] off", "turn it back on to post them, late")
    if not processes(folder, ["telegram"], lambda unit: None, now)[0]["running"]:
        return Result(name, FAIL, f"{said}: Telegram isn't running", "systemctl --user status voice-assistant-telegram")
    return Result(name, SKIP, f"{said}; Telegram is running")


def browser(cfg: Config) -> Result:
    """TARS's browser can start: its extra is installed, and there's a Chrome or Chromium to run."""
    if not cfg.browser.enabled:
        return Result("Browser", SKIP, "off ([browser] enabled)")
    try:
        import cryptography  # noqa: F401 - only whether they're there
        import playwright  # noqa: F401

        from .browser.chrome import executable
    except ImportError:
        return Result("Browser", FAIL, 'no optional extra "browser"', "uv sync --all-extras")
    orders = "orders once approved" if cfg.browser.really_order else "approved orders are a dry run"
    if cfg.browser.sprite:
        return sprite_browser(cfg, orders)
    if platform.system() != "Darwin":  # the Pi: a browser here is for developing it, on a desktop
        fix = "deploy/browser-host/setup.sh <name>, then [browser] sprite (docs/browser.md#on-a-sprite)"
        return Result("Browser", FAIL, "it runs on a Fly Sprite, and [browser] sprite isn't set", fix)
    try:
        found = executable()
    except RuntimeError:
        return Result("Browser", FAIL, "no Chrome or Chromium", "sudo apt install chromium (install-pi.sh does)")
    return Result("Browser", OK, f"{cfg.browser.model} at {cfg.browser.effort} effort, in {found}; {orders}")


def sprite_browser(cfg: Config, orders: str, reach=None) -> Result:
    """The browser on a Fly Sprite ([browser] sprite): the link opens and the control service there answers. Wakes
    the Sprite for a moment."""
    from .browser.sprite import SpriteUnreachable, reachable

    sprite = cfg.browser.sprite
    try:
        (reach or reachable)(sprite)
    except SpriteUnreachable as e:
        return Result("Browser", FAIL, f"on the Sprite {sprite}: {e}", f"deploy/browser-host/setup.sh {sprite}")
    said = f"{cfg.browser.model} at {cfg.browser.effort} effort, on the Sprite {sprite}; {orders}"
    return Result("Browser", OK, said)


def usage_cap(cfg: Config, folder: Path, now: float | None = None) -> Result:
    """This month's estimated cost against [usage] monthly_cap_usd (docs/usage.md): a warning from 80% of it.
    `folder`: the event log's."""
    from .store import DB_FILE
    from .usage import WARN_SHARE, month

    name, cap = "Usage this month", cfg.usage.monthly_cap_usd
    if not (folder / DB_FILE).exists():
        return Result(name, SKIP, "nothing counted yet")
    from .events import EventLog

    m = month(EventLog(folder).store, now=now)
    if not cap:
        return Result(name, SKIP, f"${m.cost:,.2f} so far, with no cap ([usage] monthly_cap_usd)")
    said = f"${m.cost:,.2f} of the ${cap:,.2f} cap ({m.cost / cap:.0%})"
    if m.cost >= cap:
        off = f"{said}: the paid services are off until the month ends"
        return Result(name, WARN, off, "raise [usage] monthly_cap_usd")
    if m.cost / cap * 100 >= WARN_SHARE:
        return Result(name, WARN, f"{said}: near it", "voice-assistant --usage says what it went on")
    return Result(name, OK, said)


def bodies(cfg: Config, folder: Path, now: float | None = None) -> list[Result]:
    """[bodies]: whether TARS listens for network bodies, and each one paired, with when it last connected
    (docs/bodies.md). Never a key: TARS has only their public halves. `folder`: the event log's."""
    from .store import DB_FILE

    paired = []
    if (folder / DB_FILE).exists():
        from .bodykeys import BodyKeys
        from .events import EventLog

        paired = BodyKeys(EventLog(folder).store).listed()
    b = cfg.bodies
    if not b.enabled:
        detail = "off ([bodies] enabled)" + (f", with {len(paired)} paired: they can't connect" if paired else "")
        return [Result("Bodies", WARN if paired else SKIP, detail, "turn on [bodies]" if paired else "")]
    results = [Result("Bodies", OK, f"bodies may connect to port {b.port}, from home addresses, with their keys")]
    if not paired:
        results.append(Result("Bodies", WARN, "none paired yet", "voice-assistant --body-add ROOM"))
    from .wiring import bodies_here

    now = time.time() if now is None else now
    here = bodies_here(folder)
    for r in paired:
        if (here.get(r["device"]) or {}).get("connected"):
            results.append(Result(f"Body: {r['room']}", OK, f"{r['device']}, connected now"))
            continue
        seen = f"last connected {_ago(now - r['last_seen'])}" if r["last_seen"] else "never connected yet"
        results.append(Result(f"Body: {r['room']}", OK if r["last_seen"] else WARN, f"{r['device']}, {seen}",
                              "" if r["last_seen"] else "start --body on that machine with its key"))  # fmt: skip
    return results


def errands_waiting(cfg: Config, folder: Path, now: float | None = None) -> Result:
    """Errands asked aloud that wait in the queue while nothing runs them: the Telegram service does. `folder`: the
    event log's."""
    from .store import DB_FILE

    name = "Errands"
    if not (cfg.browser.enabled and (folder / DB_FILE).exists()):
        return Result(name, SKIP, "none")
    from .events import EventLog
    from .health import processes

    now = time.time() if now is None else now
    from .browser.errands import Queue

    waiting = Queue(EventLog(folder).store).waiting(now - OVERDUE_S)
    if not waiting:
        return Result(name, SKIP, "none waiting")
    said = f"{len(waiting)} waiting to be run"
    if not processes(folder, ["telegram"], lambda unit: None, now)[0]["running"]:
        return Result(name, FAIL, f"{said}: Telegram isn't running", "systemctl --user status voice-assistant-telegram")
    return Result(
        name,
        WARN,
        f"{said}, with Telegram running",
        "is an errand stuck? (journalctl --user-unit voice-assistant-telegram)",
    )


def backup(cfg: Config, make: Callable[[], Backup], now: float | None = None) -> list[Result]:
    """The S3 bucket answers with the key TARS has, and how the timer's last pass went. `make`: the Backup, raising
    ConfigError if it can't be made."""
    from .backup import BackupError, Status

    if not cfg.backup.enabled:
        return [Result("Backup", SKIP, "off ([backup] enabled)")]
    try:
        job = make()
    except ConfigError as e:
        return [Result("Backup", FAIL, str(e.code), "docs/backup.md")]
    t = time.perf_counter()
    try:
        late = within(BACKUP_CHECK_S, "Backup", job.check, "the bucket didn't answer", "check the network")
    except BackupError as e:
        fix = "check the bucket's name and region, and the key's policy (docs/backup.md)"
        return [Result("Backup", FAIL, str(e), fix)]
    if late is not None:  # within's own failure: no answer in time
        return [late]
    where = f"s3://{cfg.backup.bucket}/{cfg.backup.prefix} answers ({time.perf_counter() - t:.1f} s)"
    first, *rest = last_pass(Status.load(job.status_path), now or time.time())
    said = f"the last pass failed: {first.detail}" if first.status == FAIL else first.detail
    return [replace(first, detail=f"{where}; {said}"), *rest]


def last_pass(status: BackupStatus, now: float) -> list[Result]:
    """How the timer's last pass went, as it left it in backup.json: for --check, and the web UI's Status page."""
    start = "systemctl --user start voice-assistant-backup, and see journalctl --user-unit voice-assistant-backup"
    if not status.last_run:
        return [Result("Backup", WARN, "no pass has run yet", start)]
    if status.error:
        return [Result("Backup", FAIL, status.error, start)]
    ago = _ago(now - status.last_ok)
    files = f"{status.in_bucket} files there, {status.only_in_bucket} only there; the last good pass {ago}"
    stale = now - status.last_ok > STALE_BACKUP_S
    results = [Result("Backup", WARN if stale else OK, files, start if stale else "")]
    if not status.lifecycle_ok:
        results.append(Result("Backup lifecycle", WARN, status.lifecycle, "set the rules by hand (docs/backup.md)"))
    return results


def _ago(seconds: float) -> str:
    if seconds < 90:
        return "just now"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)} minutes ago"
    return f"{seconds / 3600:.1f} hours ago"


def ha_config(
    cfg: Config, make: Callable[[], HAConfig | None], sealed: bool = True, now: float | None = None
) -> Result:
    """Home Assistant's setup's history: there, how recent its last change is, and whether the backup has it
    (`sealed`: there's a key to seal it with)."""
    from .haconfig import KEY_NAME, HAConfigError

    name = "Home Assistant's setup"
    if (ha := make()) is None:
        return Result(name, SKIP, "no history kept ([home] config_dir)")
    if not cfg.backup.enabled:
        return Result(
            name, WARN, "nothing commits its changes: the backup's passes do", "turn on [backup] (docs/backup.md)"
        )
    if not ha.ready():
        return Result(name, WARN, "no history yet", "voice-assistant --backup starts it")
    try:
        last = ha.history(1)[0]
    except (HAConfigError, IndexError) as e:
        return Result(name, FAIL, f"its history can't be read: {e}", "docs/home.md#home-assistants-own-setup")
    ago = _ago((now or time.time()) - last.when)
    said = f"versioned in {ha.folder}; the last change kept {ago}: {last.message}"
    if not sealed:
        return Result(name, WARN, f"{said}; not in the backup", f"voice-assistant --ha-config-key makes {KEY_NAME}")
    return Result(name, OK, said)


def backup_timer(active: Callable[[str], str | None]) -> Result:
    """The backup's timer, whose passes log under the service it starts."""
    found = systemd("voice-assistant-backup.timer", active)
    if found.status == WARN:
        fix = (
            "systemctl --user enable --now voice-assistant-backup.timer; the passes' logs: "
            "journalctl --user-unit voice-assistant-backup"
        )
        return Result(found.name, WARN, found.detail, fix)
    return found


def systemd(unit: str, active: Callable[[str], str | None]) -> Result:
    state = active(unit)
    if state is None:
        return Result(unit, SKIP, "no systemd here")
    if state != "active":
        return Result(unit, WARN, state, f"systemctl --user start {unit}; journalctl --user-unit {unit} says why")
    return Result(unit, OK, "running")


def systemd_state(unit: str) -> str | None:
    if not shutil.which("systemctl"):
        return None
    try:
        out = subprocess.run(
            ["systemctl", "--user", "is-active", unit], capture_output=True, text=True, check=False, timeout=5
        )
    except subprocess.TimeoutExpired:
        return "not answering"
    return out.stdout.strip() or "unknown"


def http_status(url: str, headers: dict | None = None, verify: bool = True) -> int:
    """The HTTP status, whatever it is; httpx.TransportError if nothing answered. `verify`: False for this machine's
    own web UI, asked at 127.0.0.1, which its certificate (made for its name) doesn't cover."""
    import httpx

    return httpx.get(url, headers=headers, timeout=5, follow_redirects=True, verify=verify).status_code


def service_status(name: str, key: str, status: int, took: float) -> Result:
    if status in (401, 403):
        return Result(name, FAIL, f"the API key was refused ({status})", f"check {key} in .env")
    if status != 200:
        return Result(name, FAIL, f"HTTP {status}", f"check the network, and {name}'s status page")
    return Result(name, OK, f"answers ({took:.1f} s)")


def home_assistant(cfg: Config, token: str | None, ping: Callable[[], object]) -> Result:
    """Home Assistant answers, with the token TARS has. `ping`: asks it, raising HomeError."""
    from .home import TOKEN_KEY, HomeError

    if not cfg.home.url:
        return Result("Home Assistant", SKIP, "not used ([home] url is empty)")
    if not token:
        fix = f"in Home Assistant: your profile, Security, Long-lived access tokens; put it in .env as {TOKEN_KEY}"
        return Result("Home Assistant", FAIL, f"no {TOKEN_KEY}", fix)
    t = time.perf_counter()
    try:
        ping()
    except HomeError as e:
        return Result("Home Assistant", FAIL, str(e), f"is it running at {cfg.home.url}? docs/home.md")
    return Result("Home Assistant", OK, f"answers at {cfg.home.url} ({time.perf_counter() - t:.1f} s)")


# Home Assistant just started (an update that changed deploy/home-assistant/compose.yaml restarts it right before the
# check) answers within seconds, and has its entities only once its integrations are set up: a minute or two on a Pi.
# Checked before then, every device in the house would fail, and an update would take itself back for it.
HASS_STARTING_S = 240.0
# Not answering at all is waited on for less: it's as likely down as starting, and a person may be waiting.
HASS_REFUSED_S = 30.0
HASS_POLL_S = 5.0


def wait_for_home_assistant(
    hass,
    starting_s: float = HASS_STARTING_S,
    refused_s: float = HASS_REFUSED_S,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Pings Home Assistant, waiting while it's still starting (up to `starting_s`) or not answering (up to
    `refused_s`): what its last ping said, or the HomeError of the last try."""
    from .home import HomeError

    start, said_so = clock(), False

    def wait(why: str) -> None:
        nonlocal said_so
        if not said_so:
            print(f"(Home Assistant {why}; waiting for it)", flush=True)
            said_so = True
        sleep(HASS_POLL_S)

    while True:
        try:
            said = hass.ping()
        except HomeError:
            if clock() - start >= refused_s:
                raise
            wait("doesn't answer yet")
            continue
        try:
            started = hass.running()
        except HomeError:  # it answers, and won't say whether it's started: the devices' checks will tell
            return said
        if started or clock() - start >= starting_s:
            return said
        wait("is still starting")


def house(built, hass_ok: bool) -> list[Result]:
    """Every device in [home], as TARS made it (home.build), and what each says about itself: the entities it reads,
    whether a box or a blaster answers, a profile that was never tried. One that couldn't be made says why."""
    from .hass import Entity
    from .home import HomeError

    results = [plugin_result(p) for p in (built.plugins or {}).values()]
    results += [Result(name, FAIL, why, "docs/home.md") for name, why in built.unavailable.items()]
    for name, device in (built.tools.devices if built.tools else {}).items():
        if isinstance(device, Entity) and not hass_ok:
            results.append(Result(name, SKIP, "needs Home Assistant"))
            continue
        try:
            found = device.check()
        except HomeError as e:
            found = [(FAIL, str(e), "")]
        results += [Result(name, status, detail, fix) for status, detail, fix in found] or [Result(name, OK, "ready")]
    return results


def plugin_result(p: Loaded) -> Result:
    """A plugin, as it loaded: its version and what it was granted."""
    name, fix = f"Plugin {p.name}", "docs/home.md#plugins"
    if p.error:
        return Result(name, FAIL, f"{p.version + ': ' if p.version else ''}didn't load: {p.error}", fix)
    if p.granted is None:
        needs = ", ".join(f'"{n}"' for n in p.needs)
        return Result(
            name,
            WARN,
            f"{p.version}: given everything, since no grant is set",
            f"pin what it may use: grant = [{needs}] under [home.plugins.{p.name}]" if p.needs else fix,
        )
    granted = f"{p.version}: granted {', '.join(p.granted) or 'nothing'}"
    if own := sorted(TARS_KEYS.intersection(p.granted)):
        return Result(name, WARN, f"{granted}; {', '.join(own)} is TARS's own", "give it a key of its own in .env")
    return Result(name, OK, granted)


def own_speaker(cfg: Config, mixer: Callable[[str], Mixer]) -> Result | list[Result]:
    """[home] own_speaker: whether TARS can read and set its own speaker's volume (`mixer`: volume.speaker_mixer),
    and what it is now."""
    from .home import HomeError
    from .volume import DEVICE, OwnVolume

    if not cfg.home.own_speaker:
        return Result(DEVICE, SKIP, "off ([home] own_speaker)")
    try:
        found = OwnVolume(mixer(cfg.audio.output_device)).check()
    except HomeError as e:
        return Result(DEVICE, FAIL, str(e), "docs/home.md#tarss-own-speaker")
    return [Result(DEVICE, status, detail, fix) for status, detail, fix in found]


BUTTONS = "Buttons"
BUTTONS_FIX = "docs/home.md#buttons"


def buttons(
    cfg: Config, find: Callable | None = None, system: str = "", readable=os.access, find_hids: Callable | None = None
) -> Result | list[Result]:
    """The volume keys, [home] remote and speakerphone_mute: whether there's anything to read the buttons from, and
    whether TARS's user may (`find`: buttons.inputs; `find_hids`: speakerphone.hids). Never presses anything: the
    speakerphone's mute is only looked at, not set."""
    from .buttons import inputs
    from .speakerphone import hids, layout

    keys = cfg.home.own_speaker and cfg.home.volume_keys
    if not (keys or cfg.home.remote or cfg.home.speakerphone_mute):
        return Result(BUTTONS, SKIP, "off ([home] volume_keys, remote, speakerphone_mute)")
    if (system or platform.system()) != "Linux":
        return Result(BUTTONS, SKIP, "Linux only: on a Mac, the system has the keys")
    results = []
    if keys or cfg.home.remote:
        found = (find or inputs)()
        unreadable = [i.name for i in found if not readable(i.path, os.R_OK)]
        receivers = [i.name for i in found if i.remote]
        if unreadable:
            fix = f"add TARS's user to the input group (sudo usermod -aG input $USER), then log in again; {BUTTONS_FIX}"
            results.append(Result(BUTTONS, FAIL, f"can't read {', '.join(unreadable)}", fix))
        elif cfg.home.remote and not receivers:
            fix = f"turn the receiver on (dtoverlay=gpio-ir in /boot/firmware/config.txt); {BUTTONS_FIX}"
            results.append(Result(BUTTONS, WARN, "[home] remote is set, and there's no IR receiver", fix))
        else:
            codes = ", ".join(f"{button} {code:#x}" for button, code in cfg.home.remote.items())
            which = ["volume keys"] if keys else []
            if cfg.home.remote:
                which.append(f"the remote on {', '.join(receivers)} ({codes})")
            results.append(Result(BUTTONS, OK, " and ".join(which)))
    if cfg.home.speakerphone_mute:
        name = "Speakerphone mute"
        wanted = cfg.audio.output_device
        matching = [h for h in (find_hids or hids)() if wanted and wanted.lower() in h.name.lower()]
        muting = [h for h in matching if layout(h.descriptor)]
        if not wanted:
            results.append(Result(name, SKIP, "[audio] output_device doesn't name the speakerphone"))
        elif not muting:
            why = f"{matching[0].name} has no mute button with a mute light" if matching else "no HID device found"
            results.append(Result(name, WARN, f"TARS can't follow its mute: {why}", BUTTONS_FIX))
        elif not readable(muting[0].path, os.R_OK | os.W_OK):
            fix = f"install deploy/99-tars-speakerphone.rules (install-pi.sh does), then replug it; {BUTTONS_FIX}"
            results.append(Result(name, FAIL, f"TARS's user may not use {muting[0].path}", fix))
        else:
            results.append(Result(name, OK, f"{muting[0].name}'s: while it's muted, TARS doesn't listen"))
    return results


def routers_now(
    cfg: Config,
    secret: Callable[[str], str | None],
    make_router: Callable | None = None,
    broker: Callable[[dict, str | None, list[str]], tuple[str, str]] | None = None,
    sensor_state: Callable[[str], str] | None = None,
) -> Result | list[Result]:
    """--check's: each router in [[presence.routers]], signed into now, and whose phone it sees; the broker the
    doors' locks publish to ([[presence.doors]]), connected to now, and whether it keeps the locks' topics to them;
    and each door's sensor, read in Home Assistant now (`sensor_state(entity)`, its state)."""
    from .presence import People
    from .routers import RouterError, make

    if not cfg.presence.enabled:
        return Result(PRESENCE, SKIP, "off ([presence] enabled)")
    make_router = make_router or make
    people, results = People(cfg.presence.people), []
    for spec in cfg.presence.routers:
        where = f"Router {spec['address']}"
        password = secret(spec["secret"])
        if not password:
            results.append(Result(where, FAIL, f"no {spec['secret']} in .env", ROUTER_FIX))
            continue
        router = make_router(spec, password)
        try:
            seen = router.connected()
        except RouterError as e:
            results.append(Result(where, FAIL, str(e), ROUTER_FIX))
            continue
        finally:
            router.close()
        here = sorted(people.names[p] for p in people.whose(seen))
        phones = f"; sees the phone of {', '.join(here)}" if here else "; sees nobody's phone just now"
        results.append(Result(where, OK, f"{len(seen)} devices connected{phones}"))
    if cfg.presence.doors:
        from .doors import broker_answers

        mqtt, names = cfg.presence.mqtt, ", ".join(d["name"] for d in cfg.presence.doors)
        topics = [d["topic"] for d in cfg.presence.doors]
        password = secret(mqtt["secret"]) if mqtt.get("secret") else None
        problem, open_to_all = (broker or broker_answers)(mqtt, password, topics)
        fix = "check [presence.mqtt] and its password in .env; docs/presence.md#the-front-door"
        if problem:
            results.append(Result("Doors", FAIL, f"the MQTT broker at {mqtt['address']}: {problem}", fix))
        elif open_to_all:
            acl = "give the broker deploy/home-assistant/mosquitto/acl's rules; docs/presence.md#the-front-door"
            results.append(Result("Doors", WARN, f"the MQTT broker at {mqtt['address']}: {open_to_all}", acl))
        else:
            results.append(Result("Doors", OK, f"listening to the {names} on the MQTT broker at {mqtt['address']}"))
    for door in [d for d in cfg.presence.doors if d.get("sensor")]:
        results.append(door_sensor_now(cfg, door, secret, sensor_state))
    return results


def door_sensor_now(
    cfg: Config, door: dict, secret: Callable[[str], str | None], sensor_state: Callable[[str], str] | None
) -> Result:
    """A [[presence.doors]] sensor, read in Home Assistant now: open or shut, or why it can't be."""
    from .home import TOKEN_KEY, HomeError

    where, entity = f"Door sensor ({door['name']})", door["sensor"]
    fix = "pair it in Home Assistant (Bluetooth, then BTHome); docs/presence.md#the-door-sensor"
    if sensor_state is None:
        token = secret(TOKEN_KEY)
        if not token:
            return Result(where, FAIL, f"it's read from Home Assistant: no {TOKEN_KEY} in .env")
        from .hass import HomeAssistant

        hass = HomeAssistant(cfg.home.url, token)

        def sensor_state(e: str) -> str:
            try:
                return str(hass.state(e).get("state", ""))
            finally:
                hass.close()

    try:
        state = sensor_state(entity)
    except HomeError as e:
        return Result(where, FAIL, f"{entity}: {e}", fix)
    said = {"on": "open", "off": "shut"}.get(state)
    if said is None:
        return Result(where, WARN, f"{entity} is {state or 'not known'}: not heard from lately", fix)
    return Result(where, OK, f"{entity}: the {door['name']} is {said}")


def routers_last(cfg: Config, folder: Path, now: float | None = None) -> Result | list[Result]:
    """The Status page's: how each router last answered the assistant, and who's home, from the event log; it never
    signs into a router itself. `folder`: the event log's."""
    from .store import DB_FILE

    if not cfg.presence.enabled:
        return Result(PRESENCE, SKIP, "off ([presence] enabled)")
    if not (folder / DB_FILE).exists():
        return Result(PRESENCE, WARN, "the routers haven't been asked yet", "is the assistant running? (it asks them)")
    from .events import EventLog
    from .presence import STALE_AFTER_S, Board, People

    now = time.time() if now is None else now
    board = Board(EventLog(folder).store, People(cfg.presence.people), clock=lambda: now)
    answers, results = board.routers(), []
    for spec in cfg.presence.routers:
        where, a = f"Router {spec['address']}", answers.get(spec["address"])
        last = max((t for t in (a.ok_at, a.error_at) if t is not None), default=None) if a else None
        if last is None or now - last > STALE_AFTER_S:
            results.append(Result(where, WARN, "not asked lately", "is the assistant running? (it asks the routers)"))
        elif a.error:
            results.append(Result(where, FAIL, a.error, ROUTER_FIX))
        else:
            results.append(Result(where, OK, f"{a.connected} devices connected, {_ago(now - a.ok_at)}"))
    results.append(Result(PRESENCE, OK, board.summary()))
    return results


def env_value(env: Path, name: str) -> str | None:
    return dotenv_values(env).get(name) or None


def with_keys_there(cfg: Config, env: Path) -> tuple[Config, set[str], bool]:
    """The setup cut down to the keys in `env` (config.with_keys), the keys, and whether they're enough to run on; if
    they aren't, the setup as it's written."""
    from . import wiring

    have = wiring.env_keys(env)
    try:
        return with_keys(cfg, have)[0], have, True
    except ConfigError:
        return cfg, have, False


def service_checks(cfg: Config, root: Path, ask_home_model: bool = False) -> ServiceChecks:
    """The cloud services TARS uses, and Home Assistant, each asked with its own key: --check runs them, and so does
    the web UI's Status page. A service TARS doesn't use, as config.toml and .env set it up, is a SKIP."""
    import httpx

    from . import wiring
    from .hass import HomeAssistant
    from .home import TOKEN_KEY
    from .tts import CARTESIA_API, CARTESIA_VERSION

    env = root / ".env"
    asked = cfg
    cfg, have, have_keys = with_keys_there(cfg, env)

    def openai():
        if OPENAI_KEY not in have:
            return Result("OpenAI", SKIP, f"not used (no {OPENAI_KEY})")
        try:
            return timed("OpenAI", lambda: wiring.make_openai_client(env).models.retrieve(cfg.llm.model).id)
        except Exception as e:  # noqa: BLE001 - what went wrong is the result
            return service_error("OpenAI", e)

    def quick(provider: QuickProvider):
        model = getattr(cfg.llm, provider.setting)
        if not model:
            missing = provider.key_name and provider.key_name not in have
            why = f"no {provider.key_name}" if missing else f"[llm] {provider.setting} is empty"
            return Result(provider.name, SKIP, f"not used ({why})")
        try:
            client = wiring.make_quick_client(env, provider, cfg.llm.local_url)
            if not provider.key_name:
                return local_server(
                    client.with_options(timeout=LOCAL_CHECK_S), cfg.llm.local_url, model, ask=ask_home_model
                )
            return timed(provider.name, lambda: has_model(client.models.list(), model))
        except Exception as e:  # noqa: BLE001
            if not provider.key_name:
                return local_server_error(cfg.llm.local_url, model, e)
            return service_error(provider.name, e)

    def deepgram():
        if cfg.stt.provider not in ("deepgram", "flux") and cfg.tts.provider != "deepgram":
            return Result("Deepgram", SKIP, "not used")
        key = wiring.api_key(env, DEEPGRAM_KEY)
        t = time.perf_counter()
        try:
            host = cfg.stt.deepgram_host if cfg.stt.provider in ("deepgram", "flux") else cfg.tts.deepgram_host
            # /v1/auth/token: the EU servers don't serve /v1/projects (404 with a good key); both answer this one
            status = http_status(f"https://{host}/v1/auth/token", {"Authorization": f"Token {key}"})
        except httpx.TransportError as e:
            return service_error("Deepgram", e)
        return service_status("Deepgram", DEEPGRAM_KEY, status, time.perf_counter() - t)

    def cartesia():
        if cfg.tts.provider != "cartesia":
            return Result("Cartesia", SKIP, "not used")
        key = wiring.api_key(env, CARTESIA_KEY)
        t = time.perf_counter()
        try:
            status = http_status(
                f"{CARTESIA_API}/voices?limit=1", {"X-API-Key": key, "Cartesia-Version": CARTESIA_VERSION}
            )
        except httpx.TransportError as e:
            return service_error("Cartesia", e)
        return service_status("Cartesia", CARTESIA_KEY, status, time.perf_counter() - t)

    def bot_me(token: str) -> dict:
        from .telegram import Bot

        return Bot(token).me()

    def hass_ping(token: str) -> str:
        hass = HomeAssistant(cfg.home.url, token)
        try:
            return wait_for_home_assistant(hass)
        finally:
            hass.close()

    def hass():
        token = env_value(env, TOKEN_KEY)
        return home_assistant(cfg, token, lambda: hass_ping(token or ""))

    def on_this_machine():
        import importlib.util

        hears_here = cfg.stt.provider == "local" and not cfg.stt.local_url
        from .stt import PARAKEET

        parakeet = cfg.stt.local_model in PARAKEET
        wanted = {
            "faster_whisper": hears_here and not parakeet,
            "sherpa_onnx": hears_here and parakeet,
            "piper_tts": cfg.tts.provider == "piper",
        }
        if not any(wanted.values()) and not cfg.stt.local_url and cfg.tts.provider != "local":
            return Result("On this machine", SKIP, "not used")
        if missing := [name for name, used in wanted.items() if used and importlib.util.find_spec(name) is None]:
            return Result("On this machine", FAIL, f"{', '.join(missing)} not installed", "uv sync --all-extras")
        return local_parts(cfg, root, whisper_cached, ask_home_model)

    keyed: list[tuple[str, Check]] = [
        ("OpenAI", openai),
        *((provider.name, lambda provider=provider: quick(provider)) for provider in QUICK_PROVIDERS),
        ("Deepgram", deepgram),
        ("Cartesia", cartesia),
        ("On this machine", on_this_machine),
    ]
    return ServiceChecks(
        keyed if have_keys else [],
        lambda: keys(asked, env),
        lambda: telegram(cfg, env_value(env, TELEGRAM_KEY), bot_me),
        lambda: telegram_waiting(cfg, root / cfg.learning.folder),
        hass,
        lambda: routers_last(cfg, root / cfg.learning.folder),
    )


def check_all(cfg: Config, root: Path, silent: bool = False, device_notes: Sequence[str] = ()) -> int:
    """`silent`: nothing played, nothing listened to: the voice is made and not said. `device_notes`: what someone
    should see to about the devices TARS keeps (devices.with_devices)."""
    from . import wiring
    from .audio import BLOCK_SECONDS, Microphone, NoDeviceError, Speaker, device_names, find_device
    from .haconfig import KEY_NAME
    from .health import PROCESSES, expected
    from .recorder import make_recorder

    env = root / ".env"
    asked = cfg
    cfg, _, have_keys = with_keys_there(cfg, env)

    def audio_device(kind: str):
        names, default_in, default_out = device_names()
        wanted = cfg.audio.input_device if kind == "input" else cfg.audio.output_device
        found = device(kind, wanted, find_device, names, default_in if kind == "input" else default_out)
        # A device the running assistant has isn't even listed: nothing else can ask it about itself.
        return (found.status == FAIL and assistant_has_it(found.name, systemd_state)) or found

    def listen():
        print(f"(listening {LISTEN_S:.0f} s: say something)", flush=True)

        def measure():
            try:
                mic = Microphone(find_device(cfg.audio.input_device, "input"))
            except NoDeviceError:
                if held := assistant_has_it("Microphone", systemd_state):
                    return held
                raise
            with mic:
                return mic_level(mic.read, round(LISTEN_S / BLOCK_SECONDS))

        return within(
            LISTEN_S + 7,
            "Microphone",
            measure,
            "it didn't open, or sent no audio",
            "it may be waiting for permission (macOS: run it from a terminal you can see, and allow the microphone), "
            "or in use by something that won't share it",
        )

    def speaking():
        if not have_keys:
            return Result("Voice", SKIP, "needs the API keys")
        _, _, tts = wiring.make_pipeline(cfg, root, typed=True)
        if silent:
            return within(30, "Voice", lambda: voice(tts.stream, None), "no voice in time", "check the network")

        def say():
            try:
                speaker = Speaker(
                    find_device(cfg.audio.output_device, "output"), tts.sample_rate, cfg.audio.playback_prebuffer_s
                )
            except NoDeviceError:
                if held := assistant_has_it("Speaker", systemd_state):
                    return held  # the voice service's own check says whether it answers
                raise
            with speaker:
                return voice(tts.stream, lambda audio: speaker.play_pcm_stream(iter(audio), tts.sample_rate))

        return within(30, "Voice", say, "no voice in time", "check the network, and [audio] output_device")

    def made_house():
        from .home import Context, build

        context = Context(root, functools.partial(env_value, env), announce=lambda line: None)
        from .androidtv import make_tv_agent

        context.tv_agent = functools.partial(make_tv_agent, cfg, env, context.announce)
        return build(cfg.home, context)

    services = service_checks(asked, root, ask_home_model=True)
    hass_check = functools.cache(services.home_assistant)  # asked once: the house's devices want to know too
    secret = functools.partial(env_value, env)

    def devices():
        if not cfg.home.devices:
            return Result("The house", SKIP, "no devices (docs/home.md#adding-a-device)")
        built = made_house()
        return within(60, "The house", lambda: house(built, hass_check().status == OK), "a device didn't answer", "")

    def speaker_volume():
        from .volume import speaker_mixer

        return own_speaker(cfg, speaker_mixer)

    def models():
        def load():
            t = time.perf_counter()
            wiring.make_trigger(cfg, False, root)
            make_recorder(cfg, root)
            took = time.perf_counter() - t
            return Result("Local models", OK, f"wake word, double-check and speech detectors loaded ({took:.0f} s)")

        why = "still not loaded (a download that stalled?)"
        return within(MODELS_S, "Local models", load, why, "check the network and run it again")

    def echo():
        if not cfg.audio.echo_cancel:
            return Result("Echo cancellation", SKIP, "off ([audio] echo_cancel)")
        try:
            wiring.load_echo_canceller()
        except Exception as e:  # noqa: BLE001 - what went wrong is the result
            return Result("Echo cancellation", FAIL, f"can't start: {e}", "or set [audio] echo_cancel = false")
        return echo_delay(device_delay("input"), device_delay("output"))

    def device_delay(kind: str) -> float:
        import sounddevice as sd

        wanted = cfg.audio.input_device if kind == "input" else cfg.audio.output_device
        return sd.query_devices(find_device(wanted, kind), kind)[f"default_high_{kind}_latency"]

    def speakers():
        if not cfg.speaker.enabled:
            return Result("Voiceprints", SKIP, "speaker ID is off")
        if not aloud:  # chat-only, or the voice's packages missing: no voices to know
            return Result("Voiceprints", SKIP, "nothing heard here to know voices by")
        why = "the speaker model didn't load in time (a download that stalled?)"
        return within(
            MODELS_S,
            "Voiceprints",
            lambda: voiceprints(wiring.make_speaker_id(cfg, root).names()),
            why,
            "check the network and run it again",
        )

    aloud = cfg.audio.enabled  # chat-only ([audio] enabled = false): nothing to hear with or speak from
    no_audio = "chat-only ([audio] enabled = false): no microphone, speaker or wake word to check"
    chat_only: list[tuple[str, Check]] = [("Audio", lambda: Result("Audio", SKIP, no_audio))]
    if aloud:
        try:
            wiring.need_voice()
        except ConfigError as e:  # no devices to look at without them: one line for all of it
            aloud, fix = False, "uv sync --all-extras, or [audio] enabled = false for a chat-only home"
            missing = e.code.split("(")[1].split(")")[0] if "(" in e.code else "the voice's packages"
            chat_only = [
                (
                    "Audio",
                    lambda: Result("Audio", FAIL, f'the optional extra "voice" isn\'t installed ({missing})', fix),
                )
            ]
    checks: list[tuple[str, Check]] = [
        ("API keys", services.keys),
        *(
            [
                ("Input device", lambda: audio_device("input")),
                ("Output device", lambda: audio_device("output")),
                ("Local models", models),
                ("Echo cancellation", echo),
            ]
            if aloud
            else chat_only
        ),
        ("Voiceprints", speakers),
        *services.keyed,
        ("Telegram", services.telegram),
        ("Telegram reminders", services.telegram_reminders),
        *(
            [
                ("Voice", speaking),
                (
                    "Microphone",
                    (lambda: Result("Microphone", SKIP, "not listened to (a silent check)")) if silent else listen,
                ),
            ]
            if aloud
            else []
        ),
        ("Storage", lambda: disk(root / cfg.learning.folder)),
        ("Web UI", lambda: web(functools.partial(http_status, verify=False), web_port(), cfg)),
        ("Home Assistant", hass_check),
        ("The house", devices),
        *(("Devices", lambda n=n: Result("Devices", WARN, n, "docs/home.md#by-hand")) for n in device_notes),
        *([("TARS's speaker", speaker_volume), (BUTTONS, lambda: buttons(cfg))] if aloud else []),
        (PRESENCE, lambda: within(60, PRESENCE, lambda: routers_now(cfg, secret), "a router didn't answer", "")),
        ("Backup", lambda: backup(cfg, lambda: wiring.make_backup(cfg, root))),
        (
            "Home Assistant's setup",
            lambda: ha_config(
                cfg, lambda: wiring.make_ha_config(cfg, root), sealed=KEY_NAME in wiring.env_keys(root / ".env")
            ),
        ),
        ("Browser", lambda: browser(cfg)),
        ("Errands", lambda: errands_waiting(cfg, root / cfg.learning.folder)),
        ("Bodies", lambda: bodies(cfg, root / cfg.learning.folder)),
        ("Usage this month", lambda: usage_cap(cfg, root / cfg.learning.folder)),
        *((unit, lambda unit=unit: systemd(unit, systemd_state)) for unit in (PROCESSES[p][1] for p in expected(cfg))),
        *([("voice-assistant-backup.timer", lambda: backup_timer(systemd_state))] if cfg.backup.enabled else []),
    ]
    print("Checking TARS...\n", flush=True)
    results = run(checks)
    print(f"\n{summary(results)}", flush=True)
    if any(t.name.startswith("check-") for t in threading.enumerate()):
        os._exit(exit_code(results))  # a device still blocked would hold up the exit
    return exit_code(results)
