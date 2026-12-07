"""voice-assistant --check: each check's verdict and what it says to do, and that the run never stops or hangs."""

import dataclasses
import platform
import time
from pathlib import Path

import httpx
import numpy as np
import pytest

from voice_assistant import check
from voice_assistant.audio import NoDeviceError
from voice_assistant.check import FAIL, OK, SKIP, WARN, Result
from voice_assistant.config import ConfigError, WebConfig, load_config

from .conftest import raising
from .test_presence import FakeHomeware, FakeXiaomi, presence_config


@pytest.fixture
def cfg():
    # The repo's, as shipped: OpenAI, Deepgram and Cerebras.
    return load_config(Path(__file__).parents[1] / "config.toml", local=False)


def test_missing_keys_say_what_runs_instead_and_where_to_put_them(cfg, tmp_path):
    env = tmp_path / ".env"
    env.write_text("OPENAI_API_KEY=sk-1\nDEEPGRAM_API_KEY=\n")
    r = check.keys(cfg, env)
    assert r.status == WARN and str(env) in r.fix
    assert "no DEEPGRAM_API_KEY" in r.detail and "no CEREBRAS_API_KEY" in r.detail
    env.write_text("CEREBRAS_API_KEY=c\n")
    assert check.keys(cfg, env).status == FAIL
    env.write_text("OPENAI_API_KEY=a\nDEEPGRAM_API_KEY=b\nGROQ_API_KEY=g\nCEREBRAS_API_KEY=c\nCARTESIA_API_KEY=d\n")
    env.chmod(0o600)
    assert check.keys(cfg, env).status == OK


def test_keys_others_can_read_are_a_warning_with_the_fix(cfg, tmp_path):
    env = tmp_path / ".env"
    env.write_text("OPENAI_API_KEY=a\nDEEPGRAM_API_KEY=b\nGROQ_API_KEY=g\nCEREBRAS_API_KEY=c\nCARTESIA_API_KEY=d\n")
    env.chmod(0o644)
    r = check.keys(cfg, env)
    assert r.status == WARN and "other users can read .env" in r.detail and r.fix == f"chmod 600 {env}"
    env.write_text("OPENAI_API_KEY=sk-1\n")
    r = check.keys(cfg, env)
    assert r.status == WARN and "no DEEPGRAM_API_KEY" in r.detail and "other users" in r.detail
    assert str(env) in r.fix and "chmod 600" in r.fix


def test_a_device_is_found_by_name_or_says_how_to_find_it():
    names = ["MacBook Pro Microphone", "Anker PowerConf"]
    assert check.device("input", "powerconf", lambda w, k: 1, names, 0).detail == "Anker PowerConf"
    default = check.device("input", "", lambda w, k: None, names, 0)
    assert default.status == OK and "MacBook Pro Microphone" in default.detail and "input_device" in default.fix
    missing = check.device("input", "jabra", raising(NoDeviceError("no such device")), names, 0)
    assert missing.status == FAIL and "--list-devices" in missing.fix


@pytest.mark.parametrize(
    "level, status, words",
    [(0, WARN, "heard nothing"), (20, WARN, "very quiet"), (3000, OK, "hears the room")],
)
def test_the_mic_level_tells_silence_from_quiet_from_working(level, status, words):
    block = np.full(1280, level, dtype=np.int16)
    r = check.mic_level(lambda: block, blocks=3)
    assert r.status == status and words in r.detail


def test_pure_silence_may_be_a_quiet_room_so_it_says_to_talk_and_still_names_a_mute():
    r = check.mic_level(lambda: np.zeros(1280, dtype=np.int16), blocks=3)
    assert "say something" in r.fix and "muted" in r.fix


def test_a_device_that_never_opens_fails_in_time_instead_of_hanging():
    t = time.perf_counter()
    r = check.within(0.2, "Microphone", lambda: time.sleep(5), "it didn't open", "allow the microphone")
    assert r.status == FAIL and "it didn't open" in r.detail and time.perf_counter() - t < 1


def test_a_service_says_whether_the_key_or_the_model_is_wrong():
    class HTTPError(Exception):
        def __init__(self, status):
            super().__init__(f"HTTP {status}")
            self.status_code = status

    assert "key was refused" in check.service_error("OpenAI", HTTPError(401)).detail
    assert "model isn't available" in check.service_error("OpenAI", HTTPError(404)).detail
    assert check.timed("OpenAI", lambda: "gpt-x").detail.startswith("answers (")


