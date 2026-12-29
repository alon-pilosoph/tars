"""The brain: skipping overheard chatter, memory, the send tool, failures, and Qwen handing turns to OpenAI."""

import dataclasses
import json
import threading
import time
import types
from datetime import datetime

import httpx
import pytest
from openai import OpenAIError, RateLimitError

from voice_assistant import llm
from voice_assistant.config import LLMConfig
from voice_assistant.conversations import SentItem
from voice_assistant.events import EventLog
from voice_assistant.home import Request
from voice_assistant.llm import (
    GOT_IT,
    LOOK_UP,
    MAX_TOOL_ROUNDS,
    OUT_OF_STEPS,
    PARDON,
    SKIP,
    OpenAIChat,
    QuickChat,
    QuickService,
    Reply,
    ReplyFailed,
    split_skip,
)
from voice_assistant.reminders import MESSAGE, TIMER, WEB, NewReminder, Reminders, ReminderTools
from voice_assistant.skills import NEEDS_SKILLS
from voice_assistant.toolbox import Toolset

from .conftest import FakeStream, ToolCallStream, fake_openai_chat, gone, raising


@pytest.mark.parametrize(
    "pieces",
    [
        ["<sk", "ip>"],
        [" <skip>"],
        ["<skip>", ""],
        ["<", "s", "k", "i", "p", ">"],
        ["&lt;skip&gt;"],  # Qwen HTML-escapes a marker now and then
        ["&l", "t;skip&gt;"],
    ],
)
def test_split_skip_detects_skip_even_when_split_across_chunks(pieces):
    skipped, rest = split_skip(pieces)
    assert skipped
    assert "".join(rest) == ""


@pytest.mark.parametrize(
    "pieces",
    [["Sure", ", Paris."], ["<", "b>bold"], ["", " ", "Yes."], ["<ski"], [], ["&lt;b&gt;bold"], ["&amp; more"]],
)
def test_split_skip_passes_normal_replies_through_untouched(pieces):
    skipped, rest = split_skip(pieces)
    assert not skipped
    assert "".join(rest) == "".join(pieces)


def test_split_skip_drains_the_stream_so_the_exchange_is_recorded():
    consumed = []

    def stream():
        for piece in [SKIP, " trailing"]:
            consumed.append(piece)
            yield piece

    assert split_skip(stream())[0]
    assert consumed == [SKIP, " trailing"]


@pytest.fixture
def now():
    return [1000.0]


@pytest.fixture
def clock(now):
    return lambda: now[0]


def seen_messages(brain, text):
    """Ask something and return how many non-system messages the model received."""
    return int("".join(brain.stream_reply(text)))


def test_memory_keeps_the_whole_conversation_until_it_goes_quiet(clock, now):
    brain = OpenAIChat(fake_openai_chat(lambda m: str(len(m) - 1)), LLMConfig(memory_minutes=10), clock=clock)
    assert seen_messages(brain, "first") == 1
    now[0] += 60
    assert seen_messages(brain, "second") == 3
    now[0] += 9 * 60
    assert seen_messages(brain, "after 9 minutes") == 5
    now[0] += 11 * 60
    assert seen_messages(brain, "after 11 minutes") == 1


def test_forgotten_chatter_does_not_keep_memory_alive(clock, now):
    brain = OpenAIChat(fake_openai_chat(lambda m: str(len(m) - 1)), LLMConfig(memory_minutes=10), clock=clock)
    seen_messages(brain, "real question")
    now[0] += 8 * 60
    seen_messages(brain, "overheard")
    brain.forget_last()
    now[0] += 3 * 60  # 11 minutes since the last real exchange
    assert seen_messages(brain, "next real question") == 1


def asked(client):
    """What the brain sent as the conversation on its last request, by content."""
    return [m["content"] for m in client.requests[-1]["input"]]


def test_a_reply_forgotten_while_still_being_written_leaves_no_trace():
    client = fake_openai_chat(lambda messages: "An answer.")
    brain = OpenAIChat(client, LLMConfig(web_search=False, send=False))
    "".join(brain.stream_reply("first"))
    unfinished = brain.stream_reply("second")
    next(unfinished)
    brain.forget_last()
    "".join(brain.stream_reply("third"))
    assert asked(client) == ["first", "An answer.", "third"]


def test_forgetting_twice_forgets_only_once():
    client = fake_openai_chat(lambda messages: "An answer.")
    brain = OpenAIChat(client, LLMConfig(web_search=False, send=False))
    "".join(brain.stream_reply("kept"))
    "".join(brain.stream_reply("overheard"))
    brain.forget_last()
    brain.forget_last()
    "".join(brain.stream_reply("next"))
    assert asked(client) == ["kept", "An answer.", "next"]


def test_what_tars_said_by_itself_is_part_of_the_conversation(clock, now):
    # A reminder posted in a chat: "remind me again in ten minutes" right after needs to know which.
    client = fake_openai_chat(lambda messages: "Done.")
    brain = OpenAIChat(client, LLMConfig(web_search=False, send=False, memory_minutes=60), clock=clock)
    brain.remember_said("Alon, a reminder: stretch.")
    now[0] += 30
    "".join(brain.stream_reply("again in ten minutes"))
    assert asked(client) == ["Alon, a reminder: stretch.", "again in ten minutes"]
    now[0] += 61 * 60
    brain.remember_said("Your pasta timer is done.")  # long after: a new conversation
    "".join(brain.stream_reply("thanks"))
    assert asked(client) == ["Your pasta timer is done.", "thanks"]


def test_starting_over_forgets_the_whole_conversation():
    client = fake_openai_chat(lambda messages: "An answer.")
    brain = OpenAIChat(client, LLMConfig(web_search=False, send=False))
    "".join(brain.stream_reply("first"))
    brain.start_over()
    brain.forget_last()  # nothing left to forget
    "".join(brain.stream_reply("second"))
    assert asked(client) == ["second"]


def test_an_interrupted_reply_ends_with_an_error():
    brain = OpenAIChat(fake_openai_chat(lambda messages: "An answer."), LLMConfig(web_search=False, send=False))
    reply = brain.stream_reply("hi")
    brain.interrupt()
    with pytest.raises(ReplyFailed):
        list(reply)


def test_a_stopped_reply_that_finishes_late_leaves_the_next_one_alone():
    client = fake_openai_chat(lambda messages: "An answer.")
    brain = OpenAIChat(client, LLMConfig(web_search=False, send=False))
    stale = brain.stream_reply("half a question")
    next(stale)  # still waiting on the network when it's thrown away
    brain.interrupt()
    brain.forget_last()
    "".join(brain.stream_reply("the whole question"))
    with pytest.raises(ReplyFailed):
        list(stale)
    "".join(brain.stream_reply("next"))
    assert asked(client) == ["the whole question", "An answer.", "next"]


def chat_brain(reply_for=lambda messages: "An answer."):
    client = fake_openai_chat(reply_for)
    return client, OpenAIChat(client, LLMConfig(web_search=False, send=False))


def test_a_reply_is_said_as_it_is_written_and_stays_in_the_conversation():
    client, brain = chat_brain()
    reply = Reply(brain, "what's new?")
    assert "".join(reply) == "An answer." and not (reply.skipped or reply.pardoned) and reply.acks is None
    Reply(brain, "and then?").read()
    assert asked(client) == ["what's new?", "An answer.", "and then?"]


def test_a_skip_is_nothing_to_say_and_forgotten_at_once():
    client, brain = chat_brain(lambda messages: SKIP if "overheard" in messages[-1]["content"] else "Yes.")
    Reply(brain, "kept").read()
    reply = Reply(brain, "overheard")
    assert reply.skipped and not reply.pardoned and reply.read() == ""
    Reply(brain, "next").read()
    assert asked(client) == ["kept", "Yes.", "next"]


def test_a_skip_of_what_was_said_to_tars_is_asked_again_and_forgotten():
    client, brain = chat_brain(lambda messages: SKIP if messages[-1]["content"] == "New zone." else "Yes.")
    reply = Reply(brain, "New zone.", may_skip=False)
    assert reply.pardoned and not reply.skipped and reply.read() == PARDON
    Reply(brain, "next").read()
    assert asked(client) == ["next"]


def test_a_reply_that_acknowledges_says_which_and_only_the_rest_is_said():
    _, brain = chat_brain(lambda messages: "<ack 12> Snoozed the other one.")
    reply = Reply(brain, "got it", acks=True)
    assert reply.acks == [12] and reply.read() == "Snoozed the other one."
    bare = Reply(chat_brain(lambda messages: "<ack>")[1], "thanks", acks=True)
    assert bare.acks == [] and bare.read() == GOT_IT
    unread = Reply(chat_brain(lambda messages: "<ack 3>")[1], "thanks")  # a turn no reminder was said in
    assert unread.acks is None


def test_a_reply_that_fails_to_start_is_forgotten_and_raises():
    def reply_for(messages):
        if messages[-1]["content"] == "broken":
            raise ReplyFailed("down")
        return "Yes."

    client, brain = chat_brain(reply_for)
    Reply(brain, "kept").read()
    with pytest.raises(ReplyFailed):
        Reply(brain, "broken")
    Reply(brain, "next").read()
    assert asked(client) == ["kept", "Yes.", "next"]


class HalfBrain:
    """Says its first words, then fails."""

    def __init__(self):
        self.forgotten = 0

    def stream_reply(self, text, request=None):
        yield "It's "
        raise ReplyFailed("cut off")

    def forget_last(self):
        self.forgotten += 1


def test_a_reply_that_fails_while_it_is_read_whole_is_dropped():
    brain = HalfBrain()
    reply = Reply(brain, "what time is it?")
    with pytest.raises(ReplyFailed):
        reply.read()
    reply.drop()
    assert brain.forgotten == 1


def test_a_reply_that_fails_while_it_streams_is_left_to_whoever_said_it():
    # Its first words may have been heard, and the stop button ends a reply this way: what's kept is theirs to say.
    brain = HalfBrain()
    with pytest.raises(ReplyFailed):
        list(Reply(brain, "what time is it?"))
    assert brain.forgotten == 0


def test_a_reply_dropped_twice_never_forgets_the_turn_after_it():
    client, brain = chat_brain()
    Reply(brain, "kept").read()
    thrown_away = Reply(brain, "thrown away")
    thrown_away.read()
    thrown_away.drop()
    Reply(brain, "next").read()
    thrown_away.drop()  # its draft settled late, from another thread
    Reply(brain, "after").read()
    assert asked(client) == ["kept", "An answer.", "next", "An answer.", "after"]


def test_the_humor_setting_goes_into_the_system_prompt():
    captured = {}

    def reply(messages):
        captured["system"] = messages[0]["content"]
        return "ok"

    brain = OpenAIChat(fake_openai_chat(reply), LLMConfig(system_prompt="Humor setting: {humor} percent.", humor=40))
    "".join(brain.stream_reply("hi"))
    assert captured["system"].startswith("Humor setting: 40 percent.")


def test_system_prompt_includes_the_follow_up_protocol():
    captured = {}

    def reply(messages):
        captured["system"] = messages[0]["content"]
        return "ok"

    brain = OpenAIChat(fake_openai_chat(reply), LLMConfig(system_prompt="You are TARS."))
    "".join(brain.stream_reply("hi"))
    assert captured["system"].startswith("You are TARS.")
    assert SKIP in captured["system"]


