"""The brain. Qwen answers first (QuickChat), on Cerebras (or Groq, if set up), with its own tools for reminders and the
TARS page when `quick_tools` is on, and hands over the turns it can't do (the web, and whatever it has no tool for) to
OpenAI's model and its tools (OpenAIChat), and the questions that need real thinking to the thinking model. Each model
is told exactly what it can do, what it hands over, and what TARS can't do at all (abilities()). One shared history,
kept until the conversation goes quiet. Replies are streamed, and every reply can be stopped and forgotten."""

import dataclasses
import itertools
import json
import re
import threading
import time
import types
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from openai import OpenAI, OpenAIError, RateLimitError

from . import hangup, usage
from .attached import has_parts, latest_photo, put_away, with_parts
from .config import LLMConfig
from .conversations import FILE, HOUSEHOLD, KINDS, LINK, LIST, NOTE, PERSON, SentItem
from .home import ONE_MOMENT, HomeTools, Request
from .reminders import Change, ReminderTools
from .toolbox import COLLECTS, TARS_TOOL, Marker, Provider, Tool, Toolbox, Toolset, Turn

# The whole conversation is sent until it goes quiet for `memory_minutes`; this only stops a marathon session from
# growing the prompt forever.
MAX_TURNS = 50


def _escaped(marker: str) -> str:
    """A marker as Qwen sometimes writes it, HTML-escaped ("&lt;look-up&gt;"): the same marker, and never to be said."""
    return marker.replace("<", "&lt;").replace(">", "&gt;")


def _could_become(start: str, forms: tuple[str, ...]) -> bool:
    """Whether a reply that so far is `start` may yet turn out to start with one of `forms`."""
    return any(len(start) < len(form) and form.startswith(start) for form in forms)


FOLLOW_UP_TAG = "[Follow-up, no wake word]"
ASKED_TAG = "[Reply to your 'Did you call me?']"
SKIP = "<skip>"
SKIPS = (SKIP, _escaped(SKIP))
# Said instead when the model skips what was said to it by name, or written in a chat: "New zone." heard for "news on"
# can look overheard, but someone was talking to TARS, and the tag itself is never theirs to hear.
PARDON = "Sorry, I didn't catch that. Say it again?"
SKIP_RULES = (
    f"Messages starting with {FOLLOW_UP_TAG} were overheard right after your last reply, without anyone "
    f"addressing you. If one isn't meant for you (people talking to each other, or unrelated to your "
    f"conversation), reply with exactly {SKIP} and nothing else. A fragment that neither answers what you just "
    f'asked nor asks you for anything ("eight hours.", a name) is overheard too, often from the TV: skip it. Never '
    f"set a timer, change a device or do anything else on a follow-up unless it plainly asks for it, or answers "
    f"your question.\n"
    f'When you just asked them to choose ("11 or 12?", "the kitchen or the bedroom?"), a short follow-up is their '
    f'pick, often with its first sound cut off: take the choice it sounds like ("well" or "elve" is twelve, '
    f'"leven" is eleven, "chen" is the kitchen) and do it, never skip it. Only where a wrong pick is harmless and '
    f"easily put right, like a channel or a room; if the choice opens, unlocks, buys, sends or deletes something, "
    f"ask again unless it plainly names one.\n"
    f"Messages starting with {ASKED_TAG} answer the question you just asked because you weren't sure someone "
    f"said your name. If they ask for something, just do it; if it's a bare yes, ask briefly what they need; "
    f"if it's a no, or clearly not meant for you, reply with exactly {SKIP} and nothing else."
)
REMINDER_TAG = "[Reply to the reminder you just said]"
# How a reply acknowledges reminders: "<ack>" for the ones just said, "<ack 12>" (or "<ack 12, 14>") by number.
ACK = "<ack>"
ACK_MARK = re.compile(r"\s*(?:<|&lt;)ack((?:[\s,]*\d+)*)\s*(?:>|&gt;)")
ACK_STARTS = ("<ack", _escaped("<ack"))
GOT_IT = "Got it."  # said for a bare <ack>
ACK_RULES = (
    f"Messages starting with {REMINDER_TAG} answer a reminder, timer or message you just said aloud, or a timer "
    f"that's ringing. If it acknowledges it (got it, okay, thanks, will do, on it; or stop, off, turn it off, for "
    f"a timer), reply with exactly {ACK} and nothing else. If it asks "
    f"for something, just do it; to be reminded of it again later, put that one off with snooze_reminder, rather "
    f"than setting a new one or acknowledging it. If it isn't meant for you, reply with exactly {SKIP} and nothing "
    f"else."
)


def split_ack(pieces: Iterable[str]) -> tuple[list[int] | None, Iterator[str]]:
    """Peek at the start of a streamed reply: (the reminder numbers acknowledged, [] for a bare <ack>, the rest of
    the reply) if it starts with an ack, as written or HTML-escaped, else (None, the whole reply). A bare <ack> with
    nothing after it says GOT_IT."""
    stream = iter(pieces)
    head = ""
    for piece in stream:
        head += piece
        start = head.lstrip()
        maybe = _could_become(start, ACK_STARTS) or start.startswith(ACK_STARTS)
        if not maybe or ">" in start or "&gt;" in start or len(start) > 40:
            break
    if not (mark := ACK_MARK.match(head)):
        return None, itertools.chain([head], stream)
    ids = [int(n) for n in re.findall(r"\d+", mark.group(1))]
    return ids, _or_else(itertools.chain([head[mark.end() :]], stream), GOT_IT)


def _or_else(pieces: Iterable[str], default: str) -> Iterator[str]:
    """The reply without its leading whitespace, or `default` if that's all there was."""
    said = False
    for piece in pieces:
        if not said:
            piece = piece.lstrip()
            said = bool(piece)
        if piece:
            yield piece
    if not said:
        yield default


# What TARS can't do. Without saying so, a model asked for a timer TARS can't set says "Twelve minutes, starting
# now." and nothing ever goes off.
# What TARS can't do at all, unless what's set up says otherwise (OpenAIChat._cant).
CANT_CALL = "make phone calls"
CANT_CALL_OTHERS = "call anyone on the phone but {people}"
CANT_MUSIC = "play music or sounds"
CANT_HOUSE = "control anything in the house"
CANT_UNLISTED = "work anything in the house the home tool doesn't list"
CANT_REMIND = "set timers, alarms or reminders"
CANT_WEB = "look anything up on the web"
CANT_SEND = "send anything to a phone or the TARS page"
NO_LIVE_FACTS = (
    "You can't look anything up on the web, so you don't know what changes from day to day: today's weather, the "
    "news, scores, prices, opening hours, what's on. Never guess one of those; asked for one, say in one short line "
    "that you can't look that up, unless one of your tools gives it. Everything else you know (facts, history, how "
    "things work, the capital of a country), answer as usual."
)
# A request that could mean more than one thing gets a question, not a refusal or a guess (Gemini for Home does the
# same: "which bedroom?").
ASK_DONT_REFUSE = (
    "When a request could mean more than one thing and a wrong guess would matter, ask one short question that names "
    "the choices, instead of guessing or saying you can't."
)
# A reply is all TARS does until they speak again: "give me a second" with nothing behind it leaves them waiting.
DO_IT_NOW = (
    'Never end a reply on a promise to do something ("give me a second", "let me check"): your turn is over when '
    "your reply is, so whatever needs a tool, call it in this reply."
)
# What a model can do itself, with its tools.
CAN_WEB = "look things up on the web, with web search"
CAN_SEND = "send a link, a note, a list or a text file to the household's TARS page, with the send tool"
CAN_SEND_NO_LINKS = "send a note, a list or a text file to the household's TARS page, with the send tool"
CAN_REMIND = "set, cancel and put off timers, reminders and messages for people in the house, with your tools"
REMIND_RULES = (
    "You can set timers, reminders and messages for people in the house with the remind tool; TARS says them aloud "
    'when they\'re due. A reminder or message is for the person named ("remind me" is whoever is speaking, by '
    'the [Speaker: name] tag; "remind Stacey" is Stacey). Something to tell someone ("tell Stacey dinner\'s at '
    'eight") is a message, for them; a reminder is something for them to do (what you can do yourself later, '
    "like turning the AC back on, you do, unless they ask to be reminded). A message always needs someone it's "
    "for. Give the "
    'time as in_minutes for "in ten minutes", or for a clock time, time as HH:MM on a 24-hour clock, with day as '
    'it was said ("friday", "tomorrow"; null if no day was said): never work out a date yourself. Morning is 9:00, '
    "afternoon 15:00, evening 19:00 and tonight 20:00, unless a time was said. Use when_back "
    "only when asked to wait until someone is back or next around. Set wait_for_ack, so it's said again until "
    "someone says they got it, unless they say once is enough; a timer always rings until someone turns it off. "
    "After setting one, confirm it in one short line with the time the tool says it's set for. To cancel one or "
    "put it off, use cancel_reminder or snooze_reminder with its number from the list of what's set now; when more "
    'than one there could be meant (two timers, and "cancel the timer"), ask which, and change nothing yet. To have '
    "one said again in a while, put it off; to move one to another time, cancel it and set it again. Never set a "
    'second one for the same thing and the same person. The text is only what it\'s about ("call mum"), never the '
    "words TARS says around it in that list. If a tool "
    "says there's an error, fix it or ask, and never say it's set when it isn't."
)
REMIND_TOOLS = [
    {
        "type": "function",
        "name": "remind",
        "description": "Set a timer, a reminder or a message for someone, said aloud by TARS when it's due.",
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["kind", "text", "for", "in_minutes", "day", "time", "when_back", "wait_for_ack"],
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["timer", "reminder", "message"],
                    "description": 'timer: a countdown with nothing to do but hear it ring ("a timer for ten '
                    'minutes", "pasta timer"); reminder: something for someone to do ("remind me to call the bank '
                    'at six"); message: something to tell someone ("tell Stacey dinner\'s ready").',
                },
                "text": {
                    "type": ["string", "null"],
                    "description": 'What to say, short, as said to them ("call the bank"). A timer\'s optional '
                    'label ("pasta").',
                },
                "for": {"type": ["string", "null"], "description": "Who it's for, by name; null for whoever is there."},
                "in_minutes": {"type": ["number", "null"], "description": "Due this many minutes from now."},
                "day": {
                    "type": ["string", "null"],
                    "description": "With time: the day as said: today, tomorrow, a weekday (monday...sunday), or a "
                    'date as said, like "november 3" (TARS works out which year). null: the next time the clock shows '
                    "that time.",
                },
                "time": {"type": ["string", "null"], "description": "Due at this clock time, HH:MM, 24-hour."},
                "when_back": {"type": "boolean", "description": "Wait until their voice is next heard instead."},
                "wait_for_ack": {"type": "boolean", "description": "Say it again until someone acknowledges it."},
            },
        },
    },
    {
        "type": "function",
        "name": "cancel_reminder",
        "description": "Cancel a timer, reminder or message, by its number.",
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["id"],
            "properties": {"id": {"type": "integer"}},
        },
    },
    {
        "type": "function",
        "name": "snooze_reminder",
        "description": "Say a timer, reminder or message again later instead, by its number.",
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["id", "minutes"],
            "properties": {"id": {"type": "integer"}, "minutes": {"type": "number"}},
        },
    },
]
SEND_RULES = (
    "You can send things to the household's TARS page (a web app they open on their phone or laptop) with the "
    "send tool: a link, a note, a list, or a text file. Use it when asked to send, save or share something, or "
    "when the answer is a link, a recipe, a list or anything too long to hear. Send links from your web search "
    "results, never made-up ones; one link, unless more were asked for. When the send tool answers that it sent "
    "something, it's on the TARS page: say so in one short line, and don't send it again. Never say a link or a web "
    "address out loud, not even a site's name with its .com: that's what the TARS page is for. In anything you send, "
    "write like a person: no middots (·) or em dashes."
)
# The quick model has no web search, so no real links: those turns are handed over.
QUICK_SEND_RULES = (
    "You can send things to the household's TARS page (a web app they open on their phone or laptop) with the "
    "send tool: a note, a list, or a text file. Use it when asked to send, save or share something, or when the "
    "answer is a recipe, a list or anything too long to hear. Never put a link or a web address in it{links}. After "
    "sending, say in one short line that you sent it and that it's on the TARS page. In anything you send, write like "
    "a person: no middots (·) or em dashes."
)
# How the quick model is told it can't send a link: hand the turn over, or say so when nothing can.
LINK_HAND_OFF = (
    ": when someone asks for a link, reply <look-up>, even for something you could write out yourself, like a recipe"
)
NO_LINKS = ": you can't send links"

