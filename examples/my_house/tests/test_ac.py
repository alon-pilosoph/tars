"""The Electra AC: onboarding reads a remote's presses and works out its code from them alone, checked against every
press; TARS then makes codes the way that remote does, and toggles the power only when it has to."""

import json
import math
import random
from datetime import UTC, datetime
from pathlib import Path

import pytest

from examples.my_house.ac import (
    AC,
    DISTANCE,
    MANCHESTER,
    Profile,
    Settings,
    State,
    frame_pulses,
    with_checksum,
)
from examples.my_house.ac_onboard import (
    STEPS,
    Capture,
    _load_captures,
    capture,
    decode,
    fit,
    parse_screen,
    published,
    run_fit,
)
from voice_assistant.home import HomeError, Request

ELECTRA_MODES = {"cool": 1, "heat": 2, "auto": 3, "dry": 4, "fan": 5}
ELECTRA_FANS = {"low": 0, "medium": 1, "high": 2, "auto": 3}
ELECTRA_TIMING = {"unit": 1000, "header": [3, 3], "trailer": 4, "one": "01", "gap": 0}


def electra_bits(s: Settings, power: bool, hide_fan_mode_temperature: bool = False) -> str:
    """The 34 bits Electra's remotes send, as published (github.com/barakwei/IRelectra), first bit first."""
    temperature = 0 if hide_fan_mode_temperature and s.mode == "fan" else s.temperature - 15
    value = (
        power << 33
        | ELECTRA_MODES[s.mode] << 30
        | ELECTRA_FANS[s.fan] << 28
        | s.swing << 25
        | temperature << 19
        | 1 << 1
    )
    return format(value, "034b")


def captured(pulses: list[int], rng: random.Random) -> list[int]:
    """As a Tuya blaster hears a remote: marks a little long, spaces a little short, none exactly."""
    return [max(50, p + (60 if i % 2 == 0 else -60) + rng.randint(-40, 40)) for i, p in enumerate(pulses)]


def press_through_the_steps(bits_for, scheme=MANCHESTER, timing=ELECTRA_TIMING, repeats=3) -> list[Capture]:
    """Every onboarding step, pressed on a remote that writes `bits_for(settings, power)`."""
    rng, screen, captures = random.Random(7), Settings("cool", 23, "auto"), []
    for step in STEPS:
        if step.setup.startswith("Set it to"):
            screen = Settings(screen.mode, int(step.setup.split()[3]), screen.fan, screen.swing)
        screen = step.expect(step.first(screen))
        pulses = captured(frame_pulses(bits_for(screen, step.power), scheme, timing, repeats), rng)
        captures.append(Capture(screen, step.power, pulses, step.name))
    return captures


def electra_profile() -> dict:
    result = fit(press_through_the_steps(electra_bits))
    assert result.profile, result.report
    return result.profile


# Reading presses.


def test_a_manchester_press_reads_back_as_its_bits_whatever_the_first_and_last_bit():
    rng = random.Random(1)
    for bits in ("1" + "0" * 32 + "1", "0" * 33 + "1", "0110" * 8 + "01", "1" * 34):
        pulses = captured(frame_pulses(bits, MANCHESTER, ELECTRA_TIMING, 3), rng)
        d = decode(pulses)
        assert d and (d.scheme, d.bits, d.repeats) == (MANCHESTER, bits, 3)
        assert d.timing["header"] == [3, 3] and d.timing["trailer"] == 4


def test_frames_with_a_gap_between_them_read_as_repeats():
    timing = {**ELECTRA_TIMING, "gap": 20000}
    d = decode(captured(frame_pulses("1100" * 8, MANCHESTER, timing, 2), random.Random(2)))
    assert d and d.bits == "1100" * 8 and d.repeats == 2 and 19000 < d.timing["gap"] < 21000