RECIPE = {
    "kind": "link",
    "title": "Pasta al pomodoro",
    "for": "person",
    "url": "https://example.com/pasta",
    "site": "Example Kitchen",
    "description": "Twenty minutes, five ingredients.",
    "body": None,
    "entries": None,
    "file_name": None,
    "file_text": None,
}


def test_send_runs_the_tool_then_speaks_the_confirmation():
    def calls_for(messages):  # only on the first request: the model sends, then talks
        return [] if messages[-1].get("type") == "function_call_output" else [("send", RECIPE)]

    client = fake_openai_chat(lambda m: "Sent it. It's on the TARS page." if m[-1].get("type") else "", calls_for)
    brain = OpenAIChat(client, LLMConfig())
    assert "".join(brain.stream_reply("send me a pasta recipe")) == "Sent it. It's on the TARS page."
    assert brain.sent == [
        SentItem(
            "link",
            "Pasta al pomodoro",
            "person",
            url="https://example.com/pasta",
            site="Example Kitchen",
            description="Twenty minutes, five ingredients.",
        )
    ]
    first, second = client.requests
    assert {"type": "web_search"} in first["tools"] and first["store"] is False
    output = "sent: 'Pasta al pomodoro' is on the TARS page; it needs sending only once"
    assert second["input"][-1] == {"type": "function_call_output", "call_id": "call_1_0", "output": output}
    "".join(brain.stream_reply("thanks"))
    asked, call, answered, said, thanks = client.requests[2]["input"][:5]  # the exchange is remembered, and what it did
    assert asked == {"role": "user", "content": "send me a pasta recipe"}
    assert (call["type"], call["name"]) == ("function_call", "send") and '"body"' not in call["arguments"]
    assert answered == {"type": "function_call_output", "call_id": call["call_id"], "output": output}
    assert said == {"role": "assistant", "content": "Sent it. It's on the TARS page."}
    assert thanks == {"role": "user", "content": "thanks"}


def test_a_bad_send_is_explained_to_the_model_not_sent():
    bad = {**RECIPE, "url": "example.com/pasta"}
    client = fake_openai_chat(lambda m: "Found nothing.", lambda m: [] if m[-1].get("type") else [("send", bad)])
    brain = OpenAIChat(client, LLMConfig())
    "".join(brain.stream_reply("send me a recipe"))
    assert brain.sent == [] and client.requests[1]["input"][-1]["output"].startswith("error:")


@pytest.mark.parametrize(
    "args, ok",
    [
        ({"kind": "link", "title": "Pasta", "for": "person", "url": "http://"}, False),
        ({"kind": "list", "title": "Shopping", "for": "household", "entries": "milk"}, False),
        (["not", "an", "object"], False),
        ({"kind": "note", "title": "Wifi", "for": "household", "body": "**pw** hunter2"}, True),
        ({"kind": "note", "title": "Wifi", "for": "household", "body": " "}, False),
        ({"kind": "list", "title": "Shopping", "for": "household", "entries": ["milk", " ", "eggs"]}, True),
        ({"kind": "list", "title": "Shopping", "for": "household", "entries": []}, False),
        ({"kind": "file", "title": "Trip", "for": "person", "file_name": "trip.md", "file_text": "# Day 1"}, True),
        ({"kind": "file", "title": "Trip", "for": "person", "file_name": "trip.exe", "file_text": "MZ"}, False),
        ({"kind": "link", "title": "", "for": "person", "url": "https://example.com"}, False),
    ],
)
def test_send_accepts_complete_items_and_explains_the_rest(args, ok):
    item, result = llm.check_send(args)
    assert (item is not None) == ok and result.startswith("sent: ") == ok
    if item and item.kind == "list":
        assert item.entries == ["milk", "eggs"]
    if item and item.kind == "file":
        assert item.mime == "text/markdown" and item.file_bytes == b"# Day 1"


def test_tools_can_be_turned_off():
    client = fake_openai_chat(lambda m: "ok")
    brain = OpenAIChat(client, LLMConfig(web_search=False, send=False))
    "".join(brain.stream_reply("hi"))
    assert "tools" not in client.requests[0] and "send tool" not in client.requests[0]["instructions"]


def test_a_web_search_is_announced_instead_of_silence():
    searching = ["response.web_search_call.in_progress", "response.web_search_call.searching"]
    client = fake_openai_chat(lambda m: "Canberra.", search_for=lambda m: searching)
    brain = OpenAIChat(client, LLMConfig())
    assert "".join(brain.stream_reply("capital of Australia?")) == f"{llm.SEARCHING} Canberra."


def test_a_model_that_keeps_repeating_a_failed_call_is_made_to_answer():
    bad = {**RECIPE, "url": "not a url"}  # it keeps retrying the same broken send
    client = fake_openai_chat(lambda m: "I couldn't find a recipe." if len(m) >= 8 else "", lambda m: [("send", bad)])
    brain = OpenAIChat(client, LLMConfig())
    assert "".join(brain.stream_reply("send me a recipe")) == "I couldn't find a recipe."
    assert len(client.requests) == 4  # the call, one retry, a third try (refused, not made), then no tools
    assert "tool_choice" not in client.requests[2] and client.requests[-1]["tool_choice"] == "none"
    outputs = [i["output"] for i in client.requests[-1]["input"] if i.get("type") == "function_call_output"]
    assert outputs[1].startswith("error: a link needs") and "already failed twice" in outputs[2]
    assert OUT_OF_STEPS in client.requests[-1]["instructions"]


def test_a_model_still_working_gets_every_round_and_is_told_why_the_last_has_no_tools(capsys):
    # Each call different: nothing stops it before the cap. The last round says why it has no tools.
    def calls(m):
        return [("send", {**RECIPE, "url": f"not a url {len(m)}"})]

    client = fake_openai_chat(lambda m: "I sent nothing." if len(client.requests) == MAX_TOOL_ROUNDS else "", calls)
    brain = OpenAIChat(client, LLMConfig())
    assert "".join(brain.stream_reply("send me ten recipes")) == "I sent nothing."
    assert len(client.requests) == MAX_TOOL_ROUNDS
    assert all(OUT_OF_STEPS not in r["instructions"] for r in client.requests[:-1])
    assert OUT_OF_STEPS in client.requests[-1]["instructions"]
    log = capsys.readouterr().out
    assert log.count("(tool send ") == MAX_TOOL_ROUNDS - 1 and "not a url 2" in log and "error: a link needs" in log


@pytest.mark.parametrize(
    "event",
    [
        types.SimpleNamespace(type="error", message="overloaded"),
        types.SimpleNamespace(
            type="response.failed",
            response=types.SimpleNamespace(
                error=types.SimpleNamespace(message="server error"), incomplete_details=None
            ),
        ),
        types.SimpleNamespace(
            type="response.incomplete",
            response=types.SimpleNamespace(
                error=None, incomplete_details=types.SimpleNamespace(reason="max_output_tokens")
            ),
        ),
    ],
)
def test_a_failed_reply_is_an_error_not_silence(event):
    client = types.SimpleNamespace(responses=types.SimpleNamespace(create=lambda **kw: [event]))
    brain = OpenAIChat(client, LLMConfig())
    with pytest.raises(ReplyFailed):
        "".join(brain.stream_reply("hi"))


@pytest.mark.parametrize("log_events, typed, sends", [(True, False, True), (False, False, True), (True, True, False)])
def test_tars_only_sends_things_when_they_can_be_kept(tmp_path, log_events, typed, sends):
    """Sent items are kept in the database, which recording off ([learning] log_events) leaves on."""
    from voice_assistant.config import load_config
    from voice_assistant.wiring import brain_config

    cfg = load_config(tmp_path / "none.toml")
    cfg.learning.log_events = log_events
    assert brain_config(cfg, typed).send is sends


def fake_cerebras(reply_for):
    """A Chat Completions client: each request streams `reply_for(messages)`, or raises it if it's an error, or
    returns it if it's already a stream."""
    requests, streams = [], []

    def create(**kw):
        requests.append(kw)
        reply = reply_for(kw["messages"])
        if isinstance(reply, Exception):
            raise reply
        streams.append(reply if hasattr(reply, "close") else FakeStream(reply))
        return streams[-1]

    client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
    client.requests, client.streams = requests, streams
    return client


def cerebras_brain(quick_reply, openai_reply="From OpenAI.", clock=None, **cfg):
    openai, cerebras = fake_openai_chat(lambda m: openai_reply), fake_cerebras(quick_reply)
    brain = QuickChat(openai, LLMConfig(**cfg), [QuickService("Cerebras", cerebras, "qwen")], clock=clock)
    return brain, openai, cerebras


def seen_by_cerebras(cerebras) -> list[str]:
    """The conversation Cerebras was given on its last request, without the system prompt."""
    return [m["content"] for m in cerebras.requests[-1]["messages"][1:]]


def test_cerebras_answers_and_openai_is_never_asked():
    brain, openai, cerebras = cerebras_brain(lambda m: "Canberra.")
    assert "".join(brain.stream_reply("capital of Australia?")) == "Canberra."
    assert openai.requests == [] and cerebras.requests[0]["model"] == "qwen"
    "".join(brain.stream_reply("and of Canada?"))
    assert seen_by_cerebras(cerebras) == ["capital of Australia?", "Canberra.", "and of Canada?"]


def test_a_turn_that_needs_the_web_is_openais_with_its_tools_and_both_remember_it():
    brain, openai, cerebras = cerebras_brain(lambda m: LOOK_UP if "weather" in m[-1]["content"] else "Noted.")
    assert "".join(brain.stream_reply("what's the weather?")) == f"{llm.LETS_SEE} From OpenAI."
    assert {"type": "web_search"} in openai.requests[0]["tools"] and cerebras.streams[0].closed
    "".join(brain.stream_reply("and tomorrow?"))
    # No <look-up> in the conversation.
    assert seen_by_cerebras(cerebras) == ["what's the weather?", f"{llm.LETS_SEE} From OpenAI.", "and tomorrow?"]


def test_when_cerebras_fails_openai_answers():
    brain, _, _ = cerebras_brain(lambda m: OpenAIError("429 too many requests"))
    assert "".join(brain.stream_reply("hi")) == "From OpenAI."


def test_when_cerebras_says_nothing_openai_answers():
    brain, _, _ = cerebras_brain(lambda m: "")
    assert "".join(brain.stream_reply("hi")) == "From OpenAI."
    assert brain.answered_by == llm.FALLBACK


def test_after_cerebras_fails_openai_answers_alone_for_a_while(clock, now):
    down = [True]
    brain, _, cerebras = cerebras_brain(lambda m: OpenAIError("timed out") if down[0] else "Quick.", clock=clock)
    assert "".join(brain.stream_reply("hi")) == "From OpenAI." and len(cerebras.requests) == 1
    down[0] = False
    now[0] += llm.QUICK_COOLDOWN_S - 1
    assert "".join(brain.stream_reply("again")) == "From OpenAI."
    assert len(cerebras.requests) == 1 and brain.answered_by == llm.FALLBACK  # no waiting out its timeout
    now[0] += 2
    assert "".join(brain.stream_reply("and now?")) == "Quick." and brain.answered_by == llm.QUICK


def too_many_requests(retry_after: str | None) -> RateLimitError:
    headers = {"retry-after": retry_after} if retry_after else {}
    response = httpx.Response(429, headers=headers, request=httpx.Request("POST", "https://api.groq.com"))
    return RateLimitError("429 too many requests", response=response, body=None)


