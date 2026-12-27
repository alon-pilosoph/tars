"""House commands handled on the Pi ([home] commands_on_pi, docs/home.md#house-commands-on-the-pi): "lock the door",
"turn off the boiler", "AC to 23" done at once, with no model, and (commands_offline) with the internet down.

The phrases are made from the house's own devices: verbs ("turn on", "switch off", "put on", "lock"), each device by
its name and label, temperatures for a device that takes one, "turn on the AC on heat" for one with modes, and the
polite bits ("please", "can you", "TARS").
A request that's exactly one of them (as speech to text wrote it, or as Vosk heard it from the same list when the
cloud can't be reached) becomes the home tool's own call, with the same checks: done only when the device says so,
and never unlocking, which stays with the model and its challenge. Anything else goes on to the model as ever.

TARS answers in its own voice from a few lines for each outcome (done, on its way, sent, not confirmed, couldn't),
made ahead and kept on disk, never the same one twice running when there's another. The exchange joins the
conversation, so "and the boiler" can follow.
"""

import random
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NamedTuple

from .home import LOCK, OFF, ON, SET, Request

if TYPE_CHECKING:
    from .home import Device
    from .stt import Session, Transcriber

WITTY_FROM_HUMOR = 50  # [llm] humor, percent: the replies with a joke in them, from here on
# Said before the outcome, only while the house is still at it (assistant.py): after the thing is done, it says nothing.
ON_IT = "On it."
ON_IT_AFTER_S = 0.3  # how long the house has to answer, once the turn is over, before ON_IT is said
ON_PI = "pi"  # answered_by for a turn handled here, as the turns table keeps it
# A fixed range, not each device's own: anything else goes to the model, and a device that can't take one of these
# answers with an error, said as "couldn't".
TEMPERATURES = range(16, 31)
# [home] local_first: a recording longer than this, its end-of-turn silence included, is no house command; it goes
# straight to the cloud.
LONGEST_COMMAND_S = 8.0
NUMBER_WORDS = {
    16: "sixteen", 17: "seventeen", 18: "eighteen", 19: "nineteen", 20: "twenty", 21: "twenty one",
    22: "twenty two", 23: "twenty three", 24: "twenty four", 25: "twenty five", 26: "twenty six",
    27: "twenty seven", 28: "twenty eight", 29: "twenty nine", 30: "thirty",
}  # fmt: skip
POLITE_BEFORE = ("", "please ", "can you ", "could you ", "will you ", "tars ", "hey tars ")
POLITE_AFTER = ("", " please")
VERBS = {
    ON: ("turn on {d}", "turn {d} on", "switch on {d}", "switch {d} on", "put on {d}", "put {d} on"),
    OFF: (
        "turn off {d}",
        "turn {d} off",
        "switch off {d}",
        "switch {d} off",
        "{d} off",
        "off {d}",
    ),  # its first word lost: "off the AC"
    LOCK: ("lock {d}",),
}
SET_TEMPERATURE = ("set {d} to {t}", "{d} to {t}", "turn {d} to {t}", "put {d} on {t}", "set {d} to {t} degrees",
                   "{d} to {t} degrees", "make {d} {t} degrees")  # fmt: skip
# Turned on in one of its modes. "Put the AC on heat" isn't here: said of an AC that's on, it's a change of mode, and
# on would press a power button that switches either way. The model can tell which was meant.
ON_IN_MODE = tuple(
    f"{verb} {prep} {{m}}{mode}"
    for verb in ("turn on {d}", "turn {d} on", "switch on {d}", "switch {d} on")
    for prep in ("on", "in", "to")
    for mode in ("", " mode")
)
MODES_SAID = {"cool": ("cool", "cooling"), "heat": ("heat", "heating")}  # any other mode is said as it's named
# What the home tool's answer starts with (home.Device): each outcome has its own lines. Anything else is said as not
# confirmed, which claims neither way.
DONE, STARTED, SENT, NOT_CONFIRMED, COULDNT = "done", "started", "sent", "not confirmed", "couldn't"
ALREADY, NOT_AGAIN = "already", "not again"
OUTCOMES = {"done": DONE, "started": STARTED, "sent": SENT, "not confirmed": NOT_CONFIRMED, "error": COULDNT,
            "refused": COULDNT, "already": ALREADY, "nothing sent": NOT_AGAIN}  # fmt: skip