def test_a_pulse_distance_press_reads_back_as_its_bits():
    timing = {"header": [9000, 4500], "mark": 560, "zero": 560, "one": 1690, "trailer": 560, "gap": 40000}
    bits = "1100101000001111" * 2
    d = decode(captured(frame_pulses(bits, DISTANCE, timing, 2), random.Random(3)))
    assert d and (d.scheme, d.bits, d.repeats) == (DISTANCE, bits, 2)


def test_a_cut_off_press_doesnt_read():
    pulses = frame_pulses("1" * 34, MANCHESTER, ELECTRA_TIMING, 3)
    assert decode(pulses[5:]) is None and decode(pulses[:8]) is None


# Working out the code.


def test_electras_layout_is_found_from_the_presses_alone():
    profile = electra_profile()
    fields = profile["fields"]
    assert fields["power"]["at"] == [0] and fields["power"]["values"] == {"press": "1", "none": "0"}
    assert fields["mode"]["values"] == {"cool": "001", "heat": "010", "auto": "011", "dry": "100", "fan": "101"}
    assert fields["fan"]["values"] == {"auto": "11", "low": "00", "medium": "01", "high": "10"}
    assert sorted(int(t) for t in fields["temperature"]["values"]) == list(range(16, 31))
    p = Profile(profile)
    for t in range(16, 31):  # every temperature, heard or only counted
        s = Settings("heat", t, "high", True)
        assert p.bits(s, True) == electra_bits(s, True)


def test_every_code_tars_makes_reads_back_as_the_remote_would_send_it():
    p = Profile(electra_profile())
    for s, toggle in [(Settings("cool", 22, "low"), False), (Settings("dry", 27, "auto", True), True)]:
        d = decode(p.pulses(s, toggle))
        assert d and d.bits == electra_bits(s, toggle) and d.repeats == 3


def test_a_mode_that_writes_the_temperature_its_own_way_is_left_out_not_sent_wrong():
    result = fit(press_through_the_steps(lambda s, power: electra_bits(s, power, hide_fan_mode_temperature=True)))
    assert result.profile and "fan" not in result.profile["fields"]["mode"]["values"]
    assert any("fan mode is left out" in line for line in result.report)


def test_electras_published_code_makes_a_profile_with_nothing_recorded(tmp_path):
    assert run_fit(tmp_path, published()) == 0
    profile = Profile.load(tmp_path / "profile.json")
    for s in (Settings("heat", 30, "high", True), Settings("dry", 16, "low"), Settings("auto", 22, "medium")):
        for power in (True, False):
            assert profile.bits(s, power) == electra_bits(s, power)
    assert profile.temperatures() == (16, 30) and not profile.checked  # still to be tried on the AC


def test_a_checksum_in_the_last_byte_is_found_and_made():
    modes = {"cool": 1, "heat": 2, "auto": 3, "dry": 4, "fan": 5}
    fans = {"low": 0, "medium": 1, "high": 2, "auto": 3}

    def bits_for(s: Settings, power: bool) -> str:
        first = format(power << 7 | modes[s.mode] << 4 | fans[s.fan] << 2 | s.swing << 1, "08b")
        frame = "11000011" + first + format(s.temperature - 16, "05b") + "000" + "00000000"
        return with_checksum(frame, {"order": "lsb"})

    timing = {"header": [9000, 4500], "mark": 560, "zero": 560, "one": 1690, "trailer": 560, "gap": 40000}
    result = fit(press_through_the_steps(bits_for, DISTANCE, timing, 2))
    assert result.profile and result.profile["checksum"] == {"kind": "sum8", "order": "lsb"}
    p = Profile(result.profile)
    s = Settings("heat", 19, "medium")
    assert p.bits(s, False) == bits_for(s, False)


def test_a_bit_that_follows_no_setting_means_no_profile():
    counter = iter(range(1000))
    result = fit(press_through_the_steps(lambda s, power: electra_bits(s, power)[:-3] + str(next(counter) % 2) + "10"))
    assert result.profile is None


def test_without_a_power_press_there_is_no_profile():
    captures = [c for c in press_through_the_steps(electra_bits) if not c.power]
    result = fit(captures)
    assert result.profile is None and any("power" in line for line in result.report)