# Strict mode needs every field listed as required; the ones a kind doesn't use are nullable instead.
SEND_TOOL = {
    "type": "function",
    "name": "send",
    "description": "Send a link, note, list or text file to the household's TARS page.",
    "strict": True,
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "title", "for", "url", "site", "description", "body", "entries", "file_name", "file_text"],
        "properties": {
            "kind": {"type": "string", "enum": list(KINDS)},
            "title": {"type": "string", "description": "Short, like a headline."},
            "for": {
                "type": "string",
                "enum": [PERSON, HOUSEHOLD],
                "description": "person: whoever asked. household: things the house shares, like a shopping list.",
            },
            "url": {"type": ["string", "null"], "description": "link: the address, found with web search."},
            "site": {"type": ["string", "null"], "description": "link: the site's name, e.g. BBC Good Food."},
            "description": {"type": ["string", "null"], "description": "link: one line on what it is."},
            "body": {"type": ["string", "null"], "description": "note: short markdown (headings, lists, bold)."},
            "entries": {"type": ["array", "null"], "items": {"type": "string"}, "description": "list: the items."},
            "file_name": {
                "type": ["string", "null"],
                "description": "file: a name with an extension: .txt, .md, .csv or .ics.",
            },
            "file_text": {"type": ["string", "null"], "description": "file: the whole content."},
        },
    },
}
# The send tool without links, for the quick model.
LINK_FIELDS = ("url", "site", "description")
QUICK_SEND_TOOL = {
    **SEND_TOOL,
    "description": "Send a note, list or text file to the household's TARS page.",
    "parameters": {
        **SEND_TOOL["parameters"],
        "required": [f for f in SEND_TOOL["parameters"]["required"] if f not in LINK_FIELDS],
        "properties": {
            **{k: v for k, v in SEND_TOOL["parameters"]["properties"].items() if k not in LINK_FIELDS},
            "kind": {"type": "string", "enum": [k for k in KINDS if k != LINK]},
        },
    },
}
# A web search takes several seconds: say something the moment one starts, instead of going silent.
SEARCHING = "Looking it up."
# Said the moment a question goes to the thinking model, which can take a while before its first word.
THINKING = "Let me think about that for a moment."
# What TARS says the moment a question is handed to OpenAI: the news, a feed or the house can take several seconds
# before its first word, and silence leaves the person wondering whether TARS heard them at all. The quick model picks
# the one that fits; a fixed few, so each is made ahead and plays at once. LETS_SEE when it picks none.
LETS_SEE = "Let's see."
FILLERS = (LETS_SEE, "Let me check.", SEARCHING, "On it.")
_FILLER_WORDS = {f.rstrip(".").lower() for f in FILLERS}


def only_filler(text: str) -> bool:
    """Whether `text` is just one of the FILLERS, however it ends ("Let me check", "Let me check...")."""
    return text.strip().rstrip(".…!").lower() in _FILLER_WORDS


# A reply that ends on one of these has promised something it didn't do: the quick model's turn is over when its
# reply is ("Hebrew ones, is that it? Give me one second." with no tool call, and nothing followed).
PROMISES = frozenset(
    {
        *_FILLER_WORDS,
        "give me one second", "give me a second", "give me a sec", "give me a moment", "one second", "one sec",
        "one moment", "just a moment", "just a second", "just a sec", "hang on", "hold on", "let me look",
        "let me see", "let me look into it", "let me look into that", "let me find it", "let me find that",
        "let me find one", "i'll check", "i'll look into it", "i'll find it", "looking into it", "checking",
        "i'm looking into it", "i'm on it",
    }
)  # fmt: skip
# "Let me put it back.", "Doing it now.": something about to be done, whatever it is. Not "let me know", "let me guess".
_ABOUT_TO = re.compile(
    r"let me (?!know\b|guess\b|think\b|explain\b|say\b|tell\b|rephrase\b|put it (?:this|another) way)|"
    r"(?:doing|trying) (?:it|that|this)?\s*(?:now|again)\b|i'll (?:try|do) (?:it|that|again)\b"
)
_LAST_SENTENCE = re.compile(r"(?:^|[.!?…]\s+)([^.!?…]+)[.!?…\s]*$")


def ends_on_promise(text: str) -> bool:
    """Whether `text`'s last sentence only promises to do something ("Give me one second.", "Let me check...")."""
    last = _LAST_SENTENCE.search(text.strip())
    if not last:
        return False
    sentence = last[1].strip().lower().replace("’", "'")
    parts = (sentence, sentence.rsplit(",", 1)[-1].strip())  # "Okay, one moment"
    return any(p in PROMISES or _ABOUT_TO.match(p) for p in parts)


def until_an_empty_promise(pieces: Iterable[str], did: list) -> Iterator[str]:
    """`pieces`, stopped where the reply goes on after a promise ("One moment.") with no tool called (`did` is empty):
    what it says next is what it would have said had it done it ("It's on the panel.")."""
    said = ""
    for piece in pieces:
        for word in re.findall(r"\s+|\S+", piece):
            over = said[-1:].isspace() and said.rstrip()[-1:] in tuple(".!?…")
            if over and not word.isspace() and not did and ends_on_promise(said):
                return
            said += word
            yield word


FILE_TYPES = {".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv", ".ics": "text/calendar"}
# A backstop, not a budget: a request that checks and then acts on a few things (two feeds previewed, then followed)
# takes several rounds, and a model only uses the rounds it needs. A call repeating one that failed is stopped sooner.
MAX_TOOL_ROUNDS = 10
# The last round has no tools, so it says something rather than leaving TARS silent: told why, so it doesn't make up
# a reason ("I can't finish that from here").
OUT_OF_STEPS = (
    "You've used every round of tools this reply may take, so you can't call any more now. Say plainly what you did "
    "and what's left undone, and that they can ask you to carry on; never give any other reason for stopping."
)
# A change held back because the reply read the web ("put the news on" read as a question for the web first) is
# written again once, from the person's own words, with no web search and nothing from it.
REDO_WITHOUT_WEB = (
    "Web search is off for this reply: do what they asked from their own words alone, without looking anything up. "
    "If something stops you, say what it was; never blame a device for a change that was held back by you."
)
TOOL_LOG_CHARS = 300  # how much of a tool call and its result the log keeps
# What the quick model replies when a turn needs OpenAI's tools; that turn is then OpenAI's to answer.
LOOK_UP = "<look-up>"
# What it replies when a question needs real thinking; the thinking model answers it. Not "<think>": Qwen 3 models
# write their own reasoning between <think> tags.
PONDER = "<ponder>"
# The quick model sets reminders, but can't do things later itself (the skills tool is OpenAI's): asked to work the
# house at five, it would set a reminder to be read out at five and say it's done; asked to in half an hour, a timer,
# which then rings until someone stops it. A reminder from it whose asker said nothing of being reminded is refused, as
# is a named timer ("turn off the AC") whose asker said nothing of a timer, and the turn handed over.
ASKED_TO_BE_REMINDED = re.compile(r"\b(remind|forget|remember)", re.IGNORECASE)
ASKED_FOR_A_TIMER = re.compile(
    r"\b(timer|alarm|remind|forget|remember|count ?down|wake (me|us)|(tell|call|buzz|alert|ping) (me|us)|"
    r"let (me|us) know)",
    re.IGNORECASE,
)
DO_IT_LATER = (
    "error: they didn't ask for a reminder or a timer: what they asked is for TARS to do later, which this tool can't "
    "do. Nothing was set; the turn is handed over."
)
# How Qwen starts a tool call when it writes one out as text instead of making it, now and then in a long reply. Its
# words go to the voice as they come, so the reply is cut off there, unsaid, and OpenAI takes the turn.
TOOL_CALL_TEXT = ("<toolcall>", "<tool_call>", "<function=")


# After a quick service fails (down, slow), it's skipped for this long, so each turn doesn't wait out its timeout
# first. After "too many requests", it's skipped for as long as the service asks (Retry-After), or for the minute its
# limits are counted over if it doesn't say.
QUICK_COOLDOWN_S = 120.0
RATE_LIMITED_S = 60.0
# A quick reply's cap, reasoning included, unless its service has its own (config.QUICK_PROVIDERS). Groq refuses a
# request that doesn't say: it assumes 2,048 tokens, over its free key's 1,000 a minute.
QUICK_MAX_TOKENS = 500
# If the quick service hasn't started answering by then, the next one is asked too, and the first to answer is kept.
HEDGE_S = 0.5
# Who answered a reply (Brain.answered_by), kept with the turn: Qwen, OpenAI because Qwen handed the turn over, the
# thinking model because Qwen handed it a hard question, OpenAI because every quick service failed or is cooling
# down, or OpenAI as the only brain.
QUICK, LOOKED_UP, PONDERED, FALLBACK, OPENAI = "quick", "look_up", "ponder", "fallback", "openai"
NEEDS_THE_WEB = "anything current or live: the weather, news, sports results, prices or opening hours, or a real link"
NEEDS_SENDING = (
    "sending, saving or sharing something to the household's TARS page: a recipe, a list, a note, a link "
    "or a file, or any answer too long to hear"
)
NEEDS_REMINDING = "setting, cancelling or putting off a timer, a reminder or a message for someone"
NEEDS_THINKING = (
    "a question that needs real thinking: planning something (a trip, a party, a budget), comparing options, or "
    "working through several steps or a tricky calculation; never small talk, a plain fact, or anything the web "
    "answers"
)
# A hand-off's first words are already said when OpenAI's model takes over ("Timer set. Let me think about that for
# a moment."): it carries on from them, rather than starting the reply again.
CARRY_ON = (
    'This reply has already begun, aloud: "{said}" Carry on from there, without repeating any of it or confirming '
    "again what it already says was done."
)
THINK_RULES = (
    "This question was handed to you because it needs real thinking. Work it through carefully, then answer in a "
    "few short sentences; send anything longer to the TARS page."
)


def local_time() -> str:
    """The date and time here, which no model knows. Goes last in the instructions, so the rest can be cached."""
    now = datetime.now().astimezone()
    clock = f"{now:%I:%M %p}".lstrip("0")
    return f"It's {now:%A, %B} {now.day}, {now.year}, {clock} here ({now.tzname()}, UTC{now:%:z})."


# How each hand-off is introduced: the quick model can't do the first at all, and does the second less well.
LOOK_UP_INTRO = "You can't do these yourself, but another model can."
PONDER_INTRO = "A stronger model, which takes longer, does these better than you."


def home_rule(cfg: LLMConfig) -> list[str]:
    """Where the household is, for the instructions, if it's set."""
    place = ", ".join(p for p in (cfg.home_city, cfg.home_country) if p)
    if not place:
        return []
    rule = (
        f"The household is in {place}. Questions about the weather, the time, opening hours, prices or anything "
        "nearby are about there, unless another place is named; never ask where they are."
    )
    return [rule]


