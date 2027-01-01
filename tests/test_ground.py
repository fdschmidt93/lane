"""What lane makes of the colours of the terminal: dark ones stay as they are, on light ones grey text can be read."""

import asyncio
import os
import pty
import termios
import threading
import time

import pytest
from test_review_ui import seen, ui  # noqa: F401
from test_supervisor import until
from textual.color import Color

from lane.ui import api, ground

DARK, LIGHT = (Color(235, 219, 178), Color(40, 40, 40)), (Color(60, 56, 54), Color(251, 241, 199))


def terminal(answer, typed=b"", wait=1, palette=False):
    """What ask() makes of a terminal that says this when it is asked, while somebody types."""
    ours, its = pty.openpty()
    was = termios.tcgetattr(its)
    termios.tcsetattr(
        its, termios.TCSANOW, [was[0] & ~termios.ICRNL, *was[1:]]
    )  # as lane has it from its start on

    def talk():
        asked = b""
        while b"\x1b[c" not in asked:
            asked += os.read(ours, 100)
        os.write(ours, answer)

    os.write(ours, typed)
    threading.Thread(target=talk, daemon=True).start()
    try:
        return ground.ask(its, its, wait)[: 4 if palette else 3]
    finally:
        os.close(its), os.close(ours)


def test_the_terminal_is_asked():
    both = b"\x1b]10;rgb:3c3c/3838/3636\x1b\\\x1b]11;rgb:fbfb/f1f1/c7c7\x07"
    assert terminal(both + b"\x1b[?62;c") == (*LIGHT, b"")
    assert terminal(b"\x1b]11;rgb:28/28/28\x1b\\\x1b[?1;2c") == (None, DARK[1], b"")
    assert terminal(b"\x1b[?6c") == (None, None, b"")  # it knows no colours
    began = time.time()
    assert terminal(b"", wait=0.2) == (None, None, b"") and time.time() - began < 1


def test_the_colours_of_curves_are_those_of_the_terminal():
    """If it says them and they can be seen on its background."""
    said = (
        b"".join(b"\x1b]4;%d;rgb:%02x/80/80\x1b\\" % (n, 100 + n) for n in range(1, 7))
        + b"\x1b]11;rgb:00/00/00\x1b\\\x1b[?6c"
    )
    _, back, typed, palette = terminal(said, palette=True)
    assert typed == b"" and ground.Ground(None, back, palette).curves[:2] == ["#6A8080", "#678080"]
    assert (
        ground.Ground(None, Color(100, 128, 128), palette).curves is None
        and ground.Ground(None, back).curves is None
    )


def test_what_was_typed_ahead_is_kept():
    text = "grüße\r\x1b[A".encode()
    assert terminal(b"x\x1b]11;rgb:fb/f1/c7\x1b\\y\x1b[?62;cz", text) == (None, LIGHT[1], text + b"xyz")


@pytest.mark.parametrize(
    "answer",
    [
        "\x1b]5522;type=write:status=DONE\x1b\\",
        "\x1b_Gi=251658256;OK\x1b\\",
        "\x1b]11;rgb:fbfb/f1f1/c7c7\x07",
        "\x1b]4;3;rgb:fb/f1/c7\x1b\\",
        "\x1b[?997;2n",
    ],
)
def test_what_the_terminal_answers_is_no_key(answer):
    """However it is cut into pieces; what is typed before and after it is."""
    said = f"ab{answer}cd"
    for at in {*range(1, len(said))} - {3}:  # cut there it is an Escape so far, which nobody holds up
        told = []
        parser = ground.Parser(told.append)
        assert [e.key for part in (said[:at], said[at:]) for e in parser.feed(part)] == [
            "a",
            "b",
            "c",
            "d",
        ], at
        assert [m[0] for m in told] == [answer]