def test_a_typo_on_the_screen_is_caught_not_learned():
    captures = press_through_the_steps(electra_bits)
    captures[2].settings = Settings("cool", 25, "auto")  # said 25; the remote sent 24
    result = fit(captures)
    assert result.profile is None and "different codes" in result.report[-1]


@pytest.mark.parametrize(
    ("typed", "settings"),
    [
        ("", Settings("cool", 24, "auto")),
        ("heat 26 high swing", Settings("heat", 26, "high", True)),
        ("fan - 2", Settings("fan", 24, "medium")),
        ("dry 22 a noswing", Settings("dry", 22, "auto")),
    ],
)
def test_what_the_screen_shows_is_read(typed, settings):
    assert parse_screen(typed, Settings("cool", 24, "auto")) == settings


@pytest.mark.parametrize("typed", ["freeze 24 auto", "cool hot auto", "cool 24 turbo", "cool 24 auto swing extra x"])
def test_a_screen_it_cant_read_says_why(typed):
    with pytest.raises(ValueError):
        parse_screen(typed, Settings())


def test_capturing_with_every_guess_taken_gives_a_profile(tmp_path, monkeypatch):
    """The whole capture, as someone does it who only presses Enter: the remote does what the steps say it will."""
    rng, screen = random.Random(5), [Settings("cool", 23, "auto")]
    steps = iter(STEPS)

    class Remote:
        def learn(self, timeout_s=20.0):
            step = next(steps)
            if step.setup.startswith("Set it to"):
                screen[0] = Settings("cool", int(step.setup.split()[3]), "auto")
            screen[0] = step.expect(step.first(screen[0]))
            return captured(frame_pulses(electra_bits(screen[0], step.power), MANCHESTER, ELECTRA_TIMING, 3), rng)

    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    capture(Remote(), tmp_path, again=None)
    saved = json.loads((tmp_path / "captures.json").read_text())
    assert len(saved) == len(STEPS) and fit(_load_captures(tmp_path)).profile


# The AC in use.


class Sent:
    def __init__(self, fail=False):
        self.codes, self.fail = [], fail

    def __call__(self, pulses):
        if self.fail:
            raise HomeError("the IR blaster didn't answer")
        d = decode(pulses)
        self.codes.append((d.bits[0] == "1", d.bits))


def ac(tmp_path: Path, sensor=None, sent=None, clock=None) -> tuple[AC, Sent, Path]:
    """The AC, its blaster, and where it keeps its state. `sensor()`: the light sensor's state, or all of what Home
    Assistant says of it. `clock`: [seconds], which only waiting (and the test) moves."""
    sent, clock = sent or Sent(), clock or [1000.0]
    path = tmp_path / "state.json"
    hass = None
    if sensor is not None:
        hass = type("Hass", (), {"state": lambda self, entity: _as_state(sensor())})()

    def sleep(s):
        clock[0] += s

    light = "binary_sensor.ac_light" * (sensor is not None)
    unit = AC("AC", Profile(electra_profile()), sent, path, hass, light, clock=lambda: clock[0], sleep=sleep)
    return unit, sent, path


def _as_state(found) -> dict:
    return found if isinstance(found, dict) else {"state": found}


NOTHING = {"mode": None, "temperature": None, "fan": None}
START = 1_800_000_000  # when Home Assistant says the sensor last reported before the toggle


def light(state: str, changed: float, reported: float) -> dict:
    """The light sensor's state as Home Assistant has it: what it says, when that changed, when it last reported."""
    at = [datetime.fromtimestamp(START + t, UTC).isoformat() for t in (changed, reported)]
    return {"state": state, "last_changed": at[0], "last_reported": at[1]}


def every_2_s(t: float) -> float:
    """A sensor that reports every 2 s, changed or not."""
    return 2 * math.floor(t / 2)