def web_search_tool(cfg: LLMConfig) -> dict:
    """OpenAI's web search, told roughly where home is when it's set, so results are local."""
    where = {k: v for k, v in (("city", cfg.home_city), ("country", cfg.home_country)) if v}
    if not where:
        return {"type": "web_search"}
    return {"type": "web_search", "user_location": {"type": "approximate", **where}}


def abilities(
    can: list[str], hand_offs: list[tuple[str, str, list[str], list[str]]], cant: list[str], wishes: bool = False
) -> str:
    """What a model can do itself (`can`), what it hands over and how ((marker, intro, what for, examples)), and what
    TARS can't do at all, from one place, so it never claims what it can't do or hands over what it could have done.
    `wishes`: it has the tars tool, to note what it couldn't do as a wish."""
    parts = [f"What you can do yourself: {'; '.join(can)}."] if can else []
    parts.append(ASK_DONT_REFUSE)
    parts.append(DO_IT_NOW)
    for marker, intro, needs, examples in hand_offs:
        quoted = " or ".join(f'"{e}"' for e in examples)
        reply = f"reply with exactly {marker} and nothing else"
        if marker == LOOK_UP:
            lines = ", ".join(f'"{f}"' for f in FILLERS)
            reply = (
                f"reply with exactly one of these lines, whichever fits, then {marker}, and nothing else: {lines} "
                f'(like "Let me check. {marker}" for whether the door is locked, or "Let\'s see. {marker}" for '
                "what's new)"
            )
        parts.append(
            f"{intro} When a message needs any of them, {reply}, and it answers instead:\n"
            + "\n".join(f"- {n}" for n in needs)
            + f"\nFor example, {quoted} get{'s' * (len(examples) == 1)} {marker}."
        )
    if hand_offs:
        parts.append(
            "Never say you can't do something you can hand over, or that you'll look it up or think it over: hand it "
            "over. Answer everything else yourself."
            + " The line before a hand-off is the only exception." * (LOOK_UP in [m for m, *_ in hand_offs])
            + f" Planning something, comparing options or working something out is never what you can't do: {PONDER}."
            * (PONDER in [m for m, *_ in hand_offs])
        )
    if hand_offs and can:
        parts.append(
            "When one message asks for something you can do and something you hand over, do your part first, with your "
            "tools, then hand the rest over as above, without starting on it yourself, however much of it you could "
            "answer: whoever answers next sees what you did, and answers the rest."
        )
    parts.append(
        f"You can't {', '.join(cant)}. Before you say you can't do anything, these or something else, see whether "
        "what you have does it, combined: a skill that runs at a time or when something happens, a reminder or a "
        "message, the house, the web, what you know of yourself. Say you can't only when nothing does, and then in "
        "one short line: exactly what stops you, and what would make it possible."
        + " Note it with the tars tool as a wish, so whoever looks after TARS sees it." * wishes
        + " Never say you did something you can't do."
    )
    return "\n\n".join(parts)


def check_send(args: dict) -> tuple[SentItem | None, str]:
    """(the item to send, "sent: ...") if the send call is complete, else (None, what's wrong) for the model to fix.
    The answer says plainly that it went through: told only "sent", OpenAI's model now and then sent another, and
    said it couldn't."""
    if not isinstance(args, dict):
        return None, "error: the arguments must be an object"
    kind, title = args.get("kind"), _text(args.get("title"))
    if not title:
        return None, "error: a title is required"
    item = SentItem(kind, title, scope=HOUSEHOLD if args.get("for") == HOUSEHOLD else PERSON)
    if kind == LINK:
        url = _text(args.get("url"))
        if not url.startswith(("https://", "http://")) or len(url.split("//", 1)[1]) < 3:
            return None, "error: a link needs a full http(s) url from web search"
        item.url, item.site = url, _text(args.get("site")) or None
        item.description = _text(args.get("description")) or None
    elif kind == NOTE:
        if not (body := _text(args.get("body"))):
            return None, "error: a note needs a body"
        item.body = body
    elif kind == LIST:
        entries = args.get("entries")
        entries = [_text(e) for e in entries if _text(e)] if isinstance(entries, list) else []
        if not entries:
            return None, "error: a list needs entries"
        item.entries = entries
    elif kind == FILE:
        name, text = _text(args.get("file_name")), args.get("file_text")
        mime = next((m for ext, m in FILE_TYPES.items() if name.lower().endswith(ext)), None)
        if not mime or not isinstance(text, str) or not text:
            return None, f"error: a file needs a name ending in {', '.join(FILE_TYPES)} and its text"
        item.file_name, item.file_bytes, item.mime = name, text.encode(), mime
    else:
        return None, f"error: kind must be one of {', '.join(KINDS)}"
    return item, f"sent: {item.title!r} is on the TARS page; it needs sending only once"


# A web address, in anything the quick model sends: it has no web search, so any link would be from memory.
WEB_ADDRESS = re.compile(r"https?://|www\.|\b[\w-]+\.(?:com|org|net|io|gov|edu|co\.uk)\b", re.IGNORECASE)


def _same_send(a: SentItem, b: SentItem) -> bool:
    """The same thing sent twice: the same kind, and one title is the other with words added ("Three days in
    Lisbon", "Three days in Lisbon, for two")."""
    ta, tb = (" ".join(re.sub(r"[^\w\s]", " ", t.lower()).split()) for t in (a.title, b.title))
    return a.kind == b.kind and bool(ta and tb) and (ta in tb or tb in ta)


def _has_link(args: dict) -> bool:
    """Whether a send call is a link or has a web address anywhere in it."""
    return args.get("kind") == LINK or bool(WEB_ADDRESS.search(json.dumps(args, ensure_ascii=False)))


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _send(args, turn: Turn) -> str:
    if turn.no_links and isinstance(args, dict) and _has_link(args):
        return f"error: a link needs web search, which you can't do: {turn.no_links}"
    item, result = check_send(args)
    if item and any(_same_send(s, item) for s in turn.sent):
        return "already sent: it's on the TARS page once"  # asked twice in one reply
    if item:
        turn.sent.append(item)
    return result


# The send tool: what it sends goes on the turn, and reaches the TARS page once the reply is kept.
SENDING = Toolset([Tool(SEND_TOOL, COLLECTS, _send)], [SEND_RULES], [CAN_SEND], [NEEDS_SENDING])


def quick_sending(links: str) -> Toolset:
    """The send tool without links, for the quick model; `links`: what it's told to do instead (LINK_HAND_OFF or
    NO_LINKS). The same call as SENDING's, so a link is turned down by what the turn says it can't do (Turn.no_links),
    whichever was offered."""
    rules = [QUICK_SEND_RULES.format(links=links)]
    return Toolset([Tool(QUICK_SEND_TOOL, COLLECTS, _send)], rules, [CAN_SEND_NO_LINKS], [NEEDS_SENDING])


# With more than one person to call, one can have another called.
OTHERS_CALL = (
    " To call someone else for whoever is speaking ('call Sam and say I'm running late'), kind is message, for is "
    "who's called, and text is what to tell them, as a whole sentence that makes sense after 'Robin asked me to tell "
    "you' ('They're running late.'). If they didn't say what to tell them, they want to talk to them: that's connect."
)


def _either(people: Collection[str]) -> str:
    return " or ".join(people)


def _with_call(tool: dict, people: Collection[str]) -> dict:
    """The remind tool, able to say it on a phone call TARS makes to one of `people`, whom it can call."""
    if tool["name"] != "remind":
        return tool
    parameters = tool["parameters"]
    call = {
        "type": "boolean",
        "description": "Call their phone and say it there, only when a call is asked for ('call me at seven', "
        f"'call me when the wash is done'). Only for {_either(people)}: give their name in for. Kind is reminder, and "
        "text is what TARS tells them when they pick up, a whole sentence said to them ('It's time to wake up.', 'The "
        "wash is done.'), never their own words back ('I want to talk'): null if they gave no reason. For a call right "
        "now, in_minutes is 0." + OTHERS_CALL * (len(people) > 1),
    }
    return {
        **tool,
        "parameters": {
            **parameters,
            "required": [*parameters["required"], "call"],
            "properties": {**parameters["properties"], "call": call},
        },
    }


def reminding(reminders: ReminderTools, specs: Sequence[dict]) -> Toolset:
    """The reminder tools (`specs`: REMIND_TOOLS, or a chat's), over `reminders`, which checks each call: what it asks
    to change goes on the turn, and is made once the reply is kept. Their rules come with the acks'
    (OpenAIChat._reminder_rules), since a model that doesn't set reminders still hears them acknowledged."""

    def calling(name: str) -> Callable[[object, Turn], str]:
        def call(args, turn: Turn) -> str:
            change, result = reminders.call(name, args if isinstance(args, dict) else {}, pending=turn.changes)
            if change:
                turn.changes.append(change)
            return result

        return call

    if reminders.calls:
        specs = [_with_call(spec, reminders.calls) for spec in specs]
    failed = "error: couldn't reach the reminders ({e!r})"
    tools = [Tool(spec, COLLECTS, calling(spec["name"]), failed) for spec in specs]
    return Toolset(tools, can=[CAN_REMIND], needs=[NEEDS_REMINDING])


class ReplyFailed(OpenAIError):
    pass


class Brain(Protocol):
    sent: list[SentItem]  # what the last reply sent to the web UI
    answered_by: str | None  # who wrote the last reply (QUICK, LOOKED_UP, PONDERED, FALLBACK or OPENAI), once known
    quick_service: str | None  # the service whose quick reply was used (Groq, Cerebras), hand-offs included
    changes: list[Change]  # what the last reply asked to change in the reminders, made once it's kept

    def stream_reply(self, text: str, request: Request | None = None) -> Iterator[str]:
        """Yield the reply in pieces as it's generated. `request`: who asked, how, and whether the turn is over yet,
        for the home tool; None for a typed turn, over already, from nobody in particular."""

    def forget_last(self) -> None:
        """Drop the most recent exchange from the conversation history, finished or not. Once only."""

    def remember_said(self, text: str) -> None:
        """TARS said `text` without being asked (a reminder posted in a chat): part of the conversation from now."""

    def remember_exchange(self, asked: str, said: str) -> None:
        """Someone asked and TARS answered without the model (a house command on the Pi): part of the conversation."""

    def start_over(self) -> None:
        """Forget the whole conversation: the next question starts a new one."""

    def interrupt(self) -> None:
        """From another thread: stop writing the reply in progress; its stream ends with an error."""

    def cut_short(self) -> None:
        """The last reply, written whole, wasn't all heard: its markers' providers are told (toolbox.Marker.cut)."""

    def warm(self) -> None:
        """Get a connection ready, when TARS wakes, so the reply doesn't wait to connect."""


def split_skip(pieces: Iterable[str]) -> tuple[bool, Iterator[str]]:
    """Peek at the start of a streamed reply: (True, empty) if the model chose to skip, as written or HTML-escaped,
    else the full stream."""
    stream = iter(pieces)
    head = ""
    for piece in stream:
        head += piece
        start = head.lstrip()
        if not _could_become(start, SKIPS):
            break
    if head.strip().startswith(SKIPS):
        for _ in stream:  # Finish the stream so the exchange is recorded before it's forgotten.
            pass
        return True, iter(())
    return False, itertools.chain([head], stream)


