"""What TARS used of the paid services (docs/usage.md): a row for each call to a model, to speech to text or to a
voice, with who it was for and how they asked, and the cost worked out when it's read, from prices.toml, so a price
changed never means rewriting what was kept.

Each process installs one Meter at its start (install), and the code that calls a provider reports what the call used
through this module's own functions (llm, stt, tts), which do nothing without one: the evals and the tests run with
none. Who a call was for comes from the turn it's part of, set by the code that starts the turn (turn), not from the
provider's code, which knows nothing of people. A turn is one record shared by every thread it starts with its
context (carried): naming the speaker partway through (identified) reaches a draft already running on its own thread.
A call on a thread started without it is counted as nobody's, in the background.

Recording never costs a reply: rows go through a queue to one writer thread, and one that can't be written is said
and dropped. A call the provider said nothing about (cut off part-way: a draft thrown away when someone kept talking)
is still billed by the provider. A fast provider's (Cerebras, Groq) is read to its end on the side, so it's counted
exactly; one that's hung up on (OpenAI's, where finishing would cost more, or any interrupted while being read) is
counted as an estimate, marked unreported: its input from the size of what was sent, at the tokens per character this
model's reported calls have shown, and its output from the text that had come back. Measured against Cerebras's own
request log, a quarter of a voice session's calls were such drafts."""

import contextvars
import json
import queue
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from . import hangup
from .events import person_key

LLM, STT, TTS = "llm", "stt", "tts"
IMAGE = "image"  # a picture made by a service priced per image (a display's, display.py): `output` is how many
VOICE, TELEGRAM, WEB, ERRAND, SKILL, BACKGROUND = "voice", "telegram", "web", "errand", "skill", "background"
PRICES = Path(__file__).with_name("prices.toml")
LOCAL_SERVICE = "Local model"
KEEP_DAYS = 400  # a little over a year: this month against the same one last year
COLUMNS = ("input", "output", "reasoning", "cached", "searches", "seconds", "characters")
TOKENS_PER_CHAR = 0.25  # a cut-off call's estimate, until a model's reported calls have shown its own
DRAIN_S = 10.0  # the most a draft thrown away is read on, for its count


@dataclass
class _Turn:
    person: str
    channel: str


_turn: contextvars.ContextVar[_Turn | None] = contextvars.ContextVar("usage_turn", default=None)
_meter: Meter | None = None


@contextmanager
def turn(person: str | None, channel: str) -> Iterator[None]:
    """What the calls made inside are counted for: `person` (as TARS knows them; None or "" when it doesn't, which
    identified can say later), asking by `channel` (VOICE, TELEGRAM, WEB, ERRAND, SKILL)."""
    token = _turn.set(_Turn(person_key(person) if person else "", channel))
    try:
        yield
    finally:
        _turn.reset(token)


def identified(person: str | None) -> None:
    """Who the turn under way is for, once it's known (the voice knows the speaker only once they've spoken)."""
    if (now := _turn.get()) is not None:
        now.person = person_key(person) if person else ""


def carried(target: Callable) -> Callable:
    """`target`, to run on another thread as part of the turn under way (a draft, a sentence spoken)."""
    context = contextvars.copy_context()
    return lambda *args, **kwargs: context.run(target, *args, **kwargs)


def install(meter: Meter | None) -> None:
    """This process's meter, which the functions below report to; None: nothing is counted."""
    global _meter
    _meter = meter


def llm(
    service: str,
    model: str,
    input: int = 0,
    output: int = 0,
    reasoning: int = 0,
    cached: int = 0,
    searches: int = 0,
    reported: bool = True,
) -> None:
    """A call to a model: its tokens (`reasoning` of the output, `cached` of the input), and the web searches it made.
    `reported`: False when the provider said nothing of what it used."""
    if _meter:
        _meter.add(LLM, service, model, input=input, output=output, reasoning=reasoning, cached=cached,
                   searches=searches, reported=reported)  # fmt: skip


