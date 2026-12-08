"""A streamed reply as TARS says it: split into sentences, cleaned of what can't be read out, and the TARS effect."""

import threading
import types
from concurrent.futures import Future

import numpy as np
import pytest

from voice_assistant.effects import SpeakerBox, VoiceWithEffect, apply_effect
from voice_assistant.speech import StreamedReply, clean_for_speech, split_sentences


def test_sentences_are_split_as_they_stream_in():
    pieces = ["Hello th", "ere. It is 3.5 deg", "rees! Want more?", " Ok"]
    assert list(split_sentences(pieces)) == ["Hello there.", "It is 3.5 degrees!", "Want more?", "Ok"]


def test_a_sentence_never_ends_inside_a_link():
    pieces = ["Read the [Dr. Who fan ", "site](https://example.com/who) now. ", "Then rest."]
    assert list(split_sentences(pieces)) == ["Read the Dr. Who fan site now.", "Then rest."]


def test_a_bracket_that_isnt_a_link_doesnt_stop_the_splitting():
    pieces = ["Rome has three airports [1]. ", "The main one is Fiumicino. ", "It's big."]
    assert list(split_sentences(pieces)) == ["Rome has three airports [1].", "The main one is Fiumicino.", "It's big."]


def test_markdown_is_stripped_before_speaking():
    assert clean_for_speech("**Bold** and `code` # heading ") == "Bold and code  heading"


@pytest.mark.parametrize(
    "text, spoken",
    [
        (
            "A frittata works well ([mayoclinic.org](https://www.mayoclinic.org/recipes/frittata?utm_source=openai)).",
            "A frittata works well.",
        ),
        ("([mayoclinic.org](https://www.mayoclinic.org/x?p=1&utm_source=openai))", ""),
        ("Try [this frittata](https://example.com/frittata) tonight.", "Try this frittata tonight."),
        ("It's at https://example.com/a?b=1 if you want it.", "It's at if you want it."),
        ("See [Python](https://en.wikipedia.org/wiki/Python_(programming_language)) for more.", "See Python for more."),
    ],
)
def test_links_and_citations_are_never_read_out(text, spoken):
    assert clean_for_speech(text) == spoken


def test_speaker_box_is_identical_whether_streamed_or_whole():
    audio = (np.random.default_rng(1).normal(0, 3000, 24_000 * 2)).astype(np.int16).tobytes()
    whole = SpeakerBox(24_000).process(audio)
    box = SpeakerBox(24_000)
    streamed = b"".join(box.process(audio[i : i + 4096]) for i in range(0, len(audio), 4096))
    assert streamed == whole


def test_voice_with_effect_handles_odd_sized_chunks():
    class OddVoice:
        sample_rate = 24_000

        def stream(self, text):
            yield b"\x01"  # half a sample
            yield b"\x00" * 999

    out = b"".join(VoiceWithEffect(OddVoice(), "tars").stream("hi"))
    assert len(out) % 2 == 0 and len(out) >= 1000


def test_no_effect_returns_the_voice_unchanged():
    voice = object()
    assert apply_effect(voice, "") is voice


def test_html_entities_are_said_as_what_they_stand_for():
    assert clean_for_speech("Salt &amp; pepper, 5&nbsp;minutes") == "Salt & pepper, 5\xa0minutes"


def test_the_half_sentence_left_when_a_reply_is_stopped_never_reaches_the_voice():
    asked = []
    voice = types.SimpleNamespace(stream=lambda text: asked.append(text) or iter([b"audio"]))
    made, constructed = [], threading.Event()

    def pieces():
        yield "Half a sent"
        constructed.wait()
        made[0].stop()  # thrown away while it was being written
        yield "ence."

    made.append(StreamedReply(pieces(), voice, lambda sentence: None))
    constructed.set()
    assert list(made[0]) == [] and asked == []


def test_a_line_made_ahead_plays_as_it_is_and_the_rest_go_to_the_voice():
    asked = []
    voice = types.SimpleNamespace(stream=lambda text: asked.append(text) or iter([b"live"]))
    made: Future = Future()
    made.set_result([b"kept"])
    lines = {"Let's see.": made}
    reply = StreamedReply(iter(["Let's see. The news."]), voice, lambda sentence: None, lines.get)
    assert list(reply) == [b"kept", b"live"] and asked == ["The news."]


def test_a_slow_voice_starts_on_the_reply_s_first_clause_once_it_has_enough_words():
    pieces = ["Canberra is the capital of Australia,", " not Sydney, which surprises people.", " Next, a fact, here."]
    assert list(split_sentences(pieces, first_clause=4)) == [
        "Canberra is the capital of Australia,",
        "not Sydney, which surprises people.",
        "Next, a fact, here.",
    ]
    assert list(split_sentences(["Sure, I set it.", " Done, all of it, now."], first_clause=4)) == [
        "Sure, I set it.",
        "Done, all of it, now.",
    ]
    assert list(split_sentences(["It costs 1,000 dollars or so today."], first_clause=4)) == [
        "It costs 1,000 dollars or so today."
    ]
    assert list(split_sentences(pieces)) == [
        "Canberra is the capital of Australia, not Sydney, which surprises people.",
        "Next, a fact, here.",
    ]


def test_piper_and_its_effect_say_they_start_on_a_clause():
    from voice_assistant.effects import VoiceWithEffect
    from voice_assistant.tts import PiperSpeech

    assert PiperSpeech.first_clause == 4
    piper = type("Piper", (), {"sample_rate": 24000, "first_clause": 4})()
    assert VoiceWithEffect(piper, "tars").first_clause == 4


def test_the_effect_asks_its_voice_when_asked_and_closes_it():
    from voice_assistant.effects import VoiceWithEffect

    asked, closed = [], []

    class Voice:
        sample_rate = 24000

        def stream(self, text):
            asked.append(text)

            def audio():
                try:
                    yield b"\x00\x00" * 240
                    yield b"\x00\x00" * 240
                finally:
                    closed.append(text)

            return audio()

    voice = VoiceWithEffect(Voice(), "tars")
    first = voice.stream("first")
    assert asked == ["first"]  # before a chunk is taken
    next(first)
    first.close()
    assert closed == ["first"]


def test_tags_a_small_model_wraps_a_line_in_are_never_said():
    assert clean_for_speech("<p>Let's see.</p>") == "Let's see."
    assert clean_for_speech("<pause>Done, it's off.") == "Done, it's off."
    assert clean_for_speech("Is 3<4? Yes, and x > y too.") == "Is 3<4? Yes, and x > y too."