class Reply:
    """A turn's reply, with what its markers mean done in one place: asked of `brain` at once, its start read for
    <skip>, and with `acks` for <ack>, then iterated for the words to say or post as they're written. A skip is
    forgotten at once, and the reply is then nothing (`skipped`), or, unless it `may_skip` (said to TARS by name, or
    written in a chat), PARDON (`pardoned`). Anything else stays in the conversation once written, unless dropped.
    One that fails to start is forgotten, and raises."""

    def __init__(
        self, brain: Brain, asked: str, request: Request | None = None, *, may_skip: bool = True, acks: bool = False
    ):
        self._brain, self._lock, self._dropped = brain, threading.Lock(), False
        self.skipped = self.pardoned = False
        self.acks: list[int] | None = None  # the reminders it acknowledged, [] for the ones just said
        try:
            skipped, pieces = split_skip(brain.stream_reply(asked, request))
            if skipped:
                self.drop()
                self.skipped, self.pardoned = may_skip, not may_skip
                pieces = iter(() if may_skip else [PARDON])
            elif acks:
                self.acks, pieces = split_ack(pieces)
        except BaseException:
            self.drop()
            raise
        self._pieces = pieces

    def __iter__(self) -> Iterator[str]:
        return self._pieces

    def read(self) -> str:
        """The whole reply, once it's written. One that fails meanwhile is dropped, and raises."""
        try:
            return "".join(self._pieces).strip()
        except Exception:
            self.drop()
            raise

    def drop(self) -> None:
        """Leaves the brain as if it was never asked: the reply failed, was thrown away, or isn't said. Once, from
        any thread: a second drop can't forget the turn after it."""
        with self._lock:
            if self._dropped:
                return
            self._dropped = True
        self._brain.forget_last()


class _UpTo:
    """A streamed reply up to the first of `markers`, holding back only what might be the start of one. `found`: the
    marker that came, if one did."""

    def __init__(self, pieces: Iterable[str], markers: tuple[str, ...]):
        self._pieces, self._markers = pieces, markers
        self._longest = max(map(len, markers), default=0)
        self.found: str | None = None

    def __iter__(self) -> Iterator[str]:
        pending = ""
        for piece in self._pieces:
            pending += piece
            if hits := [(at, m) for m in self._markers if (at := pending.find(m)) >= 0]:
                at, self.found = min(hits)
                if at:
                    yield pending[:at]
                return
            hold = next(
                (
                    i
                    for i in range(max(0, len(pending) - self._longest), len(pending))
                    if any(m.startswith(pending[i:]) for m in self._markers)
                ),
                len(pending),
            )
            if hold:
                yield pending[:hold]
            pending = pending[hold:]
        if pending:
            yield pending


class _Unmarked:
    """A reply's words without the toolbox's markers (toolbox.Marker: the feeds' <told 2 5>), held back only while
    they could still be the start of one, and the space before one with it. `found`: what each marker carried, in
    order, by the marker's place in `markers`."""

    def __init__(self, markers: Sequence[Marker]):
        self._markers, self._held = list(markers), ""
        self.found: list[list[str]] = [[] for _ in self._markers]
        self._starts = tuple(s for m in self._markers for s in m.starts)

    def feed(self, piece: str) -> str:
        text, out = self._held + piece, ""
        while hits := [
            (found.start(), i, found) for i, m in enumerate(self._markers) if (found := m.pattern.search(text))
        ]:
            _, i, found = min(hits, key=lambda hit: hit[0])
            out += text[: found.start()].rstrip()  # the space before a marker goes with it
            self.found[i].append(found.group(1))
            text = text[found.end() :]
        hold = next((i for i, c in enumerate(text) if c in "<&" and self._could_be(text[i:])), len(text))
        hold = len(text[:hold].rstrip())  # trailing space waits for what comes after it
        self._held = text[hold:]
        return out + text[:hold]

    def flush(self) -> str:
        """What was held back, now that the round's words are over: not a marker after all."""
        held, self._held = self._held, ""
        return held

    def _could_be(self, rest: str) -> bool:
        if _could_become(rest, self._starts):
            return True
        return rest.startswith(self._starts) and ">" not in rest and "&gt;" not in rest and len(rest) < 80

    def heard(self, request: Request | None) -> None:
        """Each marker's provider told what the reply carried for it, now that it's over."""
        for marker, found in zip(self._markers, self.found, strict=True):
            try:
                marker.heard(request, found)
            except Exception as e:  # noqa: BLE001 - a provider that can't take it never costs the reply
                print(f"(couldn't hand back a reply's marker: {e!r})")


class _NoRepeat:
    """A tool round's words, without what an earlier round of the same reply already said: Qwen now and then says
    "Timer's set for 12:03." with its tool call, and again once it has the result. Held back only while they could
    still be that repeat (compared without case or spacing); a round that ends while they still could, repeated them
    and says nothing."""

    def __init__(self, before: str):
        self._before, self._held, self._passing = _squeeze(before), "", not before.strip()

    def feed(self, piece: str) -> str:
        if self._passing:
            return piece
        self._held += piece
        held = _squeeze(self._held)
        if self._before.startswith(held):
            return ""  # still the same words, so far
        self._passing = True
        if held.startswith(self._before):  # the repeat, then something new: only the new part
            return _after_squeezed(self._held, len(self._before))
        return self._held  # something else: what was held back is said after all


def _squeeze(text: str) -> str:
    return " ".join(text.lower().split())


def _last_round(round_: int, writing: _Writing | None) -> bool:
    """Whether this round of a reply gets no tools: the cap, or a failed call made again."""
    return round_ == MAX_TOOL_ROUNDS - 1 or bool(writing and writing.repeated)


def _clip(text: str) -> str:
    """One line of the log: up to TOOL_LOG_CHARS of it."""
    line = " ".join(text.split())
    return line if len(line) <= TOOL_LOG_CHARS else f"{line[:TOOL_LOG_CHARS]}…"


def _after_squeezed(text: str, n: int) -> str:
    """What's left of `text` once its start, squeezed, is `n` characters long. Short texts: a plain scan is fine."""
    for i in range(len(text) + 1):
        if len(_squeeze(text[:i])) >= n:
            return text[i:]
    return ""


class _Writing:
    """One reply being written. Each has its own stop, so a stopped reply still waiting on the network can't
    touch the conversation after the next one has started."""

    def __init__(self, answered_by: str | None = None):
        self.stopped: str | None = None  # why, once it's stopped
        self.stream = None  # the response being read, so interrupt() can close it
        self.answered_by = answered_by
        self.quick_service: str | None = None
        # The quick model's tool calls and their results, as Responses API items, for a model it hands over to.
        self.quick_calls: list[dict] = []
        self.request = Request()  # the turn it answers, for the home tool
        # Every tool call of either model's and what came back, for the conversation (_did).
        self.did: list[tuple[str, str, str]] = []
        # Its tool calls that failed, by (name, arguments): the error, and how many times.
        self.failed: dict[tuple[str, str], tuple[str, int]] = {}
        self.repeated = False  # it made one that failed twice again
        self.held_for_web = False  # a tool held something back because it read the web (Request.held_for_web)
        self.redone = False  # written again without the web, after a change was held back for it (REDO_WITHOUT_WEB)
        self.quick = False  # the quick model is answering: its tool calls go through QuickChat._call_tool
        self.hand_over = False  # a tool call of the quick model's needs OpenAI's tools: it stops, and hands over


DID = "did"  # a reply's tool calls, in the history: never sent as it is (_with_what_it_did)
DID_CHARS = 200  # how much of what a tool answered stays in the conversation


def _short(value):
    """A long text (a file it sent, a list of everything on) cut to what the conversation needs of it."""
    return value[:DID_CHARS] + "…" if isinstance(value, str) and len(value) > DID_CHARS else value


def _with_what_it_did(history: list[dict]) -> list[dict]:
    """The history as the models get it: each reply's tool calls and their answers before its words, as Responses API
    items. Without them a model reads "The fox is on the panel." with nothing done for it, and learns to only say so."""
    items, n = [], 0
    for item in history:
        for name, arguments, output in item.get(DID, ()):
            n += 1
            call = {"call_id": f"call_past_{n}"}
            items.append({"type": "function_call", **call, "name": name, "arguments": arguments})
            items.append({"type": "function_call_output", **call, "output": output})
        items.append({k: v for k, v in item.items() if k != DID})
    return items


def _as_chat(context: list[dict], tools: bool) -> list[dict]:
    """Responses API items as Chat Completions messages; with no `tools` to call, what was done is left out."""
    messages = []
    for item in context:
        kind = item.get("type")
        if kind not in ("function_call", "function_call_output"):
            messages.append(item)
        elif not tools:
            continue
        elif kind == "function_call":
            function = {"name": item["name"], "arguments": item["arguments"]}
            call = {"id": item["call_id"], "type": "function", "function": function}
            messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
        else:
            messages.append({"role": "tool", "tool_call_id": item["call_id"], "content": item["output"]})
    return messages