def test_a_quick_service_must_have_the_model_config_asks_for():
    class M:
        def __init__(self, id):
            self.id = id

    assert check.has_model([M("qwen"), M("llama")], "qwen") == "qwen"
    with pytest.raises(ValueError, match="no model 'gpt'"):
        check.has_model([M("qwen")], "gpt")


def test_storage_is_written_to_and_low_space_is_flagged(tmp_path):
    assert check.disk(tmp_path / "events", usage=lambda p: (0, 0, 50 * 1024**3)).status == OK
    assert check.disk(tmp_path / "events", usage=lambda p: (0, 0, 1024**3)).status == WARN


def test_voiceprints_web_ui_and_services(tmp_path):
    assert check.voiceprints([]).status == WARN and check.voiceprints(["alon"]).detail == "alon"
    assert check.web(lambda url: 200).status == OK
    assert check.web(raising(ConnectionRefusedError()), installed=True).status == WARN  # its service isn't answering
    assert check.web(raising(ConnectionRefusedError()), installed=False).status == SKIP  # nobody's started it here
    assert check.web(lambda url: 401).status == OK  # it asks for a session: it's running
    assert check.systemd("voice-assistant", lambda u: None).status == SKIP
    assert check.systemd("voice-assistant", lambda u: "failed").status == WARN


@pytest.mark.parametrize(
    "web, scheme, status",
    [
        (WebConfig(), "http", WARN),
        (WebConfig(sign_in=True), "http", FAIL),
        (WebConfig(sign_in=True, tls_cert="c.pem", tls_key="k.pem", link="https://pi.tail.ts.net:8080"), "https", OK),
        (WebConfig(sign_in=True, tls_cert="c.pem", tls_key="k.pem"), "https", FAIL),  # links would use an address
        (WebConfig(sign_in=True, tls_cert="c.pem", tls_key="k.pem", link="http://pi.tail.ts.net:8080"), "https", FAIL),
        (WebConfig(sign_in=True, tls_cert="c.pem", tls_key="k.pem", link="https://100.64.0.1:8080"), "https", FAIL),
    ],
)
def test_check_says_whether_the_web_ui_asks_anyone_to_sign_in(web, scheme, status):
    asked = []
    cfg = dataclasses.replace(cfg_(), web=web)
    running, signing = check.web(lambda url: asked.append(url) or 401, 8080, cfg)
    assert asked == [f"{scheme}://127.0.0.1:8080/api/status"] and running.status == OK and signing.status == status


def test_the_web_ui_is_looked_for_on_the_port_its_unit_serves_on(tmp_path):
    unit = tmp_path / "voice-assistant-web.service"

    def no_systemd(unit):
        return ""

    assert check.web_port(no_systemd, unit) == 8080  # not installed: --web's own
    shipped = (Path(__file__).parents[1] / "deploy" / "voice-assistant-web.service").read_text()
    unit.write_text(shipped.replace("--port 8080", "--port 8443"))
    assert check.web_port(no_systemd, unit) == 8443
    shown = "ExecStart={ path=/home/tars/.local/bin/uv ; argv[]=uv run voice-assistant --web --port 9000 ; }\n"
    assert check.web_port(lambda unit: shown, unit) == 9000  # a drop-in changed it: systemd's word wins
    asked = []
    assert check.web(lambda url: asked.append(url) or 200, 9000).detail == "running on port 9000"
    assert asked == ["http://127.0.0.1:9000/api/status"]


def test_the_voice_is_made_then_played(tmp_path):
    played = []
    results = check.voice(lambda text: iter([text.encode()]), played.extend)
    assert [r.name for r in results] == ["Voice", "Speaker"] and played == [check.READY.encode()]


def test_a_check_that_breaks_or_exits_is_a_failure_and_the_rest_still_run(capsys):
    results = check.run(
        [
            ("Broken", raising(OSError("disk"))),
            ("Bad setting", raising(SystemExit("no input device matching 'x'"))),
            ("Fine", lambda: Result("Fine", OK, "yes")),
            ("Two", lambda: [Result("A", OK, "a"), Result("B", WARN, "b", "do this")]),
        ]
    )
    assert [(r.name, r.status) for r in results] == [
        ("Broken", FAIL),
        ("Bad setting", FAIL),
        ("Fine", OK),
        ("A", OK),
        ("B", WARN),
    ]
    assert results[1].detail == "no input device matching 'x'"
    out = capsys.readouterr().out
    assert "✗ Broken: OSError: disk" in out and "! B: b\n    → do this" in out
    assert check.exit_code(results) == 1 and check.summary(results) == "2 problems to fix, and 1 thing to look at."
    assert check.exit_code(results[2:]) == 0 and check.summary(results[2:4]) == "Everything works."