def image(service: str, model: str, images: int = 1) -> None:
    """Pictures from a service priced per image (prices.toml [images]), counted in `output`."""
    if _meter:
        _meter.add(IMAGE, service, model, output=images)


def stt(service: str, model: str, seconds: float, reported: bool = True) -> None:
    """Speech written down: `seconds` of audio."""
    if _meter:
        _meter.add(STT, service, model, seconds=seconds, reported=reported)


def tts(service: str, model: str, characters: int, reported: bool = True) -> None:
    """A voice speaking `characters` of text."""
    if _meter:
        _meter.add(TTS, service, model, characters=characters, reported=reported)


class Meter:
    """Writes what's reported to the `usage` table of `store`, on a thread of its own."""

    def __init__(self, store, clock: Callable[[], float] = time.time):
        self.store, self._clock = store, clock
        self._queue: queue.Queue[dict | None] = queue.Queue()
        self._writer = threading.Thread(target=self._write, daemon=True, name="usage")
        self._writer.start()

    def add(self, kind: str, service: str, model: str, reported: bool = True, **used: float) -> None:
        now = _turn.get()
        person, channel = (now.person, now.channel) if now else ("", BACKGROUND)
        row = {"at": self._clock(), "service": service, "kind": kind, "model": model, "person": person,
               "channel": channel, "reported": int(reported), **used}  # fmt: skip
        self._queue.put(row)

    def flush(self) -> None:
        """Waits for what's been reported so far to be written."""
        self._queue.join()

    def _write(self) -> None:
        while True:
            row = self._queue.get()
            try:
                if row is not None:
                    names = ", ".join(row)
                    marks = ", ".join("?" * len(row))
                    self.store.write(f"INSERT INTO usage ({names}) VALUES ({marks})", tuple(row.values()))  # nosec B608  # our own column names
            except Exception as e:  # noqa: BLE001 - a row lost is said, and never stops a reply
                print(f"(usage: couldn't keep what a call used: {e!r})")
            finally:
                self._queue.task_done()

    def prune(self, keep_days: float = KEEP_DAYS, now: float | None = None) -> int:
        now = self._clock() if now is None else now
        with self.store.transaction() as db:
            return db.execute("DELETE FROM usage WHERE at < ?", (now - keep_days * 86400,)).rowcount


# Reading it back


@dataclass
class Prices:
    """What prices.toml says each thing costs: per million tokens (models), per web search, per minute of speech heard
    (speech, by model) and per million characters spoken (voices, by the start of the voice's name)."""

    models: dict[str, dict[str, float]] = field(default_factory=dict)
    search: float = 0.0
    speech: dict[str, float] = field(default_factory=dict)
    voices: dict[str, float] = field(default_factory=dict)
    images: dict[str, float] = field(default_factory=dict)  # per picture, by model
    checked: str = "?"

    def of(self, row: dict) -> float | None:
        """What a row's use cost, in dollars; None if its model or voice has no price (not free: not known). A model
        at home ([llm] local_model) is free."""
        if row.get("service") == LOCAL_SERVICE:
            return 0.0
        if row["kind"] == LLM:
            p = self.models.get(row["model"])
            if not p:
                return None
            fresh = row["input"] - row["cached"]
            cached = row["cached"] * p.get("cache_read", p.get("input", 0.0))
            tokens = fresh * p.get("input", 0.0) + cached + row["output"] * p.get("output", 0.0)
            return tokens / 1e6 + row["searches"] * self.search
        if row["kind"] == IMAGE:
            each = self.images.get(row["model"])
            return None if each is None else row["output"] * each
        if row["kind"] == STT:
            per_minute = self.speech.get(row["model"])
            return None if per_minute is None else row["seconds"] / 60 * per_minute
        name = max((v for v in self.voices if row["model"].startswith(v)), key=len, default=None)
        return None if name is None else row["characters"] / 1e6 * self.voices[name]