class OpenAIChat:
    """The conversation, through OpenAI's Responses API: streamed text, plus web search and the send tool."""

    first_answerer = OPENAI

    def __init__(
        self,
        client: OpenAI | None,
        cfg: LLMConfig,
        reminders: ReminderTools | None = None,
        clock: Callable[[], float] | None = None,
        channel_rules: str = "",
        remind_tools: list[dict] | None = None,
        home: HomeTools | None = None,
        browser=None,
        feeds=None,
        skills=None,
        myself=None,
        tools: Sequence[Provider] = (),
        memory=None,
    ):
        """`reminders`: TARS's timers, reminders and messages, when it has them. No `client` (no OpenAI key): only
        QuickChat, whose Qwen then answers everything. `clock`: seconds, for when the conversation went quiet and when
        a failed service is back (time.monotonic; the evals pass their own, to skip ahead). `channel_rules`: how
        this conversation differs from one aloud (a Telegram chat, written), last in the instructions so they win.
        `remind_tools`: the reminder tools, if not REMIND_TOOLS (a chat's can choose to have one said aloud).
        `home`: the devices in the house, when there are any. `browser`: TARS's errands in its browser
        (browser/errands.py), in a chat that has them. `feeds`: the RSS feeds people follow (feeds.py). `skills`:
        what TARS is taught to do (skills.py). `myself`: TARS knowing itself (myself.py). `tools`: any other
        providers of tools (toolbox.py), offered after those. `memory`: what TARS knows about each person and the
        household (memory.py), told on every request, with its tool."""
        self._clock = clock or time.monotonic
        self._channel_rules = [channel_rules] if channel_rules else []
        self._remind_tools = remind_tools or REMIND_TOOLS
        self._client = client
        self._cfg = cfg
        self._reminders = reminders
        self._home = home if home and home.tools else None
        self._skills = skills
        self._memory = memory
        self._history: list[dict] = []
        self._asked: dict | None = None  # the question of the reply in progress, or the last one
        self._writing = _Writing()
        self._handed_back: Request | None = None  # the last reply's request, once its markers were handed back
        # A reply is written on the voice's thread while the next can start, or be forgotten, on another.
        self._lock = threading.Lock()
        self._last_turn_at = self._previous_turn_at = 0.0
        self.sent: list[SentItem] = []
        self.changes: list[Change] = []
        # Every model's calls go through the one toolbox; each is offered its part of it.
        self._reminding = reminding(reminders, self._remind_tools) if reminders else None
        self._house = self._home.toolset() if self._home else None
        given = [p.toolset() for p in (browser, feeds, skills, memory, myself, *tools) if p]
        self._toolbox = Toolbox(t for t in [SENDING] * cfg.send + [self._reminding, self._house, *given] if t)
        self._tools = ([web_search_tool(cfg)] if cfg.web_search else []) + self._toolbox.specs
        self._system_prompt = cfg.system_prompt.replace("{humor}", str(cfg.humor))
        can = [CAN_WEB] * cfg.web_search + self._toolbox.can
        rules = [*home_rule(cfg), SKIP_RULES, *self._reminder_rules(), *self._toolbox.rules]
        rules += [NO_LIVE_FACTS] * (not cfg.web_search)
        rules.append(abilities(can, [], self._cant(), wishes=self._toolbox.offers(TARS_TOOL)))
        self._instructions = "\n\n".join([self._system_prompt, *rules, *self._channel_rules])
        # Only send optional settings that are configured; not every model accepts them.
        self._extra = {}
        if cfg.service_tier:
            self._extra["service_tier"] = cfg.service_tier
        if cfg.reasoning_effort:
            self._extra["reasoning"] = {"effort": cfg.reasoning_effort}

    def stream_reply(self, text: str, request: Request | None = None) -> Iterator[str]:
        with self._lock:
            self._forget_if_quiet()
            self._previous_turn_at, self._last_turn_at = self._last_turn_at, self._clock()
            request = request or Request()
            self._asked = {"role": "user", "content": with_parts(text, request.attached)}
            self._history.append(self._asked)
            put_away(self._history)
            self.sent, self.changes = [], []
            self._handed_back = None
            self._writing = writing = _Writing(self.first_answerer)
            photo = latest_photo(self._history)
            if request.attached:
                # Its words are from anywhere, as a web page's are, and are the message itself: there's no writing
                # it again without them, so what it holds back stays held back, and they ask again on its own.
                # by_photo: the panel may still draw from it (home.SAFE_WITH_A_PHOTO).
                writing.request = dataclasses.replace(
                    request, emit=self._emit, read_the_web=True, by_photo=True, held_for_web=None, photo=photo
                )
            else:
                writing.request = dataclasses.replace(
                    request, emit=self._emit, held_for_web=lambda: setattr(writing, "held_for_web", True), photo=photo
                )
            # Set up now rather than on the first read, so an interrupt() in between isn't lost.
            return self._stream_reply(_with_what_it_did(self._history), writing)

    def _stream_reply(
        self, context: list, writing: _Writing, said_first: str = "", think: bool = False
    ) -> Iterator[str]:
        """`said_first`: what TARS already said of this reply (a hand-off's first sentence), for the history.
        `think`: a hard question, for the thinking model at its reasoning effort."""
        answer = said_first
        model, extra, instructions = self._cfg.model, self._extra, self._instructions
        if think:
            model = self._cfg.think_model or self._cfg.model
            extra = {**self._extra, "reasoning": {"effort": self._cfg.think_effort}}
            if self._cfg.think_timeout_s:
                extra["timeout"] = self._cfg.think_timeout_s
            instructions = f"{self._instructions}\n\n{THINK_RULES}"
        if said_first.strip():
            instructions = f"{instructions}\n\n{CARRY_ON.format(said=said_first.strip())}"
        unmarked = _Unmarked(self._toolbox.markers)
        first, offered = list(context), self._tools
        for round_ in range(MAX_TOOL_ROUNDS):
            calls, said = [], ""
            tools = {"tools": offered} if offered else {}
            last = bool(tools) and _last_round(round_, writing)
            if last:
                tools["tool_choice"] = "none"  # the last round has to say something, or TARS goes silent
            _check(writing)
            stream = writing.stream = usage.CountedResponses(
                self._client.responses.create(
                    model=model,
                    instructions=f"{instructions}\n\n{OUT_OF_STEPS * last}\n\n{self._now()}",
                    input=context,
                    stream=True,
                    store=False,  # nothing kept on OpenAI's side beyond the request itself
                    **extra,
                    **tools,
                ),
                "openai",
                model,
                {"instructions": instructions, "input": context, **tools},
            )
            for event in stream:
                _check(writing)
                if event.type == "response.output_text.delta" and event.delta:
                    if piece := unmarked.feed(event.delta):
                        said += piece
                        yield piece
                elif event.type.startswith("response.web_search_call"):
                    # What the search brings back can say anything: from here on, the house is only read.
                    writing.request = dataclasses.replace(writing.request, read_the_web=True, by_photo=False)
                    if event.type == "response.web_search_call.in_progress" and not (answer.strip() or said):
                        said = f"{SEARCHING} "
                        yield said
                elif event.type == "response.output_item.done" and event.item.type == "function_call":
                    calls.append(event.item)
                elif event.type in ("error", "response.failed", "response.incomplete"):
                    # The SDK only raises for some of these; the rest would otherwise end the reply in silence.
                    raise ReplyFailed(f"{event.type}: {_why(event)}")
            writing.stream = None
            if rest := unmarked.flush():
                said += rest
                yield rest
            answer += said
            if not calls:
                break
            if said:
                context.append({"role": "assistant", "content": said})
            if moment := self._one_moment([(c.name, c.arguments) for c in calls], answer):
                answer += moment
                yield moment
            with self._lock:
                _check(writing)
                for call in calls:
                    context.append(
                        {
                            "type": "function_call",
                            "call_id": call.call_id,
                            "name": call.name,
                            "arguments": call.arguments,
                        }
                    )
                    output = self._run_tool(call, writing=writing)
                    context.append({"type": "function_call_output", "call_id": call.call_id, "output": output})
            if writing.held_for_web and not writing.redone:
                # A change they asked for, held back only because this reply read the web: written again from their
                # own words, with nothing from the web in it and no way to read it, so the change can be made.
                print("(a change was held back for the web: writing the reply again without it)")
                writing.redone = True
                writing.request = dataclasses.replace(writing.request, read_the_web=False)
                context[:] = first
                offered = self._without_the_web()
                instructions = f"{instructions}\n\n{REDO_WITHOUT_WEB}"
        if not answer.strip() and not self.sent:
            raise ReplyFailed("the reply was empty")
        unmarked.heard(writing.request)
        self._handed_back = writing.request
        self._remember(answer, writing)

    def _without_the_web(self) -> list:
        """The tools, less web search and those whose answers are words from anywhere (Tool.outside)."""
        return [
            t
            for t in self._tools
            if t.get("type") != "web_search" and not getattr(self._toolbox.get(t.get("name", "")), "outside", False)
        ]

    def _reminder_rules(self, tools: bool = True) -> list[str]:
        """`tools`: this model sets them itself, rather than handing the turn over."""
        if not self._reminders:
            return []
        return [ACK_RULES] + ([REMIND_RULES] if tools else [])

    def _cant(self) -> list[str]:
        """What TARS can't do at all, whichever model answers: worked out from what's set up, so it's never told it
        can't do what it can (play music with a Spotify device, work anything with all of Home Assistant)."""
        cfg, home = self._cfg, self._home
        calls = self._reminders.calls if self._reminders else ()
        devices = home.devices.values() if home else []
        everything = bool(getattr(home, "ha", None))  # all of Home Assistant, not only the devices listed
        plays = everything or any(getattr(d, "kind", type(d).__name__) == "Spotify" for d in devices)
        house = [] if everything else [CANT_UNLISTED] if home else [CANT_HOUSE]
        return (
            [CANT_REMIND] * (not self._reminders)
            + [CANT_WEB] * (not cfg.web_search)
            + [CANT_SEND] * (not cfg.send)
            + [CANT_CALL_OTHERS.format(people=_either(calls)) if calls else CANT_CALL]
            + [CANT_MUSIC] * (not plays)
            + house
        )

    def _one_moment(self, calls: list[tuple[str, str]], said: str) -> str:
        """ONE_MOMENT, to say before tool calls that take a few seconds (a lock turning), if nothing's been said."""
        slow = any(self._toolbox.slow(name, arguments) for name, arguments in calls)
        return f"{ONE_MOMENT} " if slow and not said.strip() else ""

    def _now(self) -> str:
        """What changes from one request to the next, so it goes after the instructions that can be cached."""
        parts = [local_time()]
        if self._reminders:
            try:
                parts.append(self._reminders.note())
            except Exception as e:  # noqa: BLE001 - a reminder list that can't be read never costs a reply
                print(f"(couldn't read the reminders: {e!r})")
        if self._home:
            try:
                parts.append(self._home.note())
            except Exception as e:  # noqa: BLE001 - a device that can't be asked never costs a reply
                print(f"(couldn't read the devices' notes: {e!r})")
        if self._skills:
            try:  # whoever this reply is for: their skills and what they like
                parts.append(self._skills.note(self._writing.request.speaker))
            except Exception as e:  # noqa: BLE001 - what TARS was taught that can't be read never costs a reply
                print(f"(couldn't read the skills: {e!r})")
        if self._memory:
            request = self._writing.request
            try:  # what's known of whoever this reply is for, and the household; their private things in their chat
                at_home = not (request.by_chat or request.by_web)
                parts.append(self._memory.note(request.speaker, private=request.by_chat, at_home=at_home))
            except Exception as e:  # noqa: BLE001 - what TARS knows that can't be read never costs a reply
                print(f"(couldn't read what TARS knows: {e!r})")
        return "\n\n".join(p for p in parts if p)

    @property
    def answered_by(self) -> str | None:
        return self._writing.answered_by

    @property
    def quick_service(self) -> str | None:
        return self._writing.quick_service

    def _remember(self, answer: str, writing: _Writing) -> None:
        with self._lock:
            _check(writing)
            said = {"role": "assistant", "content": answer.strip()}
            if writing.did:
                # ONE_MOMENT is TARS's own line before a slow call, not the model's: kept, it's copied without the call.
                said["content"] = said["content"].removeprefix(ONE_MOMENT).strip() or said["content"]
                said[DID] = writing.did
            self._history.append(said)
            self._history = self._history[-MAX_TURNS * 2 :]

    def _emit(self, item: object) -> None:
        """A home device (a camera) handing its media to this turn's reply: onto the TARS page and the asker's chat,
        exactly like the send tool's own items, and cleared with them if the reply is thrown away. Called on the
        reply's own thread from the home tool (which runs with the lock released), so self.sent isn't touched by
        anyone else meanwhile."""
        if isinstance(item, SentItem) and not any(_same_send(s, item) for s in self.sent):
            self.sent.append(item)

    def _run_tool(self, call, no_links: str = "", writing: _Writing | None = None) -> str:
        """A tool call, logged with its result. One that failed twice in the same reply (once, and its retry) isn't
        made again: the model is told to say what went wrong instead, which is what MAX_TOOL_ROUNDS was first there to
        stop."""
        writing = writing or self._writing
        key = (call.name, _squeeze(call.arguments or ""))
        failed, times = writing.failed.get(key, ("", 0))
        if times >= 2:
            writing.repeated = True  # the next round is the last: it can't loop on one failure until the cap
            output = (
                f"error: this exact call already failed twice in this reply ({failed}); don't make it again: tell them"
            )
        else:
            output = self._call_tool(call, no_links, writing)
            if output.startswith("error"):
                writing.failed[key] = (output, times + 1)
        print(f"(tool {call.name} {_clip(call.arguments or '')}: {_clip(output)})")
        writing.did.append(self._did(call, output))
        return output

    def _did(self, call, output: str) -> tuple[str, str, str]:
        """A tool call as the conversation keeps it: its settings that were set, and the start of what came back, but
        for words from anywhere (a web page's), which later replies, free to change the house, aren't to read."""
        try:
            args = json.loads(call.arguments or "{}")
            arguments = json.dumps({k: _short(v) for k, v in args.items() if v is not None}, ensure_ascii=False)
        except ValueError, AttributeError:
            arguments = "{}"
        tool = self._toolbox.get(call.name)
        if tool is None or tool.outside:
            output = "(answered then; not kept)"
        return call.name, arguments, _short(output)

    def _call_tool(self, call, no_links: str, writing: _Writing) -> str:
        """Called with the lock held, whichever model made it, through the toolbox. `no_links`: what this model should
        do instead of sending a link, which needs web search; empty if it can. `writing`: the reply the call is part
        of, whose request the tools go by. Raises ReplyFailed if that reply was stopped while a tool answered."""
        try:
            args = json.loads(call.arguments or "{}")
        except json.JSONDecodeError:
            return "error: the arguments weren't valid JSON"
        if (tool := self._toolbox.get(call.name)) is None:
            return f"error: no tool called {call.name}"
        turn = Turn(writing.request, self.sent, self.changes, no_links)
        if tool.does == COLLECTS:
            return self._toolbox.call(tool, args, turn)
        output = self._outside_lock(lambda: self._toolbox.call(tool, args, turn), writing)
        if tool.outside:  # what it brought back can say anything, as a web search's results can: the house is only read
            writing.request = dataclasses.replace(writing.request, read_the_web=True, by_photo=False)
        return output

    def _outside_lock(self, call: Callable[[], str], writing: _Writing) -> str:
        """`call()`, for a tool that may wait (for the turn to be over, a device, the network): the conversation isn't
        held meanwhile, so nothing else the brain does waits on it. Raises ReplyFailed if the reply was stopped
        meanwhile: its other calls aren't made, since what they sent or set would land on the next reply."""
        self._lock.release()
        try:
            result = call()
        finally:
            self._lock.acquire()
        _check(writing)
        return result

    def forget_last(self) -> None:
        with self._lock:
            if self._asked is None:
                return
            # From the question on, whether or not the answer got written; found by identity, since the history
            # may have been trimmed from the front since.
            for i in range(len(self._history) - 1, -1, -1):
                if self._history[i] is self._asked:
                    del self._history[i:]
                    break
            self._asked = None
            # Overheard chatter shouldn't keep the memory alive either.
            self._last_turn_at = self._previous_turn_at
            self.sent, self.changes = [], []

    def remember_said(self, text: str) -> None:
        with self._lock:
            self._forget_if_quiet()
            self._history.append({"role": "assistant", "content": text})
            self._history = self._history[-MAX_TURNS * 2 :]
            # Both: forget_last() for a question asked before this goes back to when this was said, not before.
            self._previous_turn_at = self._last_turn_at = self._clock()

    def remember_exchange(self, asked: str, said: str) -> None:
        with self._lock:
            self._forget_if_quiet()
            self._history += [{"role": "user", "content": asked}, {"role": "assistant", "content": said}]
            self._history = self._history[-MAX_TURNS * 2 :]
            self._previous_turn_at = self._last_turn_at = self._clock()

    def carry_over(self, other: OpenAIChat) -> None:
        """The other's conversation from here on, but for a question it's still answering (calls.py)."""
        with other._lock:
            history = list(other._history)
            if history and history[-1] is other._asked:
                history.pop()
            at = other._last_turn_at
        with self._lock:
            self._history, self._last_turn_at, self._previous_turn_at = history, at, at

    def start_over(self) -> None:
        with self._lock:
            self._history.clear()
            self._asked = None
            self._last_turn_at = self._previous_turn_at = 0.0

    def _forget_if_quiet(self) -> None:
        """After a long pause, start fresh: old context confuses more than it helps, and it's private. Call with the
        lock held."""
        if self._history and self._clock() - self._last_turn_at > self._cfg.memory_minutes * 60:
            self._history.clear()

    def interrupt(self) -> None:
        _stop(self._writing, "interrupted")

    def cut_short(self) -> None:
        request, self._handed_back = self._handed_back, None
        if request is None:
            return  # no reply since, or one that was never finished: its markers were never handed back
        for marker in self._toolbox.markers:
            if marker.cut:
                try:
                    marker.cut(request)
                except Exception as e:  # noqa: BLE001 - a provider that can't take it never costs the call
                    print(f"(couldn't tell a marker its reply was cut: {e!r})")

    def warm(self) -> None:
        if self._client is None:
            return
        # The cheapest request there is; the OpenAI voice reuses the same connection.
        try:
            self._client.models.retrieve(self._cfg.model)
        except OpenAIError:
            pass  # only a head start: the real request reports a failure