@pytest.mark.parametrize("name, key", [("Deepgram", "DEEPGRAM_API_KEY"), ("Cartesia", "CARTESIA_API_KEY")])
def test_a_voice_service_tells_a_refused_key_from_an_outage(name, key):
    assert check.service_status(name, key, 200, 0.3).status == OK
    refused = check.service_status(name, key, 401, 0.3)
    assert refused.status == FAIL and key in refused.fix
    outage = check.service_status(name, key, 503, 0.3)
    assert outage.detail == "HTTP 503" and name in outage.fix


def test_http_status_gives_any_status_and_raises_when_nothing_answers():
    import http.server
    import threading

    class Refuse(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(401)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Refuse)
    threading.Thread(target=server.handle_request, daemon=True).start()
    assert check.http_status(f"http://127.0.0.1:{server.server_port}/") == 401
    server.server_close()
    with pytest.raises(httpx.TransportError):
        check.http_status(f"http://127.0.0.1:{server.server_port}/")


def test_echo_cancellation_warns_when_the_devices_delay_is_more_than_it_can_take():
    assert check.echo_delay(0.1, 0.2).status == OK
    late = check.echo_delay(0.3, 0.3)
    assert late.status == WARN and "echo_bench" in late.fix


def test_telegram_is_checked_only_when_its_on_and_says_who_its_for(cfg):
    import dataclasses

    from voice_assistant.config import TelegramConfig
    from voice_assistant.telegram import TelegramError

    off = dataclasses.replace(cfg, telegram=TelegramConfig())
    assert check.telegram(off, "t", raising(AssertionError("not asked"))).status == SKIP
    on = dataclasses.replace(cfg, telegram=TelegramConfig(enabled=True, people={"Alon": 1}))
    assert check.telegram(on, None, raising(AssertionError("not asked"))).status == FAIL
    refused = check.telegram(on, "t", raising(TelegramError("getMe: Unauthorized", 401)))
    assert refused.status == FAIL and "TELEGRAM_BOT_TOKEN" in refused.fix
    ok = check.telegram(on, "t", lambda token: {"username": "hey_tars_bot"})
    assert ok.status == OK and "@hey_tars_bot" in ok.detail and "Alon" in ok.detail


def test_the_backup_says_how_its_last_pass_went(cfg, log, convos, tmp_path):
    import dataclasses

    from voice_assistant.backup import S3, Backup, Status
    from voice_assistant.config import BackupConfig

    from .test_backup import NOW, PretendS3, a_request

    on = dataclasses.replace(cfg, backup=BackupConfig(enabled=True, bucket="my-tars-backup", region="eu-central-1"))
    assert check.backup(cfg, raising(AssertionError("not asked")))[0].status == SKIP
    bucket = PretendS3()
    job = Backup(log, on.backup, S3(bucket, "my-tars-backup"), clock=lambda: NOW)
    (never,) = check.backup(on, lambda: job, now=NOW)
    assert never.status == WARN and "no pass has run yet" in never.detail
    a_request(log, convos, NOW)
    job.run()
    (fine,) = check.backup(on, lambda: job, now=NOW + 60)
    assert fine.status == OK and "s3://my-tars-backup/tars answers" in fine.detail and "2 files there" in fine.detail
    assert check.backup(on, lambda: job, now=NOW + 3 * 3600)[0].status == WARN  # no good pass for hours
    Status(last_run=NOW, last_ok=NOW - 60, error="S3 put_object: Access Denied").save(job.status_path)
    (failed,) = check.backup(on, lambda: job, now=NOW)
    assert failed.status == FAIL
    assert failed.detail.startswith("s3://my-tars-backup/tars answers (")
    assert failed.detail.endswith("; the last pass failed: S3 put_object: Access Denied")
    bucket.down = True
    assert check.backup(on, lambda: job, now=NOW)[0].status == FAIL
    assert check.backup(on, raising(ConfigError("The backup: put AWS_ACCESS_KEY_ID in .env")))[0].status == FAIL