WITTY = {
    DONE: {
        ON: ["{label}'s on.", "{label} on."],
        OFF: ["{label}'s off.", "{label} off.", "Done. {label}'s off."],
        LOCK: ["{label}'s locked.", "Locked.", "Locked. Fort Knox has nothing on us."],
        SET: ["{label} to {t} degrees.", "{t} degrees it is.", "Set. {label} to {t}."],
    },
    STARTED: {
        ON: ["{label}'s turning on.", "{label}'s on its way."],
        OFF: ["{label}'s turning off.", "{label}'s switching off."],
        LOCK: ["{label}'s locking.", "Locking. Give it a second."],
        SET: ["{label}'s going to {t} degrees.", "{t} degrees, on its way."],
    },
    SENT: ["Sent it to the {mid}.", "Sent to the {mid}. It doesn't tell me if it took."],
    NOT_CONFIRMED: ["The {mid} didn't confirm it. Check it, or ask me again.", "The {mid} didn't answer. Try again."],
    COULDNT: ["Couldn't do that with the {mid}.", "No luck with the {mid}. Nothing done."],
    ALREADY: ["The {mid} was like that already."],
    NOT_AGAIN: ["I only just sent that to the {mid}. If it didn't take, tell me how it is now."],
}
PLAIN = {
    DONE: {
        ON: ["{label}'s on."],
        OFF: ["{label}'s off."],
        LOCK: ["{label}'s locked."],
        SET: ["{label} to {t} degrees."],
    },
    STARTED: {
        ON: ["{label}'s turning on."],
        OFF: ["{label}'s turning off."],
        LOCK: ["{label}'s locking."],
        SET: ["{label}'s going to {t} degrees."],
    },
    SENT: ["Sent it to the {mid}."],
    NOT_CONFIRMED: ["The {mid} didn't confirm it. Check it, or ask me again."],
    COULDNT: ["Couldn't do that with the {mid}."],
    ALREADY: ["The {mid} was like that already."],
    NOT_AGAIN: ["I only just sent that to the {mid}. If it didn't take, tell me how it is now."],
}


@dataclass(frozen=True)
class Command:
    device: str
    action: str
    temperature: int | None = None
    mode: str | None = None

    @property
    def args(self) -> dict:
        settings = {"temperature": self.temperature, "mode": self.mode}
        return {"device": self.device, "action": self.action} | {k: v for k, v in settings.items() if v is not None}


class DeviceWords(NamedTuple):
    """A device as house commands say it: its name in config.toml, its label, what it does, whether it takes a
    temperature, and the modes it can be turned on in."""

    name: str
    label: str
    actions: tuple[str, ...]
    takes_temperature: bool
    modes: tuple[str, ...] = ()


def device_words(devices: Mapping[str, Device]) -> list[DeviceWords]:
    """The house's devices (Home.devices), as house commands and house recording sessions say them."""
    return [
        DeviceWords(name, d.display, tuple(d.actions), SET in d.actions and d.takes_temperature, _modes(d))
        for name, d in devices.items()
    ]


def _modes(device: Device) -> tuple[str, ...]:
    modes = getattr(device, "modes", None)  # a plugin's device needn't subclass Device
    return tuple(modes()) if callable(modes) else ()


def normalize(text: str) -> str:
    """Lower case, no punctuation, numbers as digits and spoken numbers too: "Set the AC to twenty-three." is
    "set the ac to 23"."""
    text = re.sub(r"[^\w\s]", " ", text.lower().replace("-", " "))
    # Letters said one by one, as Vosk writes an acronym: "a c" is "ac".
    text = re.sub(r"\b[a-z](?: [a-z]\b)+", lambda m: m[0].replace(" ", ""), " ".join(text.split()))
    for n, words in sorted(NUMBER_WORDS.items(), key=lambda kv: -len(kv[1])):
        text = re.sub(rf"\b{words}\b", str(n), text)
    return re.sub(r"\b(the|my)\b ?", "", text).strip()