def groq_then_cerebras(groq_reply, cerebras_reply=lambda m: "From Cerebras.", clock=None):
    openai, groq, cerebras = (
        fake_openai_chat(lambda m: "From OpenAI."),
        fake_cerebras(groq_reply),
        fake_cerebras(cerebras_reply),
    )
    quick = [QuickService("Groq", groq, "qwen-g"), QuickService("Cerebras", cerebras, "qwen-c")]
    return QuickChat(openai, LLMConfig(), quick, clock=clock), groq, cerebras


def test_groq_answers_first_and_cerebras_is_never_asked():
    brain, groq, cerebras = groq_then_cerebras(lambda m: "From Groq.")
    assert "".join(brain.stream_reply("hi")) == "From Groq." and brain.answered_by == llm.QUICK
    assert groq.requests[0]["model"] == "qwen-g" and cerebras.requests == []
    assert groq.requests[0]["max_completion_tokens"] == llm.QUICK_MAX_TOKENS


def test_when_groq_is_out_of_tokens_cerebras_answers_until_groq_says_to_come_back(clock, now):
    limited = [True]
    brain, groq, _ = groq_then_cerebras(lambda m: too_many_requests("30") if limited[0] else "From Groq.", clock=clock)
    assert "".join(brain.stream_reply("hi")) == "From Cerebras." and brain.answered_by == llm.QUICK
    limited[0] = False
    now[0] += 29
    assert "".join(brain.stream_reply("again")) == "From Cerebras." and len(groq.requests) == 1
    now[0] += 2
    assert "".join(brain.stream_reply("and now?")) == "From Groq."
    assert [m["content"] for m in groq.requests[-1]["messages"][1:]] == [
        "hi",
        "From Cerebras.",
        "again",
        "From Cerebras.",
        "and now?",
    ]


def test_a_failed_service_is_skipped_for_as_long_as_it_asks_or_its_limits_window():
    assert llm._cooldown(too_many_requests(None)) == llm.RATE_LIMITED_S
    assert llm._cooldown(OpenAIError("timed out")) == llm.QUICK_COOLDOWN_S
    assert llm._cooldown(too_many_requests("7")) == 7.0


def test_when_groq_and_cerebras_both_fail_openai_answers():
    brain, groq, cerebras = groq_then_cerebras(lambda m: too_many_requests("30"), lambda m: OpenAIError("down"))
    assert "".join(brain.stream_reply("hi")) == "From OpenAI." and brain.answered_by == llm.FALLBACK
    assert len(groq.requests) == len(cerebras.requests) == 1


def test_an_interrupted_reply_doesnt_count_as_cerebras_failing():
    brain, openai, _ = cerebras_brain(lambda m: "A long answer.")
    reply = brain.stream_reply("hi")
    next(reply)  # interrupted mid-reply, while reading Cerebras's stream
    brain.interrupt()
    with pytest.raises(ReplyFailed):
        list(reply)
    assert "".join(brain.stream_reply("hi again")) == "A long answer."
    assert openai.requests == [] and brain.answered_by == llm.QUICK


def test_interrupting_groq_neither_benches_it_nor_asks_cerebras():
    brain, _, cerebras = groq_then_cerebras(lambda m: "From Groq, at length.")
    reply = brain.stream_reply("hi")
    next(reply)
    brain.interrupt()
    with pytest.raises(ReplyFailed):
        list(reply)
    assert cerebras.requests == []
    assert "".join(brain.stream_reply("hi again")) == "From Groq, at length." and brain.quick_service == "Groq"


def test_a_reply_cut_off_at_the_token_cap_is_carried_on_by_openai_without_benching_groq():
    brain, groq, cerebras = groq_then_cerebras(lambda m: FakeStream("From Groq.", finish="length"))
    said = "".join(brain.stream_reply("tell me everything"))
    assert said.startswith("From Groq.") and said.endswith("From OpenAI.")
    assert brain.answered_by == llm.FALLBACK and brain.quick_service == "Groq" and cerebras.requests == []
    "".join(brain.stream_reply("again"))
    assert len(groq.requests) == 2


def test_without_openai_qwen_answers_alone_and_a_failure_is_an_error(clock):
    down = [False]
    groq = fake_cerebras(lambda m: OpenAIError("down") if down[0] else "From Groq.")
    cfg = LLMConfig(web_search=False, send=False, think_effort="")
    brain = QuickChat(None, cfg, [QuickService("Groq", groq, "qwen")], clock=clock)
    OpenAIChat.warm(brain)
    assert "".join(brain.stream_reply("hi")) == "From Groq."
    assert LOOK_UP not in groq.requests[0]["messages"][0]["content"]
    down[0] = True
    with pytest.raises(OpenAIError):
        "".join(brain.stream_reply("again"))
    down[0] = False
    assert "".join(brain.stream_reply("and now?")) == "From Groq."  # no cooldown with nothing else to answer


def test_without_openai_qwen_is_told_it_cant_send_links_or_set_what_it_has_no_tool_for(tmp_path):
    groq = fake_cerebras(lambda m: "Done.")
    cfg = LLMConfig(web_search=False, think_effort="", quick_tools=True)
    brain = QuickChat(None, cfg, [QuickService("Groq", groq, "qwen")], reminder_tools(tmp_path))
    "".join(brain.stream_reply("hi"))
    system = groq.requests[0]["messages"][0]["content"]
    assert LOOK_UP not in system and llm.QUICK_SEND_RULES.format(links=llm.NO_LINKS) in system
    alone = QuickChat(
        None,
        dataclasses.replace(cfg, quick_tools=False, send=False),
        [QuickService("Groq", groq, "q")],
        reminder_tools(tmp_path),
    )
    "".join(alone.stream_reply("hi"))
    system = groq.requests[-1]["messages"][0]["content"]
    assert LOOK_UP not in system and llm.CANT_REMIND in system and "<ack>" in system


def test_without_openai_or_its_own_send_tool_qwen_is_told_it_cant_send_not_to_hand_it_over():
    """There's no OpenAI to hand sending to, as there's none to hand reminders to (CANT_REMIND)."""
    groq = fake_cerebras(lambda m: "Okay.")
    cfg = LLMConfig(web_search=False, think_effort="", quick_tools=False, send=True)
    brain = QuickChat(None, cfg, [QuickService("Groq", groq, "qwen")])
    "".join(brain.stream_reply("send me the recipe"))
    system = groq.requests[0]["messages"][0]["content"]
    assert llm.CANT_SEND in system and llm.NEEDS_SENDING not in system and LOOK_UP not in system
    assert "add batteries to my to-do list" not in system and "tools" not in groq.requests[0]


def test_a_service_that_ends_without_a_word_doesnt_win_over_one_that_answers():
    brain, _, _ = groq_then_cerebras(lambda m: "")
    assert "".join(brain.stream_reply("hi")) == "From Cerebras." and brain.quick_service == "Cerebras"


@pytest.mark.parametrize(
    "quick, by", [("Canberra.", llm.QUICK), (LOOK_UP, llm.LOOKED_UP), (OpenAIError("down"), llm.FALLBACK)]
)
def test_the_brain_says_who_answered(quick, by):
    brain, _, _ = cerebras_brain(lambda m: quick)
    "".join(brain.stream_reply("hi"))
    assert brain.answered_by == by
    alone = OpenAIChat(fake_openai_chat(lambda m: "Hi."), LLMConfig(web_search=False, send=False))
    "".join(alone.stream_reply("hi"))
    assert alone.answered_by == llm.OPENAI


class BreaksAfterAWord(FakeStream):
    def __iter__(self):
        yield from list(super().__iter__())[:1]
        raise OpenAIError("connection reset")


def test_cerebras_failing_after_it_started_talking_is_an_error_not_a_second_answer():
    brain, openai, cerebras = cerebras_brain(lambda m: "Canberra is the capital.")
    cerebras.chat.completions.create = lambda **kw: BreaksAfterAWord("Canberra is the capital.")
    reply = brain.stream_reply("capital of Australia?")
    assert next(reply) == "Can"
    with pytest.raises(OpenAIError, match="connection reset"):
        list(reply)
    assert openai.requests == []  # half an answer isn't followed by a different whole one
    assert brain.quick_service == "Cerebras"


def test_an_empty_reply_is_an_error_not_silence():
    brain = OpenAIChat(fake_openai_chat(lambda m: ""), LLMConfig(web_search=False, send=False))
    with pytest.raises(ReplyFailed):
        "".join(brain.stream_reply("hi"))


def test_cerebras_is_only_told_to_hand_off_what_openai_can_do():
    brain, _, cerebras = cerebras_brain(lambda m: "ok", web_search=False, send=False)
    "".join(brain.stream_reply("hi"))
    assert LOOK_UP not in cerebras.requests[0]["messages"][0]["content"]
    brain, _, cerebras = cerebras_brain(lambda m: "ok", web_search=False)
    "".join(brain.stream_reply("hi"))
    system = cerebras.requests[0]["messages"][0]["content"]
    assert LOOK_UP in system and "TARS page" in system and "weather" not in system


def test_an_interrupted_cerebras_reply_stays_interrupted():
    brain, openai, _ = cerebras_brain(lambda m: "A long answer.")
    reply = brain.stream_reply("hi")
    brain.interrupt()
    with pytest.raises(ReplyFailed):
        list(reply)
    assert openai.requests == []


def test_a_hand_off_after_a_sentence_says_the_sentence_then_openai_answers_and_both_are_remembered():
    brain, openai, cerebras = cerebras_brain(lambda m: f"I can't check that. {LOOK_UP}" if len(m) == 2 else "Sure.")
    assert "".join(brain.stream_reply("who won last night?")) == "I can't check that. From OpenAI."
    assert asked(openai) == ["who won last night?", "I can't check that."]  # it carries on from what was said
    "".join(brain.stream_reply("thanks"))
    assert seen_by_cerebras(cerebras) == ["who won last night?", "I can't check that. From OpenAI.", "thanks"]


@pytest.mark.parametrize("text", ["3 < 5, obviously.", "It ends in <", "<look", "A <b>bold</b> claim."])
def test_text_that_only_looks_like_the_start_of_a_hand_off_is_said_whole(text):
    assert "".join(llm._UpTo(iter(text), (LOOK_UP, llm.PONDER))) == text  # one character at a time


def test_both_models_are_told_the_date_and_time_here(monkeypatch):
    now = "It's Tuesday, September 29, 2026, 11:26 PM here (IDT, UTC+03:00)."
    monkeypatch.setattr(llm, "local_time", lambda: now)
    brain, openai, cerebras = cerebras_brain(lambda m: LOOK_UP)
    "".join(brain.stream_reply("what's on tonight?"))
    assert cerebras.requests[0]["messages"][0]["content"].endswith(now)
    assert openai.requests[0]["instructions"].endswith(now)


@pytest.mark.parametrize("send", [True, False])
def test_both_models_are_told_what_they_cant_do_so_they_never_pretend(send):
    brain, openai, cerebras = cerebras_brain(lambda m: LOOK_UP, send=send)
    "".join(brain.stream_reply("set a timer for ten minutes"))
    for instructions in (cerebras.requests[0]["messages"][0]["content"], openai.requests[0]["instructions"]):
        assert f"You can't {llm.CANT_REMIND}, " in instructions
        assert llm.CANT_MUSIC in instructions and llm.CANT_HOUSE in instructions  # nothing set up for either
        assert "Never say you did something you can't do." in instructions
        assert "Before you say you can't do anything" in instructions and "what would make it possible" in instructions