def test_the_service_checks_skip_what_has_no_key(tmp_path):
    (tmp_path / ".env").write_text("OPENAI_API_KEY=o\n")
    cfg = load_config(Path(__file__).parents[1] / "config.toml", local=False)
    checks = check.service_checks(cfg, tmp_path).listed()
    names = [
        "OpenAI",
        "Local model",
        "Groq",
        "Cerebras",
        "Deepgram",
        "Cartesia",
        "On this machine",
        "Telegram",
        "Telegram reminders",
        "Home Assistant",
        "Who's home",
    ]
    assert [name for name, _ in checks] == names
    assert all(c().status == SKIP for name, c in checks if name != "OpenAI")  # no key for them, or not used


def test_keys_that_cant_run_tars_are_one_failure_in_place_of_the_services(tmp_path):
    (tmp_path / ".env").write_text("GROQ_API_KEY=g\n")
    cfg = load_config(Path(__file__).parents[1] / "config.toml", local=False)
    services = check.service_checks(cfg, tmp_path)
    assert services.keyed == [] and [name for name, _ in services.listed()] == [
        "API keys",
        "Telegram",
        "Telegram reminders",
        "Home Assistant",
        "Who's home",
    ]
    keys = services.keys()
    assert keys.status == FAIL and "DEEPGRAM_API_KEY or OPENAI_API_KEY" in keys.detail


def test_home_assistant_is_one_of_the_services_when_home_uses_it(tmp_path):
    from voice_assistant.config import HomeConfig

    (tmp_path / ".env").write_text("OPENAI_API_KEY=o\n")
    assert check.service_checks(cfg_with(HomeConfig()), tmp_path).home_assistant().status == SKIP
    on = cfg_with(HomeConfig(url="http://ha.invalid:8123"))
    hass = check.service_checks(on, tmp_path).home_assistant()
    assert hass.status == FAIL and "HOME_ASSISTANT_TOKEN" in hass.detail


class StartingHass:
    """Home Assistant as it starts: refusing `refused` pings, then answering, and reporting it's started only after
    `starting` more."""

    def __init__(self, refused: int = 0, starting: int = 0, config_fails: bool = False):
        self.refused, self.starting, self.config_fails, self.pings = refused, starting, config_fails, 0

    def ping(self):
        from voice_assistant.home import HomeError

        self.pings += 1
        if self.pings <= self.refused:
            raise HomeError("Home Assistant didn't answer (ConnectError)")
        return "API running."

    def running(self):
        from voice_assistant.home import HomeError

        if self.config_fails:
            raise HomeError("HTTP 401")
        return self.pings > self.refused + self.starting


def waited(hass, **limits):
    """What wait_for_home_assistant returned, and the seconds it slept, on a clock that only its sleeps move."""
    now = [0.0]
    said = check.wait_for_home_assistant(
        hass, sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0], **limits
    )
    return said, now[0]


def test_the_check_waits_for_home_assistant_to_finish_starting():
    # Restarted by an update just before: it answers at once, and has its entities 12 pings later.
    hass = StartingHass(refused=2, starting=12)
    assert waited(hass) == ("API running.", 14 * check.HASS_POLL_S)
    assert waited(StartingHass()) == ("API running.", 0.0)  # already up: no wait


def test_the_check_stops_waiting_for_home_assistant_in_time():
    from voice_assistant.home import HomeError

    assert waited(StartingHass(starting=1000), starting_s=60)[1] == 60  # still starting: checked as it is
    with pytest.raises(HomeError, match="didn't answer"):
        waited(StartingHass(refused=1000), refused_s=30)  # down: a person isn't kept long
    assert waited(StartingHass(config_fails=True)) == ("API running.", 0.0)  # won't say: not waited on


def test_reminders_waiting_for_telegram_are_counted_while_nothing_posts_them(log):
    import dataclasses

    from voice_assistant.config import TelegramConfig
    from voice_assistant.health import Heartbeat
    from voice_assistant.reminders import REMINDER, TELEGRAM, NewReminder, Reminders

    base = load_config(Path(__file__).parents[1] / "config.toml", local=False)
    on = dataclasses.replace(base, telegram=TelegramConfig(enabled=True, people={"Alon": 1}))
    now = time.time()
    assert check.telegram_waiting(on, log.folder, now).status == SKIP  # none
    reminders = Reminders(log.store)
    for minutes in (10, 1):  # one long overdue, one only just due
        new = NewReminder(REMINDER, "call mum", "alon", due=now - minutes * 60)
        reminders.add(new, TELEGRAM, channel=TELEGRAM, now=now - minutes * 60 - 1)
    stopped = check.telegram_waiting(on, log.folder, now)
    assert stopped.status == FAIL and stopped.detail == "1 waiting to be posted: Telegram isn't running"
    off = check.telegram_waiting(dataclasses.replace(on, telegram=TelegramConfig()), log.folder, now)
    assert off.status == WARN and "[telegram] off" in off.detail
    Heartbeat(log.folder, "telegram").beat()
    assert check.telegram_waiting(on, log.folder, time.time()).status == SKIP  # it's running: it'll post them