@dataclass
class QuickService:
    name: str
    client: OpenAI
    model: str
    max_tokens: int = QUICK_MAX_TOKENS
    back_at: float = 0.0
    at_home: bool = False  # a server on the home network ([llm] local_model): free, and maybe slow to load
    warmed_at: float = float("-inf")


type _Opened = tuple[object, Iterator]


# "e.g. at dinner", "6 p.m. tomorrow": one sentence that goes on.
_NOT_AN_END = r"(?<![eE]\.g)(?<![iI]\.e)(?<!\bvs)(?<!\betc)(?<!\ba\.m)(?<!\bp\.m)(?<!\bU\.S)(?<!\.\.)"
_SENTENCE_START = re.compile(rf"(^\s*|{_NOT_AN_END}[.!?]\s+|\n\s*)([a-z])(\w*)")
_NEXT_SENTENCE = re.compile(rf"({_NOT_AN_END}[.!?]\s+|\n\s*)([a-z])(\w*)")
_LONE_I = re.compile(r"\bi\b(?!\.e\.)(?=['\u2019\s.,!?]|$)")
_OWN_NAME = re.compile(r"\btars\b(?!\.\w)")  # not in an address: tars.example.com


LOOP_PROBE = 30


def _until_it_loops(pieces: Iterable[str], name: str) -> Iterator[str]:
    """`pieces`, until the reply starts going round in a loop."""
    said, held = "", ""
    for piece in pieces:
        said += piece
        if len(said) >= 3 * LOOP_PROBE and said.count(said[-LOOP_PROBE:]) >= 3:
            print(f"({name} was repeating itself; its reply ends here)")
            return
        held += piece
        cut = max(held.rfind(" "), held.rfind("\n"))
        if cut >= 0:
            yield held[: cut + 1]
            held = held[cut + 1 :]
    if held:
        yield held


def _cased(pieces: Iterable[str]) -> Iterator[str]:
    """`pieces`, as they stream, with sentence case put right; let out a word at a time, so a word split between two
    pieces is seen whole."""
    held, start = "", True
    for piece in pieces:
        held += piece
        cut = max(held.rfind(" "), held.rfind("\n"))
        if cut > 0:
            out, held = held[:cut], held[cut:]
            yield _sentence_case(out, start)
            if out.strip():
                start = bool(re.search(rf"{_NOT_AN_END}[.!?]$", out.rstrip())) or out.endswith("\n")
    if held:
        yield _sentence_case(held, start)


def _sentence_case(text: str, start: bool) -> str:
    """`text` with each sentence's first letter capitalized (its first too, if `start`: a sentence begins it), a lone
    "i" made "I", and TARS's name in capitals."""
    text = _LONE_I.sub("I", _OWN_NAME.sub("TARS", text))

    def upper(m: re.Match) -> str:
        return m[0] if any(c.isupper() for c in m[3]) else m[1] + m[2].upper() + m[3]

    return (_SENTENCE_START if start else _NEXT_SENTENCE).sub(upper, text)


AT_HOME_WARM_S = 60.0
WARM_ASK = {"role": "user", "content": "Say nothing."}


def _at_home_hint(service: QuickService, e: Exception) -> str:
    """What to do about a server at home failing, where there's something to do: its context is set on the server."""
    if service.at_home and "context size" in str(e):
        return (
            f"\n({service.name}: TARS's instructions are longer than the server's context. For Ollama, start it with "
            "OLLAMA_CONTEXT_LENGTH=16384: docs/local.md)"
        )
    return ""


def _cooldown(e: Exception) -> float:
    try:
        return float(e.response.headers["retry-after"])
    except AttributeError, KeyError, ValueError:
        return RATE_LIMITED_S if isinstance(e, RateLimitError) else QUICK_COOLDOWN_S