def test_on_toggles_when_tars_thinks_its_off(tmp_path):
    unit, sent, path = ac(tmp_path)
    said = unit.call("on", {**NOTHING, "temperature": 22})
    assert said.startswith("sent: turn on, set to cool 22, fan auto") and sent.codes[-1][0] is True
    assert State.load(path).on


def test_set_while_on_leaves_the_power_alone(tmp_path):
    unit, sent, _ = ac(tmp_path)
    unit.call("on", NOTHING)
    said = unit.call("set", {**NOTHING, "temperature": 21})
    assert said.startswith("sent: cool 21, fan auto; TARS thinks the AC was already on") and sent.codes[-1][0] is False


@pytest.mark.parametrize("action", ["on", "off"])
def test_asked_for_what_tars_thinks_it_already_is_it_toggles_anyway(tmp_path, action):
    # Someone used the remote or the wall controller: whoever asks can see the AC, TARS can't.
    unit, sent, path = ac(tmp_path)
    if action == "on":
        unit.call("is_on", NOTHING)
    said = unit.call(action, NOTHING)
    assert said.startswith(f"sent: turn {action}")
    assert sent.codes[-1][0] is True and State.load(path).on is (action == "on")


def test_the_same_ask_again_soon_after_doesnt_toggle_it_back(tmp_path):
    clock = [1000.0]
    unit, sent, _ = ac(tmp_path, clock=clock)
    unit.call("off", NOTHING)  # TARS had it off, but was asked: toggled
    clock[0] += 20
    said = unit.call("off", NOTHING)  # said twice, or retried: a second toggle would turn it back on
    assert said.startswith("nothing sent: TARS turned the AC off 20 seconds ago") and "is_on, then off" in said
    assert len(sent.codes) == 1
    unit.call("on", NOTHING)
    clock[0] += 20
    said = unit.call("on", {**NOTHING, "temperature": 23})  # its settings, without the power
    assert said.startswith("sent: cool 23, fan auto, without touching its power") and sent.codes[-1][0] is False
    clock[0] += 60
    assert unit.call("off", NOTHING).startswith("sent: turn off")  # long enough after: a new ask
    unit.call("is_off", NOTHING)
    assert unit.call("off", NOTHING).startswith("sent: turn off")  # told, not sent: a correction, then the ask
    assert [toggle for toggle, _ in sent.codes] == [True, True, False, True, True]


TURN_ON_WORDS = ["Turn on the AC on heat.", "Turn the AC on on heat.", "Turn ac on heat", "switch it on"]


@pytest.mark.parametrize("heard", TURN_ON_WORDS)
def test_a_set_for_turn_on_words_turns_it_on_even_when_tars_thinks_its_on(tmp_path, heard):
    # Someone turned it off with the remote; TARS still has it as on, and the model asked for a set, not an on.
    unit, sent, path = ac(tmp_path)
    unit.call("is_on", NOTHING)
    said = unit.call("set", {**NOTHING, "mode": "heat"}, Request(heard=heard))
    assert said.startswith("sent: turn on, set to heat") and sent.codes[-1][0] is True and State.load(path).on


def test_a_set_for_turn_on_words_while_off_turns_it_on(tmp_path):
    unit, sent, _ = ac(tmp_path)
    said = unit.call("set", {**NOTHING, "mode": "heat"}, Request(heard="turn on the air conditioner on heat"))
    assert said.startswith("sent: turn on, set to heat") and sent.codes[-1][0] is True


@pytest.mark.parametrize("heard", ["turn the AC to heat", "turn the temperature down on the AC", "set it on heat", ""])
def test_a_set_for_other_words_leaves_the_power_alone(tmp_path, heard):
    unit, sent, _ = ac(tmp_path)
    unit.call("is_on", NOTHING)
    said = unit.call("set", {**NOTHING, "mode": "heat"}, Request(heard=heard))
    assert said.startswith("sent: heat") and sent.codes[-1][0] is False


def test_set_while_off_says_so_and_sends_nothing(tmp_path):
    unit, sent, _ = ac(tmp_path)
    assert unit.call("set", {**NOTHING, "mode": "heat"}).startswith("error: the AC is off") and sent.codes == []