def test_home_assistant_is_checked_only_when_its_used_and_says_what_to_do():
    from voice_assistant.config import HomeConfig
    from voice_assistant.home import HomeError

    off = check.home_assistant(cfg_with(HomeConfig()), "t", raising(AssertionError("not asked")))
    assert off.status == SKIP
    on = cfg_with(HomeConfig(url="http://ha:8123"))
    assert "Long-lived access tokens" in check.home_assistant(on, None, lambda: None).fix
    refused = check.home_assistant(on, "t", raising(HomeError("Home Assistant refused the token")))
    assert refused.status == FAIL and "running at http://ha:8123" in refused.fix
    assert check.home_assistant(on, "t", lambda: "API running.").status == OK


def cfg_with(home):
    import dataclasses

    from voice_assistant.config import load_config

    return dataclasses.replace(load_config(Path(__file__).parents[1] / "config.toml", local=False), home=home)


def test_the_house_says_each_device_as_it_was_made_and_what_it_found():
    from evals.house import make_house
    from voice_assistant.home import Built

    h = make_house({"lock": "locked"})
    results = check.house(Built(h.tools, {"garage": "the plugin garden didn't load: oops"}), hass_ok=True)
    by_name = {r.name: r for r in results}
    assert by_name["garage"].status == FAIL and "didn't load" in by_name["garage"].detail
    assert by_name["front door"].status == OK and "lock.front_door locked" in by_name["front door"].detail
    assert by_name["tv"].status == OK and "it does tasks with pretend" in by_name["tv"].detail
    without = {r.name: r.status for r in check.house(Built(h.tools, {}), hass_ok=False)}
    assert without["front door"] == SKIP and without["tv"] == OK  # the box needs no Home Assistant


# Who's home: --check signs into each router; the Status page goes by how they last answered the assistant.

TWO_ROUTERS = (
    '[presence]\nenabled = true\npeople = { Alon = ["ca:fe:00:00:00:01"] }\n'
    '[[presence.routers]]\nkind = "technicolor"\naddress = "192.168.1.1"\nsecret = "ROUTER_PASSWORD"\n'
    '[[presence.routers]]\nkind = "xiaomi"\naddress = "192.168.1.160"\nsecret = "XIAOMI_PASSWORD"\n'
)


def test_check_signs_into_each_router_and_says_whose_phone_it_sees(tmp_path):
    from voice_assistant.routers import make

    fakes = {"technicolor": FakeHomeware(), "xiaomi": FakeXiaomi()}
    results = check.routers_now(
        presence_config(tmp_path, TWO_ROUTERS),
        {"ROUTER_PASSWORD": "hunter2!"}.get,
        lambda spec, password: make(spec, password, httpx.MockTransport(fakes[spec["kind"]])),
    )
    assert [(r.name, r.status, r.detail) for r in results] == [
        ("Router 192.168.1.1", OK, "3 devices connected; sees the phone of Alon"),
        ("Router 192.168.1.160", FAIL, "no XIAOMI_PASSWORD in .env"),
    ]
    assert check.routers_now(cfg_(), {}.get).status == SKIP


DOOR = '[[presence.doors]]\nname = "front door"\ntopic = "nuki/4224E764"\n'
BROKER = '[presence.mqtt]\naddress = "localhost"\nuser = "tars"\nsecret = "MQTT_PASSWORD"\n'