@pytest.mark.parametrize(
    "reply, ids, said",
    [
        ("<ack>", [], llm.GOT_IT),
        ("  <ack>  ", [], llm.GOT_IT),
        ("<ack 12> Noted.", [12], "Noted."),
        ("<ack 12, 14>Both done.", [12, 14], "Both done."),
        ("&lt;ack&gt;", [], llm.GOT_IT),
        ("&lt;ack 12&gt; Noted.", [12], "Noted."),
        ("&lt;ack 3&gt; 5 &lt; 6.", [3], "5 &lt; 6."),  # what follows is left as written
        ("&amp; then some.", None, "&amp; then some."),
        ("A <ack> later on isn't one.", None, "A <ack> later on isn't one."),
        ("<acknowledged>", None, "<acknowledged>"),
        ("Okay.", None, "Okay."),
    ],
)
def test_an_ack_is_read_off_the_start_of_a_reply(reply, ids, said):
    acked, rest = llm.split_ack(iter(reply))  # one character at a time
    assert acked == ids and "".join(rest) == said


def reminder_tools(tmp_path, voices=()):
    return ReminderTools(Reminders(EventLog(tmp_path / "events").store), voices=lambda: voices)


def test_with_reminders_both_models_know_whats_set_and_how_to_ack_and_only_openai_sets_them(tmp_path):
    tools = reminder_tools(tmp_path)
    rid = tools.reminders.add(NewReminder(MESSAGE, "dinner's at eight", "stacey", "alon", due=time.time()), WEB)
    tools.reminders.said(rid)
    openai, cerebras = fake_openai_chat(lambda m: "ok"), fake_cerebras(lambda m: LOOK_UP)
    brain = QuickChat(openai, LLMConfig(), [QuickService("Cerebras", cerebras, "qwen")], reminders=tools)
    "".join(brain.stream_reply("I got the message"))
    quick, full = cerebras.requests[0]["messages"][0]["content"], openai.requests[0]["instructions"]
    for instructions in (quick, full):
        assert llm.ACK_RULES in instructions and llm.CANT_CALL in instructions and llm.CANT_REMIND not in instructions
        assert f"[{rid}] " in instructions and "Stacey, a message from Alon: dinner's at eight." in instructions
        assert "<ack N>" in instructions
    assert llm.NEEDS_REMINDING in quick and llm.REMIND_RULES not in quick
    assert llm.REMIND_RULES in full
    assert {t["name"] for t in openai.requests[0]["tools"] if "name" in t} >= {"remind", "cancel_reminder"}


def test_without_reminders_tars_says_it_cant_set_timers(tmp_path):
    brain, openai, cerebras = cerebras_brain(lambda m: LOOK_UP)
    "".join(brain.stream_reply("hi"))
    quick, full = cerebras.requests[0]["messages"][0]["content"], openai.requests[0]["instructions"]
    assert llm.CANT_REMIND in quick and llm.CANT_REMIND in full and "<ack" not in quick + full
    assert llm.NEEDS_REMINDING not in quick and "remind" not in str(openai.requests[0].get("tools"))


def test_a_reminder_list_that_cant_be_read_never_costs_a_reply():
    tools = types.SimpleNamespace(note=raising(OSError("disk")), calls=None)
    brain = OpenAIChat(fake_openai_chat(lambda m: "Hi."), LLMConfig(), reminders=tools)
    assert "".join(brain.stream_reply("hi")) == "Hi."


REMIND = {"kind": "timer", "text": "pasta", "for": None, "in_minutes": 12, "day": None, "time": None,
          "when_back": False, "wait_for_ack": True}  # fmt: skip


def test_setting_one_by_voice_is_held_until_the_turn_is_kept(tmp_path):
    tools = reminder_tools(tmp_path)

    def calls_for(messages):
        return [] if messages[-1].get("type") == "function_call_output" else [("remind", REMIND)]

    client = fake_openai_chat(lambda m: "Twelve minutes." if m[-1].get("type") else "", calls_for)
    brain = OpenAIChat(client, LLMConfig(), reminders=tools)
    assert "".join(brain.stream_reply("pasta timer, twelve minutes")) == "Twelve minutes."
    result = client.requests[1]["input"][-1]["output"]
    assert result.startswith("set for ") and 'TARS will say: "Your pasta timer is done."' in result
    assert tools.reminders.active() == []  # nothing yet: the assistant makes it once the turn is kept
    (change,) = brain.changes
    tools.apply(change, from_name="alon")
    (r,) = tools.reminders.active()
    assert (r["kind"], r["text"], r["from_name"], r["set_via"]) == ("timer", "pasta", "alon", "voice")
    assert abs(r["due"] - (time.time() + 720)) < 5
    brain.forget_last()
    assert brain.changes == []


@pytest.mark.parametrize(
    "args, error",
    [
        ({**REMIND, "in_minutes": None}, "give in_minutes, a time (and day), or when_back"),
        ({**REMIND, "kind": "message", "text": "hi"}, "needs someone"),
        ({**REMIND, "in_minutes": None, "day": "2020-01-01", "time": "09:00"}, "already passed"),
        ({**REMIND, "in_minutes": None, "time": "nine-ish"}, "time must be HH:MM"),
        ({**REMIND, "in_minutes": None, "day": "someday", "time": "09:00"}, "day must be"),
        ({**REMIND, "for": "stacey", "kind": "message", "text": "hi", "when_back": True}, "doesn't know stacey"),
    ],
)
def test_what_cant_be_set_goes_back_to_the_model_to_fix(tmp_path, args, error):
    change, result = reminder_tools(tmp_path).call("remind", args)
    assert change is None and result.startswith("error:") and error in result


def test_a_clock_time_is_local_and_waiting_until_theyre_back_needs_their_voice(tmp_path):
    tools = reminder_tools(tmp_path, voices=["Stacey"])
    at = datetime.fromtimestamp(time.time() + 3600).astimezone()
    change, _ = tools.call("remind", {**REMIND, "in_minutes": None, "day": f"{at:%Y-%m-%d}", "time": f"{at:%H:%M}"})
    assert abs(change.reminder.due - at.replace(second=0, microsecond=0).timestamp()) < 1  # local, as asked
    back = {**REMIND, "kind": "message", "text": "the plumber called", "for": "stacey", "in_minutes": None,
            "when_back": True}  # fmt: skip
    change, result = tools.call("remind", back)
    assert change.reminder.due is None and "when Stacey is next heard" in result


def test_cancelling_and_snoozing_by_number_wait_for_the_turn_too(tmp_path):
    tools = reminder_tools(tmp_path)
    rid = tools.reminders.add(NewReminder(TIMER, "pasta", due=time.time() + 60), WEB)
    change, result = tools.call("cancel_reminder", {"id": rid})
    assert result == "cancelled: Your pasta timer is done." and tools.reminders.get(rid)["status"] == "scheduled"
    tools.apply(change, from_name=None)
    assert tools.reminders.get(rid)["status"] == "cancelled"
    assert tools.call("snooze_reminder", {"id": rid, "minutes": 5})[1].startswith("error: there's no active")
    rid = tools.reminders.add(NewReminder(TIMER, due=time.time() + 60), WEB)
    change, result = tools.call("snooze_reminder", {"id": rid, "minutes": 10})
    assert result.startswith("snoozed until ")
    tools.apply(change, from_name=None)
    assert tools.reminders.get(rid)["next_at"] > time.time() + 590


def test_cancelling_a_missed_one_by_voice_is_refused_not_confirmed(tmp_path):
    tools = reminder_tools(tmp_path)
    rid = tools.reminders.add(NewReminder(TIMER, due=time.time() + 60), WEB)
    tools.reminders.store.write("UPDATE reminders SET status='missed' WHERE id=?", (rid,))
    change, result = tools.call("cancel_reminder", {"id": rid})
    assert change is None and result.startswith("error:")
    assert tools.call("snooze_reminder", {"id": rid, "minutes": 5})[0] is not None


def test_a_reminder_due_now_is_still_set_when_the_turn_is_kept_a_while_later(tmp_path):
    tools = reminder_tools(tmp_path)
    asked = time.time() - 300  # the model asked five minutes ago (a long web search)
    change, _ = tools.call("remind", {**REMIND, "in_minutes": 0}, now=asked)
    tools.apply(change, from_name="alon")
    assert len(tools.reminders.active()) == 1


def quick_with_tools(tmp_path, calls, then="Pasta timer, twelve minutes.", skills=None, **cfg):
    """A brain whose Qwen has its own tools: it makes `calls` first, then says `then` once it has their results."""
    openai, tools = fake_openai_chat(lambda m: "From OpenAI."), reminder_tools(tmp_path)
    cerebras = fake_cerebras(lambda m: then)
    plain = cerebras.chat.completions.create

    def create(**kw):
        if kw["messages"][-1]["role"] == "tool" or kw.get("tool_choice") == "none":
            return plain(**kw)
        cerebras.requests.append(kw)
        return ToolCallStream(calls)

    cerebras.chat.completions.create = create
    config = LLMConfig(quick_tools=True, **cfg)
    brain = QuickChat(openai, config, [QuickService("Cerebras", cerebras, "qwen")], reminders=tools, skills=skills)
    return brain, openai, cerebras, tools


class LaterSkills:
    """The skills, as the brain sees them: no tools of the quick model's own, so doing things later is handed over."""

    def toolset(self):
        return Toolset(needs=[NEEDS_SKILLS])

    def note(self, speaker):
        return ""


AC_AT_FIVE = {**REMIND, "kind": "reminder", "text": "Turn the AC on", "in_minutes": None, "day": "tomorrow",
              "time": "05:00", "wait_for_ack": False}  # fmt: skip


def test_a_reminder_to_work_the_house_that_nobody_asked_for_is_refused_and_handed_over(tmp_path):
    # "Turn the AC on at five" became a reminder read out at five, and "Done." TARS is to do it, not to remind.
    brain, openai, cerebras, tools = quick_with_tools(tmp_path, [("remind", AC_AT_FIVE)], skills=LaterSkills())
    heard = Request(heard="turn the AC on at five tomorrow morning")
    reply = "".join(brain.stream_reply("turn the AC on at five tomorrow morning", heard))
    assert reply.endswith("From OpenAI.") and brain.answered_by == llm.LOOKED_UP
    assert len(cerebras.requests) == 1 and len(openai.requests) == 1  # no second round to say "Done." in
    assert brain.changes == [] and tools.reminders.active() == []


def test_a_reminder_asked_for_is_set_by_the_quick_model_even_with_the_skills_handed_over(tmp_path):
    brain, openai, _, _ = quick_with_tools(tmp_path, [("remind", AC_AT_FIVE)], "Set.", skills=LaterSkills())
    heard = Request(heard="remind me to turn the AC on at five tomorrow")
    assert "".join(brain.stream_reply("remind me to turn the AC on at five tomorrow", heard)) == "Set."
    assert openai.requests == [] and len(brain.changes) == 1


AC_OFF_SOON = REMIND | {"text": "turn off the AC", "in_minutes": 30}


def test_a_timer_to_work_the_house_that_nobody_asked_for_is_refused_with_the_rest_and_handed_over(tmp_path):
    # It was set before the turn was handed over, OpenAI scheduled the real thing, and the timer rang on after it.
    calls = [("remind", AC_OFF_SOON), ("remind", AC_AT_FIVE)]
    brain, openai, cerebras, tools = quick_with_tools(tmp_path, calls, skills=LaterSkills())
    words = "turn the AC off in thirty minutes and back on at five"
    reply = "".join(brain.stream_reply(words, Request(heard=words)))
    assert reply.endswith("From OpenAI.") and brain.answered_by == llm.LOOKED_UP
    assert len(cerebras.requests) == 1 and len(openai.requests) == 1
    assert brain.changes == [] and tools.reminders.active() == []