def test_the_beginning_of_an_answer_that_never_ends_was_typed():
    parser = ground.Parser()
    assert not [*parser.feed("\x1b]5"), *parser.tick()]  # it may be an answer
    parser.since -= 1
    keys = [e.key for e in parser.tick()]
    time.sleep(0.2)  # Textual itself waits, too
    assert "5" in [*keys, *(e.key for e in parser.tick())]  # it was typed


async def drawn(ui, text, back):  # noqa: F811
    """The styles of the screen by their words."""
    ui.fake.sessions["main"].update(thinking="high", levels=["low", "high"])
    fake, app, pilot = await ui(terminal=ground.Ground(text, back))
    fake.block(kind="user", text="my question")
    fake.block(
        kind="text",
        md="the answer",
        reasoning="a thought",
        state="done",
        final=True,
        took={"steps": 3, "seconds": 4, "cost": 0},
    )
    await until(lambda: "3 steps" in seen(app))
    return [s for line in app.screen._compositor.render_strips() for s in line if s.text.strip() and s.style]


@pytest.mark.parametrize("colours", [LIGHT, DARK])
async def test_grey_text_can_be_read(ui, colours):  # noqa: F811
    parts = await drawn(ui, *colours)
    assert not [p.text for p in parts if p.style.dim]
    for word in ("thought: a thought", "3 steps", "high"):
        colour = next(p.style.color for p in parts if word in p.text)
        assert ground.contrast(Color.from_rich_color(colour), colours[1]) >= 4.5, word
    mine = next(p.style for p in parts if "my question" in p.text)
    assert ground.contrast(Color.from_rich_color(mine.bgcolor), colours[0]) >= 4.5


async def test_a_terminal_that_does_not_say_its_colours_draws_it_itself(ui):  # noqa: F811
    parts = await drawn(ui, None, None)
    assert all(
        next(p.style.dim for p in parts if word in p.text) for word in ("thought: a thought", "3 steps")
    )


async def test_the_terminal_gets_other_colours(ui):  # noqa: F811
    """All that is on the screen goes along, both ways, and a theme that you chose stays."""
    await drawn(ui, *DARK)
    app = api._App.now
    styles = lambda: [
        (s.text, s.style.color)
        for line in app.screen._compositor.render_strips()
        for s in line
        if s.text.strip() and s.style
    ]
    grey = lambda: next((Color.from_rich_color(c) for x, c in styles() if "3 steps" in x and c), None)
    for colours in (LIGHT, DARK):
        app.post_message(ground.Colours(*colours))
        await until(lambda: (c := grey()) and ground.contrast(c, colours[1]) >= 4.5)
    app.theme = "nord"
    app.post_message(ground.Colours(*LIGHT))
    await asyncio.sleep(0.5)
    assert app.theme == "nord"


@pytest.mark.parametrize(
    "theme, colours", [("textual-light", DARK), ("gruvbox", LIGHT), ("ansi-light", DARK)]
)
async def test_a_theme_other_than_terminal_has_its_own_colours(ui, theme, colours):  # noqa: F811
    """Text and background of all that is drawn: none of its colours stands on one of the terminal's."""
    await drawn(ui, *colours)
    app = api._App.now

    def foreign():
        styles = [s.style for line in app.screen._compositor.render_strips() for s in line if s.text.strip()]
        return [
            s for s in styles if not (s and s.color and s.color.triplet and s.bgcolor and s.bgcolor.triplet)
        ]

    assert foreign()  # the theme `terminal` leaves them to the terminal
    app.theme = theme
    await until(lambda: not foreign())
    app.post_message(ground.Colours(*(LIGHT if colours == DARK else DARK)))
    await asyncio.sleep(0.2)
    assert not foreign()
    strips = app.screen._compositor.render_strips()
    mine = next(s.style for line in strips for s in line if "my question" in s.text)
    text, back = (Color.from_rich_color(c) for c in (mine.color, mine.bgcolor))
    assert ground.contrast(text, back) >= 4.5
    app.theme = "terminal"
    await until(foreign)