@pytest.mark.parametrize(
    "answer, status, says",
    [
        (("", ""), OK, "listening to the front door"),
        (("it refused TARS: Not authorized", ""), FAIL, "it refused TARS: Not authorized"),
        (("", "it lets TARS write on nuki/4224E764"), WARN, "it lets TARS write on nuki/4224E764"),
    ],
)
def test_check_connects_to_the_broker_the_doors_locks_publish_to(tmp_path, answer, status, says):
    asked = []
    cfg = presence_config(
        tmp_path, TWO_ROUTERS.replace("[[presence.routers]]", DOOR + BROKER + "[[presence.routers]]", 1)
    )
    results = check.routers_now(
        cfg,
        {"MQTT_PASSWORD": "hunter2"}.get,
        None,  # no router's password is in .env: none is signed into
        lambda mqtt, password, topics: asked.append((mqtt["address"], password, topics)) or answer,
    )
    assert asked == [("localhost", "hunter2", ["nuki/4224E764"])]
    assert (results[-1].name, results[-1].status) == ("Doors", status) and says in results[-1].detail
    if status == WARN:
        assert "mosquitto/acl" in results[-1].fix


@pytest.mark.parametrize(
    "state, status, says",
    [("off", OK, "the front door is shut"), ("on", OK, "the front door is open"),
     ("unavailable", WARN, "is unavailable: not heard from lately"), (None, FAIL, "no such entity")],
)  # fmt: skip
def test_check_reads_each_doors_sensor_in_home_assistant(tmp_path, state, status, says):
    from voice_assistant.home import HomeError

    def read(entity):
        assert entity == "binary_sensor.front_door"
        if state is None:
            raise HomeError("no such entity")
        return state

    door = DOOR + 'sensor = "binary_sensor.front_door"\n'
    body = TWO_ROUTERS.replace("[[presence.routers]]", door + BROKER + "[[presence.routers]]", 1)
    cfg = presence_config(tmp_path, '[home]\nurl = "http://127.0.0.1:8123"\n' + body)
    results = check.routers_now(cfg, {}.get, None, lambda *a: ("", ""), read)
    assert (results[-1].name, results[-1].status) == ("Door sensor (front door)", status) and says in results[-1].detail


def cfg_():
    return load_config(Path(__file__).parents[1] / "config.toml", local=False)


def test_the_status_page_goes_by_how_the_routers_last_answered_the_assistant(tmp_path):
    from voice_assistant.presence import Board, People, RouterStatus, State
    from voice_assistant.store import Store

    cfg, folder, now = presence_config(tmp_path, TWO_ROUTERS), tmp_path / "events", 1_800_000_000.0
    assert check.routers_last(cfg, folder, now).status == WARN  # no event log yet: asked about, never made
    assert not folder.exists()
    board = Board(Store(folder), People(cfg.presence.people))
    routers = [
        RouterStatus("192.168.1.1", "technicolor", ok_at=now, connected=9),
        RouterStatus("192.168.1.160", "xiaomi", ok_at=now - 600, error="no answer", error_at=now - 30),
    ]
    board.write({"alon": State(True, None, now)}, routers, now)
    assert [(r.status, r.detail) for r in check.routers_last(cfg, folder, now + 30)] == [
        (OK, "9 devices connected, just now"),
        (FAIL, "no answer"),
        (OK, "Alon: home"),
    ]
    # Hours later, with the assistant stopped: nothing is known now, failing or not.
    later = check.routers_last(cfg, folder, now + 3 * 3600)
    assert [r.status for r in later] == [WARN, WARN, OK] and later[-1].detail == "Alon: not known yet"
    assert check.routers_last(cfg_(), folder).status == SKIP


@pytest.mark.parametrize(("state", "held"), [("active", True), ("failed", False), ("inactive", False), (None, False)])
def test_a_device_that_wont_open_is_the_running_assistants_not_broken(state, held):
    asked = []

    def state_of(unit):
        asked.append(unit)
        return state

    result = check.assistant_has_it("Microphone", state_of)
    assert asked == ["voice-assistant"]
    if held:  # on Linux one program at a time has it, and the service only runs with it open
        assert result.status == OK and "running assistant" in result.detail
    else:  # nothing has it: the device's own failure stands
        assert result is None


def test_the_browser_is_checked_only_when_it_is_on(tmp_path, cfg):
    from voice_assistant.check import browser, errands_waiting
    from voice_assistant.config import BrowserConfig

    assert browser(cfg).status == SKIP and errands_waiting(cfg, tmp_path).status == SKIP
    on = dataclasses.replace(cfg, browser=BrowserConfig(enabled=True))
    from voice_assistant.browser import chrome

    found = browser(on)
    assert found.status == (OK if _has_chrome(chrome) and platform.system() == "Darwin" else FAIL)