def load_prices(path: Path = PRICES) -> Prices:
    data = tomllib.loads(path.read_text())
    return Prices(
        models=data.get("models", {}),
        search=float(data.get("searches", {}).get("each", 0.0)),
        speech={m: float(p["per_minute"]) for m, p in data.get("speech", {}).items()},
        voices={v: float(p["per_million_characters"]) for v, p in data.get("voices", {}).items()},
        images={m: float(p["each"]) for m, p in data.get("images", {}).items()},
        checked=data.get("checked", "?"),
    )


def month_bounds(month: str | None = None, now: float | None = None) -> tuple[float, float, str]:
    """(start, end, "2026-11") of `month` ("YYYY-MM"; None: this one), in this machine's time."""
    if month:
        start = datetime.strptime(month, "%Y-%m").astimezone()  # its first day, here
    else:
        today = datetime.fromtimestamp(time.time() if now is None else now).astimezone()
        start = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + (start.month == 12), month=start.month % 12 + 1)
    return start.timestamp(), end.timestamp(), start.strftime("%Y-%m")


@dataclass
class Line:
    """What one thing (a service and model, or a person) used in the month, and what it cost as far as it's priced."""

    name: str
    calls: int = 0
    used: dict[str, float] = field(default_factory=lambda: dict.fromkeys((*COLUMNS, "images"), 0))
    cost: float = 0.0
    unpriced: int = 0  # calls with no price: their cost isn't in `cost`
    unreported: int = 0  # calls the provider said nothing about


@dataclass
class Month:
    month: str
    by_service: list[Line]
    by_person: list[Line]
    cost: float
    unpriced: int
    unreported: int
    checked: str  # the date prices.toml's prices were checked


def month(store, month_name: str | None = None, prices: Prices | None = None, now: float | None = None) -> Month:
    """What was used in `month_name` ("YYYY-MM"; None: this month), by service and model, and by person."""
    prices = prices or load_prices()
    start, end, name = month_bounds(month_name, now)
    rows = store.rows("SELECT * FROM usage WHERE at >= ? AND at < ?", (start, end))
    services: dict[str, Line] = {}
    people: dict[str, Line] = {}
    total = unpriced = unreported = 0
    for row in rows:
        cost = prices.of(row)
        for line in (
            services.setdefault(f"{row['service']} {row['model']}", Line(f"{row['service']} {row['model']}")),
            people.setdefault(row["person"] or "", Line(row["person"] or "")),
        ):
            line.calls += 1
            for column in COLUMNS:
                line.used["images" if row["kind"] == IMAGE and column == "output" else column] += row[column]
            line.cost += cost or 0.0
            line.unpriced += cost is None
            line.unreported += not row["reported"]
        total += cost or 0.0
        unpriced += cost is None
        unreported += not row["reported"]
    by_cost = sorted(services.values(), key=lambda line: (-line.cost, line.name))
    return Month(name, by_cost, sorted(people.values(), key=lambda line: -line.cost), total, unpriced, unreported,
                 prices.checked)  # fmt: skip


def report(m: Month) -> str:
    """`m` as the terminal shows it (--usage)."""
    lines = [f"What TARS used in {m.month} (prices checked {m.checked}; estimates, not a bill):", ""]
    if not m.by_service:
        return lines[0] + "\n\nNothing yet."
    for line in m.by_service:
        lines.append(f"  {line.name:<40} {line.calls:>6} calls  {_used(line):<34} {_dollars(line)}")
    lines += ["", "  By person:"]
    for line in m.by_person:
        lines.append(f"  {line.name or '(nobody known)':<40} {line.calls:>6} calls  {'':<34} {_dollars(line)}")
    lines += ["", f"  In all: ${m.cost:.2f}"]
    if m.unpriced:
        lines.append(f"  {m.unpriced} calls to something with no price in prices.toml aren't in that.")
    if m.unreported:
        lines.append(
            f"  {m.unreported} calls were cut off before the provider said what they used: estimated from what was"
            " sent."
        )
    return "\n".join(lines)