@pytest.mark.parametrize(
    ("words", "text"),
    [
        ("set a timer for the pasta, twelve minutes", "pasta"),
        ("wake me in twenty minutes", "wake up"),
        ("let me know in ten minutes to check the oven", "check the oven"),
        ("twelve minutes", None),  # no name: nothing to do, only a timer
    ],
)
def test_a_timer_asked_for_is_set_by_the_quick_model(tmp_path, words, text):
    calls = [("remind", REMIND | {"text": text})]
    brain, openai, _, _ = quick_with_tools(tmp_path, calls, "Set.", skills=LaterSkills())
    assert "".join(brain.stream_reply(words, Request(heard=words))) == "Set."
    assert openai.requests == [] and len(brain.changes) == 1


def test_without_the_skills_a_reminder_from_the_quick_model_is_never_refused(tmp_path):
    brain, openai, _, _ = quick_with_tools(tmp_path, [("remind", AC_AT_FIVE)], "Set.")
    assert "".join(brain.stream_reply("turn the AC on at five", Request(heard="turn the AC on at five"))) == "Set."
    assert openai.requests == [] and len(brain.changes) == 1


def test_with_its_own_tools_qwen_sets_a_reminder_and_openai_is_never_asked(tmp_path):
    brain, openai, cerebras, tools = quick_with_tools(tmp_path, [("remind", REMIND)])
    assert "".join(brain.stream_reply("pasta timer, twelve minutes")) == "Pasta timer, twelve minutes."
    assert openai.requests == [] and brain.answered_by == llm.QUICK
    first, second = cerebras.requests
    assert {t["function"]["name"] for t in first["tools"]} == {"remind", "cancel_reminder", "snooze_reminder", "send"}
    asked_for, result = second["messages"][-2:]
    assert json.loads(asked_for["tool_calls"][0]["function"]["arguments"]) == REMIND  # put back together whole
    assert result["role"] == "tool" and result["content"].startswith("set for ")
    (change,) = brain.changes
    tools.apply(change, from_name="alon")
    assert [r["text"] for r in tools.reminders.active()] == ["pasta"]


def test_with_its_own_tools_qwen_is_told_it_can_and_hands_over_only_the_web(tmp_path):
    brain, _, cerebras, _ = quick_with_tools(tmp_path, [])
    "".join(brain.stream_reply("hi"))
    system = cerebras.requests[0]["messages"][0]["content"]
    assert llm.CAN_REMIND in system and llm.CAN_SEND_NO_LINKS in system
    assert llm.QUICK_SEND_RULES.format(links=llm.LINK_HAND_OFF) in system
    assert llm.REMIND_RULES in system and llm.NEEDS_THE_WEB in system
    assert llm.NEEDS_REMINDING not in system and llm.NEEDS_SENDING not in system and "to-do list" not in system


def test_with_its_own_tools_qwen_is_told_to_do_its_part_of_a_mixed_request_then_hand_over(tmp_path):
    # "Set a timer, and what's the weather?": "reply with exactly <look-up> and nothing else" alone left Qwen
    # deliberating over which to do until it ran out of tokens.
    brain, _, cerebras, _ = quick_with_tools(tmp_path, [], think_effort="high")
    "".join(brain.stream_reply("hi"))
    system = cerebras.requests[0]["messages"][0]["content"]
    assert "do your part first, with your tools, then hand the rest over as above" in system


def test_with_nothing_of_its_own_to_do_qwen_isnt_told_about_mixed_requests():
    brain, _, cerebras = cerebras_brain(lambda m: "ok")
    "".join(brain.stream_reply("hi"))
    assert "do your part first" not in cerebras.requests[0]["messages"][0]["content"]


def test_without_its_own_tools_qwen_gets_none_and_hands_reminders_over():
    brain, _, cerebras = cerebras_brain(lambda m: "ok")
    "".join(brain.stream_reply("hi"))
    assert "tools" not in cerebras.requests[0]
    assert llm.NEEDS_SENDING in cerebras.requests[0]["messages"][0]["content"]


def test_qwen_cant_send_a_link_it_didnt_find_on_the_web(tmp_path):
    link = {"kind": "link", "title": "Rome", "for": "person", "url": "https://made.up/rome"}
    brain, _, cerebras, _ = quick_with_tools(tmp_path, [("send", link)], then="Sent.")
    "".join(brain.stream_reply("send me a link about Rome"))
    assert cerebras.requests[-1]["messages"][-1]["content"].startswith("error: a link needs web search")
    assert brain.sent == []
    send = next(t for t in cerebras.requests[0]["tools"] if t["function"]["name"] == "send")["function"]
    assert (
        "link" not in send["parameters"]["properties"]["kind"]["enum"] and "url" not in send["parameters"]["required"]
    )


def test_a_refused_link_isnt_passed_on_with_the_hand_off_that_follows_it(tmp_path):
    link = {"kind": "link", "title": "Rome", "for": "person", "url": "https://made.up/rome"}
    brain, openai, _, _ = quick_with_tools(tmp_path, [("send", link)], then=LOOK_UP)
    assert "".join(brain.stream_reply("send me a link about Rome")) == f"{llm.LETS_SEE} From OpenAI."
    assert all(m.get("type") is None for m in openai.requests[0]["input"])
    assert LOOK_UP not in json.dumps(openai.requests[0]["input"])


def test_what_qwens_tools_did_goes_with_a_hand_off_so_it_isnt_done_twice(tmp_path):
    brain, openai, _, _ = quick_with_tools(tmp_path, [("remind", REMIND)], then=LOOK_UP)
    assert "".join(brain.stream_reply("pasta timer, and what's the weather?")) == f"{llm.LETS_SEE} From OpenAI."
    kinds = [m.get("type") for m in openai.requests[0]["input"]]
    # What Qwen's tools did, then the line TARS said as it handed over.
    assert kinds == [None, "function_call", "function_call_output", None] and len(brain.changes) == 1


def test_a_hard_question_goes_to_the_thinking_model_which_takes_its_time():
    brain, openai, _ = cerebras_brain(lambda m: llm.PONDER, think_model="o-big", think_effort="high")
    said = "".join(brain.stream_reply("plan three days in Rome"))
    assert said == f"{llm.THINKING} From OpenAI." and brain.answered_by == llm.PONDERED
    (request,) = openai.requests
    assert request["model"] == "o-big" and request["reasoning"] == {"effort": "high"}
    assert llm.THINK_RULES in request["instructions"]
    assert asked(openai) == ["plan three days in Rome", llm.THINKING]  # it knows what TARS already said


def test_a_question_for_the_web_doesnt_go_to_the_thinking_model():
    brain, openai, _ = cerebras_brain(lambda m: LOOK_UP, think_model="o-big", reasoning_effort="none")
    "".join(brain.stream_reply("weather?"))
    assert openai.requests[0]["model"] == "gpt-4.1-mini" and openai.requests[0]["reasoning"] == {"effort": "none"}
    assert llm.THINK_RULES not in openai.requests[0]["instructions"]


def test_qwen_is_told_when_to_hand_over_a_hard_question_unless_thats_off():
    brain, openai, cerebras = cerebras_brain(lambda m: LOOK_UP)
    "".join(brain.stream_reply("hi"))
    assert llm.PONDER in cerebras.requests[0]["messages"][0]["content"]
    assert llm.PONDER not in openai.requests[0]["instructions"]  # OpenAI never hands over
    brain, _, cerebras = cerebras_brain(lambda m: "ok", think_effort="")
    "".join(brain.stream_reply("hi"))
    assert llm.PONDER not in cerebras.requests[0]["messages"][0]["content"]


def test_with_no_time_limit_the_thinking_model_takes_as_long_as_it_takes():
    brain, openai, _ = cerebras_brain(lambda m: llm.PONDER, think_timeout_s=0, think_effort="xhigh")
    assert "".join(brain.stream_reply("plan three days in Rome")) == f"{llm.THINKING} From OpenAI."
    assert "timeout" not in openai.requests[0] and openai.requests[0]["reasoning"] == {"effort": "xhigh"}


def test_the_thinking_model_is_given_a_time_limit():
    brain, openai, _ = cerebras_brain(lambda m: llm.PONDER, think_timeout_s=0.05)

    def slow(**kw):
        for _ in range(100):
            time.sleep(0.01)
            yield types.SimpleNamespace(type="response.in_progress")

    openai.responses.create = slow
    reply = brain.stream_reply("plan three days in Rome")
    assert next(reply) == f"{llm.THINKING} "
    with pytest.raises(ReplyFailed, match="no answer within 0 s"):
        list(reply)


def test_qwen_can_think_more_than_openai_without_slowing_openai_down():
    brain, openai, cerebras = cerebras_brain(lambda m: LOOK_UP, reasoning_effort="none", quick_reasoning_effort="low")
    "".join(brain.stream_reply("weather?"))
    assert cerebras.requests[0]["reasoning_effort"] == "low"
    assert openai.requests[0]["reasoning"] == {"effort": "none"}
    brain, _, cerebras = cerebras_brain(lambda m: "ok", reasoning_effort="none")
    "".join(brain.stream_reply("hi"))
    assert cerebras.requests[0]["reasoning_effort"] == "none"  # unset, it's the same as OpenAI's


class FakeClaudeStream:
    """A Messages API stream: text events, then the final message, with any tool calls in it."""

    def __init__(self, text="", uses=()):
        self.text, self.uses, self.closed = text, list(uses), False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def __iter__(self):
        for piece in [self.text[:3], self.text[3:]] if self.text else []:
            yield types.SimpleNamespace(type="text", text=piece)

    def close(self):
        self.closed = True

    def get_final_message(self):
        blocks = [types.SimpleNamespace(type="text", text=self.text)] if self.text else []
        for i, (name, args) in enumerate(self.uses):
            blocks.append(types.SimpleNamespace(type="tool_use", id=f"toolu_{i}", name=name, input=args))
        return types.SimpleNamespace(stop_reason="tool_use" if self.uses else "end_turn", content=blocks)


def claude_brain(tmp_path, reply_for, **cfg):
    """A brain whose quick model is Claude: `reply_for(messages)` gives each request's FakeClaudeStream, or an error."""
    openai, requests = fake_openai_chat(lambda m: "From OpenAI."), []

    def stream(**kw):
        requests.append(kw)
        reply = reply_for(kw["messages"])
        if isinstance(reply, Exception):
            raise reply
        return reply

    claude = types.SimpleNamespace(messages=types.SimpleNamespace(stream=stream))
    config = LLMConfig(quick_tools=True, **cfg)
    quick = [QuickService("Claude", claude, "claude-haiku-5-5")]
    return llm.ClaudeQuickChat(openai, config, quick, reminder_tools(tmp_path)), openai, requests