def test_on_the_pi_the_browser_is_the_sprites_and_a_local_one_is_for_development_only(cfg, monkeypatch):
    from voice_assistant.check import browser
    from voice_assistant.config import BrowserConfig

    monkeypatch.setattr(check.platform, "system", lambda: "Linux")
    found = browser(dataclasses.replace(cfg, browser=BrowserConfig(enabled=True)))
    assert found.status == FAIL and "[browser] sprite" in found.detail and "setup.sh" in found.fix
    monkeypatch.setattr(check, "sprite_browser", lambda cfg, orders: check.Result("Browser", OK, "on the Sprite"))
    assert browser(dataclasses.replace(cfg, browser=BrowserConfig(enabled=True, sprite="tars-browser"))).status == OK


def _has_chrome(chrome) -> bool:
    try:
        return bool(chrome.executable())
    except RuntimeError:
        return False


def test_errands_asked_aloud_waiting_while_telegram_is_off_fail(tmp_path, cfg):
    from voice_assistant.browser.errands import VOICE, Queue
    from voice_assistant.check import errands_waiting
    from voice_assistant.config import BrowserConfig
    from voice_assistant.events import EventLog

    cfg = dataclasses.replace(cfg, browser=BrowserConfig(enabled=True))
    Queue(EventLog(tmp_path).store, clock=lambda: 0.0).add("Alon", "order a pizza on Wolt", VOICE)
    found = errands_waiting(cfg, tmp_path, now=1_000.0)
    assert found.status == FAIL and "Telegram isn't running" in found.detail


def test_a_silent_check_makes_the_voice_without_playing_it():
    played = []
    results = check.voice(lambda text: iter([b"audio"]), None)
    assert [r.name for r in results] == ["Voice"] and played == []
    loud = check.voice(lambda text: iter([b"audio"]), played.append)
    assert [r.name for r in loud] == ["Voice", "Speaker"] and played == [[b"audio"]]


def test_with_everything_at_home_and_no_keys_only_the_local_parts_are_checked(tmp_path):
    (tmp_path / ".env").write_text("")
    (tmp_path / "config.toml").write_text(
        '[stt]\nprovider = "local"\n[tts]\nprovider = "piper"\n[llm]\nlocal_model = "qwen3:8b"\n'
        'local_url = "http://127.0.0.1:9/v1"\ncerebras_model = ""'
    )
    services = check.service_checks(load_config(tmp_path / "config.toml"), tmp_path)
    results = {name: c() for name, c in services.keyed}
    assert {name for name, r in results.items() if r.status == SKIP} == {
        "OpenAI",
        "Groq",
        "Cerebras",
        "Deepgram",
        "Cartesia",
    }
    here = results["On this machine"]  # nothing downloaded into this folder yet
    assert (
        here.status == OK and "downloaded on first use" in here.detail and "the voice en_US-joe-medium" in here.detail
    )
    local = results["Local model"]  # nothing listens there
    assert local.status == FAIL and "http://127.0.0.1:9/v1" in local.detail and "ollama pull qwen3:8b" in local.fix


def test_a_local_server_without_the_model_says_which_to_pull():
    result = check.local_server_error("http://h:11434/v1", "qwen3:4b-instruct", ValueError("no model 'x' here"))
    assert result.status == FAIL and result.fix.startswith("ollama pull qwen3:4b-instruct")


def test_what_runs_at_home_is_ok_once_its_models_are_here(tmp_path):
    from voice_assistant.config import STTConfig, TTSConfig

    cfg = load_config(tmp_path / "none.toml")
    cfg = dataclasses.replace(
        cfg, stt=STTConfig(provider="local", local_model="base.en"), tts=TTSConfig(provider="piper")
    )
    (tmp_path / "models" / "piper").mkdir(parents=True)
    (tmp_path / "models" / "piper" / "en_US-joe-medium.onnx").write_bytes(b"")
    result = check.local_parts(cfg, tmp_path, cached=lambda model: True)
    assert result.status == OK and result.detail == "faster-whisper base.en, Piper en_US-joe-medium"
    later = check.local_parts(cfg, tmp_path, cached=lambda model: False)
    assert later.status == OK and "downloaded on first use: faster-whisper's base.en" in later.detail


