"""Words on the LED panel: wrapped, the biggest size that fits, centred, a colour a line (display_text.py)."""

import numpy as np
import pytest

from voice_assistant import display_text as dt


def lit(frame):
    ys, xs = np.nonzero(frame.any(2))
    return ys.min(), ys.max(), xs.min(), xs.max()


def test_every_font_writes_a_short_greeting():
    for family in dt.families():
        frame = dt.render("Hi", family)
        assert frame.shape == (64, 64, 3) and frame.any(), family


def test_the_words_are_centred_on_the_panel():
    top, bottom, left, right = lit(dt.render("Welcome back", "clean"))
    assert abs(top - (63 - bottom)) <= 1 and abs(left - (63 - right)) <= 1


def test_the_biggest_size_that_fits_is_taken():
    short, long = dt.layout("Hi", "clean")[0], dt.layout("You're welcome, see you soon", "clean")[0]
    assert short["height"] * short["scale"] > long["height"] * long["scale"]


def test_words_wrap_and_a_line_break_is_kept():
    assert (
        dt.layout("Home sweet home", "clean")[1] == ["Home sweet", "home"]
        or len(dt.layout("Home sweet home", "clean")[1]) >= 2
    )
    assert dt.layout("Good\nnight", "clean")[1] == ["Good", "night"]


def test_each_line_takes_the_next_colour():
    frame = dt.render("Good\nnight", "clean", ["#ff0000", "#0000ff"])
    ys, _ = np.nonzero(frame.any(2))
    first = frame[ys.min()][frame[ys.min()].any(1)][0]
    last = frame[ys.max()][frame[ys.max()].any(1)][0]
    assert tuple(first) == (255, 0, 0) and tuple(last) == (0, 0, 255)


def test_curly_quotes_fall_back_in_fonts_without_them():
    assert dt.render("You’re welcome", "clean").any()


def test_what_doesnt_fit_is_said():
    with pytest.raises(dt.TextError, match="too long"):
        dt.render("x" * 61, "compact")
    with pytest.raises(dt.TextError, match="nothing to write"):
        dt.render("  ", "clean")


def test_the_goodbye_gets_a_font_it_fits_and_a_colour():
    import random

    for seed in range(20):
        font, colour = dt.goodbye_look("You're welcome.", random.Random(seed).choice)
        assert dt.render("You're welcome.", font, [colour]).any()