def test_being_told_the_ac_is_on_sends_nothing_and_makes_off_toggle(tmp_path):
    unit, sent, path = ac(tmp_path)
    assert unit.call("is_on", NOTHING) == "noted: the AC is on; nothing was sent" and sent.codes == []
    assert "someone said so" in unit.status()
    unit.call("off", NOTHING)
    assert sent.codes[-1][0] is True and not State.load(path).on
    assert unit.status().startswith("AC: off (TARS turned it off)")


def test_settings_it_has_no_code_for_are_an_error(tmp_path):
    unit, sent, _ = ac(tmp_path)
    assert "from 16 to 30" in unit.call("on", {**NOTHING, "temperature": 35})
    assert "modes cool" in unit.call("on", {**NOTHING, "mode": "turbo"})
    assert sent.codes == []


def test_the_last_settings_are_kept_for_next_time(tmp_path):
    unit, sent, _ = ac(tmp_path)
    unit.call("on", {"mode": "heat", "temperature": 26, "fan": "low"})
    unit.call("off", NOTHING)
    unit.call("on", NOTHING)
    assert sent.codes[-1] == (True, electra_bits(Settings("heat", 26, "low"), True))


def test_with_the_light_sensor_it_checks_and_sends_once_more_if_it_was_missed(tmp_path):
    # The sensor reports every 2 s: still off well after the first toggle, so the AC missed it. The second one, sent
    # at 6 s, turns it on.
    clock = [0.0]

    def sensor():
        t = clock[0]
        return light("on", 8, every_2_s(t)) if t >= 8 else light("off", -100, every_2_s(t))

    unit, sent, path = ac(tmp_path, sensor=sensor, clock=clock)
    said = unit.call("on", NOTHING)
    assert said == "done: the AC is on (on the second try), its light says so"
    assert [toggle for toggle, _ in sent.codes] == [True, True] and State.load(path).how == "sensor"


@pytest.mark.parametrize("reported", [0.0, 0.3])  # nothing since; once, a moment after the toggle, before it showed
def test_a_slow_light_sensor_gets_no_second_toggle(tmp_path, reported):
    # The AC came on at once, but the sensor says so only after 7 s: a second toggle sent then would turn it off, and
    # the late "on" would have said it was done.
    clock = [0.0]

    def sensor():
        t = clock[0]
        if t >= 7:
            return light("on", 7, 7)
        return light("off", -100, reported if t >= reported else -100)

    unit, sent, _ = ac(tmp_path, sensor=sensor, clock=clock)
    said = unit.call("on", NOTHING)
    assert said.startswith("not confirmed: sent it, but the AC's light sensor hasn't reported since")
    assert [toggle for toggle, _ in sent.codes] == [True]


class FailsAgain(Sent):
    """The blaster sending the first code, then not answering."""

    def __call__(self, pulses):
        if self.codes:
            raise HomeError("the IR blaster didn't answer")
        super().__call__(pulses)


def test_a_second_toggle_that_cant_be_sent_is_not_confirmed_rather_than_nothing_changed(tmp_path):
    clock = [0.0]
    unit, sent, path = ac(tmp_path, lambda: light("off", -100, every_2_s(clock[0])), FailsAgain(), clock)
    said = unit.call("on", NOTHING)
    assert said == (
        "not confirmed: sent it, and the AC's light still says off; sending it again failed (the IR blaster didn't "
        "answer)"
    )
    assert len(sent.codes) == 1 and not State.load(path).on


def test_a_light_sensor_that_doesnt_answer_gets_no_second_toggle(tmp_path):
    unit, sent, path = ac(tmp_path, sensor=lambda: "unavailable")
    assert unit.call("on", NOTHING) == "not confirmed: sent it, but the AC's light sensor didn't answer"
    assert [toggle for toggle, _ in sent.codes] == [True] and State.load(path).how == "sent"