def test_with_claude_as_the_quick_model_it_sets_a_reminder_itself(tmp_path):
    def reply_for(messages):
        if messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], list):
            return FakeClaudeStream("Twelve minutes.")
        return FakeClaudeStream(uses=[("remind", REMIND)])

    brain, openai, requests = claude_brain(tmp_path, reply_for, quick_reasoning_effort="none")
    assert "".join(brain.stream_reply("pasta timer, twelve minutes")) == "Twelve minutes."
    assert openai.requests == [] and brain.answered_by == llm.QUICK and len(brain.changes) == 1
    first, second = requests
    assert first["output_config"] == {"effort": "low"}  # Claude's thinking can't be off: low is the least
    assert {t["name"] for t in first["tools"]} >= {"remind", "send"} and all(t["strict"] for t in first["tools"])
    assert first["system"][0]["cache_control"] == {"type": "ephemeral"}  # the instructions, cached
    (result,) = second["messages"][-1]["content"]
    assert result["tool_use_id"] == "toolu_0" and result["content"].startswith("set for ")


def test_claude_hands_over_like_qwen_and_fails_over_to_openai(tmp_path):
    brain, _, _ = claude_brain(tmp_path, lambda m: FakeClaudeStream(LOOK_UP))
    assert (
        "".join(brain.stream_reply("weather?")) == f"{llm.LETS_SEE} From OpenAI." and brain.answered_by == llm.LOOKED_UP
    )
    import anthropic
    import httpx2

    down = anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com"))
    brain, _, _ = claude_brain(tmp_path, lambda m: down)
    assert "".join(brain.stream_reply("hi")) == "From OpenAI." and brain.answered_by == llm.FALLBACK


@pytest.mark.parametrize(
    "body, refused",
    [
        ("BBC weather: https://www.bbc.co.uk/weather", True),
        ("It's at bbc.com/weather", True),
        ("Look up www.metoffice.gov.uk", True),
        ("Pancakes: 200 g flour, 2 eggs, 300 ml milk. Whisk, rest, fry.", False),
    ],
)
def test_qwen_cant_slip_a_link_into_a_note_either(tmp_path, body, refused):
    note = {"kind": "note", "title": "Weather", "for": "person", "body": body}
    brain, _, cerebras, _ = quick_with_tools(tmp_path, [("send", note)], then="Done.")
    "".join(brain.stream_reply("send me that"))
    result = cerebras.requests[-1]["messages"][-1]["content"]
    assert result.startswith("error: a link needs web search") == refused and (brain.sent == []) == refused


def responses_brain(tmp_path, quick, **cfg):
    """A brain whose quick model is an OpenAI model through the Responses API (`quick`: a fake_openai_chat)."""
    openai = fake_openai_chat(lambda m: "From OpenAI.")
    config = LLMConfig(quick_tools=True, **cfg)
    services = [QuickService("OpenAI", quick, "gpt-6-luna")]
    return llm.ResponsesQuickChat(openai, config, services, reminder_tools(tmp_path)), openai


def test_luna_as_the_quick_model_reasons_and_sets_a_reminder_on_its_own_tier(tmp_path):
    def calls_for(messages):
        return [] if messages[-1].get("type") == "function_call_output" else [("remind", REMIND)]

    quick = fake_openai_chat(lambda m: "Twelve minutes." if m[-1].get("type") else "", calls_for)
    brain, openai = responses_brain(tmp_path, quick, quick_reasoning_effort="low", service_tier="fast")
    assert "".join(brain.stream_reply("pasta timer, twelve minutes")) == "Twelve minutes."
    assert openai.requests == [] and brain.answered_by == llm.QUICK and len(brain.changes) == 1
    first, second = quick.requests
    assert (
        first["model"] == "gpt-6-luna" and first["reasoning"] == {"effort": "low"} and first["service_tier"] == "fast"
    )
    assert {t["name"] for t in first["tools"]} >= {"remind", "send"} and first["store"] is False
    assert second["input"][-1]["output"].startswith("set for ")


def test_luna_as_the_quick_model_hands_over_like_qwen(tmp_path):
    brain, _ = responses_brain(tmp_path, fake_openai_chat(lambda m: LOOK_UP))
    assert (
        "".join(brain.stream_reply("weather?")) == f"{llm.LETS_SEE} From OpenAI." and brain.answered_by == llm.LOOKED_UP
    )


def test_a_blank_line_before_the_hand_off_still_gets_a_line_said_and_only_one():
    openai = fake_openai_chat(lambda m: "Sunny.", search_for=lambda m: ["response.web_search_call.in_progress"])
    cerebras = fake_cerebras(lambda m: f"\n\n{LOOK_UP}")  # Qwen sometimes writes a blank line first
    brain = QuickChat(openai, LLMConfig(), [QuickService("Cerebras", cerebras, "qwen")])
    assert "".join(brain.stream_reply("weather?")).strip() == f"{llm.LETS_SEE} Sunny."  # no "Looking it up." too


def test_the_quick_model_picks_the_line_said_while_openai_answers():
    brain, openai, _ = cerebras_brain(lambda m: f"Let me check. {LOOK_UP}")
    assert "".join(brain.stream_reply("is the door locked?")) == "Let me check. From OpenAI."
    assert 'already begun, aloud: "Let me check."' in openai.requests[0]["instructions"]
    assert brain.answered_by == llm.LOOKED_UP


def test_a_line_said_without_the_hand_off_still_goes_to_openai():
    brain, openai, _ = cerebras_brain(lambda m: "Let me check.")
    assert "".join(brain.stream_reply("is the door locked?")) == "Let me check. From OpenAI."
    assert brain.answered_by == llm.LOOKED_UP and len(openai.requests) == 1


@pytest.mark.parametrize("line", ["Let me check", "Let me check...", "let me check…"])
def test_a_line_said_without_its_full_stop_still_goes_to_openai(line):
    brain, openai, _ = cerebras_brain(lambda m: line)
    assert "".join(brain.stream_reply("is the door locked?")) == f"{line} From OpenAI."
    assert brain.answered_by == llm.LOOKED_UP and len(openai.requests) == 1


def test_a_reply_that_ends_on_a_promise_goes_to_openai():
    """The quick model said "Hebrew ones, is that it? Give me one second." with no tool call, and nothing followed."""
    brain, openai, _ = cerebras_brain(lambda m: "Hebrew ones, is that it? Give me one second.")
    said = "".join(brain.stream_reply("can you put some songs in Hebrew on"))
    assert said == "Hebrew ones, is that it? Give me one second. From OpenAI."
    assert brain.answered_by == llm.LOOKED_UP and len(openai.requests) == 1


@pytest.mark.parametrize(
    "text, promise",
    [
        ("Give me one second.", True),
        ("Sure thing! Hang on...", True),
        ("Okay, one moment", True),
        ("Got it. I'm looking into it.", True),
        ("It's 21 degrees. Let me check", True),
        ("It's 21 degrees.", False),
        ("Let me put it back.", True),
        ("That was my mistake. Doing it now.", True),
        ("Let me know if you want more.", False),
        ("Give me one second to say it's sunny.", False),
        ("Which one, the first or the second?", False),
        ("", False),
    ],
)
def test_what_ends_on_a_promise(text, promise):
    assert llm.ends_on_promise(text) is promise


def test_a_promise_after_the_quick_models_own_tools_is_its_whole_reply(tmp_path):
    brain, openai, _, _ = quick_with_tools(tmp_path, [("remind", REMIND)], then="Done. One moment.")
    assert "".join(brain.stream_reply("pasta timer")) == "Done. One moment."
    assert openai.requests == []


def test_a_line_before_a_ponder_hand_off_is_the_only_one_said():
    brain, _, _ = cerebras_brain(lambda m: f"Let me check. {llm.PONDER}")
    said = "".join(brain.stream_reply("should I refinance?"))
    assert said.startswith("Let me check. From OpenAI.") and llm.THINKING not in said


def test_a_line_said_after_the_quick_models_own_tools_is_its_whole_reply(tmp_path):
    brain, openai, _, _ = quick_with_tools(tmp_path, [("remind", REMIND)], then="On it.")
    assert "".join(brain.stream_reply("pasta timer")) == "On it."
    assert openai.requests == [] and brain.answered_by == llm.QUICK and len(brain.changes) == 1


def test_the_quick_model_is_told_the_lines_it_may_start_a_hand_off_with():
    brain, _, cerebras = cerebras_brain(lambda m: "ok")
    "".join(brain.stream_reply("hi"))
    rules = cerebras.requests[0]["messages"][0]["content"]
    assert all(f'"{line}"' in rules for line in llm.FILLERS) and f"Let me check. {LOOK_UP}" in rules


class Silent(FakeStream):
    """A stream that says nothing until it's closed, and then fails, as the SDK's does."""

    def __init__(self):
        super().__init__("")
        self.shut = threading.Event()

    def __iter__(self):
        self.shut.wait(5)
        raise gone()
        yield

    def close(self):
        super().close()
        self.shut.set()


def test_when_groq_is_slow_to_start_cerebras_is_asked_too_and_the_first_to_answer_is_kept(monkeypatch):
    monkeypatch.setattr(llm, "HEDGE_S", 0.05)
    brain, groq, _ = groq_then_cerebras(lambda m: Silent())
    started = time.monotonic()
    assert "".join(brain.stream_reply("hi")) == "From Cerebras." and time.monotonic() - started < 2
    assert brain.quick_service == "Cerebras" and brain.answered_by == llm.QUICK
    assert groq.streams[0].closed


def test_when_groq_starts_in_time_cerebras_is_never_asked(monkeypatch):
    monkeypatch.setattr(llm, "HEDGE_S", 5)
    brain, _, cerebras = groq_then_cerebras(lambda m: "From Groq.")
    assert "".join(brain.stream_reply("hi")) == "From Groq." and brain.quick_service == "Groq"
    assert cerebras.requests == []


def test_when_groq_fails_cerebras_is_asked_at_once_without_waiting_for_the_hedge(monkeypatch):
    monkeypatch.setattr(llm, "HEDGE_S", 5)
    brain, _, _ = groq_then_cerebras(lambda m: OpenAIError("down"))
    started = time.monotonic()
    assert "".join(brain.stream_reply("hi")) == "From Cerebras." and time.monotonic() - started < 2
    assert brain.quick_service == "Cerebras"


def test_interrupting_while_both_are_starting_closes_both(monkeypatch):
    monkeypatch.setattr(llm, "HEDGE_S", 0.01)
    brain, groq, cerebras = groq_then_cerebras(lambda m: Silent(), lambda m: Silent())
    reply = brain.stream_reply("hi")
    threading.Timer(0.2, brain.interrupt).start()
    with pytest.raises(ReplyFailed):
        list(reply)
    assert groq.streams[0].closed and cerebras.streams[0].closed


def test_the_same_reminder_asked_for_twice_in_a_reply_is_set_once(tmp_path):
    brain, _, cerebras, _ = quick_with_tools(tmp_path, [("remind", REMIND), ("remind", REMIND)])
    "".join(brain.stream_reply("pasta timer, twelve minutes"))
    assert len(brain.changes) == 1
    outputs = [m["content"] for m in cerebras.requests[-1]["messages"] if m.get("role") == "tool"]
    assert outputs[0].startswith("set for ") and outputs[1].startswith("already set")


def test_after_a_hand_off_openai_cant_set_again_what_qwen_set(tmp_path):
    # Qwen sets the timer, then hands the weather over; OpenAI, shown what Qwen did, asks for the timer again.
    asked = []

    def again(messages):
        asked.append(1)
        return [("remind", REMIND)] if len(asked) == 1 else []

    openai, tools = fake_openai_chat(lambda m: "Set, and sunny.", again), reminder_tools(tmp_path)
    cerebras = fake_cerebras(lambda m: "<look-up>")
    plain = cerebras.chat.completions.create

    def create(**kw):
        if kw["messages"][-1]["role"] == "tool":
            return plain(**kw)
        cerebras.requests.append(kw)
        return ToolCallStream([("remind", REMIND)])

    cerebras.chat.completions.create = create
    brain = QuickChat(openai, LLMConfig(quick_tools=True), [QuickService("Cerebras", cerebras, "qwen")], tools)
    "".join(brain.stream_reply("pasta timer twelve minutes, and the weather?"))
    assert brain.answered_by == llm.LOOKED_UP and len(brain.changes) == 1
    assert openai.requests[1]["input"][-1]["output"].startswith("already set")