class QuickChat(OpenAIChat):
    """Answers with Qwen on the first of its services that isn't failing (at low reasoning with its tools, Groq about
    0.4 s to the first sentence, Cerebras about 0.6 s, against about 0.7 s for OpenAI's), with its own tools when
    `quick_tools` is on, and hands a turn to OpenAI's model, tools and all, when it needs the web (or anything it has
    no tool for), to the thinking model when it needs real thinking, and to OpenAI when every service fails. One
    conversation: each sees what the others said."""

    first_answerer = QUICK

    def __init__(
        self,
        client: OpenAI | None,
        cfg: LLMConfig,
        quick: list[QuickService],
        reminders: ReminderTools | None = None,
        clock: Callable[[], float] | None = None,
        channel_rules: str = "",
        remind_tools: list[dict] | None = None,
        home: HomeTools | None = None,
        browser=None,
        feeds=None,
        skills=None,
        myself=None,
        tools: Sequence[Provider] = (),
        memory=None,
    ):
        super().__init__(
            client, cfg, reminders, clock, channel_rules, remind_tools, home, browser, feeds, skills, myself, tools,
            memory,
        )  # fmt: skip
        self._quick = quick
        own_remind, own_send = cfg.quick_tools and bool(reminders), cfg.quick_tools and cfg.send
        # Qwen works the house itself with its own tools, or when there's no OpenAI to hand it to.
        own_home = (cfg.quick_tools or client is None) and bool(self._home)
        owned = [t for t, own in ((self._reminding, own_remind), (SENDING, own_send), (self._house, own_home)) if own]
        # Handed over to OpenAI's model when there is one; without it, what Qwen has no tool for it can't do at all.
        handed = [t for t in self._toolbox.toolsets if t not in owned and client is not None]
        # Doing something later is OpenAI's (the skills tool): a reminder that's really that is handed over to it.
        self._later_handed = own_remind and skills is not None and client is not None
        hands_sending = cfg.send and not own_send and client is not None
        look_up = [NEEDS_THE_WEB] * cfg.web_search + [need for t in handed for need in t.needs]
        examples = ["how much is a flight to Rome?"] + ["add batteries to my to-do list"] * hands_sending
        hand_offs = [(LOOK_UP, LOOK_UP_INTRO, look_up, examples)] if look_up else []
        if cfg.think_effort:
            ponder = ["plan three days in Rome for us", "should we lease the car or buy it?"]
            hand_offs.append((PONDER, PONDER_INTRO, [NEEDS_THINKING], ponder))
        self._markers = tuple(marker for marker, *_ in hand_offs)
        # What Qwen's reply is watched for, as written or HTML-escaped, and the marker each one is.
        self._watch = {form: m for m in self._markers + TOOL_CALL_TEXT for form in (m, _escaped(m))}
        self._no_links = f"reply {LOOK_UP} instead" if LOOK_UP in self._markers else "say you can't send links"
        links = LINK_HAND_OFF if LOOK_UP in self._markers else NO_LINKS
        # Offered in this order: reminders before send, unlike OpenAI's.
        mine = Toolbox([self._reminding] * own_remind + [quick_sending(links)] * own_send + [self._house] * own_home)
        self._quick_tool_defs = mine.specs  # as the Responses API takes them
        self._quick_tools = [_chat_tool(t) for t in mine.specs]
        rules = [*home_rule(cfg), SKIP_RULES, *self._reminder_rules(tools=own_remind), *mine.rules]
        can = mine.can
        alone = client is None  # nobody to hand a turn to: what Qwen can't do itself, it can't do
        cant = self._cant() + [CANT_REMIND] * (bool(reminders) and not own_remind and alone)
        cant += [CANT_SEND] * (cfg.send and not own_send and alone)
        rules += [NO_LIVE_FACTS] * (not cfg.web_search and LOOK_UP not in self._markers)
        rules.append(abilities(can, hand_offs, cant, wishes=mine.offers(TARS_TOOL)))
        self._quick_instructions = "\n\n".join([self._system_prompt, *rules, *self._channel_rules])
        effort = cfg.quick_reasoning_effort or cfg.reasoning_effort
        self._quick_extra = {"reasoning_effort": effort} if effort else {}

    def _call_tool(self, call, no_links: str, writing: _Writing) -> str:
        if writing.quick and self._later_handed and call.name == "remind" and _not_a_reminder(call, writing.request):
            writing.hand_over = True
            return DO_IT_LATER
        return super()._call_tool(call, no_links, writing)

    def _stream_reply(self, context: list, writing: _Writing) -> Iterator[str]:
        if self._client is not None and any(has_parts(item) for item in context):
            # Something to see or read is still in front of the conversation, and Qwen can't see it: OpenAI answers.
            writing.answered_by = OPENAI
            yield from super()._stream_reply(context, writing)
            return
        answer, handed_off, cut_off = "", None, False
        ready = [service for service in self._quick if self._clock() >= service.back_at]
        if not ready and self._client is None:
            ready = list(self._quick)
        writing.quick = True
        while ready:
            service, opened, failed = self._first_to_answer(ready, context, writing)
            for gone, e in failed:
                self._cool_down(gone, e)
                ready.remove(gone)
            if service is None:
                break
            writing.quick_service = service.name
            quick = self._quick_reply(service, context, writing, opened)
            # Usually the whole reply is the marker; now and then it comes after a sentence ("I can't check that.
            # <look-up>").
            reply = _UpTo(quick, tuple(self._watch))
            told = _cased(_until_it_loops(reply, service.name)) if service.at_home else reply
            if LOOK_UP in self._markers:  # with nobody to hand it to, its words are all there is
                told = until_an_empty_promise(told, writing.did)
            try:
                for piece in told:
                    answer += piece
                    yield piece
                found = self._watch.get(reply.found)
                if found in TOOL_CALL_TEXT:
                    print(f"({service.name} wrote a tool call out as text)")
                    cut_off = True
                else:
                    handed_off = found
                writing.answered_by = {LOOK_UP: LOOKED_UP, PONDER: PONDERED}.get(handed_off, QUICK)
            except _CutOff:
                print(f"({service.name}'s reply ran into its {service.max_tokens} tokens)")
                roomier = [s for s in ready if s.max_tokens > service.max_tokens]
                if roomier and not answer.strip() and not writing.quick_calls:
                    # Nothing said or done yet (a long note, say): the same turn, where there's room for it.
                    ready, writing.quick_service = roomier, None
                    continue
                cut_off = True
            except OpenAIError as e:
                _check(writing)  # an interrupted reply stays interrupted: closing its stream makes it fail
                self._cool_down(service, e)
                ready.remove(service)
                if answer.strip():
                    raise
                writing.quick_service = None
                if writing.quick_calls:
                    break
                continue
            finally:
                quick.close()
            if not handed_off and not answer.strip():
                print(f"({service.name} said nothing)")
                writing.quick_service = None
            break
        writing.quick = False
        # Only when it did nothing itself: "On it." is the whole reply once it has started the TV on a film. A reply
        # that ends on a promise ("..., is that it? Give me one second.") would otherwise leave them waiting.
        if not handed_off and ends_on_promise(answer) and LOOK_UP in self._markers and not writing.quick_calls:
            print(f"({writing.quick_service} said {answer.strip()!r} and stopped; OpenAI answers)")
            handed_off, writing.answered_by = LOOK_UP, LOOKED_UP  # "Let me check." alone would leave them hanging
            if not answer[-1].isspace():
                answer += " "
                yield " "
        if not handed_off and answer.strip() and not cut_off:
            self._remember(answer, writing)
            return
        if self._client is None:
            if answer.strip():
                self._remember(answer, writing)
                return
            raise QuickFailed("no quick service answered, and there's no OpenAI to fall back on")
        if not ready:
            print("(no quick service can answer; OpenAI answers)")
        if not handed_off:
            handed_off, writing.answered_by = LOOK_UP, FALLBACK
        context.extend(writing.quick_calls)  # what Qwen's tools already did, so it isn't done twice
        if handed_off == PONDER and not only_filler(answer):  # one waiting line, not two
            thinking = f"{' ' * bool(answer.strip() and not answer[-1].isspace())}{THINKING} "
            answer += thinking
            yield thinking
        elif handed_off == LOOK_UP and writing.answered_by == LOOKED_UP and not answer.strip():
            answer += f"{LETS_SEE} "  # the quick model picked no line; and so no "One moment." after it either
            yield f"{LETS_SEE} "
        if answer.strip():  # OpenAI carries on from what TARS already said, rather than repeating it
            context.append({"role": "assistant", "content": answer.strip()})
        if handed_off != PONDER:
            yield from super()._stream_reply(context, writing, said_first=answer)
            return
        limit = self._cfg.think_timeout_s
        if not limit:  # no limit: it thinks for as long as it takes
            yield from super()._stream_reply(context, writing, said_first=answer, think=True)
            return
        timer = threading.Timer(limit, _stop, (writing, f"no answer within {limit:.0f} s"))
        timer.daemon, timer.name = True, "think-timeout"
        timer.start()
        try:
            yield from super()._stream_reply(context, writing, said_first=answer, think=True)
        finally:
            timer.cancel()

    def _stable_first(self, messages: list) -> list:
        """For a server at home, which keeps the start of the last request it read and reads only what changed: the
        instructions alone first (its template puts the tools right after them), the conversation as it was, and what
        changes from minute to minute (the time, the reminders, the last round's note) in a system message at the end.
        In the person's own message instead, a small model took it for theirs ("that's right, I just told you")."""
        system, *rest = messages
        content = system["content"]
        if not content.startswith(self._quick_instructions):
            return messages
        changing = content[len(self._quick_instructions) :].strip()
        if not changing:
            return messages
        return [{**system, "content": self._quick_instructions}, *rest, {"role": "system", "content": changing}]

    def _quick_messages(self, context: list) -> list:
        system = {"role": "system", "content": f"{self._quick_instructions}\n\n{self._now()}"}
        return [system, *_as_chat(context, bool(self._quick_tools))]

    def _quick_tools_for(self, round_: int, writing: _Writing | None = None) -> dict:
        tools = {"tools": self._quick_tools} if self._quick_tools else {}
        if tools and _last_round(round_, writing):
            tools["tool_choice"] = "none"  # the last round has to say something, or TARS goes silent
        return tools

    def _create(self, service: QuickService, messages: list, round_: int, writing: _Writing | None = None):
        if self._quick_tools and _last_round(round_, writing):
            system, *rest = messages
            messages = [{**system, "content": f"{system['content']}\n\n{OUT_OF_STEPS}"}, *rest]
        if service.at_home:
            messages = self._stable_first(messages)
        stream = service.client.chat.completions.create(
            model=service.model,
            stream=True,
            messages=messages,
            max_completion_tokens=service.max_tokens,
            # Ollama's chat completions ignore max_completion_tokens.
            **({"max_tokens": service.max_tokens} if service.at_home else {}),
            **self._at_home_sampling(service),
            **self._quick_extra,
            **self._quick_tools_for(round_, writing),
        )
        sent = {"messages": messages, **self._quick_tools_for(round_, writing)}
        return usage.CountedChat(stream, service.name, service.model, sent)

    def _open(self, service: QuickService, messages: list, streams: _Streams) -> _Opened:
        """`service`'s first round, read up to its first sign of an answer."""
        stream = self._create(service, messages, 0)
        streams.add(stream)
        events, seen = iter(stream), []
        for event in events:
            seen.append(event)
            if _says_something(event):
                return stream, itertools.chain(seen, events)
        raise QuickFailed(f"{service.name} said nothing")

    def _first_to_answer(
        self, services: list[QuickService], context: list, writing: _Writing
    ) -> tuple[QuickService | None, _Opened | None, list[tuple[QuickService, Exception]]]:
        """(the service that started answering first, its opened stream, the services that failed meanwhile). The
        next service is asked too when the one before fails, or hasn't started answering within HEDGE_S; the first to
        start answering is kept, before any of its tools run, and the others are closed."""
        messages, streams = self._quick_messages(context), _Streams()
        writing.stream = streams
        pending, failed, todo = {}, [], iter(services)
        pool = ThreadPoolExecutor(len(services), thread_name_prefix="quick-open")
        try:
            while True:
                _check(writing)
                if service := next(todo, None):
                    pending[pool.submit(usage.carried(self._open), service, messages, streams)] = service
                if not pending:
                    return None, None, failed
                done, _ = wait(pending, timeout=HEDGE_S, return_when=FIRST_COMPLETED)
                _check(writing)
                winner = None
                for future in done:
                    service = pending.pop(future)
                    if error := future.exception():
                        failed.append((service, error))
                    elif winner is None:
                        winner = service, future.result()
                if winner:
                    service, opened = winner
                    streams.close(keep=opened[0])
                    writing.stream = opened[0]
                    return service, opened, failed
        except BaseException:
            streams.close()
            raise
        finally:
            pool.shutdown(wait=False)

    def _cool_down(self, service: QuickService, e: Exception) -> None:
        cooldown = _cooldown(e)
        service.back_at = self._clock() + cooldown
        print(f"({service.name} failed: {e!r}; skipped for the next {cooldown:.0f} s){_at_home_hint(service, e)}")

    def _quick_reply(
        self, service: QuickService, context: list, writing: _Writing, opened: _Opened | None = None
    ) -> Iterator[str]:
        """Qwen's reply, streamed, with as many rounds of its tools as it needs (up to MAX_TOOL_ROUNDS). `opened`:
        its first round, already started by _first_to_answer."""
        messages, earlier = self._quick_messages(context), ""
        for round_ in range(MAX_TOOL_ROUNDS):
            _check(writing)
            if round_ == 0 and opened:
                stream, events = opened
            else:
                stream = writing.stream = self._create(service, messages, round_, writing)
                events = iter(stream)
            said, calls, finish = "", {}, None  # calls: index -> {"id", "name", "arguments"}, from the stream
            fresh = _NoRepeat(earlier)
            with stream:
                for event in events:
                    _check(writing)
                    if not event.choices:
                        continue
                    finish = getattr(event.choices[0], "finish_reason", None) or finish
                    delta = event.choices[0].delta
                    if delta.content:
                        said += delta.content
                        if new := fresh.feed(delta.content):
                            yield new
                    for part in getattr(delta, "tool_calls", None) or []:
                        call = calls.setdefault(part.index, {"id": "", "name": "", "arguments": ""})
                        call["id"] = part.id or call["id"]
                        if part.function:
                            call["name"] = part.function.name or call["name"]
                            call["arguments"] += part.function.arguments or ""
            writing.stream = None
            earlier += said
            if finish == "length":
                raise _CutOff
            if not calls:
                return
            calls = [{**c, "id": c["id"] or f"call_{round_}_{i}"} for i, c in sorted(calls.items())]
            messages.append(
                {
                    "role": "assistant",
                    "content": said or None,
                    "tool_calls": [
                        {
                            "id": c["id"],
                            "type": "function",
                            "function": {"name": c["name"], "arguments": c["arguments"]},
                        }
                        for c in calls
                    ],
                }
            )
            if moment := self._one_moment([(c["name"], c["arguments"]) for c in calls], earlier):
                earlier += moment
                yield moment
            with self._lock:
                _check(writing)
                for c in calls:
                    output = self._run_tool(types.SimpleNamespace(**c), self._no_links, writing)
                    messages.append({"role": "tool", "tool_call_id": c["id"], "content": output})
                    if output.startswith("error"):
                        continue
                    writing.quick_calls += [
                        {"type": "function_call", "call_id": c["id"], "name": c["name"], "arguments": c["arguments"]},
                        {"type": "function_call_output", "call_id": c["id"], "output": output},
                    ]
            if writing.hand_over:
                yield LOOK_UP
                return

    def warm(self) -> None:
        for service in self._quick:
            try:
                if service.at_home:
                    self._warm_at_home(service)
                else:
                    service.client.models.list()
            except OpenAIError:
                pass  # only a head start
        super().warm()

    def _warm_at_home(self, service: QuickService) -> None:
        """A server at home loads its model on the first request (seconds, after five idle minutes on Ollama) and
        reads TARS's long instructions once, then keeps them: one word asked with the same instructions does both
        while the person is still talking. At most once a minute: after that, they're still there."""
        if self._clock() - service.warmed_at < AT_HOME_WARM_S:
            return
        service.warmed_at = self._clock()
        service.client.chat.completions.create(
            model=service.model,
            messages=self._stable_first(self._quick_messages([WARM_ASK])),
            max_tokens=1,
            max_completion_tokens=1,
            **self._quick_extra,
            **self._at_home_sampling(service),
            **self._quick_tools_for(0),
        )

    def _at_home_sampling(self, service: QuickService) -> dict:
        temperature = self._cfg.local_temperature
        return {"temperature": temperature} if service.at_home and temperature >= 0 else {}