def test_with_the_light_sensor_on_already_means_no_toggle(tmp_path):
    unit, sent, _ = ac(tmp_path, sensor=lambda: "on")
    assert unit.call("on", NOTHING).startswith("sent: cool 24") and sent.codes[-1][0] is False
    assert unit.status().startswith("AC: on (its light says so)")


def test_with_the_light_sensor_off_already_off_sends_nothing(tmp_path):
    unit, sent, _ = ac(tmp_path, sensor=lambda: "off")
    assert unit.call("off", NOTHING) == "already off, its light says so, so nothing was sent" and sent.codes == []


def test_a_blaster_that_doesnt_answer_changes_nothing(tmp_path):
    unit, _, path = ac(tmp_path, sent=Sent(fail=True))
    with pytest.raises(HomeError):
        unit.call("on", NOTHING)
    assert not State.load(path).on


def test_a_profile_from_another_version_is_refused(tmp_path):
    with pytest.raises(ValueError):
        Profile({"scheme": "morse"})
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({**electra_profile(), "fields": {}}))
    with pytest.raises(ValueError, match="no power bit"):
        Profile.load(path)


def test_the_ac_says_how_to_use_it_and_what_check_finds(tmp_path):
    unit, _, _ = ac(tmp_path)
    assert unit.actions == ("status", "on", "off", "set", "is_on", "is_off")
    assert "16 to 30 degrees" in unit.what() and "is_on or is_off" in unit.rules()
    assert "even if TARS thinks it already is" in unit.rules()
    (untried,) = unit.check()  # fitted from the presses, never tried on the AC itself
    assert untried.status == "warn" and "ac_onboard try" in untried.fix
    unit.profile.checked = True
    (found,) = unit.check()
    assert found.status == "ok" and found.detail.startswith("profile: cool")


def test_at_a_glance_on_with_its_settings_and_how_tars_knows(tmp_path):
    unit, _, _ = ac(tmp_path)
    assert unit.glance() == "off (as TARS last set it)"
    unit.call("on", {**NOTHING, "temperature": 24})
    assert unit.glance() == "on · cool 24, fan auto (as TARS last set it)"
    seen, _, _ = ac(tmp_path / "seen", sensor=lambda: "on")  # its light says so: nothing to add
    assert seen.glance() == "on · cool 24, fan auto"


def test_a_chats_buttons_know_its_modes_and_whether_its_on(tmp_path):
    unit, _, _ = ac(tmp_path)
    assert unit.power() is False and {"cool", "heat"} <= set(unit.modes())
    unit.call("on", NOTHING)
    assert unit.power() is True
    seen, _, _ = ac(tmp_path, sensor=lambda: "off")
    assert seen.power() is False  # its light, over what TARS sent


@pytest.mark.parametrize("really", [True, False])
@pytest.mark.parametrize("button, want", [("heat", True), ("cool", True), ("off", False)])
def test_a_chats_button_tapped_again_puts_right_an_ac_tars_has_wrong(tmp_path, really, button, want):
    """Through the card itself: what's sent has the power bit only when it's needed, or the first tap didn't do it."""
    from voice_assistant.config import HomeConfig
    from voice_assistant.home import HomeTools
    from voice_assistant.telegram_menu import Menu

    clock = [START]
    unit, sent, path = ac(tmp_path, clock=clock)
    State(on=not really, settings=Settings("cool", 24, "auto"), how="sent", at=START - 3600).save(path)
    menu = Menu(HomeTools(HomeConfig(), {"AC": unit}), clock=lambda: clock[0])
    (card,) = menu.run("Alon", "/ac")
    data = next(d for label, d in card.rows[0] if label.lower() == button)
    on, taps = really, 0
    while taps == 0 or on != want:
        taps, before = taps + 1, len(sent.codes)
        menu.tap("Alon", data)
        on ^= sum(power for power, _ in sent.codes[before:]) % 2 == 1  # each power bit switches it over
        clock[0] += 10
        assert taps <= 2
    assert State.load(path).on == want