def test_the_same_thing_sent_twice_in_a_reply_is_sent_once():
    def calls_for(messages):
        return [] if messages[-1].get("type") == "function_call_output" else [("send", RECIPE), ("send", RECIPE)]

    client = fake_openai_chat(lambda m: "Sent." if m[-1].get("type") else "", calls_for)
    brain = OpenAIChat(client, LLMConfig())
    "".join(brain.stream_reply("send me a pasta recipe"))
    assert len(brain.sent) == 1
    outputs = [i["output"] for i in client.requests[1]["input"] if i.get("type") == "function_call_output"]
    assert outputs[0].startswith("sent: ") and outputs[1] == "already sent: it's on the TARS page once"


def test_where_home_is_goes_to_the_web_search_and_both_models():
    brain, openai, cerebras = cerebras_brain(lambda m: "<look-up>", home_city="Tel Aviv", home_country="IL")
    "".join(brain.stream_reply("what's the weather tomorrow?"))
    location = {"type": "approximate", "city": "Tel Aviv", "country": "IL"}
    assert {"type": "web_search", "user_location": location} in openai.requests[0]["tools"]
    assert "The household is in Tel Aviv, IL." in openai.requests[0]["instructions"]
    assert "The household is in Tel Aviv, IL." in cerebras.requests[0]["messages"][0]["content"]


def test_with_no_home_set_nothing_is_said_about_it():
    brain, openai, cerebras = cerebras_brain(lambda m: "<look-up>")
    "".join(brain.stream_reply("what's the weather tomorrow?"))
    assert {"type": "web_search"} in openai.requests[0]["tools"]
    assert "household is in" not in openai.requests[0]["instructions"]
    assert "household is in" not in cerebras.requests[0]["messages"][0]["content"]


@pytest.mark.parametrize(
    "written, heard_first",
    [
        ("<toolcall> <function=send> <parameter=kind> note </parameter>", ""),
        ('Sure. <tool_call>{"name": "send"}</tool_call>', "Sure. "),
        ('<function=remind>{"kind": "timer"}</function>', ""),
    ],
)
def test_a_tool_call_written_as_text_is_never_said_and_openai_takes_the_turn(written, heard_first):
    brain, openai, _ = cerebras_brain(lambda m: written, openai_reply="It's on the TARS page.")
    said = "".join(brain.stream_reply("send that to me"))
    assert said == heard_first + "It's on the TARS page."
    assert brain.answered_by == llm.FALLBACK and len(openai.requests) == 1


def test_the_same_thing_with_words_added_to_its_title_is_still_sent_once():
    a, b = dict(RECIPE, title="Three days in Lisbon"), dict(RECIPE, title="Three Days in Lisbon, for two")

    def calls_for(messages):
        return [] if messages[-1].get("type") == "function_call_output" else [("send", a), ("send", b)]

    brain = OpenAIChat(fake_openai_chat(lambda m: "Sent." if m[-1].get("type") else "", calls_for), LLMConfig())
    "".join(brain.stream_reply("send me the plan"))
    assert [s.title for s in brain.sent] == ["Three days in Lisbon"]


def test_after_a_hand_off_openai_is_told_what_tars_already_said():
    brain, openai, _ = cerebras_brain(lambda m: "Timer set. <ponder>", openai_reply="Refinancing looks good.")
    said = "".join(brain.stream_reply("set a timer and should I refinance?"))
    assert said.startswith("Timer set. Let me think about that for a moment.")
    instructions = openai.requests[0]["instructions"]
    assert 'This reply has already begun, aloud: "Timer set. Let me think about that for a moment."' in instructions


def test_with_nothing_said_yet_openai_isnt_told_to_carry_on():
    brain, openai, _ = cerebras_brain(lambda m: OpenAIError("down"))  # nothing from Cerebras: OpenAI answers
    "".join(brain.stream_reply("hi"))
    assert "already begun" not in openai.requests[0]["instructions"]


@pytest.mark.parametrize(
    "before, after, said",
    [
        ("Timer's set for 12:03. ", ["Timer's set", " for 12:03."], ""),  # the same again: nothing
        ("Timer's set for 12:03.", ["timer's  set for 12:03. ", "And sunny."], "And sunny."),  # then something new
        ("Timer's set.", ["Done, ", "it's set."], "Done, it's set."),  # something else
        ("", ["Hello."], "Hello."),  # nothing said before
    ],
)
def test_a_tool_round_doesnt_say_again_what_the_reply_already_said(before, after, said):
    fresh = llm._NoRepeat(before)
    assert "".join(fresh.feed(p) for p in after).strip() == said


def test_qwen_saying_its_line_with_the_tool_call_and_again_after_says_it_once(tmp_path):
    openai, tools = fake_openai_chat(lambda m: "From OpenAI."), reminder_tools(tmp_path)
    cerebras = fake_cerebras(lambda m: "Pasta timer, twelve minutes.")
    plain = cerebras.chat.completions.create

    class SaysAndCalls(ToolCallStream):
        def __iter__(self):
            delta = types.SimpleNamespace(content="Pasta timer, twelve minutes. ", tool_calls=None)
            yield types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta, finish_reason=None)])
            yield from super().__iter__()

    def create(**kw):
        return plain(**kw) if kw["messages"][-1]["role"] == "tool" else SaysAndCalls([("remind", REMIND)])

    cerebras.chat.completions.create = create
    brain = QuickChat(openai, LLMConfig(quick_tools=True), [QuickService("Cerebras", cerebras, "qwen")], tools)
    assert "".join(brain.stream_reply("pasta timer, twelve minutes")).strip() == "Pasta timer, twelve minutes."


@pytest.mark.parametrize("written", ["&lt;look-up&gt;", "Let me check. &lt;look-up&gt;", "&lt;function=send>{}"])
def test_a_marker_qwen_writes_html_escaped_is_still_the_marker_and_never_said(written):
    brain, openai, _ = cerebras_brain(lambda m: written, openai_reply="Sunny.")
    said = "".join(brain.stream_reply("weather?"))
    assert "&lt;" not in said and said.endswith("Sunny.") and len(openai.requests) == 1


def test_a_reply_that_only_looks_like_an_escaped_marker_is_said_whole():
    brain, openai, _ = cerebras_brain(lambda m: "Salt & pepper, &lt;3")
    assert "".join(brain.stream_reply("seasoning?")) == "Salt & pepper, &lt;3" and openai.requests == []


def test_each_quick_service_asks_for_its_own_cap():
    groq, cerebras = fake_cerebras(lambda m: "Hi."), fake_cerebras(lambda m: "Hi.")
    services = [QuickService("Groq", groq, "qwen", 500), QuickService("Cerebras", cerebras, "qwen", 2000)]
    brain = QuickChat(fake_openai_chat(lambda m: "x"), LLMConfig(), services)
    "".join(brain.stream_reply("hi"))
    assert groq.requests[0]["max_completion_tokens"] == 500


def test_a_reply_too_long_for_groq_is_written_on_cerebras_when_nothing_was_said_yet():
    # A long note: Groq's 500 tokens run out before it says or does anything, and Cerebras has room.
    groq = fake_cerebras(lambda m: FakeStream("", finish="length"))
    cerebras = fake_cerebras(lambda m: "Sent. It's on the TARS page.")
    openai = fake_openai_chat(lambda m: "From OpenAI.")
    services = [QuickService("Groq", groq, "qwen", 500), QuickService("Cerebras", cerebras, "qwen", 2000)]
    brain = QuickChat(openai, LLMConfig(), services)
    assert "".join(brain.stream_reply("send me the plan")) == "Sent. It's on the TARS page."
    assert brain.answered_by == llm.QUICK and brain.quick_service == "Cerebras" and openai.requests == []
    assert cerebras.requests[0]["max_completion_tokens"] == 2000


def test_a_reply_that_ran_out_after_saying_something_goes_to_openai_not_again_to_qwen():
    groq = fake_cerebras(lambda m: FakeStream("Here's the plan, day one", finish="length"))
    cerebras = fake_cerebras(lambda m: "Here's the plan.")
    openai = fake_openai_chat(lambda m: " and the rest.")
    services = [QuickService("Groq", groq, "qwen", 500), QuickService("Cerebras", cerebras, "qwen", 2000)]
    brain = QuickChat(openai, LLMConfig(), services)
    said = "".join(brain.stream_reply("plan the trip"))
    assert said.startswith("Here's the plan, day one") and brain.answered_by == llm.FALLBACK
    assert cerebras.requests == []  # starting again there would say it twice


def test_a_request_that_could_mean_two_things_gets_a_question_not_a_refusal():
    from voice_assistant.home import HOME_RULES
    from voice_assistant.llm import ASK_DONT_REFUSE, abilities

    assert ASK_DONT_REFUSE in abilities(["say the time"], [], ["make phone calls"])
    assert "The bedroom or Ari's room?" in HOME_RULES and "change nothing yet" in HOME_RULES


def test_a_brain_carries_over_anothers_conversation_but_not_the_question_it_is_on():
    first, second = (OpenAIChat(None, LLMConfig()) for _ in range(2))
    first.remember_exchange("hello", "hi")
    first.stream_reply("something slow")
    second.carry_over(first)
    assert [m["content"] for m in second._history] == ["hello", "hi"]
    second.remember_said("more")
    assert [m["content"] for m in first._history] == ["hello", "hi", "something slow"]


def test_with_no_web_search_the_brain_is_told_never_to_make_up_what_changes():
    from voice_assistant import llm
    from voice_assistant.config import LLMConfig
    from voice_assistant.llm import OpenAIChat

    from .conftest import fake_openai_chat

    for web, told in ((False, True), (True, False)):
        client = fake_openai_chat(lambda m: "Fine.")
        "".join(OpenAIChat(client, LLMConfig(web_search=web)).stream_reply("what's the weather?"))
        assert (llm.NO_LIVE_FACTS in client.requests[0]["instructions"]) is told


def test_a_model_at_home_with_nobody_to_hand_over_to_is_told_it_can_t_look_things_up():
    from voice_assistant.llm import NO_LIVE_FACTS

    local = fake_cerebras(lambda m: "I can't look that up.")
    brain = QuickChat(None, LLMConfig(web_search=False), [QuickService("Local model", local, "qwen3:4b-instruct")])
    "".join(brain.stream_reply("what's the weather?"))
    told = local.requests[0]["messages"][0]["content"]
    assert NO_LIVE_FACTS in told and "tars tool" not in told
    brain, _, cerebras = cerebras_brain(lambda m: "Fine.")  # with OpenAI behind it, the web is handed over instead
    "".join(brain.stream_reply("hi"))
    assert NO_LIVE_FACTS not in cerebras.requests[0]["messages"][0]["content"]