def _used(line: Line) -> str:
    u = line.used
    parts = []
    if u["input"] or u["output"]:
        parts.append(f"{u['input'] / 1000:,.0f}k in, {u['output'] / 1000:,.0f}k out")
    if u["searches"]:
        parts.append(f"{u['searches']:.0f} searches")
    if u["images"]:
        parts.append(f"{u['images']:.0f} pictures")
    if u["seconds"]:
        parts.append(f"{u['seconds'] / 60:,.1f} min heard")
    if u["characters"]:
        parts.append(f"{u['characters'] / 1000:,.1f}k characters")
    return ", ".join(parts)


def _dollars(line: Line) -> str:
    said = f"${line.cost:,.2f}"
    return said + (" + not priced" if line.unpriced else "")


# The cap


WARN_SHARE = 80  # percent of the cap at which the maintainers are told it's near
CAP_RECHECK_S = 60.0  # how long what's been spent is trusted before it's added up again
CAPPED_LINE = "I've used up this month's budget for the services I think with, so that has to wait for next month."


class Capped(Exception):
    """A turn not started: this month's use has reached [usage] monthly_cap_usd."""

    def __init__(self):
        super().__init__("this month's cap on the paid services is reached")


@dataclass
class Spent:
    month: str
    cost: float
    cap: float
    checked: str  # the date prices.toml's prices were checked

    @property
    def share(self) -> float:
        return self.cost / self.cap if self.cap else 0.0

    @property
    def reached(self) -> bool:
        return bool(self.cap) and self.cost >= self.cap