@dataclass
class Commands:
    """The phrases for `devices`: DeviceWords each."""

    devices: Sequence[DeviceWords]
    phrases: dict[str, Command | None] = field(default_factory=dict, init=False)

    def __post_init__(self):
        # Every all-caps word of a label, said a letter at a time: "Fire TV" is "fire t v".
        self._acronyms = {
            word.lower() for _, label, *_ in self.devices for word in label.split() if word.isupper() and word.isalpha()
        }
        self._names: dict[str, set[str]] = {}  # each device's names, as phrases have them
        for name, label, actions, warm, modes in (DeviceWords(*d) for d in self.devices):
            for said in {name.lower(), label.lower()}:
                d = normalize(said)
                self._names.setdefault(name, set()).add(d)
                for action, verbs in VERBS.items():
                    if action in actions:
                        for verb in verbs:
                            self._add(verb.format(d=d), Command(name, action))
                for mode in modes if ON in actions else ():
                    for said_mode in MODES_SAID.get(mode, (mode,)):
                        for verb in ON_IN_MODE:
                            self._add(verb.format(d=d, m=said_mode), Command(name, ON, mode=mode))
                if warm and SET in actions:
                    for t in TEMPERATURES:
                        for verb in SET_TEMPERATURE:
                            self._add(verb.format(d=d, t=t), Command(name, SET, t))

    def _add(self, phrase: str, command: Command) -> None:
        phrase = normalize(phrase)
        had = self.phrases.get(phrase)
        if had is not None and had != command:
            self.phrases[phrase] = None  # two devices said the same way: neither, the model asks which
        elif had is None and phrase not in self.phrases:
            self.phrases[phrase] = command

    def match(self, text: str) -> Command | None:
        """The command `text` is, exactly, give or take the polite bits; None for anything else."""
        said = normalize(text)
        for before in POLITE_BEFORE:
            for after in POLITE_AFTER:
                if said.startswith(normalize(before)) and said.endswith(normalize(after)):
                    core = said[len(normalize(before)) : len(said) - len(normalize(after))].strip()
                    if command := self.phrases.get(core):
                        return command
        return None

    def grammar(self) -> list[str]:
        """Every phrase as Vosk is told to listen for it, numbers in words, and "[unk]" for everything else: also
        before and after each phrase, so words around a command ("don't ... yet") are heard as something else rather
        than squeezed into the command. hear() refuses anything with "[unk]" in it. Without the padding, Vosk heard
        "Don't turn on the fire TV yet" as "turn on the fire t v" (on the Pi, from a house recording session)."""
        spoken = set()
        for phrase, command in self.phrases.items():
            if command is None:
                continue
            # With "the" and without: the matcher drops it, but Vosk has to hear it said.
            with_the = {phrase} | {
                re.sub(rf"\b{re.escape(n)}\b", f"the {n}", phrase, count=1) for n in self._names[command.device]
            }
            for said in with_the:
                words = re.sub(r"\d+", lambda m: NUMBER_WORDS.get(int(m[0]), m[0]), said)
                for acronym in self._acronyms:  # Vosk knows words: "AC" is said "a c"
                    words = re.sub(rf"\b{acronym}\b", " ".join(acronym), words)
                spoken |= {f"{b}{words}{a}".strip() for b in POLITE_BEFORE for a in POLITE_AFTER}
        padded = {f"[unk] {s}" for s in spoken} | {f"{s} [unk]" for s in spoken} | {f"[unk] {s} [unk]" for s in spoken}
        return sorted(spoken | padded) + ["[unk]"]