class QuickFailed(OpenAIError):
    """The quick model's service failed (whichever it is), so OpenAI answers instead."""


class _CutOff(Exception):
    """The quick model's reply ran into its service's max_tokens."""


class ResponsesQuickChat(QuickChat):
    """QuickChat with an OpenAI model (Luna) as the quick model, through the Responses API: unlike Chat Completions,
    it lets the model reason and use tools in the same request. Each QuickService's client is an OpenAI client (it can
    be the same one), and service_tier applies to it as to OpenAI's other requests."""

    def __init__(
        self,
        client: OpenAI | None,
        cfg: LLMConfig,
        quick: list[QuickService],
        reminders: ReminderTools | None = None,
        clock: Callable[[], float] | None = None,
        home: HomeTools | None = None,
    ):
        super().__init__(client, cfg, quick, reminders, clock, home=home)
        effort = cfg.quick_reasoning_effort or cfg.reasoning_effort
        self._quick_extra = {"reasoning": {"effort": effort}} if effort else {}
        if cfg.service_tier:
            self._quick_extra["service_tier"] = cfg.service_tier

    def _first_to_answer(self, services: list[QuickService], context: list, writing: _Writing) -> tuple:
        return services[0], None, []

    def _quick_reply(
        self, service: QuickService, context: list, writing: _Writing, opened: _Opened | None = None
    ) -> Iterator[str]:
        items, said = list(context), ""
        for round_ in range(MAX_TOOL_ROUNDS):
            tools = {"tools": self._quick_tool_defs} if self._quick_tool_defs else {}
            last = bool(tools) and _last_round(round_, writing)
            if last:
                tools["tool_choice"] = "none"  # the last round has to say something
            _check(writing)
            stream = writing.stream = usage.CountedResponses(
                service.client.responses.create(
                    model=service.model,
                    instructions=f"{self._quick_instructions}\n\n{OUT_OF_STEPS * last}\n\n{self._now()}",
                    input=items,
                    stream=True,
                    store=False,
                    **self._quick_extra,
                    **tools,
                ),
                service.name,
                service.model,
                {"instructions": self._quick_instructions, "input": items, **tools},
            )
            calls = []
            for event in stream:
                _check(writing)
                if event.type == "response.output_text.delta" and event.delta:
                    said += event.delta
                    yield event.delta
                elif event.type == "response.output_item.done" and event.item.type == "function_call":
                    calls.append(event.item)
                elif event.type in ("error", "response.failed", "response.incomplete"):
                    raise QuickFailed(f"{event.type}: {_why(event)}")
            writing.stream = None
            if not calls:
                return
            if moment := self._one_moment([(c.name, c.arguments) for c in calls], said):
                said += moment
                yield moment
            with self._lock:
                _check(writing)
                for call in calls:
                    output = self._run_tool(call, self._no_links, writing)
                    done = [
                        {
                            "type": "function_call",
                            "call_id": call.call_id,
                            "name": call.name,
                            "arguments": call.arguments,
                        },
                        {"type": "function_call_output", "call_id": call.call_id, "output": output},
                    ]
                    items += done
                    if not output.startswith("error"):
                        writing.quick_calls += done
            if writing.hand_over:
                yield LOOK_UP
                return


class ClaudeQuickChat(QuickChat):
    """QuickChat with a Claude model (Haiku) as the quick model, through Anthropic's Messages API: the same tools,
    hand-offs and fallback to OpenAI. Each QuickService's client is an anthropic.Anthropic client."""

    MAX_TOKENS = 8000  # a spoken reply is short, but thinking counts too

    def __init__(
        self,
        client: OpenAI | None,
        cfg: LLMConfig,
        quick: list[QuickService],
        reminders: ReminderTools | None = None,
        clock: Callable[[], float] | None = None,
        home: HomeTools | None = None,
    ):
        super().__init__(client, cfg, quick, reminders, clock, home=home)
        self._claude_tools = [
            {
                "name": t["function"]["name"],
                "description": t["function"]["description"],
                "input_schema": t["function"]["parameters"],
                "strict": True,
            }
            for t in self._quick_tools
        ]
        effort = cfg.quick_reasoning_effort or cfg.reasoning_effort
        # Claude's thinking can't be turned off; at low effort it skips it on simple requests.
        effort = "low" if effort in ("none", "minimal") else effort
        self._quick_extra = {"output_config": {"effort": effort}} if effort else {}

    def _first_to_answer(self, services: list[QuickService], context: list, writing: _Writing) -> tuple:
        return services[0], None, []

    def _quick_reply(
        self, service: QuickService, context: list, writing: _Writing, opened: _Opened | None = None
    ) -> Iterator[str]:
        import anthropic

        # The instructions are cached; the time and the reminders change every request, so they come after.
        system = [
            {"type": "text", "text": self._quick_instructions, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": self._now()},
        ]
        messages, said = list(context), ""
        for round_ in range(MAX_TOOL_ROUNDS):
            tools = {"tools": self._claude_tools} if self._claude_tools else {}
            last = bool(tools) and _last_round(round_, writing)
            if last:
                tools["tool_choice"] = {"type": "none"}  # the last round has to say something
            _check(writing)
            try:
                with service.client.messages.stream(
                    model=service.model,
                    max_tokens=self.MAX_TOKENS,
                    system=[*system, {"type": "text", "text": OUT_OF_STEPS}] if last else system,
                    messages=messages,
                    **self._quick_extra,
                    **tools,
                ) as stream:
                    writing.stream = stream
                    for event in stream:
                        _check(writing)
                        if event.type == "text" and event.text:
                            said += event.text
                            yield event.text
                    final = stream.get_final_message()
                    usage.claude_message(service.name, service.model, final)
            except anthropic.APIError as e:
                usage.llm(service.name, service.model, reported=False)
                raise QuickFailed(f"Claude: {e!r}") from e
            writing.stream = None
            if final.stop_reason == "refusal":
                raise QuickFailed("Claude declined")
            uses = [b for b in final.content if b.type == "tool_use"]
            if not uses:
                return
            messages.append({"role": "assistant", "content": final.content})
            if moment := self._one_moment([(u.name, json.dumps(u.input)) for u in uses], said):
                said += moment
                yield moment
            results = []
            with self._lock:
                _check(writing)
                for use in uses:
                    arguments = json.dumps(use.input)
                    call = types.SimpleNamespace(name=use.name, arguments=arguments)
                    output = self._run_tool(call, self._no_links, writing)
                    result = {"type": "tool_result", "tool_use_id": use.id, "content": output}
                    results.append(result | ({"is_error": True} if output.startswith("error") else {}))
                    if output.startswith("error"):
                        continue
                    writing.quick_calls += [
                        {"type": "function_call", "call_id": use.id, "name": use.name, "arguments": arguments},
                        {"type": "function_call_output", "call_id": use.id, "output": output},
                    ]
            if writing.hand_over:
                yield LOOK_UP
                return
            messages.append({"role": "user", "content": results})

    def warm(self) -> None:
        OpenAIChat.warm(self)  # Claude has no request cheap enough to be worth it


def _not_a_reminder(call, request: Request) -> bool:
    """Whether the quick model's remind `call` sets a reminder or a timer nobody asked for: the words heard say nothing
    of one ("turn the AC on at five", "turn the AC off in half an hour"), so what they asked is for TARS to do itself,
    later. A timer with no name can't be something to do, and a message is what it says; a turn with no words heard (a
    skill's own) is left alone."""
    try:
        args = json.loads(call.arguments or "{}")
    except json.JSONDecodeError:
        return False
    heard = request.heard.strip()
    if not isinstance(args, dict) or not heard or args.get("call"):  # "call me at seven"
        return False
    if args.get("kind") == "timer":
        return bool(args.get("text")) and not ASKED_FOR_A_TIMER.search(heard)
    return args.get("kind") == "reminder" and not ASKED_TO_BE_REMINDED.search(heard)


def _chat_tool(tool: dict) -> dict:
    """A Responses API function tool, as the Chat Completions API (Cerebras's) takes it."""
    return {"type": "function", "function": {k: v for k, v in tool.items() if k != "type"}}


class _Streams:
    """The streams _first_to_answer opens, closed together but for the one kept; any that opens after is closed.
    Each is usage-counted (usage.CountedChat), so closing one that a thread of the pool is still reading only hangs
    up on it, and that thread closes it."""

    def __init__(self):
        self._lock, self._open, self._done = threading.Lock(), [], False

    def add(self, stream) -> None:
        with self._lock:
            if not self._done:
                self._open.append(stream)
                return
        _close(stream, "a quick stream")

    def close(self, keep=None) -> None:
        with self._lock:
            streams, self._open, self._done = self._open, [], True
        for stream in streams:
            if stream is not keep:
                _close(stream, "a quick stream")


def _close(stream, what: str) -> None:
    try:
        stream.close()
    except Exception as e:  # noqa: BLE001 - a stream already closed is as good as closing it
        print(f"(couldn't close {what}: {e!r})")


def _says_something(event) -> bool:
    if not getattr(event, "choices", None):
        return False
    delta = event.choices[0].delta
    return bool(
        getattr(delta, "content", None)
        or getattr(delta, "tool_calls", None)
        or getattr(delta, "reasoning", None)
        or getattr(delta, "reasoning_content", None)
    )


def _check(writing: _Writing) -> None:
    if writing.stopped:
        raise ReplyFailed(writing.stopped)


def _stop(writing: _Writing, why: str) -> None:
    """Stops a reply being written, from any thread: its stream ends with ReplyFailed(why). The thread reading it
    may be mid-read, so the stream is never closed here: ours (usage-counted, or the quick streams) close only what
    no other thread reads, and an SDK's own (Claude's) is hung up on (hangup.py). Its reader closes it."""
    writing.stopped = writing.stopped or why
    if (stream := writing.stream) is None:
        return
    if isinstance(stream, (usage.Counted, _Streams)):
        _close(stream, "the reply's stream")
    else:
        hangup.hang_up(stream)


def _why(event) -> str:
    response = getattr(event, "response", None)
    details = getattr(response, "error", None) or getattr(response, "incomplete_details", None)
    return str(
        getattr(event, "message", None)
        or getattr(details, "message", None)
        or getattr(details, "reason", None)
        or "no details"
    )