class Cap:
    """[usage] monthly_cap_usd: past it, no turn starts that would call a paid service. What's been spent this month
    is added up from `store` at most every CAP_RECHECK_S, so asking costs nothing per turn. The maintainers are told
    once a month at WARN_SHARE percent and once when it's reached (`tell(text)`), whichever process sees it first: the
    usage_told table remembers."""

    def __init__(
        self,
        store,
        cap_usd: float,
        tell: Callable[[str], object],
        prices: Prices | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.store, self.cap_usd, self._tell, self._clock = store, cap_usd, tell, clock
        self._prices = prices or load_prices()
        self._lock = threading.Lock()
        self._spent: Spent | None = None
        self._added_at = float("-inf")

    def spent(self) -> Spent:
        """This month so far, at most CAP_RECHECK_S old."""
        with self._lock:
            now = self._clock()
            fresh = self._spent and now - self._added_at < CAP_RECHECK_S
            if not fresh or month_bounds(now=now)[2] != self._spent.month:
                m = month(self.store, prices=self._prices, now=now)
                self._spent, self._added_at = Spent(m.month, m.cost, self.cap_usd, m.checked), now
                self._told_of(self._spent)
            return self._spent

    def reached(self) -> bool:
        try:
            return self.spent().reached
        except Exception as e:  # noqa: BLE001 - a cap that can't be added up never stops TARS
            print(f"(usage: couldn't add up this month's use for the cap: {e!r})")
            return False

    def _told_of(self, spent: Spent) -> None:
        share = 100 if spent.reached else WARN_SHARE if spent.share * 100 >= WARN_SHARE else 0
        if not share:
            return
        with self.store.transaction() as db:
            first = db.execute(
                "INSERT OR IGNORE INTO usage_told (month, share, at) VALUES (?, ?, ?)",
                (spent.month, share, self._clock()),
            ).rowcount
        if first:
            self._tell(told(spent))


def told(spent: Spent) -> str:
    """What the maintainers are told when this month's use nears the cap, or reaches it."""
    used = f"${spent.cost:,.2f} of its ${spent.cap:,.2f} monthly cap"
    if spent.reached:
        return (
            f"TARS has used {used} for {spent.month}, so it's stopped using the paid services until the month ends: "
            "it says so when asked, still does house commands it hears itself, and still says the reminders already "
            "set. Raise [usage] monthly_cap_usd to start again sooner."
        )
    return f"TARS has used {used} for {spent.month} ({spent.share:.0%}). It stops using the paid services at the cap."


_cap: Cap | None = None


def install_cap(cap: Cap | None) -> None:
    """This process's cap, which capped() asks; None: no cap."""
    global _cap
    _cap = cap


def has_cap() -> bool:
    return _cap is not None


def capped() -> bool:
    """Whether this month's use has reached the cap: a turn that would call a paid service isn't started."""
    return _cap is not None and _cap.reached()


def spent() -> Spent | None:
    """This month's use against the cap, or None without one."""
    return _cap.spent() if _cap else None


# The providers' streams, counted as they're read


_rates: dict[tuple[str, str], float] = {}  # tokens per character of what's sent, by service and model, as reported


def _size(sent) -> int:
    return len(json.dumps(sent, default=str, ensure_ascii=False)) if sent is not None else 0


class Counted:
    """A provider's stream, passed through as it is, recording what it used once it ends or is closed: what the
    provider said, or, if it said nothing (closed early, cut off), an estimate marked unreported. `sent`: what the
    request sent (its instructions, messages and tools), for the estimate.

    The usage comes only at a stream's end. A stream that `drains` (a fast provider's, where finishing costs next to
    nothing: the reply is usually made before TARS lets go of it) is read to its end on a thread of its own once its
    reader has stopped, for at most DRAIN_S, so a draft thrown away is counted exactly. One closed while it's being
    read is hung up on at once, as an interrupt must, and estimated. Closed from another thread while it's being read,
    it's only hung up on (hangup.py): its reader closes it, and counts it, as it leaves."""

    drains = False

    def __init__(self, stream, service: str, model: str, sent=None):
        self._stream, self._service, self._model = stream, service, model
        self._used: dict | None = None
        self._done = self._ended = self._hung_up = False
        self._reader: int | None = None  # the thread reading it, while one is
        self._lock = threading.Lock()
        self.drainer: threading.Thread | None = None
        self._chars_in, self._chars_out = _size(sent), 0

    @property
    def _reading(self) -> bool:
        return self._reader is not None

    def __iter__(self):
        self._reader = threading.get_ident()
        try:
            for event in self._stream:
                self._read(event)
                yield event
            self._ended = True
        finally:
            self._reader = None
            if self._hung_up:  # hung up on from another thread: closed here, by its reader
                self._close_now()
            else:
                self._let_go()

    def close(self) -> None:
        """From any thread. One that another thread is reading is hung up on, never closed under it."""
        if (reader := self._reader) is not None and reader != threading.get_ident():
            self._hung_up = True
            hangup.hang_up(self._stream)
            return
        if self._reading or not self.drains:
            self._close_now()
            return
        self._let_go()

    def _close_now(self) -> None:
        try:
            self._stream.close()
        finally:
            self._record()

    def __enter__(self):
        self._stream.__enter__()
        return self

    def __exit__(self, *exc):
        try:
            return self._stream.__exit__(*exc)
        finally:
            self._record()

    def __getattr__(self, name: str):
        return getattr(self._stream, name)

    def _let_go(self) -> None:
        """Its reader is done with it: counted now, or, cut short of a draining stream, once the rest is read."""
        with self._lock:
            if self._done or self.drainer is not None:
                return
            if self._ended or not self.drains:
                drain = False
            else:
                drain = True
                self.drainer = threading.Thread(target=self._drain, daemon=True, name="usage-drain")
        if drain:
            self.drainer.start()
        else:
            self._record()

    def _drain(self) -> None:
        until = time.monotonic() + DRAIN_S
        try:
            for event in self._stream:
                self._read(event)
                if time.monotonic() > until:
                    break
        except Exception:  # noqa: BLE001, S110 - whatever stopped it, what was read is counted
            pass
        finally:
            try:
                self._stream.close()
            except Exception:  # noqa: BLE001, S110 - closed already is as good
                pass
            self._record()

    def _read(self, event) -> None:
        raise NotImplementedError

    def _record(self) -> None:
        with self._lock:
            if self._done:
                return
            self._done = True
        key = (self._service, self._model)
        if self._used:
            if self._chars_in and self._used.get("input"):
                rate = self._used["input"] / self._chars_in
                _rates[key] = rate if key not in _rates else 0.8 * _rates[key] + 0.2 * rate
            llm(self._service, self._model, **self._used)
        else:
            rate = _rates.get(key, TOKENS_PER_CHAR)
            llm(self._service, self._model, input=round(self._chars_in * rate),
                output=round(self._chars_out * TOKENS_PER_CHAR), reported=False)  # fmt: skip


class CountedChat(Counted):
    """A chat completions stream (Cerebras, Groq): the usage comes on the last chunk, as `usage` or Groq's
    `x_groq.usage`, where the provider sends it unasked. Fast enough to drain: a draft thrown away is counted
    exactly."""

    drains = True

    def _read(self, chunk) -> None:
        for choice in getattr(chunk, "choices", None) or []:
            delta = getattr(choice, "delta", None)
            self._chars_out += len(getattr(delta, "content", None) or "")
            for call in getattr(delta, "tool_calls", None) or []:
                self._chars_out += len(getattr(getattr(call, "function", None), "arguments", None) or "")
        used = getattr(chunk, "usage", None) or getattr(getattr(chunk, "x_groq", None), "usage", None)
        if used:
            self._used = {
                "input": getattr(used, "prompt_tokens", 0) or 0,
                "output": getattr(used, "completion_tokens", 0) or 0,
                "reasoning": getattr(getattr(used, "completion_tokens_details", None), "reasoning_tokens", 0) or 0,
                "cached": getattr(getattr(used, "prompt_tokens_details", None), "cached_tokens", 0) or 0,
            }


class CountedResponses(Counted):
    """A Responses API stream (OpenAI): the usage, and the web searches made, come with the response's last event."""

    def _read(self, event) -> None:
        if event.type in ("response.output_text.delta", "response.function_call_arguments.delta"):
            self._chars_out += len(getattr(event, "delta", "") or "")
        if event.type not in ("response.completed", "response.incomplete", "response.failed"):
            return
        response = getattr(event, "response", None)
        used = getattr(response, "usage", None)
        searches = sum(getattr(item, "type", "") == "web_search_call" for item in getattr(response, "output", []) or [])
        if used:
            self._used = {
                "input": getattr(used, "input_tokens", 0) or 0,
                "output": getattr(used, "output_tokens", 0) or 0,
                "reasoning": getattr(getattr(used, "output_tokens_details", None), "reasoning_tokens", 0) or 0,
                "cached": getattr(getattr(used, "input_tokens_details", None), "cached_tokens", 0) or 0,
                "searches": searches,
            }


def chat_reply(service: str, model: str, reply) -> None:
    """A whole (not streamed) chat completions reply, counted as its stream would be."""
    list(CountedChat(iter([reply]), service, model))


def response(service: str, model: str, reply) -> None:
    """A whole (not streamed) Responses API reply, counted as its stream would be."""
    list(CountedResponses(iter([SimpleNamespace(type="response.completed", response=reply)]), service, model))


def claude_message(service: str, model: str, message) -> None:
    """A finished Claude message's usage: its input in all (fresh, read from the cache and written to it) and what of
    it came from the cache."""
    used = getattr(message, "usage", None)
    if used is None:
        llm(service, model, reported=False)
        return
    read = getattr(used, "cache_read_input_tokens", 0) or 0
    written = getattr(used, "cache_creation_input_tokens", 0) or 0
    llm(service, model, input=(used.input_tokens or 0) + read + written, output=used.output_tokens or 0, cached=read)