class Replies:
    """What TARS says after a command, in its voice: a few lines an outcome, never the same one twice running when
    there's another. `witty`: the lines with a joke in them too."""

    def __init__(self, labels: dict[str, str], witty: bool = True, choose: Callable[[list[str]], str] = random.choice):
        self._labels, self._witty, self._choose = labels, witty, choose
        self._last: str | None = None

    def lines(self, command: Command) -> list[str]:
        """Every line it might say for `command`, to make ahead."""
        return [line for outcome in dict.fromkeys(OUTCOMES.values()) for line in self._options(command, outcome)]

    def say(self, command: Command, result: str) -> str:
        outcome = next((o for prefix, o in OUTCOMES.items() if result.startswith(prefix)), NOT_CONFIRMED)
        options = self._options(command, outcome)
        fresh = [o for o in options if o != self._last] or options
        self._last = self._choose(fresh)
        return self._last

    def _options(self, command: Command, outcome: str) -> list[str]:
        label = self._labels.get(command.device, command.device)
        mid = label if label.isupper() else label.lower()  # "the AC", "the front door"
        table = (WITTY if self._witty else PLAIN)[outcome]
        if isinstance(table, dict):
            table = table[command.action]
        return [line.format(label=label[:1].upper() + label[1:], mid=mid, t=command.temperature) for line in table]


def sentences(line: str) -> list[str]:
    """A reply line as the voice says it, a sentence at a time: each is made ahead on its own."""
    return [s for s in re.split(r"(?<=[.!?])\s+", line.strip()) if s]


@dataclass
class HouseCommands:
    """What the assistant needs: the phrases, the replies, the home tool's call, and `hear(pcm)`, Vosk listening for
    the phrases alone (None without it, or with [home] commands_offline off), for when the cloud's speech to text
    can't be reached."""

    commands: Commands
    replies: Replies
    call: Callable[[dict, Request], str]
    hear: Callable[[bytes], str] | None = None
    local_first: bool = False  # [home] local_first: the turn's speech to text is LocalFirstTranscriber's

    def lines(self) -> list[str]:
        """Every sentence a reply may have, to make ahead."""
        commands = {c for c in self.commands.phrases.values() if c is not None}
        return sorted({ON_IT} | {s for c in commands for line in self.replies.lines(c) for s in sentences(line)})


def vosk_hearing(grammar: list[str], models_dir) -> Callable[[bytes], str]:
    """Vosk, limited to `grammar`: what it heard in 16 kHz audio, "" for none of it ("[unk]")."""
    import json

    from vosk import KaldiRecognizer, Model, SetLogLevel

    from .audio import SAMPLE_RATE
    from .verify import ensure_model

    SetLogLevel(-1)
    model, spec = Model(str(ensure_model(models_dir))), json.dumps(grammar)

    def hear(pcm: bytes) -> str:
        recognizer = KaldiRecognizer(model, SAMPLE_RATE, spec)
        recognizer.AcceptWaveform(pcm)
        text = json.loads(recognizer.FinalResult()).get("text", "")
        return "" if "[unk]" in text else text

    return hear


class LocalFirstTranscriber:
    """[home] local_first: the recording stays on the Pi until it's over. Then Vosk listens for a house command; only
    anything else is sent, whole, to `whole`, the cloud's speech to text for a finished recording. With no service
    deciding when the speaker is done (turn_state is None), TARS's own rules do (recorder.py)."""

    def __init__(self, hear: Callable[[bytes], str], match: Callable[[str], object], whole: Transcriber):
        self._hear, self._match, self._whole = hear, match, whole

    def session(self, expect: tuple[str, ...] = ()) -> Session:
        from .stt import BufferedSession

        return BufferedSession(lambda pcm: self._transcribe(pcm, expect))

    def _transcribe(self, pcm: bytes, expect: tuple[str, ...]) -> str:
        from .audio import SAMPLE_RATE

        if len(pcm) <= LONGEST_COMMAND_S * SAMPLE_RATE * 2:
            try:
                heard = self._hear(pcm)
            except Exception as e:  # noqa: BLE001 - the cloud can still hear it
                print(f"(couldn't listen for a house command on the Pi: {e!r})")
                heard = ""
            if heard and self._match(heard):
                return heard
        # `expect`: the words TARS expects to hear (the choices it just offered), for a cloud that takes them.
        session = self._whole.session(expect) if expect else self._whole.session()
        try:
            session.feed(pcm)
            session.finish()
            return session.transcript()
        finally:
            session.close()