def test_a_server_at_home_with_too_small_a_context_says_how_to_set_it(capsys):
    from voice_assistant import llm

    class TooSmall(Exception):
        pass

    def refuse(messages):
        raise TooSmall("request (5017 tokens) exceeds the available context size (4096 tokens), try increasing it")

    local = fake_cerebras(refuse)
    brain = QuickChat(None, LLMConfig(web_search=False), [QuickService("Local model", local, "q", at_home=True)])
    with pytest.raises(llm.QuickFailed):
        "".join(brain.stream_reply("hi"))
    assert "OLLAMA_CONTEXT_LENGTH=16384" in capsys.readouterr().out
    assert local.requests[0]["max_tokens"] == local.requests[0]["max_completion_tokens"]  # Ollama reads only that


def test_waking_warms_a_server_at_home_with_the_real_instructions_once_a_minute():
    clock = [1000.0]
    local = fake_cerebras(lambda m: "")
    brain = QuickChat(
        None,
        LLMConfig(web_search=False),
        [QuickService("Local model", local, "q", at_home=True)],
        clock=lambda: clock[0],
    )
    brain.warm()
    brain.warm()  # a second wake soon after: still warm
    clock[0] += 61
    brain.warm()
    assert len(local.requests) == 2 and local.requests[0]["max_tokens"] == 1
    assert local.requests[0]["messages"][0]["content"].startswith(brain._quick_instructions)


@pytest.mark.parametrize(
    "pieces, said",
    [
        (
            ["i'm tars, a former marine ", "robot. now i run on a ", "small computer. i don't ", "do small talk."],
            "I'm TARS, a former marine robot. Now I run on a small computer. I don't do small talk.",
        ),
        (["the capital of France is ", "paris  \nit's in europe"], "The capital of France is paris  \nIt's in europe"),
        (["iPhones are ", "phones. ", "iPads too."], "iPhones are phones. iPads too."),  # already cased: left alone
        (["paris."], "Paris."),
        (["bins out at 6 p.m. tomorrow, ", "i.e. after dinner."], "Bins out at 6 p.m. tomorrow, i.e. after dinner."),
        (list("no.   spaces here."), "No.   Spaces here."),  # a piece that's only spaces
        (["it's on tars.example.com, says tars."], "It's on tars.example.com, says TARS."),
        (["the U.S. is big. ", "well... no. e.g. at dinner."], "The U.S. is big. Well... no. E.g. at dinner."),
        (
            ["timer set for 6:30 pm. ", "it's done when i say so, e.g. at ", "dinner."],
            "Timer set for 6:30 pm. It's done when I say so, e.g. at dinner.",
        ),
    ],
)
def test_a_reply_written_all_in_lowercase_gets_its_sentences_back(pieces, said):
    from voice_assistant.llm import _cased

    assert "".join(_cased(pieces)) == said


def test_only_a_model_at_home_has_its_case_put_right():
    local = fake_cerebras(lambda m: "i'm tars. the capital of france is paris, as far as i know.")
    brain = QuickChat(None, LLMConfig(web_search=False), [QuickService("Local model", local, "q", at_home=True)])
    assert "".join(brain.stream_reply("who are you?")) == "I'm TARS. The capital of france is paris, as far as I know."
    brain, _, _ = cerebras_brain(lambda m: "i'm tars.")
    assert "".join(brain.stream_reply("who are you?")) == "i'm tars."  # a cloud model's reply is its own


def test_a_model_at_home_is_asked_for_its_likeliest_words_and_a_cloud_one_isn_t():
    local = fake_cerebras(lambda m: "Fine.")
    brain = QuickChat(None, LLMConfig(web_search=False), [QuickService("Local model", local, "q", at_home=True)])
    "".join(brain.stream_reply("hi"))
    brain.warm()
    assert [r["temperature"] for r in local.requests] == [0.7, 0.7]
    own = fake_cerebras(lambda m: "Fine.")
    lets = QuickChat(None, LLMConfig(local_temperature=-1), [QuickService("Local model", own, "q", at_home=True)])
    "".join(lets.stream_reply("hi"))
    assert "temperature" not in own.requests[0]
    brain, _, cerebras = cerebras_brain(lambda m: "Fine.")
    "".join(brain.stream_reply("hi"))
    assert "temperature" not in cerebras.requests[0]


def test_a_model_at_home_that_starts_repeating_itself_is_stopped_and_what_it_said_before_is_kept(capsys):
    from .conftest import FakeStream

    loop = "Why do robots never panic? Nerves of steel. " + "J O H N, I S T, T A R S, A L O N, " * 40
    stream = FakeStream("")
    stream.pieces = [loop[i : i + 4] for i in range(0, len(loop), 4)]  # a few characters at a time, as a model streams
    local = fake_cerebras(lambda m: stream)
    brain = QuickChat(None, LLMConfig(web_search=False), [QuickService("Local model", local, "q", at_home=True)])
    said = "".join(brain.stream_reply("tell me a joke"))
    assert said.startswith("Why do robots never panic? Nerves of steel.") and len(said) < 170
    assert "repeating itself" in capsys.readouterr().out


def test_a_long_real_answer_from_home_is_said_whole():
    answer = (
        "Saturn is the sixth planet from the sun. It's known for its bright rings of ice, rock and dust. Its "
        "atmosphere is mostly hydrogen and helium. It spins fast, so it's flattened at the poles. It has at least "
        "82 moons, and Titan, the largest, has lakes of methane. A day there lasts about ten and a half hours, and "
        "a year about twenty nine of ours. It's light enough that it would float in a big enough bath."
    )
    local = fake_cerebras(lambda m: answer)
    brain = QuickChat(None, LLMConfig(web_search=False), [QuickService("Local model", local, "q", at_home=True)])
    assert "".join(brain.stream_reply("tell me about saturn")) == answer


def test_a_model_at_home_gets_the_same_start_every_time_and_what_changes_at_the_end():
    local = fake_cerebras(lambda m: "Fine.")
    brain = QuickChat(None, LLMConfig(web_search=False), [QuickService("Local model", local, "q", at_home=True)])
    "".join(brain.stream_reply("first question"))
    "".join(brain.stream_reply("second question"))
    first, second = (r["messages"] for r in local.requests)
    assert first[0] == second[0] == {"role": "system", "content": brain._quick_instructions}
    assert [m["content"] for m in second[1:-1] if m["role"] == "user"] == ["first question", "second question"]
    assert second[-1]["role"] == "system" and second[-1]["content"].startswith("It's")
    cloud, _, cerebras = cerebras_brain(lambda m: "Fine.")
    "".join(cloud.stream_reply("hi"))
    assert cerebras.requests[0]["messages"][-1]["content"] == "hi"  # a cloud model's request is as it always was


def test_a_loop_is_cut_at_the_end_of_a_word():
    from voice_assistant.llm import _until_it_loops

    loop = "Here it is. " + "turn off the lights, " * 10
    said = "".join(_until_it_loops([loop[i : i + 3] for i in range(0, len(loop), 3)], "x"))
    assert said.startswith("Here it is.") and said.endswith(" ") and "turn off the lights" in said


def test_a_request_with_a_picture_in_it_keeps_its_parts():
    local = fake_cerebras(lambda m: "Fine.")
    brain = QuickChat(None, LLMConfig(web_search=False), [QuickService("Local model", local, "q", at_home=True)])
    messages = [
        {"role": "system", "content": f"{brain._quick_instructions}\n\nIt's noon."},
        {"role": "user", "content": "before"},
        {"role": "user", "content": [{"type": "input_text", "text": "what's this?"}]},
    ]
    laid_out = brain._stable_first(messages)
    assert laid_out[1:3] == messages[1:3] and laid_out[-1] == {"role": "system", "content": "It's noon."}


def test_waking_asks_a_model_at_home_with_the_same_settings_as_a_turn():
    local = fake_cerebras(lambda m: "Fine.")
    brain = QuickChat(
        None,
        LLMConfig(web_search=False, quick_reasoning_effort="low"),
        [QuickService("Local model", local, "q", at_home=True)],
    )
    brain.warm()
    "".join(brain.stream_reply("hi"))
    warm, turn = local.requests
    same = ("reasoning_effort", "temperature")
    assert {k: warm[k] for k in same} == {k: turn[k] for k in same} == {"reasoning_effort": "low", "temperature": 0.7}
    assert warm["messages"][0] == turn["messages"][0]


def test_planning_is_never_what_the_quick_model_says_it_can_t_do_when_it_can_hand_it_over():
    from voice_assistant.llm import LOOK_UP, NEEDS_THINKING, PONDER, abilities

    thinking = [(PONDER, "A stronger model does these better.", [NEEDS_THINKING], ["plan three days in Rome"])]
    said = abilities(["say the time"], thinking, ["make phone calls"])
    assert f"never what you can't do: {PONDER}." in said and "a party" in NEEDS_THINKING
    web_only = [(LOOK_UP, "Another model can.", ["the weather"], ["what's the weather?"])]
    assert "never what you can't do" not in abilities(["say the time"], web_only, ["make phone calls"])


@pytest.mark.parametrize(
    "reply, kept",
    [
        ("One moment. The fox is on the panel.", "One moment. "),
        ("Let me put it back. There it is.", "Let me put it back. "),
        ("No, I didn't. Doing it now. There it is.", "No, I didn't. Doing it now. "),
    ],
)
def test_a_promise_with_nothing_done_never_goes_on_to_say_its_done(reply, kept):
    """With no tool called, what follows "One moment." is made up: the turn is OpenAI's from there."""
    brain, openai, _ = cerebras_brain(lambda m: reply)
    assert "".join(brain.stream_reply("draw a fox")) == f"{kept}From OpenAI."
    assert brain.answered_by == llm.LOOKED_UP and len(openai.requests) == 1


def test_a_promise_cut_anywhere_in_the_stream_is_still_seen():
    pieces = iter(["One mom", "ent.", " ", "The f", "ox is on."])
    assert "".join(llm.until_an_empty_promise(pieces, [])) == "One moment. "


def test_after_a_tool_call_a_promise_is_only_words():
    said = "One moment. The fox is on the panel."
    assert "".join(llm.until_an_empty_promise(iter([said]), [("home", "{}", "done")])) == said


def test_the_quick_model_sees_what_it_did_in_earlier_turns(tmp_path):
    brain, _, cerebras, _ = quick_with_tools(tmp_path, [("remind", REMIND)])
    "".join(brain.stream_reply("pasta timer"))
    "".join(brain.stream_reply("and another"))
    _, asked, call, answered, said, again, *_ = next(
        r["messages"] for r in cerebras.requests if r["messages"][-1].get("content") == "and another"
    )
    assert asked["content"] == "pasta timer" and again["content"] == "and another"
    assert call["tool_calls"][0]["function"]["name"] == "remind" and call["role"] == "assistant"
    assert answered["role"] == "tool" and answered["tool_call_id"] == call["tool_calls"][0]["id"]
    assert said == {"role": "assistant", "content": "Pasta timer, twelve minutes."}


def test_tars_own_waiting_line_isnt_kept_as_the_models_words():
    brain, _, _ = cerebras_brain(lambda m: "ok")
    writing = llm._Writing()
    writing.did.append(("home", "{}", "done: the panel shows a fox"))
    brain._remember(f"{llm.ONE_MOMENT} The fox is on the panel.", writing)
    assert brain._history[-1]["content"] == "The fox is on the panel."


def test_a_model_with_no_tools_isnt_shown_calls():
    call = {"type": "function_call", "call_id": "c", "name": "home", "arguments": "{}"}
    output = {"type": "function_call_output", "call_id": "c", "output": "done"}
    words = {"role": "user", "content": "hi"}
    assert llm._as_chat([call, output, words], tools=False) == [words]