def test_parakeet_is_here_once_its_folder_has_the_model(tmp_path):
    from voice_assistant.config import STTConfig, TTSConfig
    from voice_assistant.stt import PARAKEET_FILES

    cfg = dataclasses.replace(load_config(tmp_path / "none.toml"), stt=STTConfig(provider="local"))
    coming = check.local_parts(cfg, tmp_path, cached=lambda model: True)
    assert coming.detail == "Parakeet 110m; downloaded on first use: speech to text's parakeet-110m (about 135 MB)"
    (where := tmp_path / "models" / "parakeet" / "parakeet-110m").mkdir(parents=True)
    for f in PARAKEET_FILES:
        (where / f).write_bytes(b"")
    assert check.local_parts(cfg, tmp_path, cached=lambda model: False).detail == "Parakeet 110m"
    mac = TTSConfig(provider="local", local_url="http://mac:8103/v1", model="kokoro", voice="am_michael")
    detail = check.local_parts(dataclasses.replace(cfg, tts=mac), tmp_path, cached=lambda model: False).detail
    assert detail == "Parakeet 110m, a voice at http://mac:8103/v1 (kokoro, am_michael)"


class LocalServer:
    def __init__(self, ids, seconds=0.0):
        self.ids, self.seconds, self.asked = ids, seconds, []
        self.models = type("Models", (), {"list": lambda _: [type("M", (), {"id": i}) for i in self.ids]})()
        self.chat = type("Chat", (), {"completions": type("C", (), {"create": self._answer})()})()

    def with_options(self, **_):
        return self

    def _answer(self, **request):
        self.asked.append(request)
        time.sleep(self.seconds)


def test_a_local_server_that_doesn_t_list_the_model_is_a_warning_naming_what_it_has():
    server = LocalServer(["qwen3-4b.gguf"])
    result = check.local_server(server, "http://h:8080/v1", "qwen3:4b-instruct")
    assert result.status == WARN and "lists qwen3-4b.gguf" in result.detail and server.asked == []


@pytest.mark.parametrize("seconds, status", [(0.0, OK), (0.05, WARN)])
def test_the_model_at_home_is_asked_for_one_word_and_too_slow_for_a_voice_is_said(monkeypatch, seconds, status):
    monkeypatch.setattr(check, "SLOW_FOR_A_VOICE_S", 0.03)
    server = LocalServer(["qwen3:4b-instruct"], seconds)
    result = check.local_server(server, "http://h:11434/v1", "qwen3:4b-instruct", ask=True)
    assert result.status == status and server.asked[0]["max_tokens"] == 1
    assert ("where-to-run-it" in result.fix) is (status == WARN)


def test_a_web_ui_nobody_set_up_here_isn_t_a_thing_to_look_at_and_neither_is_its_sign_in():
    cfg = cfg_()
    (alone,) = check.web(raising(ConnectionRefusedError()), 8080, cfg, installed=False)
    assert alone.status == SKIP and "voice-assistant --web" in alone.detail
    there, signing = check.web(raising(ConnectionRefusedError()), 8080, cfg, installed=True)
    assert there.status == WARN and signing.name == "Web UI sign-in"


def test_the_status_page_only_looks_at_the_list_and_never_asks_the_model_at_home():
    server = LocalServer(["qwen3:4b-instruct"])
    result = check.local_server(server, "http://h:11434/v1", "qwen3:4b-instruct")
    assert result.status == OK and server.asked == []


def test_a_model_listed_but_not_answering_in_time_is_a_warning_not_nothing_there():
    server = LocalServer(["qwen3:4b-instruct"])
    server._answer = lambda **request: (_ for _ in ()).throw(TimeoutError("Request timed out."))
    server.chat.completions.create = server._answer
    result = check.local_server(server, "http://h:11434/v1", "qwen3:4b-instruct", ask=True)
    assert result.status == WARN and "lists qwen3:4b-instruct" in result.detail


def test_a_speech_to_text_server_at_home_is_checked_with_half_a_second_of_silence(tmp_path, monkeypatch):
    from voice_assistant import wiring
    from voice_assistant.config import STTConfig

    cfg = dataclasses.replace(
        cfg_(), stt=STTConfig(provider="local", local_url="http://h:8101/v1", local_model="small.en")
    )
    assert check.local_parts(cfg, tmp_path, lambda m: True).detail == "speech to text at http://h:8101/v1 (small.en)"

    class Down:
        def session(self):
            raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(wiring, "home_transcriber", lambda cfg: Down())
    down = check.local_parts(cfg, tmp_path, lambda m: True, ask=True)
    assert (
        down.status == FAIL
        and "nothing transcribing at http://h:8101/v1" in down.detail
        and "whisper-server" in down.fix
    )
